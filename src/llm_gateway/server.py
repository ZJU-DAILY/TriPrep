"""Threaded local JSON gateway backed by configurable upstream protocols."""

import http.client
import json
import ssl
import sys
from threading import BoundedSemaphore
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, Request, build_opener

import certifi
import httpx

from config import GatewayConfig, UpstreamConfig
from .chat_completions import (
    GatewayProtocolError,
    aggregate_chat_completion,
    iter_sse_payloads,
)
from .responses import (
    build_responses_request,
    aggregate_responses,
    upstream_path,
)
from .anthropic_messages import build_messages_request, aggregate_messages
from .client_protocol import upstream_headers
from .openrouter import adapt_openrouter_reasoning
from .cancellable_request import (
    RequestCancelledError,
    forward_cancellable_completion,
)
from .request_registry import RequestRegistry, RequestRegistryError


_UPSTREAM_SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
_REQUEST_ID_HEADER = "X-TriPrep-Request-ID"


class GatewayState:
    """Mutable state shared by all request-handler threads."""

    def __init__(self, config: GatewayConfig):
        self.config = config
        self.requests = RequestRegistry()
        self.completion_slots = BoundedSemaphore(config.max_concurrent_requests)


class GatewayHTTPServer(ThreadingHTTPServer):
    def __init__(self, address, handler_class, state: GatewayState):
        self.state = state
        super().__init__(address, handler_class)


class GatewayRequestHandler(BaseHTTPRequestHandler):
    """OpenAI-compatible JSON handler backed by upstream SSE transport."""

    protocol_version = "HTTP/1.1"
    server: GatewayHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        # The gateway has no logging responsibility.
        return

    @property
    def state(self) -> GatewayState:
        return self.server.state

    def _send_json(
        self,
        status: int,
        payload: Any,
    ) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _send_error_json(
        self,
        status: int,
        message: str,
        *,
        error_type: str,
    ) -> None:
        self._send_json(
            status,
            {
                "error": {
                    "message": message,
                    "type": error_type,
                }
            },
        )

    def _read_body(self) -> bytes:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise ValueError("Content-Length is required")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ValueError("Content-Length is invalid") from exc
        if length < 0:
            raise ValueError("Content-Length is invalid")
        return self.rfile.read(length)

    def _parse_json_body(self) -> dict[str, Any]:
        try:
            payload = json.loads(self._read_body().decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("request body must be valid JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("request body must be a JSON object")
        return payload

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path == "/v1/models":
            self._handle_models()
            return
        self._send_error_json(404, "not found", error_type="invalid_request_error")

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path == "/v1/chat/completions":
            self._handle_completion()
            return
        request_action = {
            "/v1/control/requests/register": "register",
            "/v1/control/requests/cancel": "cancel",
            "/v1/control/requests/release": "release",
        }.get(self.path)
        if request_action is not None:
            self._handle_request_control(request_action)
            return
        self._send_error_json(404, "not found", error_type="invalid_request_error")

    def _handle_request_control(self, action: str) -> None:
        try:
            body = self._parse_json_body()
            if set(body) != {"request_id"}:
                raise ValueError("request must contain only request_id")
            operation = getattr(self.state.requests, action)
            payload = operation(body["request_id"])
            self._send_json(200, payload)
        except (ValueError, RequestRegistryError) as exc:
            self._send_error_json(400, str(exc), error_type="invalid_request_error")

    def _handle_models(self) -> None:
        data = [
            {
                "id": model,
                "object": "model",
                "owned_by": "triprep-gateway",
            }
            for model in self.state.config.models
        ]
        self._send_json(200, {"object": "list", "data": data})

    def _handle_completion(self) -> None:
        response = None
        request_id = self.headers.get(_REQUEST_ID_HEADER)
        cancellation_token = None
        request_prepared = False
        slot_acquired = False
        try:
            body = self._parse_json_body()
            if bool(body.get("stream")):
                raise ValueError(
                    "the local gateway supports only non-streaming requests"
                )
            choice_count = body.get("n", 1)
            if type(choice_count) is not int or choice_count != 1:
                raise ValueError("the gateway supports exactly one choice")
            public_model = body.get("model")
            if not isinstance(public_model, str) or not public_model.strip():
                raise ValueError("model must be a non-empty string")
            try:
                upstream, upstream_model = self.state.config.resolve_model(
                    public_model
                )
            except KeyError as exc:
                raise ValueError(f"model is not configured: {public_model}") from exc
            if upstream.protocol == "responses":
                upstream_payload = build_responses_request(
                    body,
                    upstream_model=upstream_model,
                )
            elif upstream.protocol == "anthropic_messages":
                upstream_payload = build_messages_request(
                    body,
                    upstream_model=upstream_model,
                    default_max_tokens=8192,
                )
            else:
                # The local protocol is JSON-only. Chat Completions uses an
                # upstream SSE transport so provider usage arrives in the
                # terminal event before releasing one complete local response.
                body["stream"] = True
                body["stream_options"] = {"include_usage": True}
                body["model"] = upstream_model
                if upstream.name == "openrouter" and "reasoning_effort" in body:
                    body = adapt_openrouter_reasoning(body)
                upstream_payload = body
            # Bailian's documented request carries this switch at the top level.
            # An explicit caller value is kept. reasoning.effort still sets the level.
            if upstream.name == "bailian" and upstream.protocol != "anthropic_messages":
                upstream_payload.setdefault("enable_thinking", True)
            upstream_body = json.dumps(
                upstream_payload,
                ensure_ascii=False,
            ).encode("utf-8")
            request_prepared = True
            if request_id is not None:
                cancellation_token = self.state.requests.claim(request_id)
            while not slot_acquired:
                if cancellation_token is not None and cancellation_token.cancelled:
                    raise RequestCancelledError("request cancelled while queued")
                slot_acquired = self.state.completion_slots.acquire(timeout=0.1)
            if cancellation_token is not None and cancellation_token.cancelled:
                raise RequestCancelledError("request cancelled before forwarding")
            if request_id is None:
                response = self._open_upstream(upstream, upstream_body)
                if upstream.protocol == "responses":
                    response_payload = aggregate_responses(iter_sse_payloads(response))
                elif upstream.protocol == "anthropic_messages":
                    response_payload = aggregate_messages(iter_sse_payloads(response))
                else:
                    response_payload = aggregate_chat_completion(
                        iter_sse_payloads(response),
                    )
                self._deliver_completion(response.status, response_payload)
            else:
                forwarded = forward_cancellable_completion(
                    upstream=upstream,
                    body=upstream_body,
                    token=cancellation_token,
                    ssl_context=_UPSTREAM_SSL_CONTEXT,
                )
                if forwarded.status >= 400:
                    retry_after = next(
                        (v for k, v in forwarded.headers.items() if k.casefold() == "retry-after"),
                        None,
                    )
                    self._send_bytes(
                        forwarded.status,
                        forwarded.body,
                        content_type=forwarded.headers.get(
                            "content-type", "application/json"
                        ),
                        retry_after=retry_after,
                    )
                elif forwarded.payload is None:
                    raise GatewayProtocolError(
                        "successful upstream response has no completion payload"
                    )
                else:
                    self._deliver_completion(
                        forwarded.status,
                        forwarded.payload,
                        cancellation_token=cancellation_token,
                    )
        except GatewayProtocolError as exc:
            self._send_error_json(502 if request_prepared else 400, str(exc),
                                  error_type="upstream_error" if request_prepared else "invalid_request_error")
        except RequestCancelledError as exc:
            self._send_error_json(499, str(exc), error_type="request_cancelled")
        except RequestRegistryError as exc:
            self._send_error_json(400, str(exc), error_type="invalid_request_error")
        except HTTPError as exc:
            self._send_upstream_error(exc)
        except ValueError as exc:
            self._send_error_json(400, str(exc), error_type="invalid_request_error")
        except (URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
            self._send_error_json(502, str(exc), error_type="upstream_error")
        except httpx.HTTPError as exc:
            self._send_error_json(502, str(exc), error_type="upstream_error")
        finally:
            try:
                if response is not None:
                    response.close()
            finally:
                if slot_acquired:
                    self.state.completion_slots.release()
                if request_id is not None and cancellation_token is not None:
                    self.state.requests.complete(request_id)

    def _send_bytes(
        self,
        status: int,
        payload: bytes,
        *,
        content_type: str,
        retry_after: str | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if retry_after is not None:
            self.send_header("Retry-After", retry_after)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _open_upstream(self, upstream: UpstreamConfig, body: bytes):
        headers = upstream_headers(upstream)
        request = Request(
            f"{upstream.base_url}/{upstream_path(upstream.protocol)}",
            data=body,
            headers=headers,
            method="POST",
        )
        opener = build_opener(HTTPSHandler(context=_UPSTREAM_SSL_CONTEXT))
        opener.addheaders = []
        return opener.open(
            request,
            timeout=upstream.timeout_seconds,
        )

    def _send_upstream_error(self, error: HTTPError) -> None:
        try:
            body = error.read()
            content_type = error.headers.get("Content-Type", "application/json")
            retry_after = error.headers.get("Retry-After")
        finally:
            error.close()
        self._send_bytes(
            error.code,
            body,
            content_type=content_type,
            retry_after=retry_after,
        )

    def _deliver_completion(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        cancellation_token=None,
    ) -> None:
        if cancellation_token is not None and cancellation_token.cancelled:
            raise RequestCancelledError("request cancelled before local delivery")
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def serve(config: GatewayConfig) -> None:
    """Serve until interrupted."""

    server = GatewayHTTPServer(
        (config.host, config.port),
        GatewayRequestHandler,
        GatewayState(config),
    )
    print(
        f"TriPrep gateway listening on http://{config.host}:{config.port} "
        f"({len(config.models)} configured model(s))",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
