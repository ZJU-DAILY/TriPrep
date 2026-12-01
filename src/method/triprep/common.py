"""Shared transport and independent, persistent Agent contexts."""

from __future__ import annotations

from runtime.content import content_id
from copy import deepcopy
import json
import time
from typing import Any


from llm_client.llm_client import LLMClient
from llm_gateway.client_protocol import (
    assistant_message_dict, is_transient_llm_error, model_request_settings,
    retry_delay_seconds, retry_limit,
)
from method.triprep.run_log import AgentRunLogger
from method.triprep.tool_schema import wire_tools
from method.triprep.cancellation import BranchCancelled
from method.triprep.context import (
    ContextMemory,
    latest_exchange,
    render_checkpoint,
    render_event,
    render_task,
)


def usage_summary(response: Any) -> dict | None:
    """Extract prompt/completion token counts from an SDK response."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    return {
        "prompt_tokens": getattr(usage, "prompt_tokens", None),
        "completion_tokens": getattr(usage, "completion_tokens", None),
    }


def create_completion(
    client: LLMClient,
    config: dict,
    agent_config: dict,
    *,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    logger: AgentRunLogger,
    turn: int,
    cancellation=None,
    prefix_key=None,
    work_id=None,
):
    request: dict[str, Any] = {
        "messages": messages,
        "tools": tools,
    }
    if "max_tokens" in config["model"]:
        request["max_tokens"] = config["model"]["max_tokens"]
    effort = agent_config.get("reasoning_effort", "")
    if effort:
        request["reasoning_effort"] = effort
    request.update(model_request_settings(config["model"], prefix_key))

    retry = config["llm_retry"]
    attempt = 0
    while True:
        attempt += 1
        try:
            if cancellation is None:
                return client.chat.completions.create(**request)
            cancellation.check()
            handle = client.prepare_cancellable_request()
            def cancel():
                result = handle.cancel()
                logger.log("llm_request_cancelled", {
                    "turn": turn, **({"work_id": work_id} if work_id else {}), **result,
                })
            try:
                cancellation.register(cancel)
                logger.log("llm_request_registered", {
                    "turn": turn, "request_id": handle.request_id,
                    **({"work_id": work_id} if work_id else {}),
                })
                cancellation.check()
                result = client.chat.completions.create(**request, extra_headers=handle.extra_headers)
                cancellation.check()
                return result
            finally:
                cancellation.unregister(cancel)
                handle.release()
        except BranchCancelled:
            raise
        except Exception as exc:
            if cancellation is not None:
                cancellation.check()
            transient = is_transient_llm_error(exc)
            limit = retry_limit(exc, retry["max_attempts"])
            will_retry = attempt < limit and transient
            backoff_ms = int(retry_delay_seconds(
                exc, retry["initial_backoff_ms"] * attempt / 1000.0,
            ) * 1000) if will_retry else 0
            logger.log(
                "llm_error",
                {
                    "model": config["model"]["name"],
                    "turn": turn,
                    "attempt": attempt,
                    "max_attempts": limit,
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                    "status_code": getattr(exc, "status_code", None),
                    "transient": transient,
                    "will_retry": will_retry,
                    "backoff_ms": backoff_ms,
                },
            )
            if not will_retry:
                raise
            if cancellation is None:
                time.sleep(backoff_ms / 1000.0)
            else:
                cancellation.wait(backoff_ms / 1000.0)


def response_message(response: Any) -> Any:
    try:
        return response.choices[0].message
    except (AttributeError, IndexError) as exc:
        raise RuntimeError("LLM response contains no assistant message") from exc


def parse_tool_calls(message: Any, allowed_names: set[str]) -> list[tuple[str, str, dict]]:
    parsed: list[tuple[str, str, dict]] = []
    for tool_call in list(getattr(message, "tool_calls", None) or []):
        call_id = getattr(tool_call, "id", None)
        function = getattr(tool_call, "function", None)
        name = getattr(function, "name", None)
        if not isinstance(call_id, str) or not call_id:
            raise ValueError("tool call is missing an id")
        if name not in allowed_names:
            raise ValueError(f"unsupported tool call: {name!r}; available tools: {', '.join(sorted(allowed_names))}")
        raw = getattr(function, "arguments", None) or "{}"
        try:
            arguments = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"tool arguments are not valid JSON: {exc}") from exc
        if not isinstance(arguments, dict):
            raise ValueError("tool arguments must be a JSON object")
        parsed.append((call_id, name, arguments))
    return parsed


def tool_message(call_id: str, result: str) -> dict[str, str]:
    return {"role": "tool", "tool_call_id": call_id, "content": result}


def correction_message(reason: str) -> dict[str, str]:
    next_step = ("Call exactly one tool: `finish`, with the arguments its schema requires, if your current work is complete "
                 "or awaiting outside information; otherwise the tool needed for the next action. "
                 if reason == "exactly one tool call is required per turn" else "")
    return {
        "role": "user",
        "content": f"Tool protocol error: {reason}. {next_step}Send the call through the tool interface; JSON written in ordinary text executes nothing. "
                   "Resend one corrected tool call with the required arguments.",
    }


def append_protocol_error(
    messages: list[dict[str, Any]], message: Any, reason: str
) -> None:
    """Close every valid tool-call id, then keep the correction in context."""

    for tool_call in list(getattr(message, "tool_calls", None) or []):
        call_id = getattr(tool_call, "id", None)
        if isinstance(call_id, str) and call_id:
            messages.append(tool_message(call_id, f"ERROR: {reason}"))
    messages.append(correction_message(reason))


class AgentSession:
    """One long-lived Agent context shared by all steps of that Agent."""

    def __init__(
        self,
        system_prompt: str,
        task: dict[str, Any],
        logger: AgentRunLogger,
        token_counter,
        *, prefix_key=None, max_result_chars=20000,
    ):
        self._logger = logger
        self.memory = ContextMemory()
        self.max_result_chars = max_result_chars
        self.token_counter = token_counter
        self.last_total_tokens = None
        self._turn = 0
        self.last_finish_reason: str | None = None
        self._compact_next_step = False
        self.messages: list[dict[str, Any]] = []
        self._append_context(
            {"role": "system", "content": system_prompt},
            source="system_prompt",
        )
        self._append_context(
            {
                "role": "user",
                "content": render_task(task),
            },
            source="task_received",
        )
        self.prefix = deepcopy(self.messages)
        self.request_prefix_key = prefix_key
        self._request_settings = None
        self._request_messages = []
        self.seal_fork_context()

    def seal_fork_context(self):
        """Scheduler-only snapshot: never read live history from a reasoning worker."""
        latest_exchange(self.messages)  # Reject incomplete assistant/tool exchanges.
        self._fork_context = dict(messages=deepcopy(self.messages), memory=deepcopy(self.memory),
            prefix=deepcopy(self.prefix), request_prefix_key=self.request_prefix_key,
            request_settings=deepcopy(self._request_settings),
            request_messages=list(self._request_messages),
            last_total_tokens=self.last_total_tokens, last_finish_reason=self.last_finish_reason,
            compact_next_step=self._compact_next_step)

    def fork(self, logger, *, pending_tools=False):
        """Inherit this role's sealed history and delivered memory; siblings are isolated."""
        snapshot = deepcopy(self.context_snapshot() if pending_tools else self._fork_context)
        child = object.__new__(AgentSession)
        child._logger, child.token_counter = logger, self.token_counter
        child.max_result_chars = self.max_result_chars
        child.messages, child.memory, child.prefix = snapshot['messages'], snapshot['memory'], snapshot['prefix']
        child.request_prefix_key = snapshot['request_prefix_key']
        child._request_settings = snapshot['request_settings']
        child._request_messages = snapshot['request_messages']
        child.last_total_tokens, child.last_finish_reason = snapshot['last_total_tokens'], snapshot['last_finish_reason']
        child._compact_next_step, child._turn = snapshot['compact_next_step'], 0
        child._fork_context = self._fork_context  # Immutable until child seals its own snapshot.
        logger.log_detailed('context_inherited', dict(messages=child.messages,
            context_messages=len(child.messages), delivered_version=(child.memory.profile or {}).get('version')),
            timeline_detail=dict(context_messages=len(child.messages),
                                 delivered_version=(child.memory.profile or {}).get('version')))
        return child

    def context_snapshot(self):
        """Capture a returned request before any branch processes its tools."""
        return dict(messages=deepcopy(self.messages), memory=deepcopy(self.memory),
            prefix=deepcopy(self.prefix), request_prefix_key=self.request_prefix_key,
            request_settings=deepcopy(self._request_settings), request_messages=deepcopy(self._request_messages),
            last_total_tokens=self.last_total_tokens, last_finish_reason=self.last_finish_reason,
            compact_next_step=self._compact_next_step)

    def receive_shared_response(self, snapshot):
        """Install the actual completed request, including native protocol state."""
        self.messages = deepcopy(snapshot['messages'][:-1])
        self.memory = deepcopy(snapshot['memory'])
        self._request_settings = deepcopy(snapshot['request_settings'])
        self._request_messages = deepcopy(snapshot['request_messages'])
        self.last_total_tokens = snapshot['last_total_tokens']
        self.last_finish_reason = snapshot['last_finish_reason']
        self._compact_next_step = snapshot['compact_next_step']
        self._logger.log_detailed('context_inherited', dict(messages=self.messages,shared_response=True),
                                 timeline_detail=dict(context_messages=len(self.messages)))
        self._append_context(deepcopy(snapshot['messages'][-1]),source='llm_response')

    def history_prefix_summary(self):
        messages = self.messages
        previous = self._request_messages
        shared = 0
        for left, right in zip(previous, messages):
            if left != right:
                break
            shared += 1
        self._request_messages = deepcopy(messages)
        return dict(previous_request_messages=len(previous), shared_prefix_messages=shared,
                    history_append_only=shared == len(previous) if previous else None)

    def bind_request_prefix(self, config, agent_config, tools):
        fixed = dict(messages=self.prefix, tools=tools, model=config['model']['name'],
                     reasoning_effort=agent_config.get('reasoning_effort', ''),
                     generation_settings=model_request_settings(config['model']))
        if self.messages[:2] != self.prefix:
            raise ValueError('Agent system/task prefix changed during the session')
        if self._request_settings is not None and fixed != self._request_settings:
            raise ValueError('Agent tools/order or fixed request settings changed during the session')
        if self._request_settings is None:
            if self.request_prefix_key is None:
                self.request_prefix_key = content_id(fixed)
            self._request_settings = deepcopy(fixed)
        return self.request_prefix_key

    def observe(self, event: str, **payload: Any) -> None:
        if event == "work_batch":
            self._logger.log_detailed("work_batch_archived", payload,
                                      timeline_detail={"event_count": len(payload.get("events", []))})
            payload = self.memory.receive_batch(payload)
        elif event == 'execution_results':
            self._logger.log_detailed('execution_results_archived', payload,
                timeline_detail=dict(event_count=len(payload['events'])))
            payload = self.memory.receive_execution_results(payload)
        elif event == 'messages':
            self._logger.log_detailed('messages_archived', payload,
                timeline_detail=dict(message_count=len(payload['messages'])))
            payload = self.memory.receive_messages(payload)
        elif event == 'assignment':
            self.memory.assignment = deepcopy(payload)
        text = render_event(event, payload, self.max_result_chars)
        if not text:
            return
        self._append_context(
            {
                "role": "user",
                "content": text,
            },
            source=event,
        )


    def _append_context(self, message: dict[str, Any], *, source: str) -> None:
        self.messages.append(message)
        content = message.get("content")
        reasoning = message.get("reasoning_content")
        tool_calls = message.get("tool_calls") or []
        summary: dict[str, Any] = {
            "index": len(self.messages) - 1,
            "source": source,
            "role": message.get("role"),
            "content_chars": len(content) if isinstance(content, str) else 0,
            "reasoning_chars": len(reasoning) if isinstance(reasoning, str) else 0,
            "tool_call_count": len(tool_calls),
            "tool_names": [
                call.get("function", {}).get("name")
                for call in tool_calls
                if isinstance(call, dict)
            ],
        }
        self._logger.log_detailed(
            "context_message",
            {
                "index": len(self.messages) - 1,
                "source": source,
                "message": message,
            },
            timeline_detail=summary,
        )

    def prepare_context(self, config, agent_config, tools):
        """Replace old exchanges with current role state before crossing the budget."""
        started = time.monotonic()
        model = config["model"]
        trigger = model["context_limit_tokens"]
        effort = agent_config.get("reasoning_effort", "")
        if self.token_counter is None:
            # This explicitly configured mode uses a completed inference's measured
            # usage, never an estimate of the next request or a surrogate tokenizer.
            if self.last_total_tokens is None or self.last_total_tokens < trigger:
                return None
            before_messages = len(self.messages)
            checkpoint = {"role": "user", "content": render_checkpoint(self.memory.checkpoint(), self.max_result_chars)}
            self.messages = deepcopy(self.prefix) + [checkpoint] + latest_exchange(self.messages)
            self._logger.log_detailed("context_compressed", dict(
                turn=self._turn + 1, budget_source="reported_usage", previous_total_tokens=self.last_total_tokens,
                after_input_tokens=None, context_limit_tokens=trigger,
                prefix_key=self.request_prefix_key, before_messages=before_messages,
                after_messages=len(self.messages), messages=self.messages,
            ), timeline_detail=dict(budget_source="reported_usage", previous_total_tokens=self.last_total_tokens))
            self.last_total_tokens = None
            return None
        before = self.token_counter.count(self.messages, tools, effort)
        if before < trigger:
            return before
        checkpoint = {"role": "user", "content": render_checkpoint(self.memory.checkpoint(), self.max_result_chars)}
        tail = latest_exchange(self.messages)
        messages = deepcopy(self.prefix) + [checkpoint] + tail
        after = self.token_counter.count(messages, tools, effort)
        # If one very large completed exchange cannot fit, the structured operation
        # retains its size-limited result without replaying the call.
        if after >= trigger and tail:
            messages = messages[:3]
            after = self.token_counter.count(messages, tools, effort)
        if after >= trigger:
            raise ValueError(f"Current structured Agent state needs {after} input tokens; reduce current state below model.context_limit_tokens")
        before_messages = len(self.messages)
        self.messages = messages
        self._logger.log_detailed("context_compressed", dict(
            turn=self._turn + 1, before_input_tokens=before, after_input_tokens=after,
            context_limit_tokens=trigger, prefix_key=self.request_prefix_key,
            before_messages=before_messages, after_messages=len(messages),
            duration_ms=round((time.monotonic()-started)*1000), messages=messages,
        ), timeline_detail=dict(before_input_tokens=before, after_input_tokens=after,
                                duration_ms=round((time.monotonic()-started)*1000)))
        return after

    def step(
        self,
        client: LLMClient,
        config: dict,
        agent_config: dict,
        tools: list[dict[str, Any]],
        logger: AgentRunLogger,
        cancellation=None,
        work_id=None,
    ) -> Any:
        # Protocol recovery is appended to history; cached request settings remain fixed.
        recovery_turn = self._compact_next_step
        effective_config = agent_config
        self._compact_next_step = False
        tools = wire_tools(tools)
        prefix_key = self.bind_request_prefix(config, effective_config, tools)
        input_tokens = self.prepare_context(config, effective_config, tools)
        self._turn += 1
        request_summary = {
            **self.history_prefix_summary(),
            "turn": self._turn,
            "prefix_key": prefix_key,
            "model": config["model"]["name"],
            "context_messages": len(self.messages),
            "local_input_tokens": input_tokens,
            "context_budget_source": "reported_usage" if self.token_counter is None else "local_tokenizer",
            "previous_total_tokens": self.last_total_tokens,
            "context_chars": len(
                json.dumps(self.messages, ensure_ascii=False, separators=(",", ":"))
            ),
            "available_tools": [tool["function"]["name"] for tool in tools],
            "reasoning_effort": effective_config.get("reasoning_effort", ""),
            "generation_settings": model_request_settings(config['model'], prefix_key),
            "protocol_recovery": recovery_turn,
            **({"work_id": work_id} if work_id else {}),
        }
        logger.log_detailed(
            "llm_request",
            {
                **request_summary,
                "tools": tools,
            },
            timeline_detail=request_summary,
        )
        request_started = time.monotonic()
        response = create_completion(
            client,
            config,
            effective_config,
            messages=self.messages,
            tools=tools,
            logger=logger,
            turn=self._turn,
            cancellation=cancellation,
            prefix_key=prefix_key,
            work_id=work_id,
        )
        log_llm(
            logger,
            response,
            turn=self._turn,
            duration_ms=round((time.monotonic() - request_started) * 1000),
            work_id=work_id,
        )
        if self.token_counter is None:
            usage = getattr(response, "usage", None)
            total = getattr(usage, "total_tokens", None)
            if type(total) is not int or total <= 0:
                raise ValueError("reported_usage requires positive total_tokens from the inference response")
            self.last_total_tokens = total
        try:
            self.last_finish_reason = response.choices[0].finish_reason
        except (AttributeError, IndexError):
            self.last_finish_reason = None
        message = response_message(response)
        self._append_context(
            assistant_message_dict(message),
            source="llm_response",
        )
        return message

    def add_tool_result(self, call_id: str, result: str) -> None:
        self._append_context(
            tool_message(call_id, result),
            source="tool_result",
        )
        for index in range(len(self.messages) - 1, 1, -1):
            message = self.messages[index]
            if message["role"] == "assistant":
                calls = message.get("tool_calls", [])
                results = {m["tool_call_id"]: m["content"] for m in self.messages[index+1:] if m["role"] == "tool"}
                if {c["id"] for c in calls} == set(results):
                    self.memory.tool_exchange(calls, results)
                break

    def add_protocol_error(self, message: Any, reason: str) -> None:
        self._compact_next_step = True
        has_valid_tool_call = any(
            isinstance(getattr(tool_call, "id", None), str)
            and bool(getattr(tool_call, "id", None))
            and isinstance(
                getattr(getattr(tool_call, "function", None), "name", None), str
            )
            and bool(getattr(getattr(tool_call, "function", None), "name", None))
            for tool_call in list(getattr(message, "tool_calls", None) or [])
        )
        if (
            self.last_finish_reason == "length"
            and not has_valid_tool_call
        ):
            reason += (
                " The response exhausted its output budget before a tool call; "
                "do not review or summarize the task again. Reuse the completed "
                "reasoning and make the next response an immediate, compact tool call"
            )
        previous_length = len(self.messages)
        append_protocol_error(self.messages, message, reason)
        added = self.messages[previous_length:]
        del self.messages[previous_length:]
        for context_message in added:
            self._append_context(
                context_message,
                source="protocol_recovery",
            )


def log_llm(
    logger: AgentRunLogger,
    response: Any,
    *,
    turn: int,
    duration_ms: int,
    work_id=None,
) -> None:
    usage = usage_summary(response)
    raw_usage = getattr(response, "usage", None)
    completion_details = getattr(raw_usage, "completion_tokens_details", None)
    if usage is not None:
        usage["reasoning_tokens"] = getattr(
            completion_details, "reasoning_tokens", None
        )
        usage["cached_tokens"] = getattr(getattr(raw_usage, "prompt_tokens_details", None), "cached_tokens", None)
        usage["cache_write_tokens"] = getattr(getattr(raw_usage, "prompt_tokens_details", None), "cache_write_tokens", None)
        prompt = usage.get("prompt_tokens")
        cached = usage["cached_tokens"]
        usage["cache_hit_ratio"] = cached / prompt if type(cached) is int and type(prompt) is int and prompt > 0 else None
    try:
        finish_reason = response.choices[0].finish_reason
    except (AttributeError, IndexError):
        finish_reason = None
    logger.log(
        "llm_response",
        {
            "turn": turn,
            **({"work_id": work_id} if work_id else {}),
            "duration_ms": duration_ms,
            "response_id": getattr(response, "id", None),
            "model": getattr(response, "model", None),
            "finish_reason": finish_reason,
            "usage": usage,
            "responses_reasoning": getattr(response, "responses_reasoning", None),
        },
    )
