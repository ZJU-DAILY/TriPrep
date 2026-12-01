"""Interaction latency and end-to-end timing metrics.

All durations use the task stopwatch and are reported in milliseconds.
User-waiting intervals start when the user launches the task or finishes
answering a question, and end when the agent asks the next question or
returns the final result. A case's user waiting time is the sum of its
intervals. Reports show the average per waiting interval, pooled across cases.
End-to-end time runs from task start to task end; post-submission evaluation
remains in the event log but lies outside this metric interval.
"""

from __future__ import annotations


def compute_metrics(events: list[dict]) -> dict:
    starts = [event for event in events if event["type"] == "TASK_STARTED"]
    finishes = [event for event in events if event["type"] == "TASK_COMPLETED"]
    if len(starts) != 1:
        raise ValueError(f"expected exactly one TASK_STARTED event, got {len(starts)}")
    if len(finishes) != 1:
        raise ValueError(
            "expected exactly one terminal task event, "
            f"got {len(finishes)}"
        )
    started = starts[0]
    finished = finishes[0]

    end_to_end = finished["case_time_ms"] - started["case_time_ms"]

    user_waiting_intervals: list[int] = []
    open_user_wait_start: int | None = started["case_time_ms"]
    for event in events:
        etype = event["type"]
        if etype in (
            "USER_QUESTION_ASKED",
            "TASK_COMPLETED",
        ):
            if open_user_wait_start is not None:
                user_waiting_intervals.append(
                    event["case_time_ms"] - open_user_wait_start
                )
                open_user_wait_start = None
        elif etype == "USER_ANSWER_RECEIVED":
            open_user_wait_start = event["case_time_ms"]

    return {
        "end_to_end_ms": round(end_to_end),
        "user_waiting_ms": round(sum(user_waiting_intervals)),
        "user_waiting_interval_count": len(user_waiting_intervals),
        "average_user_waiting_ms": sum(user_waiting_intervals) / len(user_waiting_intervals),
    }
