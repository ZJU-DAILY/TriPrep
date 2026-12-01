"""Adapter between the local Chat Completions contract and Responses API."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any, Iterable

from .chat_completions import GatewayProtocolError


def upstream_path(protocol: str) -> str:
    if protocol == "chat_completions":
        return "chat/completions"
    if protocol == "responses":
        return "responses"
    if protocol == "anthropic_messages":
        return "messages"
    raise GatewayProtocolError(f"unsupported upstream protocol: {protocol!r}")


def _content_for_input(content: Any) -> Any:
    """Translate the common Chat Completions content forms to Responses input."""

    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise GatewayProtocolError("Chat message content must be text or a list")

    converted: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            raise GatewayProtocolError("Chat message content part must be an object")
        part_type = part.get("type")
        if part_type in {"text", "input_text", "output_text"}:
            text = part.get("text")
            if not isinstance(text, str):
                raise GatewayProtocolError("text content part must contain text")
            converted.append({"type": "input_text", "text": text})
        elif part_type in {"image_url", "input_image"}:
            image = part.get("image_url", part)
            if isinstance(image, dict):
                image_url = image.get("url", image.get("image_url"))
                detail = image.get("detail")
            else:
                image_url = image
                detail = None
            if not isinstance(image_url, str) or not image_url:
                raise GatewayProtocolError(
                    "image content part must contain an image URL"
                )
            item: dict[str, Any] = {
                "type": "input_image",
                "image_url": image_url,
            }
            if isinstance(detail, str) and detail:
                item["detail"] = detail
            converted.append(item)
        else:
            raise GatewayProtocolError(
                f"unsupported Chat content part for Responses: {part_type!r}"
            )
    return converted


def _content_as_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return json.dumps(content, ensure_ascii=False, separators=(",", ":"))


def _function_call_input(call: Any) -> dict[str, Any]:
    if not isinstance(call, dict):
        raise GatewayProtocolError("tool call must be an object")
    call_id = call.get("id")
    function = call.get("function")
    if not isinstance(call_id, str) or not call_id:
        raise GatewayProtocolError("tool call must contain an id")
    if not isinstance(function, dict):
        raise GatewayProtocolError("tool call must contain a function")
    name = function.get("name")
    arguments = function.get("arguments", "{}")
    if not isinstance(name, str) or not name:
        raise GatewayProtocolError("tool call function must contain a name")
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
    return {
        "type": "function_call",
        "call_id": call_id,
        "name": name,
        "arguments": arguments,
    }


def _message_inputs(message: Any) -> list[dict[str, Any]]:
    if not isinstance(message, dict):
        raise GatewayProtocolError("Chat message must be an object")
    role = message.get("role")
    if role == "tool":
        call_id = message.get("tool_call_id")
        if not isinstance(call_id, str) or not call_id:
            raise GatewayProtocolError("tool message must contain tool_call_id")
        return [
            {
                "type": "function_call_output",
                "call_id": call_id,
                "output": _content_as_text(message.get("content")),
            }
        ]
    if role not in {"system", "developer", "user", "assistant"}:
        raise GatewayProtocolError(f"unsupported Chat message role: {role!r}")

    if role == "assistant" and "responses_output" in message:
        output = message["responses_output"]
        if not isinstance(output, list):
            raise GatewayProtocolError("responses_output must be a list")
        # Replay the native sequence once, preserving reasoning, IDs and phase.
        return deepcopy(output)

    result: list[dict[str, Any]] = []
    content = message.get("content")
    tool_calls = message.get("tool_calls")
    if content is not None or not tool_calls:
        result.append(
            {
                "role": role,
                "content": _content_for_input(content),
            }
        )
    if tool_calls is not None:
        if not isinstance(tool_calls, list):
            raise GatewayProtocolError("tool_calls must be a list")
        result.extend(_function_call_input(call) for call in tool_calls)
    return result


def _response_tool(tool: Any) -> dict[str, Any]:
    if not isinstance(tool, dict):
        raise GatewayProtocolError("tool definition must be an object")
    if tool.get("type") != "function" or "function" not in tool:
        return dict(tool)
    function = tool["function"]
    if not isinstance(function, dict):
        raise GatewayProtocolError("function tool must contain an object")
    name = function.get("name")
    if not isinstance(name, str) or not name:
        raise GatewayProtocolError("function tool must contain a name")
    result: dict[str, Any] = {"type": "function", "name": name}
    for key in ("description", "parameters", "strict"):
        if key in function:
            result[key] = function[key]
    return result


def _response_format(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise GatewayProtocolError("response_format must be an object")
    format_type = value.get("type")
    if format_type == "text":
        return {"type": "text"}
    if format_type == "json_object":
        return {"type": "json_object"}
    if format_type == "json_schema":
        schema = value.get("json_schema")
        if not isinstance(schema, dict):
            raise GatewayProtocolError("json_schema response_format is incomplete")
        result = {"type": "json_schema"}
        for key in ("name", "description", "schema", "strict"):
            if key in schema:
                result[key] = schema[key]
        return result
    raise GatewayProtocolError(
        f"unsupported Chat response format for Responses: {format_type!r}"
    )


def build_responses_request(
    body: dict[str, Any],
    *,
    upstream_model: str,
) -> dict[str, Any]:
    """Build an upstream SSE request from one local JSON Chat request."""

    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise GatewayProtocolError("Responses requests require non-empty messages")
    inputs: list[dict[str, Any]] = []
    for message in messages:
        inputs.extend(_message_inputs(message))

    result: dict[str, Any] = {
        "model": upstream_model,
        "input": inputs,
        "stream": True,
        "store": False,
    }
    if "tools" in body:
        tools = body["tools"]
        if not isinstance(tools, list):
            raise GatewayProtocolError("tools must be a list")
        result["tools"] = [_response_tool(tool) for tool in tools]
    if "max_tokens" in body:
        result["max_output_tokens"] = body["max_tokens"]
    elif "max_completion_tokens" in body:
        result["max_output_tokens"] = body["max_completion_tokens"]
    if "reasoning" in body:
        if not isinstance(body["reasoning"], dict):
            raise GatewayProtocolError("reasoning must be an object")
        result["reasoning"] = deepcopy(body["reasoning"])
    if "reasoning_effort" in body:
        reasoning = result.setdefault("reasoning", {})
        if "effort" in reasoning and reasoning["effort"] != body["reasoning_effort"]:
            raise GatewayProtocolError("reasoning.effort conflicts with reasoning_effort")
        reasoning["effort"] = body["reasoning_effort"]

    for key in (
        "temperature",
        "top_p",
        "store",
        "metadata",
        "service_tier",
        "truncation",
        "include",
        "prompt",
        "user",
        "safety_identifier",
        "enable_thinking",
        "prompt_cache_key",
        "prompt_cache_options",
        "prompt_cache_retention",
        "text",
    ):
        if key in body:
            result[key] = body[key]
    if "response_format" in body:
        result["text"] = {"format": _response_format(body["response_format"])}
    return result


def _usage(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    output_tokens = payload.get("output_tokens")
    input_tokens = payload.get("input_tokens")
    total_tokens = payload.get("total_tokens")
    result: dict[str, Any] = {
        "prompt_tokens": input_tokens,
        "completion_tokens": output_tokens,
        "total_tokens": total_tokens,
    }
    input_details = payload.get("input_tokens_details")
    if isinstance(input_details, dict):
        result["prompt_tokens_details"] = deepcopy(input_details)
    details = payload.get("output_tokens_details")
    if isinstance(details, dict) and "reasoning_tokens" in details:
        result["completion_tokens_details"] = {
            "reasoning_tokens": details["reasoning_tokens"]
        }
    return result


def responses_to_chat_completion(payload: Any) -> dict[str, Any]:
    """Convert a final Responses object to the local Chat Completion shape."""

    if not isinstance(payload, dict):
        raise GatewayProtocolError("Responses response must be a JSON object")
    if "choices" in payload:
        # A few OpenAI-compatible gateways expose the Responses route while
        # retaining the Chat Completions response envelope.
        return payload
    if isinstance(payload.get("error"), dict):
        error = payload["error"]
        raise GatewayProtocolError(str(error.get("message") or error))

    status = payload.get("status")
    if status == "failed":
        error = payload.get("error")
        raise GatewayProtocolError(str(error or "Responses request failed"))

    response_id = payload.get("id")
    model = payload.get("model")
    created = payload.get("created_at")
    if not isinstance(response_id, str) or not response_id:
        raise GatewayProtocolError("Responses response did not provide id")
    if not isinstance(model, str) or not model:
        raise GatewayProtocolError("Responses response did not provide model")
    if isinstance(created, bool) or not isinstance(created, (int, float)):
        raise GatewayProtocolError("Responses response did not provide created_at")
    created = int(created)

    output = payload.get("output", [])
    if not isinstance(output, list):
        raise GatewayProtocolError("Responses output must be a list")
    text_parts: list[str] = []
    refusal_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for item in output:
        if not isinstance(item, dict):
            raise GatewayProtocolError("Responses output item must be an object")
        item_type = item.get("type")
        if item_type == "message":
            content = item.get("content", [])
            if isinstance(content, str):
                text_parts.append(content)
            elif isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        raise GatewayProtocolError(
                            "Responses message content must be an object"
                        )
                    if part.get("type") == "output_text" and isinstance(
                        part.get("text"), str
                    ):
                        text_parts.append(part["text"])
                    elif part.get("type") == "refusal" and isinstance(
                        part.get("refusal"), str
                    ):
                        refusal_parts.append(part["refusal"])
        elif item_type == "function_call":
            call_id = item.get("call_id") or item.get("id")
            name = item.get("name")
            arguments = item.get("arguments", "{}")
            if not isinstance(call_id, str) or not call_id:
                raise GatewayProtocolError("Responses function call has no call_id")
            if not isinstance(name, str) or not name:
                raise GatewayProtocolError("Responses function call has no name")
            if not isinstance(arguments, str):
                arguments = json.dumps(
                    arguments,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            tool_calls.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": arguments},
                }
            )

    if not text_parts and isinstance(payload.get("output_text"), str):
        text_parts.append(payload["output_text"])
    content = "".join(text_parts) or None
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if output:
        message["responses_output"] = deepcopy(output)
    if refusal_parts:
        message["refusal"] = "".join(refusal_parts)
    if tool_calls:
        message["tool_calls"] = tool_calls

    incomplete_reason = (
        payload.get("incomplete_details", {}).get("reason")
        if isinstance(payload.get("incomplete_details"), dict)
        else None
    )
    if status == "incomplete":
        finish_reason = "content_filter" if incomplete_reason == "content_filter" else "length"
    elif tool_calls:
        finish_reason = "tool_calls"
    else:
        finish_reason = "stop"

    usage = _usage(payload.get("usage"))
    result: dict[str, Any] = {
        "id": response_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": usage,
    }
    if "reasoning" in payload:
        result["responses_reasoning"] = deepcopy(payload["reasoning"])
    if "service_tier" in payload:
        result["service_tier"] = payload["service_tier"]
    return result


def aggregate_responses(payloads: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Release only the terminal native response, never partial tool arguments."""

    for event in payloads:
        event_type = event.get("type")
        if event_type == "error":
            raise GatewayProtocolError(str(event.get("message") or event))
        if event_type in {"response.completed", "response.incomplete", "response.failed"}:
            response = event.get("response")
            if not isinstance(response, dict):
                raise GatewayProtocolError("Responses terminal event has no response")
            expected_status = event_type.removeprefix("response.")
            if response.get("status") != expected_status:
                raise GatewayProtocolError("Responses terminal event and status disagree")
            return responses_to_chat_completion(response)
    raise GatewayProtocolError("Responses stream ended without a terminal event")
