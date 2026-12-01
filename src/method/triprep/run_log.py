"""Structured, cross-referenced logs for one TriPrep run."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from runtime.clock import utc_timestamp


AGENTS = {"profiler", "synthesizer", "validator"}
STREAM_FILES = {
    "timeline": "triprep.jsonl",
    "task_profile": "task_profile.jsonl",
    "state": "state.jsonl",
    "pipeline": "pipeline.jsonl",
    "tests": "tests.jsonl",
    "validation": "validation.jsonl",
    **{f"agent:{name}": f"{name}.jsonl" for name in sorted(AGENTS)},
}
STREAM_DESCRIPTIONS = {
    "timeline": "Concise cross-stream timeline used by experiment reporting.",
    "task_profile": "Atomic Task Profile edits, establishment checks and immutable work versions.",
    "state": "Shared-state, alignment, feedback, lifecycle, and submission transitions.",
    "pipeline": "Every generated Pipeline revision with complete source and exact content basis.",
    "tests": "Every Validator test revision with complete source and exact content basis.",
    "validation": "Test generation and each black-box validation case and outcome.",
    "agent:profiler": "Profiler context, LLM turns, retries, tools, and lifecycle.",
    "agent:synthesizer": "Synthesizer context, LLM turns, retries, tools, and lifecycle.",
    "agent:validator": "Validator context, LLM turns, retries, tools, and lifecycle.",
}


class TriPrepRunLogger:
    """Write one event to a concise timeline and one or more detailed streams.

    Every logical event receives one globally monotonic ``event_id``. Copies in
    stream-specific files retain that ID and add a stream-local ``seq``, making
    concurrent Agent activity unambiguous without forcing every reader through
    one very large file.
    """

    def __init__(
        self,
        log_dir: str | Path,
        *,
        metadata: dict[str, Any] | None = None,
    ):
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._paths = {
            stream: self.log_dir / filename
            for stream, filename in STREAM_FILES.items()
        }
        for path in self._paths.values():
            path.touch(exist_ok=True)
        self._lock = threading.RLock()
        self._started = time.monotonic()
        self._event_id = 0
        self._stream_seq = {stream: 0 for stream in STREAM_FILES}
        self._streams = {}
        manifest = {
            "schema_version": 1,
            "created_at": utc_timestamp(),
            "metadata": metadata or {},
            "event_identity": (
                "event_id is global across all JSONL files; seq is local to one file"
            ),
            "streams": {
                stream: {
                    "file": filename,
                    "description": STREAM_DESCRIPTIONS[stream],
                }
                for stream, filename in STREAM_FILES.items()
            },
        }
        (self.log_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    @property
    def path(self) -> Path:
        return self._paths["timeline"]

    def iter_records(self):
        with self.path.open(encoding='utf-8') as file:
            for line in file:
                if line.strip():
                    yield json.loads(line)

    def close(self):
        with self._lock:
            for file in self._streams.values():
                file.close()
            self._streams.clear()

    def agent(self, name: str, branch_id: str = "main", *, subagent_id=None) -> "AgentRunLogger":
        if name not in AGENTS:
            raise ValueError(f"unknown TriPrep agent: {name!r}")
        return AgentRunLogger(self, name, branch_id, subagent_id=subagent_id)

    def log_state(
        self,
        event_type: str,
        detail: dict[str, Any],
        *,
        agent: str | None = None,
        timeline_detail: dict[str, Any] | None = None,
    ) -> None:
        destinations = ["state"]
        if agent is not None:
            if agent not in AGENTS:
                raise ValueError(f"unknown TriPrep agent: {agent!r}")
            destinations.append(f"agent:{agent}")
        self._emit(
            destinations,
            event_type,
            detail,
            agent=agent,
            timeline_detail=timeline_detail,
        )

    def log_details(
        self,
        event_type: str,
        detail: dict[str, Any],
        *,
        timeline_detail: dict[str, Any] | None = None,
    ) -> None:
        self._emit(
            ["task_profile"],
            event_type,
            detail,
            timeline_detail=timeline_detail,
        )

    def log_artifact(
        self,
        kind: str,
        event_type: str,
        detail: dict[str, Any],
        *,
        agent: str,
        timeline_detail: dict[str, Any] | None = None,
    ) -> None:
        if kind not in {"pipeline", "tests"}:
            raise ValueError(f"unknown artifact kind: {kind!r}")
        self._emit(
            [kind, f"agent:{agent}"],
            event_type,
            detail,
            agent=agent,
            timeline_detail=timeline_detail,
        )

    def log_validation(
        self,
        event_type: str,
        detail: dict[str, Any],
        *,
        timeline_detail: dict[str, Any] | None = None,
    ) -> None:
        self._emit(
            ["validation", "agent:validator"],
            event_type,
            detail,
            agent="validator",
            timeline_detail=timeline_detail,
        )

    def _emit(
        self,
        destinations: list[str],
        event_type: str,
        detail: dict[str, Any],
        *,
        agent: str | None = None,
        timeline_detail: dict[str, Any] | None = None,
    ) -> None:
        if not isinstance(event_type, str) or not event_type:
            raise ValueError("event_type must be a non-empty string")
        if not isinstance(detail, dict):
            raise ValueError("log detail must be an object")
        unique_destinations = list(dict.fromkeys(destinations))
        if any(stream not in self._paths or stream == "timeline" for stream in unique_destinations):
            raise ValueError(f"invalid log destinations: {unique_destinations!r}")

        with self._lock:
            self._event_id += 1
            event_id = self._event_id
            timestamp = utc_timestamp()
            monotonic = time.monotonic()
            elapsed_ms = round((monotonic - self._started) * 1000)

            for stream in unique_destinations:
                self._stream_seq[stream] += 1
                record = {
                    "event_id": event_id,
                    "seq": self._stream_seq[stream],
                    "time": timestamp,
                    "elapsed_ms": elapsed_ms,
                    "monotonic": monotonic,
                    "stream": stream,
                    "type": event_type,
                    "detail": detail,
                }
                if agent is not None:
                    record["agent"] = agent
                self._append(self._paths[stream], record)

            self._stream_seq["timeline"] += 1
            timeline_record = {
                "event_id": event_id,
                "seq": self._stream_seq["timeline"],
                "time": timestamp,
                "elapsed_ms": elapsed_ms,
                "monotonic": monotonic,
                "stream": unique_destinations[0],
                "type": event_type,
                "detail": detail if timeline_detail is None else timeline_detail,
            }
            if agent is not None:
                # Include ``label`` for downstream log consumers and experiment reporting.
                timeline_record["label"] = agent
            self._append(self._paths["timeline"], timeline_record)

    def _append(self, path: Path, record: dict[str, Any]) -> None:
        file = self._streams.get(path)
        if file is None:
            file = path.open('a', encoding='utf-8', buffering=1)
            self._streams[path] = file
        file.write(json.dumps(record, ensure_ascii=False) + "\n")


class AgentRunLogger:
    """Agent-facing logger that mirrors concise events to ``triprep.jsonl``."""

    def __init__(self, owner: TriPrepRunLogger, name: str, branch_id: str = "main", *, subagent_id=None):
        self._owner = owner
        self._name = name
        self._branch_id = branch_id
        self._subagent_id = subagent_id

    def _scope(self, detail):
        return dict(detail, branch_id=self._branch_id,
                    **(dict(subagent_id=self._subagent_id) if self._subagent_id else {}))

    @property
    def label(self) -> str:
        return self._name + ('/' + self._subagent_id if self._subagent_id else '')

    @property
    def path(self) -> Path:
        return self._owner._paths[f"agent:{self._name}"]

    def log(self, event_type: str, detail: dict[str, Any]) -> None:
        detail = self._scope(detail)
        self._owner._emit(
            [f"agent:{self._name}"],
            event_type,
            detail,
            agent=self._name,
        )

    def log_detailed(
        self,
        event_type: str,
        detail: dict[str, Any],
        *,
        timeline_detail: dict[str, Any],
    ) -> None:
        detail = self._scope(detail)
        timeline_detail = self._scope(timeline_detail)
        self._owner._emit(
            [f"agent:{self._name}"],
            event_type,
            detail,
            agent=self._name,
            timeline_detail=timeline_detail,
        )

    def log_artifact(
        self,
        kind: str,
        event_type: str,
        detail: dict[str, Any],
        *,
        timeline_detail: dict[str, Any] | None = None,
    ) -> None:
        self._owner.log_artifact(
            kind,
            event_type,
            self._scope(detail),
            agent=self._name,
            timeline_detail=self._scope(timeline_detail) if timeline_detail is not None else None,
        )

    def log_validation(
        self,
        event_type: str,
        detail: dict[str, Any],
        *,
        timeline_detail: dict[str, Any] | None = None,
    ) -> None:
        if self._name != "validator":
            raise ValueError("only Validator can write the validation stream")
        self._owner.log_validation(
            event_type,
            self._scope(detail),
            timeline_detail=self._scope(timeline_detail) if timeline_detail is not None else None,
        )
