"""Event log and case clock.

Every event carries:
- ``time`` (the UTC wall-clock time when the event is written),
- ``case_time_ms`` (elapsed time since this case clock was created),
- detail payload.

The clock follows real elapsed time. A run does not insert a human reading
or typing interval. The only experiment deadline is the per-case limit that
stops a hung case.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from runtime.clock import utc_timestamp


class Stopwatch:
    """Elapsed time since this case clock was created."""

    def __init__(self, shared_state=None):
        # Shared 3-slot clock state passed across spawned worker processes.
        self._state = shared_state if shared_state is not None else [time.monotonic(), 0.0, -1.0]
        self._lock = shared_state.get_lock() if shared_state is not None else threading.RLock()

    def now_ms(self) -> int:
        with self._lock:
            anchor_wall, anchor_virtual, _frozen = self._state[:]
            return round(anchor_virtual + (time.monotonic() - anchor_wall) * 1000)


class EventLogger:
    """Append-only log of events observed by the experiment framework."""

    def __init__(
        self,
        path: str | Path,
        stopwatch: Stopwatch,
        observer: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=False)
        self._stopwatch = stopwatch
        self._observer = observer
        self._events: list[dict] = []
        self._lock = threading.RLock()

    def log(self, event_type: str, detail: dict[str, Any]) -> None:
        with self._lock:
            event = {
                "type": event_type,
                "time": utc_timestamp(),
                "case_time_ms": self._stopwatch.now_ms(),
                "detail": detail,
            }
            self._events.append(event)
            with open(self.path, "a", encoding="utf-8") as file:
                file.write(json.dumps(event, ensure_ascii=False) + "\n")
        if self._observer is not None:
            try:
                self._observer(event)
            except Exception:
                # Terminal progress is observational. A display failure must
                # never change the task result or event log.
                pass

    @property
    def events(self) -> list[dict]:
        with self._lock:
            return list(self._events)
