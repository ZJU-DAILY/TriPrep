"""Execute one Method on one benchmark case."""

from __future__ import annotations

import sys
import json
import shutil
import traceback
from pathlib import Path

from evaluator.evaluator import evaluate
from llm_client.llm_client import LLMCallLogger, LLMClient
from method.registry import METHODS
from runtime.batch import Batch
from runtime.events import EventLogger, Stopwatch
from runtime.metrics import compute_metrics
from runtime.pipeline_runner import run_pipeline
from runtime.progress import ExperimentProgress
from runtime.task import Task
from runtime.errors import MethodFailure, SimulatorFailure

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CASES_DIR = PROJECT_ROOT / "src/cases"


def generate_case(case_id, method_name, shared_config, method_config, case_result_dir, progress=None):
    from runtime.generation_process import run_generation
    return run_generation(case_id, method_name, shared_config, method_config, case_result_dir,
                          CASES_DIR, METHODS[method_name].run, progress)


def _generate_in_process(
    case_id: str,
    method_name: str,
    shared_config: dict,
    method_config: dict,
    case_result_dir: Path,
    progress: ExperimentProgress | None = None,
    *, run_method=None, shared_clock=None,
) -> dict:
    """Run the method through submission, without official execution or scoring."""

    if progress is not None:
        try:
            progress.job_started(method_name, case_id)
        except Exception:
            progress = None
    log_dir = case_result_dir / "log"
    stopwatch = Stopwatch(shared_clock)
    method = METHODS[method_name]
    event_logger = None
    method_client = None
    simulator_client = None
    pipeline_path = None
    status = "abort"
    failure_reason = None
    task_started = False

    def mark_abort(reason: str) -> None:
        nonlocal status, failure_reason
        status = "abort"
        failure_reason = (
            reason if failure_reason is None else f"{failure_reason}; {reason}"
        )

    try:
        event_logger = EventLogger(
            case_result_dir / "events.jsonl",
            stopwatch,
            observer=(
                (lambda event: progress.on_event(method_name, case_id, event))
                if progress is not None
                else None
            ),
        )
        call_logger = LLMCallLogger((case_result_dir / "llm.jsonl").resolve())
        method_client = _create_llm_client(
            shared_config,
            call_logger,
            event_logger,
            model=method_config["model"]["name"],
            reasoning_effort=method_config["model"]["reasoning_effort"],
            role="method",
        )
        simulator_client = _create_llm_client(
            shared_config,
            call_logger,
            event_logger,
            model=shared_config["simulator"]["model"],
            reasoning_effort=shared_config["simulator"]["reasoning_effort"],
            role="simulator",
        )
        case_dir = CASES_DIR / case_id
        workspace = case_result_dir / "workspace"
        log_dir = case_result_dir / "log"
        task = Task(
            case_dir,
            workspace,
            log_dir,
            event_logger,
            simulator_client,
            simulator_max_attempts=shared_config["simulator"].get("max_attempts", 3),
        )

        task._start()
        task_started = True
        error = None
        abort_reason = "UNEXPECTED_ERROR"
        try:
            (run_method or method.run)(task, method_client, method_config)
        except SimulatorFailure as exc:
            error = f"{type(exc).__name__}: {exc}"
            abort_reason = "SIMULATOR_FAILURE"
        except MethodFailure as exc:
            error = f"{type(exc).__name__}: {exc}"
            abort_reason = "METHOD_FAILURE"
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            _report_exception(progress, method_name, case_id)
        outcome, pipeline_path = task._finalize(error, abort_reason=abort_reason)

        if outcome == "abort":
            failure_reason = error or "NO_PIPELINE"
        else:
            status = "generated"
    except Exception as exc:
        failure_reason = f"CASE_RUNTIME_ERROR: {type(exc).__name__}: {exc}"
        _report_exception(progress, method_name, case_id)
        if task_started and event_logger is not None:
            terminal_types = {"TASK_COMPLETED", "TASK_ABORT"}
            if not any(
                event["type"] in terminal_types for event in event_logger.events
            ):
                event_logger.log(
                    "TASK_ABORT",
                    {"reason": "FRAMEWORK_ERROR", "error": failure_reason},
                )
    finally:
        for client in (simulator_client, method_client):
            if client is not None:
                try:
                    client.close()
                except Exception as exc:
                    mark_abort(
                        f"CLIENT_CLOSE_ERROR: {type(exc).__name__}: {exc}"
                    )

    events = event_logger.events if event_logger is not None else []
    metrics = None
    if task_started and status != "abort":
        try:
            metrics = compute_metrics(events)
        except Exception as exc:
            mark_abort(f"METRICS_ERROR: {type(exc).__name__}: {exc}")
            _report_exception(progress, method_name, case_id)

    if status == "abort" and event_logger is not None:
        event_logger.log("CASE_ABORT", {"reason": failure_reason})

    events = event_logger.events if event_logger is not None else []

    result = {
        "case_id": case_id,
        "method": method_name,
        "max_parallel_cases": shared_config["experiment"]["max_parallel_cases"],
        "status": status,
        "failure_reason": failure_reason,
        "checks": [],
        "metrics": metrics,
        "stats": _compute_stats(
            events,
            method_log=log_dir / f"{method_name}.jsonl",
        ),
        "events_file": str(case_result_dir / "events.jsonl"),
        "llm_file": str(case_result_dir / "llm.jsonl"),
    }
    result.update(
        pipeline_path=str(pipeline_path.resolve()) if pipeline_path is not None else None,
        input_dir=str((case_result_dir / "workspace/inputs").resolve()),
    )
    return result


def evaluate_case(
    generation: dict,
    shared_config: dict,
    evaluation_dir: Path,
    progress: ExperimentProgress | None = None,
) -> dict:
    """Execute a saved submission and score it, without constructing any LLM client."""
    method_name, case_id = generation["method"], generation["case_id"]
    if progress is not None:
        try:
            progress.job_started(method_name, case_id, stage="evaluation")
        except Exception:
            progress = None
    stopwatch = Stopwatch()
    events = EventLogger(
        evaluation_dir / "events.jsonl", stopwatch,
        observer=(lambda event: progress.on_event(method_name, case_id, event))
        if progress is not None else None,
    )
    result = dict(generation)
    result.update(status="abort", failure_reason=None, checks=[],
                  stats=dict(generation["stats"]),
                  evaluation_events_file=str(events.path),
                  output_dir=str(evaluation_dir / "outputs"))
    pipeline_path = Path(generation["pipeline_path"])
    try:
        events.log("PIPELINE_RUN_STARTED", {"pipeline_path": str(pipeline_path)})
        source_dir = evaluation_dir / "inputs"
        source_dir.mkdir()
        task_data = json.loads((CASES_DIR / case_id / "task.json").read_text(encoding="utf-8"))
        for source in task_data["source_tables"]:
            target = source_dir / source["filename"]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(CASES_DIR / case_id / source["filename"], target)
        result["evaluation_input_dir"] = str(source_dir)
        executed = run_pipeline(
            pipeline_path, source_dir, evaluation_dir / "outputs",
            timeout_ms=shared_config["timeouts"]["task_timeout_ms"],
        )
        events.log("PIPELINE_RUN_FINISHED", {
            "pipeline_path": str(pipeline_path), "ok": executed.ok,
            "error": executed.error, "duration_ms": executed.duration_ms,
            "output_files": executed.output_files, "stderr": executed.stderr,
        })
        result["stats"]["pipeline_duration_ms"] = executed.duration_ms
        scored = evaluate(executed, CASES_DIR / case_id, event_logger=events)
        result.update(status=scored.status, failure_reason=scored.failure_reason,
                      checks=[dict(id=c.check_id, passed=c.passed, detail=c.detail)
                              for c in scored.checks])
    except Exception as exc:
        result["failure_reason"] = f"EVALUATION_RUNTIME_ERROR: {type(exc).__name__}: {exc}"
        events.log("CASE_ABORT", {"reason": result["failure_reason"]})
        _report_exception(progress, method_name, case_id)
    return result


def run_case(
    case_id: str,
    method_name: str,
    shared_config: dict,
    method_config: dict,
    case_result_dir: Path,
    progress: ExperimentProgress | None = None,
) -> dict:
    """Generate and evaluate, durably saving the submission between stages."""
    batch = Batch(case_result_dir.parents[1])
    generation = batch.save_generation(
        generate_case(case_id, method_name, shared_config, method_config, case_result_dir, progress),
        case_result_dir,
    )
    if generation["status"] != "generated":
        return generation
    return evaluate_case(generation, shared_config, batch.reset_evaluation(case_result_dir), progress)


def _report_exception(
    progress: ExperimentProgress | None,
    method_name: str,
    case_id: str,
) -> None:
    """Keep tracebacks readable alongside an in-place progress dashboard."""

    if progress is None:
        traceback.print_exc()
        return
    formatted = traceback.format_exc().rstrip()
    notice = f"[{method_name}/{case_id}] {formatted.splitlines()[-1] if formatted else 'exception'}"
    try:
        progress.write_message(notice)
    except Exception:
        print(notice, file=sys.stderr)


def _compute_stats(events: list[dict], *, method_log: Path | None = None) -> dict:
    """Summarize one case run for the experiment report."""

    llm_calls = {"method": 0, "simulator": 0}
    llm_duration_ms = {"method": 0, "simulator": 0}
    for event in events:
        if event["type"] != "LLM_CALL_FINISHED":
            continue
        role = event["detail"]["role"]
        if role not in llm_calls:
            role = "method"
        llm_calls[role] += 1
        llm_duration_ms[role] += event["detail"]["duration_ms"]

    pipeline_duration_ms = None
    for event in events:
        if event["type"] == "PIPELINE_RUN_FINISHED":
            pipeline_duration_ms = event["detail"]["duration_ms"]
    llm_errors = 0
    llm_cancellations = 0
    for event in events:
        if event["type"] != "LLM_CALL_FINISHED":
            continue
        if event['detail'].get('cancelled'):
            llm_cancellations += 1
        elif not event["detail"].get("ok", False):
            llm_errors += 1
    question_count = sum(event["type"] == "USER_QUESTION_ASKED" for event in events)
    method_events: list[dict] = []
    if method_log is not None and method_log.is_file():
        try:
            method_events = [
                json.loads(line)
                for line in method_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        except (OSError, json.JSONDecodeError):
            method_events = []
    prediction_hits = sum(
        event.get("type") == "prediction_hit" for event in method_events
    )
    prediction_misses = sum(
        event.get("type") in {"prediction_miss", "prediction_missed"} for event in method_events
    )
    validation_attempts = sum(
        (event.get("type") == "tool"
         and event.get("detail", {}).get("name") == "evaluate"
         and event.get("detail", {}).get("status") == "start")
        or (event.get("type") == "work_started"
            and event.get("detail", {}).get("kind") == "black_box_validation")
        for event in method_events
    )
    feedback_count = sum(
        (event.get("type") in {"feedback_received", "gap_opened"}
         or (event.get("type") == "failure_diagnosed" and event.get("detail", {}).get("kind") == "pipeline"))
        for event in method_events
    )
    method_tool_errors = sum(
        (event.get("type") == "tool" and event.get("detail", {}).get("status") == "error")
        or (event.get("type") == "tool_finished" and "error" in event.get("detail", {}).get("result", {}))
        for event in method_events
    )
    return {
        "llm_calls": llm_calls,
        "llm_duration_ms": llm_duration_ms,
        "pipeline_duration_ms": pipeline_duration_ms,
        "questions": question_count,
        "prediction_hits": prediction_hits,
        "prediction_misses": prediction_misses,
        "validation_attempts": validation_attempts,
        "feedback_count": feedback_count,
        "llm_errors": llm_errors,
        "llm_cancellations": llm_cancellations,
        "method_tool_errors": method_tool_errors,
    }


def _create_llm_client(
    shared_config: dict,
    call_logger: LLMCallLogger,
    event_logger: EventLogger | None,
    *,
    model: str,
    reasoning_effort: str,
    role: str,
) -> LLMClient:
    fixed_params: dict = {
        "model": model,
        "stream": False,
    }
    # Empty effort means the model has no effort knob; omit the field entirely.
    if reasoning_effort:
        fixed_params["reasoning_effort"] = reasoning_effort
    return LLMClient(
        api_key=shared_config["llm"]["api_key"],
        base_url=shared_config["llm"]["base_url"],
        timeout_seconds=None,
        fixed_params=fixed_params,
        logger=call_logger,
        event_logger=event_logger,
        role=role,
    )
