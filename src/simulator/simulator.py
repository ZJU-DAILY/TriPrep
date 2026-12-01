"""Conversational user simulator for one task.

Each case receives a new simulator containing its hidden user profile, public
task data, and Q&A history. Its only interaction interface is
``ask(question, options)``. The runtime's corresponding ``task.ask_user``
function propagates simulator failures as terminal case aborts; methods must
not convert them into recoverable tool feedback.

Answers must trace to the task, user profile, or conversation history; when
there is no basis, the simulated user answers naturally, for example that they
have no special preference or do not know. Malformed model output is reported
immediately rather than retried.

``ask`` returns as soon as the model answers. It does not sleep, and it does
not record a human reading or typing time.
"""

from __future__ import annotations

import csv
import io
import json
import re
import time
from pathlib import Path
from typing import Any

from llm_client.llm_client import LLMClient
from llm_gateway.client_protocol import (
    is_transient_llm_error, retry_delay_seconds, retry_limit,
)


class SimulatorError(Exception):
    """Invalid simulator question or model output."""


def _is_transient_llm_error(error: Exception) -> bool:
    if is_transient_llm_error(error):
        return True
    text = repr(error).casefold()
    return any(marker in text for marker in (
        "apiconnectionerror", "apitimeouterror", "remoteprotocolerror",
    ))


_PROMPT_DIR = Path(__file__).resolve().parent
_SYSTEM_PROMPT = (_PROMPT_DIR / "system_prompt.md").read_text(
    encoding="utf-8"
).strip()


def _preview_csv(path: str | Path) -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    with open(path, newline="", encoding="utf-8-sig") as file:
        reader = csv.reader(file)
        for index, row in enumerate(reader):
            if index > 3:
                writer.writerow(["..."])
                break
            writer.writerow(row)
    return output.getvalue().rstrip("\n")


def _build_system_prompt(spec: dict) -> str:
    source_previews = []
    for source in spec['source_tables']:
        text = _preview_csv(source['csv_path'])
        fence = '`' * max(3, 1 + max((len(m.group()) for m in re.finditer(r'`+', text)), default=0))
        source_previews.append(f"## {source['table_id']} ({source['filename']})\n{fence}csv\n{text}\n{fence}")
    schemas = []
    for target in spec['target_schemas']:
        schemas.append(f"## {target['target_id']}")
        schemas.extend(f"- {column['name']} ({column['type']})" for column in target['columns'])
    return _SYSTEM_PROMPT.format(
        instruction=spec["instruction"].strip(),
        target_schemas='\n'.join(schemas),
        source_tables='\n\n'.join(source_previews),
        user_profile=spec["user_profile"].strip(),
    )


def _question_text(question: str, options: list[str], level: str) -> str:
    return (question + f'\n\n{level} Preset options (zero-based indices)\n\n'
            + ('\n'.join(f'- **{index}:** {option}' for index, option in enumerate(options))
               if options else 'No preset options; answer freely.'))


class UserSimulator:
    """One in-process simulator instance for one task."""

    def __init__(self, client: LLMClient, spec: dict, *, max_attempts: int = 3):
        self._client = client
        self._max_attempts = max_attempts
        self._system_prompt = _build_system_prompt(spec)
        self._history: list[dict] = []

    def ask(self, question: str, options: list[str]) -> dict:
        if not question or not question.strip():
            raise SimulatorError("empty question")
        answer = self._answer(question, options)
        self._history.append(
            {"question": question, "options": options, "answer": answer}
        )
        return answer

    # ---- answering -----------------------------------------------------

    def _answer_messages(self, question: str, options: list[str]) -> list[dict]:
        # One Markdown message carries the earlier questions, their options and
        # the answers actually delivered, so no earlier turn shows the model a
        # reply that is not the JSON object it must return.
        parts = []
        if self._history:
            parts.append('# Earlier conversation')
            for number, item in enumerate(self._history, 1):
                answer = item['answer']
                delivered = (f"Selected preset option {answer['option_index']}: "
                             f"{item['options'][answer['option_index']]}"
                             if answer['option_index'] is not None else f"Free answer: {answer['text']}")
                parts.append(f'## Earlier question {number}\n\n' + _question_text(item['question'], item['options'], '###')
                             + '\n\n### Answer delivered to the agent\n\n' + delivered)
        parts.append('# Question\n\n' + _question_text(question, options, '##'))
        return [{"role": "system", "content": self._system_prompt},
                {"role": "user", "content": '\n\n'.join(parts)}]

    def _answer(self, question: str, options: list[str]) -> dict:
        # Choose a complete option or give a complete free answer in one call.
        content = self._complete(self._answer_messages(question, options))
        parsed = self._parse_answer(content, len(options))
        if parsed is None:
            raise SimulatorError('simulator returned a malformed answer')
        return parsed

    def _complete(self, messages):
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self._client.chat.completions.create(
                    messages=messages,
                    response_format={"type": "json_object"},
                )
                break
            except Exception as exc:
                if (attempt >= retry_limit(exc, self._max_attempts)
                        or not _is_transient_llm_error(exc)):
                    raise
                # Offset this retry from the method workers' retry schedule so
                # one transient upstream disconnect does not create a new burst.
                # A 429 that names Retry-After waits at least that long.
                time.sleep(retry_delay_seconds(exc, 1.5 * attempt))
        try:
            content = response.choices[0].message.content
        except (AttributeError, IndexError):
            content = None
        return content

    @staticmethod
    def _parse_answer(content: Any, n_options: int) -> dict | None:
        """Parse one selected option or free answer; reject mixed output."""
        if not isinstance(content, str):
            return None
        try:
            answer = json.loads(content)
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(answer, dict):
            return None
        if set(answer) == {'option_index'}:
            index = answer['option_index']
            if type(index) is int and 0 <= index < n_options:
                return {'option_index': index, 'text': None}
            return None
        if set(answer) != {"text"}:
            return None
        text = answer["text"]
        if isinstance(text, str) and text.strip():
            return {"option_index": None, "text": text}
        return None
