"""Shared client-facing Gateway contract for all methods.

Methods choose messages, tool calls and generation settings. This module owns
native replay fields, their filtering, and SDK extension parameter encoding.
"""

import json
import math
import re
from copy import deepcopy
from typing import Any


def is_cancelled_call(record: dict) -> bool:
    """Recognize an explicit local cancellation, never a generic HTTP failure."""
    if record.get('cancelled') is True:
        return True
    error = record.get('error') or {}
    if not isinstance(error, dict) or error.get('status_code') != 499:
        return False
    body = error.get('body') or {}
    if isinstance(body, dict):
        body = body.get('error', body)
    return isinstance(body, dict) and body.get('type') == 'request_cancelled'


def upstream_headers(upstream) -> dict[str, str]:
    """Map configured credentials and optional user agent to upstream headers."""
    headers = {"Content-Type": "application/json"}
    if upstream.protocol == "anthropic_messages":
        headers.update({"x-api-key": upstream.api_key, "anthropic-version": "2023-06-01"})
    else:
        headers["Authorization"] = f"Bearer {upstream.api_key}"
    if upstream.user_agent is not None:
        headers["User-Agent"] = upstream.user_agent
    return headers


def assistant_message_dict(message: Any, tool_calls: list[Any] | None = None) -> dict[str, Any]:
    """Preserve transport state, optionally retaining only selected calls."""
    result = {"role": "assistant", "content": getattr(message, "content", None)}
    reasoning = getattr(message, "reasoning_content", None)
    if reasoning is not None:
        result["reasoning_content"] = reasoning
    calls = list(getattr(message, "tool_calls", None) or []) if tool_calls is None else tool_calls
    if calls:
        result["tool_calls"] = [
            {"id": getattr(call, "id", None), "type": getattr(call, "type", "function"),
             "function": {"name": getattr(getattr(call, "function", None), "name", None),
                          "arguments": getattr(getattr(call, "function", None), "arguments", None) or "{}"}}
            for call in calls
        ]
    selected = {getattr(call, "id", None) for call in calls}
    for field, call_type, id_field in (
        ("responses_output", "function_call", "call_id"),
        ("anthropic_content", "tool_use", "id"),
    ):
        native = getattr(message, field, None)
        if native is not None:
            result[field] = deepcopy(native if tool_calls is None else [
                item for item in native
                if item.get("type") != call_type or (item.get(id_field) or item.get("id")) in selected
            ])
    return result


def model_request_settings(model: dict, prefix_key: str | None = None) -> dict:
    """Encode configured transport settings without exposing wire fields to methods."""
    body = {}
    if "reasoning_context" in model:
        body["reasoning"] = {"context": model["reasoning_context"]}
    if "prompt_cache_options" in model:
        body["prompt_cache_options"] = deepcopy(model["prompt_cache_options"])
    if "prompt_cache_key" in model:
        body["prompt_cache_key"] = model["prompt_cache_key"] + (":" + prefix_key if prefix_key else "")
    return {"extra_body": body} if body else {}


def require_complete_response(response):
    """Never deliver an upstream error's partial assistant message to a method."""
    if any(getattr(choice, "finish_reason", None) == "error"
           for choice in getattr(response, "choices", [])):
        raise RuntimeError("upstream_error: inference ended with finish_reason=error; partial assistant message discarded")
    return response


_PERMANENT_RATE_LIMIT_MARKERS = (
    "usage limit", "session limit", "insufficient_quota", "insufficient quota",
    "exceeded your current quota", "quota exceeded", "billing",
    "insufficient balance", "insufficient credit", "insufficient credits",
    "out of credit", "out of credits",
)
_RETRY_AFTER_RE = re.compile(r"retry-after['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)", re.IGNORECASE)


def _http_status(exc: Exception):
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status


def _parse_delay(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _header_retry_after(headers) -> float | None:
    if headers is None:
        return None
    if isinstance(headers, dict):
        pairs = headers.items()
    else:
        getter = getattr(headers, "get", None)
        if getter is None:
            return None
        return _parse_delay(getter("retry-after"))
    for key, value in pairs:
        if str(key).casefold() == "retry-after":
            return _parse_delay(value)
    return None


def _body_retry_after(body) -> float | None:
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except json.JSONDecodeError:
            return None
    if not isinstance(body, dict):
        return None
    nodes = [body]
    error = body.get("error")
    if isinstance(error, dict):
        nodes.append(error)
    for node in nodes:
        metadata = node.get("metadata")
        if isinstance(metadata, dict):
            delay = _header_retry_after(metadata.get("headers"))
            if delay is not None:
                return delay
    return None


def retry_after_seconds(exc: Exception) -> float | None:
    """Read a provider retry delay from the HTTP header or error body."""
    response = getattr(exc, "response", None)
    delay = _header_retry_after(getattr(response, "headers", None))
    if delay is not None:
        return delay
    delay = _body_retry_after(getattr(exc, "body", None))
    if delay is not None:
        return delay
    match = _RETRY_AFTER_RE.search(repr(exc))
    return _parse_delay(match.group(1)) if match else None


def retry_delay_seconds(exc: Exception, fallback: float) -> float:
    """Use the provider delay when it is longer than the caller backoff."""
    stated = retry_after_seconds(exc)
    if stated is None:
        return fallback
    return max(fallback, stated)


def is_transient_llm_error(exc: Exception) -> bool:
    """Classify transport failures consistently; methods retain their retry budgets."""
    status = _http_status(exc)
    text = repr(exc).casefold()
    if status == 429 and "tokens per minute limit exceeded" in text:
        return True
    if status == 429 and any(marker in text for marker in (
        "retry shortly", "openrouter_admission_control",
    )):
        return True
    if status == 429 and any(marker in text for marker in _PERMANENT_RATE_LIMIT_MARKERS):
        return False
    # 520-524 are Cloudflare's codes for an origin that failed or timed out behind its proxy.
    if status in {408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}:
        return True
    return any(marker in text for marker in (
        "upstream_error", "unexpected_eof_while_reading", "wrong_version_number",
        "chat completions stream did not finish", "connection reset by peer",
        "connection error", "timed out", "timeout",
        "apiconnectionerror", "apitimeouterror", "remoteprotocolerror", "readerror",
        *_UPSTREAM_UNAVAILABLE_MARKERS,
    ))


_UPSTREAM_UNAVAILABLE_STATUSES = frozenset({500, 502, 503, 504, 520, 521, 522, 523, 524})
_UPSTREAM_UNAVAILABLE_MARKERS = (
    "bad gateway", "server disconnected", "service unavailable", "gateway timeout",
    "upstream_error", "upstream connect error", "upstream request timeout",
    "connection reset by peer",
)
# A gateway or upstream that dropped or restarted a request can stay unavailable
# for minutes; a burst of 502 responses otherwise exhausts a caller's short budget.
UPSTREAM_UNAVAILABLE_ATTEMPTS = 10


def is_upstream_unavailable(exc: Exception) -> bool:
    """True when the upstream or its proxy dropped, refused or restarted the request."""
    if _http_status(exc) in _UPSTREAM_UNAVAILABLE_STATUSES:
        return True
    text = repr(exc).casefold()
    return any(marker in text for marker in _UPSTREAM_UNAVAILABLE_MARKERS)


def retry_limit(exc: Exception, configured: int) -> int:
    """Widen a caller's attempt budget while the upstream is unavailable."""
    if is_upstream_unavailable(exc):
        return max(configured, UPSTREAM_UNAVAILABLE_ATTEMPTS)
    return configured
