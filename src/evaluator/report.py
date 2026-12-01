"""Write experiment-level evaluation reports."""

from pathlib import Path
import json

from method.registry import METHODS
from runtime.batch import atomic_write
from runtime.metrics import compute_metrics


def write_report(
    experiment_dir: Path,
    results: list[dict],
) -> Path:
    manifest_path = experiment_dir / 'batch.json'
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        selected = {(job['method'], str(job['case_id'])) for job in manifest['jobs']}
        results = [result for result in results if (result['method'], str(result['case_id'])) in selected]
    grouped: dict[str, list[dict]] = {}
    for result in results:
        grouped.setdefault(result["method"], []).append(result)
    reported_results = [
        result for result in results if result["status"] in {"pass", "fail"}
    ]
    incomplete_results = [
        result for result in results if result["status"] not in {"pass", "fail", "awaiting_evaluation", "generated"}
    ]
    awaiting_results = [result for result in results if result["status"] in {"awaiting_evaluation", "generated"}]

    lines = [
        "# Experiment Details",
        "",
        f"- batch: `{experiment_dir.name}`",
        f"- methods: {len(grouped)}",
        f"- reported outcomes: {len(reported_results)}",
        f"- generated pipelines awaiting evaluation: {len(awaiting_results)}",
        f"- incomplete trials requiring rerun: {len(incomplete_results)}",
        "- configuration: `configs/`",
        "",
    ]
    summary_lines = [
        "# Experiment Report",
        "",
        "| Method | PASS | FAIL | Awaiting evaluation | Incomplete | Accuracy "
        "| Average user waiting (s) | Average questions "
        "| Average end-to-end (s) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    missing_metrics = [r for r in reported_results if r.get("metrics") is None]
    if missing_metrics:
        lines += ["- Outcomes without completed-run timing are excluded from timing and question averages: "
                  + ", ".join(f"{r['method']}/{r['case_id']}" for r in missing_metrics), ""]
    for method_name, method_results in grouped.items():
        completed_results = [
            result
            for result in method_results
            if result["status"] in {"pass", "fail"}
        ]
        passed = sum(
            result["status"] == "pass" for result in completed_results
        )
        has_incomplete = len(method_results) != len(completed_results)
        if has_incomplete or not completed_results:
            accuracy = "—"
            average_user_waiting = "—"
            average_questions = "—"
            average_end_to_end = "—"
        else:
            accuracy = (
                f"{passed}/{len(completed_results)} = "
                f"{passed / len(completed_results) * 100:.2f}%"
            )
            timed_results = [r for r in completed_results if r.get("metrics") is not None]
            waiting = [_waiting_metrics(r) for r in timed_results]
            total_intervals = sum(m['user_waiting_interval_count'] for m in waiting)
            average_user_waiting = (
                _milliseconds_to_seconds(sum(m['user_waiting_ms'] for m in waiting) / total_intervals)
                if total_intervals > 0 else "—"
            )
            average_questions = _mean_questions([r for r in timed_results if r.get("stats") is not None])
            average_end_to_end = _mean_metric_seconds(
                timed_results, "end_to_end_ms"
            )
        awaiting = sum(
            result["status"] in {"awaiting_evaluation", "generated"}
            for result in method_results
        )
        incomplete = len(method_results) - len(completed_results) - awaiting
        summary_lines.append(
            f"| {_markdown_cell(METHODS[method_name].display_name)} "
            f"| {passed} | {len(completed_results) - passed} | {awaiting} | {incomplete} "
            f"| {accuracy} "
            f"| {average_user_waiting} "
            f"| {average_questions} "
            f"| {average_end_to_end} |"
        )

    lines += [
        "",
        "## Case Results",
        "",
        "| Method | Case | Status | Reason | Average user waiting (s) | E2E (s) |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for result in reported_results:
        metrics = result["metrics"]
        user_waiting = (_milliseconds_to_seconds(_waiting_metrics(result)['average_user_waiting_ms'])
                        if metrics is not None else "—")
        end_to_end = _milliseconds_to_seconds(metrics["end_to_end_ms"]) if metrics is not None else "—"
        lines.append(
            f"| {_markdown_cell(METHODS[result['method']].display_name)} "
            f"| {_markdown_cell(result['case_id'])} "
            f"| {result['status'].upper()} "
            f"| {_markdown_cell(result['failure_reason'] or '—')} "
            f"| {user_waiting} "
            f"| {end_to_end} |"
        )
    for result in reported_results:
        display_name = METHODS[result["method"]].display_name
        lines += ["", f"### {display_name} / Case {result['case_id']}"]
        if result["checks"]:
            lines.append("")
            for check in result["checks"]:
                mark = "✓" if check["passed"] else "✗"
                detail = (
                    f" — {_markdown_cell(check['detail'])}"
                    if check["detail"]
                    else ""
                )
                lines.append(f"- {mark} `{check['id']}`{detail}")
        stats = result.get("stats")
        if stats:
            llm_calls = stats["llm_calls"]
            llm_duration = stats["llm_duration_ms"]
            method_calls = llm_calls.get("method", 0)
            simulator_calls = llm_calls.get("simulator", 0)
            method_duration = llm_duration.get("method", 0)
            simulator_duration = llm_duration.get("simulator", 0)
            lines += [
                "",
                f"- LLM calls: {method_calls} method "
                f"({_milliseconds_to_seconds(method_duration)} s) + "
                f"{simulator_calls} simulator "
                f"({_milliseconds_to_seconds(simulator_duration)} s)",
            ]
            pipeline_duration = stats.get("pipeline_duration_ms")
            if pipeline_duration is not None:
                lines.append(
                    f"- Pipeline run: {_milliseconds_to_seconds(pipeline_duration)} s"
                )
            lines.append(
                "- Interaction/feedback: "
                f"{stats.get('questions', 0)} questions, "
                f"{stats.get('prediction_hits', 0)} prediction hits, "
                f"{stats.get('prediction_misses', 0)} prediction misses, "
                f"{stats.get('feedback_count', 0)} feedback items"
            )
            lines.append(
                "- Recovery: "
                f"{stats.get('validation_attempts', 0)} validation attempts, "
                f"{stats.get('method_tool_errors', 0)} tool errors, "
                f"{stats.get('llm_errors', 0)} LLM errors"
            )
        lines.append(f"\nEvents: `{result['events_file']}`")
        lines.append(f"\nLLM calls: `{result['llm_file']}`")
        if result.get("evaluation_events_file"):
            lines.append(f"\nEvaluation events: `{result['evaluation_events_file']}`")
        if result.get("output_dir"):
            lines.append(f"\nEvaluation outputs: `{result['output_dir']}`")
    if awaiting_results:
        lines += ["", "## Pipelines Awaiting Evaluation", "",
                  "| Method | Case | Pipeline | Average user waiting (s) | E2E (s) |",
                  "| --- | --- | --- | --- | --- |"]
        for result in awaiting_results:
            metrics = result.get("metrics")
            waiting_text = (
                _milliseconds_to_seconds(_waiting_metrics(result)['average_user_waiting_ms'])
                if metrics is not None else "—"
            )
            e2e_text = (
                _milliseconds_to_seconds(metrics['end_to_end_ms'])
                if metrics is not None else "—"
            )
            lines.append(
                f"| {_markdown_cell(METHODS[result['method']].display_name)} "
                f"| {_markdown_cell(result['case_id'])} "
                f"| `{_markdown_cell(result.get('pipeline_path') or '—')}` "
                f"| {waiting_text} "
                f"| {e2e_text} |"
            )
    if incomplete_results:
        lines += [
            "",
            "## Incomplete Trials Requiring Rerun",
            "",
            "These operational faults are not experimental outcomes and are "
            "excluded from all metrics.",
            "",
            "| Method | Case | Reason | Events |",
            "| --- | --- | --- | --- |",
        ]
        for result in incomplete_results:
            lines.append(
                f"| {_markdown_cell(METHODS[result['method']].display_name)} "
                f"| {_markdown_cell(result['case_id'])} "
                f"| {_markdown_cell(result['failure_reason'] or '—')} "
                f"| `{result['events_file']}` |"
            )
    path = experiment_dir / "report.md"
    atomic_write(
        experiment_dir / "case_details.md",
        ("\n".join(lines) + "\n").encode("utf-8"),
    )
    atomic_write(path, ("\n".join(summary_lines) + "\n").encode("utf-8"))
    return path


def _milliseconds_to_seconds(value: int | float) -> str:
    return f"{value / 1000:.3f}"


def _waiting_metrics(result):
    metrics = result['metrics']
    if 'user_waiting_interval_count' in metrics:
        return metrics
    # Fall back to the recorded event log if interval counts are absent.
    events = [json.loads(line) for line in Path(result['events_file']).read_text(encoding='utf-8').splitlines() if line]
    return compute_metrics(events)


def _mean_metric_seconds(results: list[dict], key: str) -> str:
    values = [result["metrics"][key] for result in results]
    if not values:
        return "—"
    return f"{sum(values) / len(values) / 1000:.3f}"


def _mean_questions(results: list[dict]) -> str:
    values = [result["stats"]["questions"] for result in results]
    if not values:
        return "—"
    return f"{sum(values) / len(values):.2f}"


def _markdown_cell(value: object) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("\r", " ")
        .replace("\n", "<br>")
    )
