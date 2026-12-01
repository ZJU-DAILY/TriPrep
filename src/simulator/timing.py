"""Human response-time model for post-hoc interaction latency analysis (ms).

Reading covers the question and every option. Thinking is a fixed duration.
Selecting a preset option takes a fixed duration; a free-text answer is typed
at the supplied speed. Words are split on whitespace. Live runs return model
answers immediately and record every question, option list, and answer in
``events.jsonl``; callers apply these helpers post hoc with chosen speeds.
"""

from __future__ import annotations

import math


def _word_count(text: str) -> int:
    return len(text.split())


def compute_user_time_ms(
    question: str,
    options: list[str],
    *,
    selected_option: bool,
    answer_text: str | None,
    timing: dict,
) -> int:
    reading_words = _word_count(question) + sum(_word_count(o) for o in options)
    reading_ms = reading_words / timing["reading_wpm"] * 60_000
    thinking_ms = timing["thinking_ms"]
    if selected_option:
        answer_ms = timing["option_select_ms"]
    else:
        if not isinstance(answer_text, str) or not answer_text.strip():
            raise ValueError("free-text simulator answer must be non-empty")
        answer_words = _word_count(answer_text)
        answer_ms = answer_words / timing["typing_wpm"] * 60_000
    return round(reading_ms + thinking_ms + answer_ms)


def require_timing(timing: dict) -> dict:
    """Validate the four speed parameters used to model one human response."""

    result = {}
    for key in ("reading_wpm", "typing_wpm"):
        value = timing.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"{key} must be a positive number")
        result[key] = float(value)
    for key in ("thinking_ms", "option_select_ms"):
        value = timing.get(key)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
            or int(value) != value
        ):
            raise ValueError(f"{key} must be a positive integer")
        result[key] = int(value)
    return result


def user_time_from_details(question_detail: dict, answer_detail: dict, timing: dict) -> int:
    """Human response for one recorded question, at the supplied speed."""

    timing = require_timing(timing)
    question_detail = question_detail if isinstance(question_detail, dict) else {}
    answer_detail = answer_detail if isinstance(answer_detail, dict) else {}
    question = question_detail.get("question")
    options = question_detail.get("options")
    args = question_detail.get("args")
    if not isinstance(question, str) or not question.strip():
        if isinstance(args, dict):
            question = args.get("question")
            if not isinstance(options, list):
                options = args.get("options")
    if not isinstance(question, str):
        question = ""
    if not isinstance(options, list):
        options = []
    answer = answer_detail.get("answer")
    if not isinstance(answer, dict):
        answer = {}
    option_index = answer.get("option_index", answer_detail.get("option_index"))
    text = answer.get("text", answer_detail.get("answer_text", answer_detail.get("text")))
    selected = option_index is not None
    if not selected and (not isinstance(text, str) or not text.strip()):
        raise ValueError("recorded answer has no text to apply a human speed")
    return compute_user_time_ms(
        question,
        [item if isinstance(item, str) else str(item) for item in options],
        selected_option=selected,
        answer_text=text if isinstance(text, str) else None,
        timing=timing,
    )
