"""Thread-safe lifecycle registry for cancellable gateway requests."""

from __future__ import annotations

import threading
from dataclasses import dataclass

from llm_gateway.cancellable_request import CancellationToken


class RequestRegistryError(ValueError):
    """A request ID operation violates the control protocol."""


@dataclass
class _RequestEntry:
    token: CancellationToken
    state: str = "registered"
    release_requested: bool = False


class RequestRegistry:
    """Own request IDs from registration through explicit release."""

    def __init__(self) -> None:
        self._entries: dict[str, _RequestEntry] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _validate_request_id(request_id: object) -> str:
        if not isinstance(request_id, str) or not request_id.strip():
            raise RequestRegistryError("request_id must be a non-empty string")
        if request_id != request_id.strip() or len(request_id) > 128:
            raise RequestRegistryError(
                "request_id must be at most 128 characters without outer whitespace"
            )
        return request_id

    def register(self, request_id: object) -> dict[str, str | bool]:
        request_id = self._validate_request_id(request_id)
        with self._lock:
            if request_id in self._entries:
                raise RequestRegistryError(
                    f"request_id is already registered: {request_id}"
                )
            self._entries[request_id] = _RequestEntry(CancellationToken())
        return {
            "request_id": request_id,
            "registered": True,
            "state": "registered",
        }

    def claim(self, request_id: object) -> CancellationToken:
        request_id = self._validate_request_id(request_id)
        with self._lock:
            entry = self._entries.get(request_id)
            if entry is None:
                raise RequestRegistryError(
                    f"request_id is not registered: {request_id}"
                )
            if entry.state not in {"registered", "cancelled"}:
                raise RequestRegistryError(
                    f"request_id cannot be claimed from state {entry.state}: "
                    f"{request_id}"
                )
            entry.state = "active_cancelled" if entry.state == "cancelled" else "active"
            return entry.token

    def cancel(self, request_id: object) -> dict[str, str | bool]:
        request_id = self._validate_request_id(request_id)
        with self._lock:
            entry = self._entries.get(request_id)
            if entry is None:
                raise RequestRegistryError(
                    f"request_id is not registered: {request_id}"
                )
            previous_state = entry.state
            if previous_state == "registered":
                entry.state = "cancelled"
                cancelled = True
            elif previous_state in {"active", "active_cancelled", "cancelled"}:
                entry.state = (
                    "active_cancelled"
                    if previous_state.startswith("active")
                    else "cancelled"
                )
                cancelled = True
            elif previous_state == "completed":
                cancelled = False
            else:
                raise RequestRegistryError(
                    f"request_id has invalid state {previous_state}: {request_id}"
                )
            token = entry.token
            state = entry.state
        if cancelled:
            token.cancel()
        return {
            "request_id": request_id,
            "cancelled": cancelled,
            "state": state,
        }

    def complete(self, request_id: str) -> None:
        with self._lock:
            entry = self._entries.get(request_id)
            if entry is None:
                return
            if entry.release_requested:
                del self._entries[request_id]
            else:
                entry.state = "completed"

    def release(self, request_id: object) -> dict[str, str | bool]:
        request_id = self._validate_request_id(request_id)
        with self._lock:
            entry = self._entries.get(request_id)
            if entry is None:
                raise RequestRegistryError(
                    f"request_id is not registered: {request_id}"
                )
            if entry.state in {"active", "active_cancelled"}:
                entry.release_requested = True
                state = "release_pending"
            else:
                del self._entries[request_id]
                state = "released"
        return {
            "request_id": request_id,
            "released": True,
            "state": state,
        }
