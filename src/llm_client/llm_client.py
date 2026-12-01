"""Small OpenAI SDK wrapper for request parameters and per-task call logs."""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from openai import OpenAI

from runtime.clock import utc_iso_timestamp
from runtime.events import EventLogger
from llm_gateway.client_protocol import require_complete_response, is_cancelled_call


def _json_default(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    raise TypeError(f"object of type {type(value).__name__} is not JSON serializable")


class LLMCallLogger:
    """Append complete call records to one task-local JSONL file."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=False)
        self._lock = threading.Lock()
        self._next_call_number = 1

    def next_call_id(self) -> str:
        with self._lock:
            call_id = f"llm-{self._next_call_number:04d}"
            self._next_call_number += 1
            return call_id

    def append(self, record: dict[str, Any]) -> None:
        line = json.dumps(
            record,
            ensure_ascii=False,
            sort_keys=True,
            default=_json_default,
        )
        with self._lock, self.path.open("a", encoding="utf-8") as file:
            file.write(line + "\n")


class CancellableRequestHandle:
    """Registered Gateway request ID with explicit cancel/release controls."""

    HEADER = "X-TriPrep-Request-ID"

    def __init__(self, client: "LLMClient", request_id: str):
        self._client = client
        self.request_id = request_id
        self._lock = threading.Lock()
        self._cancel_result: dict[str, Any] | None = None
        self._released = False

    @property
    def extra_headers(self) -> dict[str, str]:
        return {self.HEADER: self.request_id}

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            if self._released:
                raise RuntimeError(
                    f"cannot cancel released request {self.request_id}"
                )
            if self._cancel_result is not None:
                return dict(self._cancel_result)
            result = self._client._request_control("cancel", self.request_id)
            if result.get("cancelled") not in {True, False}:
                raise RuntimeError(
                    "gateway cancel response is missing boolean cancelled"
                )
            self._cancel_result = result
            return dict(result)

    def release(self) -> dict[str, Any]:
        with self._lock:
            if self._released:
                return {
                    "request_id": self.request_id,
                    "released": True,
                    "state": "released",
                }
            result = self._client._request_control("release", self.request_id)
            if result.get("released") is not True:
                raise RuntimeError(
                    "gateway release response did not confirm release"
                )
            self._released = True
            return result


class LLMClient:
    """Expose ``client.chat.completions.create()`` like the official SDK."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        timeout_seconds: float | None,
        fixed_params: dict[str, Any],
        logger: LLMCallLogger,
        event_logger: EventLogger | None,
        role: str,
    ):
        self._fixed_params = dict(fixed_params)
        self._logger = logger
        self._events = event_logger
        self._role = role
        self._api_key = api_key
        self._control_base_url = base_url.rstrip("/") + "/control/requests"
        self._control_client = httpx.Client(timeout=10.0 if timeout_seconds is None else timeout_seconds)
        self._openai = OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout_seconds,
            max_retries=0,
        )
        self._close_lock = threading.Lock()
        self._closed = False
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._create)
        )

    def prepare_cancellable_request(self) -> CancellableRequestHandle:
        """Register one request before its Chat Completions call starts."""

        request_id = str(uuid.uuid4())
        result = self._request_control("register", request_id)
        if result.get("registered") is not True:
            raise RuntimeError(
                "gateway register response did not confirm registration"
            )
        return CancellableRequestHandle(self, request_id)

    def _request_control(self, action: str, request_id: str) -> dict[str, Any]:
        response = self._control_client.post(
            f"{self._control_base_url}/{action}",
            headers={"Authorization": f"Bearer {self._api_key}"},
            json={"request_id": request_id},
        )
        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError(
                f"gateway {action} returned non-JSON status {response.status_code}"
            ) from exc
        if response.status_code != 200:
            raise RuntimeError(
                f"gateway {action} failed with status {response.status_code}: "
                f"{payload}"
            )
        if not isinstance(payload, dict) or payload.get("request_id") != request_id:
            raise RuntimeError(
                f"gateway {action} response does not match request {request_id}"
            )
        return payload

    def _create(self, **supplied: Any):
        # Fixed parameters provide the normal model/transport defaults, while
        # a caller may override an optional per-agent control such as
        # ``reasoning_effort`` for a particular tool-oriented turn.
        request = {**self._fixed_params, **supplied}
        headers = dict(request.get("extra_headers") or {})
        supplied_request_id = headers.get(CancellableRequestHandle.HEADER)
        owned_request = not (isinstance(supplied_request_id, str) and supplied_request_id)
        request_id = str(uuid.uuid4()) if owned_request else supplied_request_id
        headers[CancellableRequestHandle.HEADER] = request_id
        request["extra_headers"] = headers
        call_id = self._logger.next_call_id()
        record = {
            "call_id": call_id,
            "role": self._role,
            "started_at": utc_iso_timestamp(),
            "finished_at": None,
            "duration_ms": None,
            "request": request,
            "response": None,
            "response_headers": None,
            "error": None,
        }
        started = time.monotonic()
        registered = not owned_request
        try:
            if self._events is not None:
                self._events.log("LLM_CALL_STARTED", {
                    "call_id": call_id, "role": self._role, "model": request.get("model"),
                    "request_id": request_id,
                })
            if owned_request:
                self._request_control("register", request_id)
                registered = True
            raw = self._openai.chat.completions.with_raw_response.create(**request)
            record["response_headers"] = dict(raw.headers)
            response = require_complete_response(raw.parse())
            record["response"] = response
            return response
        except Exception as error:
            error_response = getattr(error, "response", None)
            if error_response is not None:
                record["response_headers"] = dict(error_response.headers)
            record["error"] = {
                "type": type(error).__name__,
                "message": str(error),
                "status_code": getattr(error, "status_code", None),
                "body": getattr(error, "body", None),
            }
            raise
        finally:
            if owned_request and registered:
                try:
                    self._request_control("release", request_id)
                except Exception as exc:
                    record["release_error"] = f"{type(exc).__name__}: {exc}"
            record["finished_at"] = utc_iso_timestamp()
            record["duration_ms"] = round(
                (time.monotonic() - started) * 1000
            )
            record['cancelled'] = is_cancelled_call(record)
            self._logger.append(record)
            if self._events is not None:
                usage = None
                if record["response"] is not None:
                    usage_object = getattr(
                        record["response"], "usage", None
                    )
                    if usage_object is not None:
                        usage = {
                            "prompt_tokens": getattr(
                                usage_object, "prompt_tokens", None
                            ),
                            "completion_tokens": getattr(
                                usage_object, "completion_tokens", None
                            ),
                        }
                self._events.log(
                    "LLM_CALL_FINISHED",
                    {
                        "call_id": call_id,
                        "request_id": request_id,
                        "cleanup_required": bool(record.get("release_error")) or not registered,
                        "role": self._role,
                        "model": request.get("model"),
                        "ok": record["error"] is None,
                        "cancelled": record['cancelled'],
                        "duration_ms": record["duration_ms"],
                        "usage": usage,
                    },
                )

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._openai.close()
        finally:
            self._control_client.close()
