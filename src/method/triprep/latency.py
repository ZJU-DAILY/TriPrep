"""Observed timing summaries; no inferred counterfactual speedups."""

from __future__ import annotations

from collections import Counter


def union_ms(intervals):
    end, total = None, 0.0
    for left, right in sorted(intervals):
        if end is None or left > end:
            total += right - left
        elif right > end:
            total += right - end
        end = right if end is None else max(end, right)
    return round(total * 1000)


def summarize(records):
    starts, intervals, work = {}, [], []
    request_waits, request_starts, branches = {}, {}, {}
    events = Counter()
    cache_usage = {'overall': Counter()}
    for event in records:
        kind, detail = event["type"], event["detail"]
        events[kind] += 1
        if kind == 'llm_response':
            usage = detail.get('usage') or {}
            groups = [cache_usage['overall'], cache_usage.setdefault(event.get('label', event.get('agent', 'unknown')), Counter())]
            for counts in groups:
                counts['responses'] += 1
                if usage.get('prompt_tokens') is not None and usage.get('cached_tokens') is not None:
                    counts['measured_responses'] += 1
                    counts['input_tokens'] += usage['prompt_tokens']
                    counts['cached_tokens'] += usage['cached_tokens']
                if usage.get('cache_write_tokens') is not None:
                    counts['cache_write_responses'] += 1
                    counts['cache_write_tokens'] += usage['cache_write_tokens']
        if kind == "work_started":
            starts[detail["work_id"]] = detail
        elif kind == "work_finished" and detail["work_id"] in starts:
            start = starts[detail["work_id"]]
            intervals.append((start["started_monotonic"], detail["finished_monotonic"]))
            work.append(dict(work_id=detail["work_id"], branch_id=detail["branch_id"],
                             role=detail["role"], kind=detail["kind"], queue_ms=start["queue_ms"],
                             duration_ms=detail["duration_ms"]))
        elif kind == "external_result_received":
            request_waits[detail["request_id"]] = detail["wait_ms"]
            request_starts[detail["request_id"]] = detail["started_monotonic"]
        elif kind in {"branch_created", "branch_started", "prediction_hit", "branch_invalidated"}:
            branch = branches.setdefault(detail["branch_id"], {})
            branch[kind] = {k: v for k, v in detail.items() if k not in {"profile_version", "branch_id"}}
    for branch in branches.values():
        started = branch.get("branch_started", {})
        rid = started.get("request_id")
        if rid in request_waits:
            delay = round((started["started_monotonic"] - request_starts[rid]) * 1000)
            branch["start_delay_ms"] = max(0, delay)
            branch["work_started_before_question_ms"] = max(0, -delay)
            branch["observed_wait_ms"] = request_waits[rid]
            branch["available_overlap_window_ms"] = max(0, request_waits[rid] - max(0, delay))
        # The critical-path continuation in a no-prediction run is unobserved in this run.
        branch["net_saved_ms"] = None
    cache_usage = {role: dict(counts, token_hit_ratio=counts['cached_tokens']/counts['input_tokens']
                             if counts['input_tokens'] else None) for role, counts in cache_usage.items()}
    return dict(work=work, observed_busy_union_ms=union_ms(intervals), cache_usage=cache_usage,
                cumulative_work_ms=sum(w["duration_ms"] for w in work),
                external_waits_ms=request_waits, branches=branches, event_counts=dict(events),
                timing_basis="monotonic wall clock; official E2E/user waiting is computed separately by Runtime",
                interpretation="overlap windows are not measured savings; compare completed matched configurations for E2E differences")
