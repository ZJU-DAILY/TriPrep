"""Translate text/tool conversations to native Messages and aggregate its SSE."""

from copy import deepcopy
import json
import time

from .chat_completions import GatewayProtocolError


def _text_blocks(content):
    if content is None or content == "":
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list) and all(
        isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        for part in content
    ):
        return deepcopy(content)
    raise GatewayProtocolError("Messages adapter accepts text content only")


def build_messages_request(body, *, upstream_model, default_max_tokens=None):
    allowed = {"model", "messages", "stream", "n", "max_tokens", "max_completion_tokens",
               "temperature", "top_p", "stop", "tools",
               "reasoning_effort", "thinking", "output_config", "response_format", "metadata",
               "prompt_cache_key"}
    unknown = set(body) - allowed
    if unknown:
        raise GatewayProtocolError(f"Unsupported Messages request fields: {', '.join(sorted(unknown))}")
    if "max_tokens" in body and "max_completion_tokens" in body:
        raise GatewayProtocolError("Supply only one output token limit")
    limit = body.get("max_tokens", body.get("max_completion_tokens", default_max_tokens))
    if (limit is not None or "max_tokens" in body or "max_completion_tokens" in body) and (type(limit) is not int or limit <= 0):
        raise GatewayProtocolError("Messages requires a positive output token limit")
    request = {"model": upstream_model, "stream": True, "messages": []}
    # This OpenAI routing hint has no Messages body equivalent; accept it
    # locally without forwarding an unsupported field to the upstream API.
    if 'prompt_cache_key' in body and not isinstance(body['prompt_cache_key'], str):
        raise GatewayProtocolError('prompt_cache_key must be a string')
    if limit is not None:
        request["max_tokens"] = limit
    system = []
    for message in body["messages"]:
        role = message["role"]
        if role in {"system", "developer"}:
            system.extend(_text_blocks(message.get("content")))
            continue
        if role == "tool":
            native_role = "user"
            blocks = [{"type": "tool_result", "tool_use_id": message["tool_call_id"],
                       "content": _text_blocks(message.get("content"))}]
        elif role == "assistant":
            native_role = role
            if "anthropic_content" in message:
                blocks = deepcopy(message["anthropic_content"])
            else:
                if message.get("reasoning_content"):
                    raise GatewayProtocolError("Messages thinking must retain its native content blocks")
                blocks = _text_blocks(message.get("content"))
                for call in message.get("tool_calls") or []:
                    arguments = json.loads(call["function"]["arguments"])
                    if not isinstance(arguments, dict):
                        raise GatewayProtocolError("Messages tool arguments must be an object")
                    blocks.append({"type": "tool_use", "id": call["id"],
                                   "name": call["function"]["name"], "input": arguments})
        elif role == "user":
            native_role = role
            blocks = _text_blocks(message.get("content"))
        else:
            raise GatewayProtocolError(f"Unsupported Messages role: {role}")
        if not blocks:
            continue
        if request["messages"] and request["messages"][-1]["role"] == native_role:
            request["messages"][-1]["content"].extend(blocks)
        else:
            request["messages"].append({"role": native_role, "content": blocks})
    if system:
        request["system"] = system
    for key in ("temperature", "top_p", "thinking", "output_config", "metadata"):
        if key in body:
            request[key] = deepcopy(body[key])
    if body.get('reasoning_effort') == 'none':
        disabled = {'type': 'disabled'}
        if 'thinking' in request and request['thinking'] != disabled:
            raise GatewayProtocolError('reasoning_effort=none conflicts with thinking')
        if 'effort' in request.get('output_config', {}):
            raise GatewayProtocolError('Disabled thinking requires output_config.effort to be omitted')
        request['thinking'] = disabled
    elif "reasoning_effort" in body:
        output_config = request.setdefault("output_config", {})
        if "effort" in output_config and output_config["effort"] != body["reasoning_effort"]:
            raise GatewayProtocolError("output_config.effort conflicts with reasoning_effort")
        output_config["effort"] = body["reasoning_effort"]
    if "stop" in body:
        request["stop_sequences"] = [body["stop"]] if isinstance(body["stop"], str) else deepcopy(body["stop"])
    if "tools" in body:
        request["tools"] = []
        for tool in body["tools"]:
            if tool.get("type") != "function":
                raise GatewayProtocolError("Messages supports function tools only")
            fn = tool["function"]
            native = {"name": fn["name"], "input_schema": deepcopy(fn["parameters"])}
            if "description" in fn:
                native["description"] = fn["description"]
            request["tools"].append(native)
    if "response_format" in body:
        fmt = body["response_format"]
        if fmt.get("type") == "json_schema":
            request.setdefault("output_config", {})["format"] = {
                "type": "json_schema", "schema": deepcopy(fmt["json_schema"]["schema"])}
        elif fmt.get("type") == "json_object":
            # Constrain only the top-level type, as Chat Completions JSON mode
            # does. Field names and values remain the caller/model's choice.
            request.setdefault("output_config", {})["format"] = {
                "type": "json_schema", "schema": {"type": "object"}}
        elif fmt.get("type") != "text":
            raise GatewayProtocolError(f"Unsupported response_format type: {fmt.get('type')}")
    return request


def messages_to_chat_completion(message):
    blocks = message["content"]
    text = []
    thinking = []
    calls = []
    for block in blocks:
        if block["type"] == "text":
            text.append(block["text"])
        elif block["type"] == "thinking":
            thinking.append(block["thinking"])
        elif block["type"] == "tool_use":
            calls.append({"id": block["id"], "type": "function", "function": {
                "name": block["name"], "arguments": json.dumps(block["input"], ensure_ascii=False)}})
        elif block["type"] != "redacted_thinking":
            raise GatewayProtocolError(f"Unsupported Messages output block: {block['type']}")
    local = {"role": "assistant", "content": ''.join(text) or None,
             "anthropic_content": deepcopy(blocks)}
    if thinking:
        local["reasoning_content"] = ''.join(thinking)
    if calls:
        local["tool_calls"] = calls
    reasons = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls",
               "max_tokens": "length", "refusal": "content_filter"}
    if message.get("stop_reason") not in reasons:
        raise GatewayProtocolError(f"Unsupported Messages stop reason: {message.get('stop_reason')}")
    result = {"id": message["id"], "object": "chat.completion", "created": int(time.time()),
              "model": message["model"], "choices": [{"index": 0, "message": local,
              "finish_reason": reasons[message["stop_reason"]]}]}
    if isinstance(message.get("usage"), dict):
        usage = message["usage"]
        # Messages input_tokens excludes cache reads and writes; local totals include them.
        cached = usage.get("cache_read_input_tokens") or 0
        written = usage.get("cache_creation_input_tokens") or 0
        prompt = (usage.get("input_tokens") or 0) + cached + written
        completion = usage.get("output_tokens") or 0
        result["usage"] = {"prompt_tokens": prompt, "completion_tokens": completion,
                           "total_tokens": prompt + completion,
                           "prompt_tokens_details": {"cached_tokens": cached, "cache_write_tokens": written}}
        result["anthropic_usage"] = deepcopy(usage)
    return result


def aggregate_messages(payloads):
    message = None
    blocks = {}
    pending_inputs = {}
    stopped = set()
    terminal = False
    for event in payloads:
        kind = event.get("type")
        if kind == "error":
            err = event.get("error")
            msg = err.get("message", err) if isinstance(err, dict) else event
            raise GatewayProtocolError(str(msg))
        if terminal:
            raise GatewayProtocolError("Messages received data after message_stop")
        if kind == "message_start":
            if message is not None:
                raise GatewayProtocolError("Messages received duplicate message_start")
            message = deepcopy(event["message"])
        elif kind == "content_block_start":
            index = event["index"]
            if index in blocks:
                raise GatewayProtocolError("Messages received duplicate block index")
            blocks[index] = deepcopy(event["content_block"])
        elif kind == "content_block_delta":
            index = event["index"]
            if index not in blocks or index in stopped:
                raise GatewayProtocolError("Messages delta has no active block")
            block, delta = blocks[index], event["delta"]
            fields = {"text_delta": ("text", "text"), "thinking_delta": ("thinking", "thinking"),
                      "signature_delta": ("signature", "signature")}
            if delta["type"] == "input_json_delta":
                pending_inputs[index] = pending_inputs.get(index, '') + delta["partial_json"]
            elif delta["type"] in fields:
                target, source = fields[delta["type"]]
                block[target] = block.get(target, '') + delta[source]
            else:
                raise GatewayProtocolError(f"Unsupported Messages delta: {delta['type']}")
        elif kind == "content_block_stop":
            index = event["index"]
            if index not in blocks or index in stopped:
                raise GatewayProtocolError("Messages stop has no active block")
            if index in pending_inputs:
                raw_input = pending_inputs[index]
                if raw_input.strip():
                    try:
                        blocks[index]["input"] = json.loads(raw_input)
                    except ValueError as exc:
                        raise GatewayProtocolError("Messages tool input is invalid JSON") from exc
                else:
                    blocks[index].setdefault("input", {})
                if not isinstance(blocks[index]["input"], dict):
                    raise GatewayProtocolError("Messages tool input must be an object")
            stopped.add(index)
        elif kind == "message_delta":
            if message is None:
                raise GatewayProtocolError("Messages delta precedes message_start")
            message.update(deepcopy(event["delta"]))
            delta_usage = event.get("usage")
            if isinstance(delta_usage, dict):
                message.setdefault("usage", {}).update(
                    {k: v for k, v in delta_usage.items() if v is not None}
                )
        elif kind == "message_stop":
            if message is None or set(blocks) != stopped or not message.get("stop_reason"):
                raise GatewayProtocolError("Messages stopped without complete content and stop reason")
            terminal = True
        elif kind != "ping":
            raise GatewayProtocolError(f"Unsupported Messages event: {kind}")
    if not terminal:
        raise GatewayProtocolError("Messages stream ended without message_stop")
    message["content"] = [blocks[i] for i in sorted(blocks)]
    return messages_to_chat_completion(message)
