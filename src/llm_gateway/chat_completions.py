"""Chat Completions SSE parsing and aggregation."""

import json
from typing import Any, BinaryIO, Iterable


class GatewayProtocolError(RuntimeError):
    """Raised when an upstream stream cannot form a complete API response."""


def _parse_payload(raw: bytes) -> dict[str, Any] | None:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GatewayProtocolError("upstream SSE frame is not valid UTF-8") from exc
    data_lines: list[str] = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    data = "\n".join(data_lines)
    if not data or data == "[DONE]":
        return None
    try:
        payload = json.loads(data)
    except json.JSONDecodeError as exc:
        raise GatewayProtocolError("upstream SSE data is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise GatewayProtocolError("upstream SSE payload must be a JSON object")
    return payload


def iter_sse_payloads(stream: BinaryIO) -> Iterable[dict[str, Any]]:
    """Yield JSON objects from complete upstream SSE frames."""

    buffer = bytearray()
    while True:
        line = stream.readline()
        if not line:
            break
        buffer.extend(line)
        if line in (b"\n", b"\r\n", b"\r"):
            payload = _parse_payload(bytes(buffer))
            if payload is not None:
                yield payload
            buffer.clear()
    if buffer:
        payload = _parse_payload(bytes(buffer))
        if payload is not None:
            yield payload


def _append_text(target: dict[str, Any], key: str, value: Any) -> None:
    """Append a streamed text field without inventing a missing value."""

    if value is None:
        return
    if not isinstance(value, str):
        raise GatewayProtocolError(f"streamed field {key!r} must be text")
    previous = target.get(key)
    if previous is None:
        target[key] = value
    else:
        target[key] = previous + value


def _merge_tool_call(
    state: dict[int, dict[str, Any]],
    item: Any,
) -> None:
    if not isinstance(item, dict):
        raise GatewayProtocolError("tool_calls contains a non-object item")
    index = item.get("index")
    if type(index) is not int or index < 0:
        raise GatewayProtocolError("tool_call index must be a non-negative integer")
    target = state.setdefault(index, {})
    for key in ("id", "type"):
        value = item.get(key)
        if value is not None:
            if target.get(key) is None:
                if value != "":
                    target[key] = value
            elif value != "" and target[key] != value:
                raise GatewayProtocolError(f"tool_call {key} changed during stream")
    function = item.get("function")
    if function is not None:
        if not isinstance(function, dict):
            raise GatewayProtocolError("tool_call function must be an object")
        target_function = target.setdefault("function", {})
        if "name" in function:
            _append_text(target_function, "name", function["name"])
        if "arguments" in function:
            _append_text(target_function, "arguments", function["arguments"])


def aggregate_chat_completion(
    payloads: Iterable[dict[str, Any]],
) -> dict[str, Any]:
    """Aggregate Chat Completions SSE chunks into one response object.

    Each gateway request expects a single choice. Content, reasoning_content,
    refusal, and tool-call arguments are appended in their received order.
    Upstreams that stream thinking in a ``reasoning`` field (Ollama
    OpenAI-compatible API) are folded into the same ``reasoning_content``
    sibling field used by the agents' Preserved Thinking.
    """

    top: dict[str, Any] = {}
    choice: dict[str, Any] | None = None
    usage = None
    for payload in payloads:
        if payload.get("error") is not None:
            err = payload["error"]
            msg = err.get("message", err) if isinstance(err, dict) else err
            raise GatewayProtocolError(f"upstream stream error: {msg}")
        if isinstance(payload.get("usage"), dict):
            usage = payload["usage"]
        for key in (
            "id",
            "model",
            "system_fingerprint",
        ):
            value = payload.get(key)
            if value is None:
                continue
            if key in top and top[key] != value:
                raise GatewayProtocolError(f"Chat Completions field {key} changed")
            top[key] = value
        service_tier = payload.get("service_tier")
        if service_tier is not None:
            # Compatible upstreams may revise this metadata while streaming.
            # The last non-null value describes the aggregated response.
            top["service_tier"] = service_tier
        created = payload.get("created")
        if created is not None and "created" not in top:
            # Ollama's OpenAI-compatible API regenerates the timestamp on
            # every chunk; keep the first one instead of failing the stream.
            top["created"] = created
        raw_choices = payload.get("choices")
        if raw_choices is None:
            continue
        if not isinstance(raw_choices, list):
            raise GatewayProtocolError("Chat Completions choices must be a list")
        if len(raw_choices) > 1:
            raise GatewayProtocolError("the gateway supports exactly one choice")
        for raw_choice in raw_choices:
            if not isinstance(raw_choice, dict):
                raise GatewayProtocolError("Chat Completions choice must be an object")
            if raw_choice.get("index") != 0:
                raise GatewayProtocolError("Chat Completions choice index must be 0")
            if choice is None:
                choice = {
                    "message": {"role": None, "content": None},
                    "finish_reason": None,
                }
            message = choice["message"]
            delta = raw_choice.get("delta")
            if not isinstance(delta, dict):
                raise GatewayProtocolError("Chat Completions delta must be an object")
            if delta.get("role"):
                if message.get("role") is None:
                    message["role"] = delta["role"]
                elif message["role"] != delta["role"]:
                    raise GatewayProtocolError("message role changed during stream")
            _append_text(message, "content", delta.get("content"))
            reasoning = delta.get("reasoning_content")
            if reasoning is None:
                # Some upstreams (e.g., Ollama / OpenRouter) stream thinking in
                # "reasoning"; fold it only when "reasoning_content" is absent.
                reasoning = delta.get("reasoning")
            _append_text(message, "reasoning_content", reasoning)
            _append_text(message, "refusal", delta.get("refusal"))
            tool_calls = delta.get("tool_calls")
            if tool_calls is not None:
                if not isinstance(tool_calls, list):
                    raise GatewayProtocolError("tool_calls must be a list")
                tool_state = message.setdefault("tool_calls", {})
                for item in tool_calls:
                    _merge_tool_call(tool_state, item)
            if raw_choice.get("finish_reason") is not None:
                finish_reason = raw_choice["finish_reason"]
                if (
                    choice["finish_reason"] is not None
                    and choice["finish_reason"] != finish_reason
                ):
                    raise GatewayProtocolError("finish reason changed during stream")
                choice["finish_reason"] = finish_reason

    if choice is None:
        raise GatewayProtocolError("Chat Completions stream contained no choices")
    for key in ("id", "created", "model"):
        if key not in top:
            raise GatewayProtocolError(f"Chat Completions stream did not provide {key}")
    result = dict(top)
    result["object"] = "chat.completion"
    message = dict(choice["message"])
    if not isinstance(message.get("role"), str) or not message["role"]:
        raise GatewayProtocolError(
            "Chat Completions stream did not provide a message role"
        )
    tool_state = message.get("tool_calls")
    if tool_state is not None:
        tool_calls = []
        for index in sorted(tool_state):
            tool_call = tool_state[index]
            function = tool_call.get("function")
            if (
                not isinstance(tool_call.get("id"), str)
                or not tool_call["id"]
                or tool_call.get("type") != "function"
                or not isinstance(function, dict)
                or not isinstance(function.get("name"), str)
                or not function["name"]
                or not isinstance(function.get("arguments"), str)
            ):
                raise GatewayProtocolError("incomplete streamed tool call")
            tool_calls.append(tool_call)
        message["tool_calls"] = tool_calls
    if not isinstance(choice["finish_reason"], str):
        raise GatewayProtocolError("Chat Completions stream did not finish")
    result["choices"] = [
        {
            "index": 0,
            "message": message,
            "finish_reason": choice["finish_reason"],
        }
    ]
    result["usage"] = usage
    return result
