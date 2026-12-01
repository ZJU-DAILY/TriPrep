"""Cancellable forwarding for one configured upstream protocol."""

from __future__ import annotations

import asyncio
import io
import ssl
import threading
from dataclasses import dataclass
from typing import Any

import httpx

from config import UpstreamConfig
from llm_gateway.chat_completions import (
    aggregate_chat_completion,
    iter_sse_payloads,
)
from llm_gateway.responses import aggregate_responses, upstream_path
from llm_gateway.anthropic_messages import aggregate_messages
from llm_gateway.client_protocol import upstream_headers


class RequestCancelledError(RuntimeError):
    """The local caller cancelled an active upstream request."""


class CancellationToken:
    """Bridge cancellation from an HTTP handler thread into an asyncio loop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._thread_event = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._event: asyncio.Event | None = None

    def bind(self) -> asyncio.Event:
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        with self._lock:
            if self._loop is not None:
                raise RuntimeError("cancellation token is already bound")
            self._loop = loop
            self._event = event
            cancelled = self._cancelled
        if cancelled:
            event.set()
        return event

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            loop = self._loop
            event = self._event
            self._thread_event.set()
        if loop is not None and event is not None:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                # The async request has already left its loop; the thread event remains set.
                pass

    def unbind(self) -> None:
        with self._lock:
            self._loop = None
            self._event = None

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def wait(self, timeout: float) -> bool:
        """Wait in a handler thread; return whether cancellation arrived."""

        return self._thread_event.wait(timeout)


@dataclass(frozen=True)
class ForwardedResponse:
    status: int
    headers: dict[str, str]
    body: bytes
    payload: dict[str, Any] | None


async def _request_once(
    *,
    upstream: UpstreamConfig,
    body: bytes,
    ssl_context: ssl.SSLContext,
) -> ForwardedResponse:
    headers = upstream_headers(upstream)
    timeout = httpx.Timeout(upstream.timeout_seconds)
    async with httpx.AsyncClient(
        timeout=timeout,
        verify=ssl_context,
        follow_redirects=True,
    ) as client:
        request = client.build_request(
            "POST",
            f"{upstream.base_url}/{upstream_path(upstream.protocol)}",
            content=body,
            headers=headers,
        )
        if upstream.user_agent is None:
            request.headers.pop("User-Agent", None)
        else:
            request.headers["User-Agent"] = upstream.user_agent

        response: httpx.Response | None = None
        try:
            response = await client.send(request, stream=True)
            raw_body = await response.aread()
            payload = None
            if response.status_code < 400:
                if upstream.protocol == "responses":
                    payload = aggregate_responses(iter_sse_payloads(io.BytesIO(raw_body)))
                elif upstream.protocol == "anthropic_messages":
                    payload = aggregate_messages(iter_sse_payloads(io.BytesIO(raw_body)))
                else:
                    payload = aggregate_chat_completion(
                        iter_sse_payloads(io.BytesIO(raw_body)),
                    )
            return ForwardedResponse(
                status=response.status_code,
                headers=dict(response.headers),
                body=raw_body,
                payload=payload,
            )
        finally:
            if response is not None:
                await response.aclose()


async def _forward(
    *,
    upstream: UpstreamConfig,
    body: bytes,
    token: CancellationToken,
    ssl_context: ssl.SSLContext,
) -> ForwardedResponse:
    cancel_event = token.bind()
    try:
        request_task = asyncio.create_task(
            _request_once(
                upstream=upstream,
                body=body,
                ssl_context=ssl_context,
            )
        )
        cancel_task = asyncio.create_task(cancel_event.wait())
        done, _pending = await asyncio.wait(
            {request_task, cancel_task},
            return_when=asyncio.FIRST_COMPLETED,
        )

        if request_task in done:
            cancel_task.cancel()
            await asyncio.gather(cancel_task, return_exceptions=True)
            return await request_task

        request_task.cancel()
        await asyncio.gather(request_task, return_exceptions=True)
        raise RequestCancelledError("request cancelled by the local client")
    finally:
        token.unbind()


def forward_cancellable_completion(
    *,
    upstream: UpstreamConfig,
    body: bytes,
    token: CancellationToken,
    ssl_context: ssl.SSLContext,
) -> ForwardedResponse:
    """Forward exactly one request and allow another thread to cancel it."""

    return asyncio.run(
        _forward(
            upstream=upstream,
            body=body,
            token=token,
            ssl_context=ssl_context,
        )
    )
