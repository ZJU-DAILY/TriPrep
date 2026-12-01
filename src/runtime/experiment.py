"""Run requested cases in a durable, resumable experiment batch."""

import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from config import ConfigError, load_shared_config, load_toml
from evaluator.report import write_report
from method.registry import METHODS
from runtime.batch import Batch, batch_lock
from runtime.case_runner import CASES_DIR, run_case, generate_case, evaluate_case
from runtime.process_tree import stop_experiment_processes
from runtime.progress import ExperimentProgress

PROJECT_ROOT = Path(__file__).resolve().parents[2]
RESULT_DIR = PROJECT_ROOT / "result"


def list_case_ids() -> list[str]:
    if not CASES_DIR.is_dir():
        return []
    return sorted(path.name for path in CASES_DIR.iterdir()
                  if (path / "task.json").is_file())


def run_experiment(
    method_names: list[str],
    requested_case_ids: list[str] | None,
    *,
    stage: str = "all",
    reevaluate: bool = False,
    config_dir: Path | None = None,
    method_parallelism: dict[str, int] | None = None,
) -> int:
    if stage not in {"all", "generate", "evaluate"} or (reevaluate and stage == "generate"):
        raise ValueError("invalid experiment stage")
    if method_parallelism is not None and (
        set(method_parallelism) - set(method_names)
        or any(type(count) is not int or count < 1 for count in method_parallelism.values())
    ):
        raise ValueError("method parallelism must give positive integer limits for selected methods")
    try:
        if config_dir is None:
            raise ConfigError("select an experiment configuration directory with --config-dir")
        config_path = Path(config_dir).resolve() / 'config.toml'
        shared_config = load_shared_config(config_path)
        method_configs = {
            name: load_toml(config_path.parent / f"{name}.toml")
            for name in method_names
        }
        for name, config in method_configs.items():
            METHODS[name].validate_config(config)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    available_case_ids = list_case_ids()
    case_ids = requested_case_ids or available_case_ids
    if not case_ids:
        print(
            "no cases found under src/cases/ (see src/cases/README.md to download the RADP benchmark)",
            file=sys.stderr,
        )
        return 1
    unknown = [case_id for case_id in case_ids if case_id not in available_case_ids]
    if unknown:
        print(f"unknown case(s): {', '.join(unknown)}", file=sys.stderr)
        return 1
    if not requested_case_ids:
        random.shuffle(case_ids)
    jobs = list(dict.fromkeys((name, case_id) for name in method_names for case_id in case_ids))
    batch_name = shared_config["experiment"]["batch_name"]
    batch = Batch(RESULT_DIR / batch_name)
    try:
        with batch_lock(batch.directory):
            batch.prepare(config_path, jobs)
            return _run_batch(batch, jobs, shared_config, method_configs, stage, reevaluate,
                              method_parallelism)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2


def _safe_report(batch, *, results=None):
    """Keep report errors separate from durable experiment records."""
    path = batch.directory / "report.md"
    for delay in (0.05, 0.15, 0.4, None):
        try:
            return write_report(batch.directory, batch.results() if results is None else results)
        except MemoryError:
            path.write_text(
                f"# Experiment Report\n\n- batch: `{batch.directory.name}`\n"
                "- report deferred because one or more generation records are too large to aggregate in memory.\n",
                encoding="utf-8",
            )
            return path
        except (KeyError, ValueError) as exc:
            path.write_text(
                f"# Experiment Report\n\n- batch: `{batch.directory.name}`\n"
                f"- report generation failed: `{type(exc).__name__}: {exc}`\n",
                encoding="utf-8",
            )
            return path
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in {5, 32, 33}:
                raise
            if delay is None:
                print(f"Report update deferred for {batch.directory.name}: {exc}", file=sys.stderr)
                return path
            time.sleep(delay)

def _run_batch(batch, jobs, shared_config, method_configs, stage="all", reevaluate=False,
               method_parallelism=None) -> int:
    default_parallelism = shared_config["experiment"]["max_parallel_cases"]
    limits = {name: (method_parallelism or {}).get(name, default_parallelism)
              for name, _ in jobs}
    total_parallelism = sum(limits.values()) if method_parallelism else default_parallelism
    saved = {(r["method"], r["case_id"]): r for r in batch.results()}
    generations = {job: batch.generation(*job) for job in jobs}
    ready = {job for job, value in generations.items() if value and value["status"] == "generated"}
    finished = {job for job in jobs if saved[job]["status"] in {"pass", "fail"}}
    reusable = (finished | ready) if stage == "generate" else (finished if not reevaluate else set())
    reused = [generations[job] if stage == "generate" and job in ready else saved[job]
              for job in jobs if job in reusable]
    pending = [job for job in jobs if job not in reusable]
    unavailable = [job for job in pending if (stage == "evaluate" or reevaluate) and job not in ready]
    for method, case_id in unavailable:
        print(f"{method}/{case_id}: no valid saved generation; run --stage generate first", file=sys.stderr)
    pending = [job for job in pending if job not in unavailable]
    report_path = _safe_report(batch, results=list(saved.values()))
    print(f"Batch {batch.directory.name} ({stage}): {len(reused)} reused, {len(pending)} pending, "
          f"{len(unavailable)} missing generation", file=sys.stderr)
    if not pending:
        if unavailable:
            return 1
        if stage == "generate":
            print(f"{len(reused)} pipeline generation(s) complete. Report: {report_path}", file=sys.stderr)
            return 0
        return _summary([saved[job] for job in jobs], report_path)

    batch.record_execution(stage, total_parallelism, pending,
                           method_parallelism=limits if method_parallelism else None)
    if method_parallelism:
        print("Independent method concurrency: " + ", ".join(f"{name}={count}" for name, count in limits.items()),
              file=sys.stderr)

    progress = None
    try:
        progress = ExperimentProgress(
            [job for job in jobs if job not in unavailable], {name: METHODS[name].display_name for name, _ in jobs},
            max_parallel_cases=total_parallelism, reused_results=reused,
        )
        progress.start(batch.directory.name)
    except Exception as exc:
        if progress is not None:
            progress.interrupt(f"progress initialization failed: {exc}")
        print(f"progress display unavailable: {type(exc).__name__}: {exc}", file=sys.stderr)
        progress = None

    def execute(method_name, case_id):
        job = (method_name, case_id)
        case_config = dict(shared_config, experiment=dict(shared_config["experiment"],
                          max_parallel_cases=limits[method_name])) if method_parallelism else shared_config
        if job in ready:
            case_directory = batch.case_directory(*job)
            result = evaluate_case(generations[job], case_config, batch.reset_evaluation(case_directory), progress)
        else:
            case_directory = batch.reset_generation(*job)
            if stage == "generate":
                result = generate_case(case_id, method_name, case_config, method_configs[method_name], case_directory, progress)
                result = batch.save_generation(result, case_directory)
            else:
                result = run_case(case_id, method_name, case_config, method_configs[method_name], case_directory, progress)
        # Generation and evaluation each become durable before progress notification.
        if result["status"] != "generated":
            result = batch.save_result(result, case_directory)
        if progress is not None:
            try:
                progress.job_finished(result)
            except Exception:
                pass
        return result

    executors = ({name: ThreadPoolExecutor(max_workers=count) for name, count in limits.items()}
                 if method_parallelism else {None: ThreadPoolExecutor(max_workers=default_parallelism)})
    futures = []
    try:
        futures = [executors[job[0] if method_parallelism else None].submit(execute, *job) for job in pending]
        for future in as_completed(futures):
            result = future.result()
            saved[(result['method'], result['case_id'])] = result
            report_path = _safe_report(batch, results=list(saved.values()))
    except KeyboardInterrupt:
        stop_experiment_processes()
    except BaseException as exc:
        for future in futures:
            future.cancel()
        if progress is not None:
            progress.interrupt(f"{type(exc).__name__}: {exc}")
        # Keep the batch lock until running workers stop writing. Queued cases
        # stay pending; completed cases remain durable even on interruption.
        for executor in executors.values():
            executor.shutdown(wait=True, cancel_futures=True)
        _safe_report(batch)
        raise
    else:
        for executor in executors.values():
            executor.shutdown(wait=True)

    if progress is not None:
        try:
            progress.finish(report_path)
        except Exception as exc:
            print(f"progress display finalization failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    if stage == "generate":
        completed = sum(job in ready or saved[job]['status'] in {'generated', 'awaiting_evaluation', 'pass', 'fail'}
                        for job in jobs)
        print(f"{completed}/{len(jobs)} pipeline generation(s) complete. Report: {report_path}", file=sys.stderr)
        return 0 if completed == len(jobs) else 1
    return 1 if unavailable else _summary([saved[job] for job in jobs], report_path)


def _summary(results: list[dict], report_path: Path) -> int:
    passed = sum(r["status"] == "pass" for r in results)
    failed = sum(r["status"] == "fail" for r in results)
    incomplete = len(results) - passed - failed
    print(f"\n{passed} passed, {failed} failed, {incomplete} incomplete trial(s) require rerun. "
          f"Report: {report_path}", file=sys.stderr)
    return 1 if incomplete else 0
