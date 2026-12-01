"""Own the complete generation process tree; only the parent returns a result."""

from __future__ import annotations

import contextlib
import json
import multiprocessing
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from runtime.clock import utc_timestamp
from runtime.events import Stopwatch
from runtime.process_tree import ProcessTree


class _ForwardProgress:
    def __init__(self, connection):
        self.connection = connection
        self.lock = threading.Lock()

    def send(self, kind, value):
        with self.lock:
            self.connection.send((kind, value))

    def job_started(self, *args, **kwargs):
        pass

    def on_event(self, method, case_id, event):
        self.send("event", event)

    def write_message(self, message):
        self.send("message", message)


def _worker(connection, start, finish, shared_clock, case_id, method_name,
            shared_config, method_config, directory, cases_dir, run_method):
    if os.name != "nt":
        os.setsid()
    start.wait()  # Parent assigns the Windows Job before any method can spawn.
    from runtime import case_runner
    case_runner.CASES_DIR = cases_dir
    progress = _ForwardProgress(connection)
    with (directory / "worker.stdout.log").open("w", encoding="utf-8") as stdout, \
         (directory / "worker.stderr.log").open("w", encoding="utf-8") as stderr, \
         contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            result = case_runner._generate_in_process(
                case_id, method_name, shared_config, method_config, directory, progress,
                run_method=run_method, shared_clock=shared_clock)
            payload = ("result", result)
        except BaseException as exc:
            import traceback
            traceback.print_exc()
            payload = ("error", f"{type(exc).__name__}: {exc}")
        finally:
            stdout.flush()
            stderr.flush()
    progress.send(*payload)
    finish.wait()  # Keep process ownership until the parent has received the result.


def _cancel_requests(config, request_ids):
    def cancel(request_id):
        url = config["llm"]["base_url"].rstrip("/") + "/control/requests/"
        with httpx.Client(timeout=5) as client:
            for action in ("cancel", "release"):
                response = client.post(url + action, json={"request_id": request_id},
                                       headers={"Authorization": "Bearer " + config["llm"]["api_key"]})
                # Already released requests no longer own running work.
                if response.status_code == 400 and "not registered" in response.text:
                    return
                response.raise_for_status()
    errors = []
    if request_ids:
        with ThreadPoolExecutor(max_workers=len(request_ids)) as pool:
            for future in [pool.submit(cancel, rid) for rid in request_ids]:
                try:
                    future.result()
                except Exception as exc:
                    errors.append(f"{type(exc).__name__}: {exc}")
    return errors


def run_generation(case_id, method_name, shared_config, method_config, directory,
                   cases_dir, run_method, progress=None):
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    if progress is not None:
        try:
            progress.job_started(method_name, case_id)
        except Exception:
            progress = None
    context = multiprocessing.get_context("spawn")
    clock_state = context.Array("d", [time.monotonic(), 0.0, -1.0])
    clock = Stopwatch(clock_state)
    start, finish = context.Event(), context.Event()
    receive, send = context.Pipe(duplex=False)
    process = context.Process(target=_worker, args=(send, start, finish, clock_state, case_id,
                              method_name, shared_config, method_config, directory, cases_dir, run_method))
    limit = shared_config["timeouts"]["task_timeout_ms"]
    events, requests = [], set()
    result, error, started_ms = None, None, None
    launched = time.monotonic()

    def consume(kind, value):
        nonlocal result, error, started_ms
        if kind == "result":
            result = value
        elif kind == "error":
            error = "GENERATION_WORKER_ERROR: " + value
        elif kind == "event":
            events.append(value)
            detail = value["detail"]
            if value["type"] == "TASK_STARTED":
                started_ms = value["case_time_ms"]
            if value["type"] == "LLM_CALL_STARTED" and detail.get("request_id"):
                requests.add(detail["request_id"])
            if value["type"] == "LLM_CALL_FINISHED" and not detail.get("cleanup_required"):
                requests.discard(detail.get("request_id"))
            if progress is not None:
                try:
                    progress.on_event(method_name, case_id, value)
                except Exception:
                    pass
        elif kind == "message" and progress is not None:
            try:
                progress.write_message(value)
            except Exception:
                pass

    tree = None
    try:
        process.start()
        send.close()
        tree = ProcessTree(process)
        start.set()
        while result is None and error is None:
            if receive.poll(0.05):
                try:
                    consume(*receive.recv())
                except (EOFError, OSError):
                    error = "GENERATION_WORKER_EXITED"
                    break
            if result is not None or error is not None:
                break
            elapsed = (clock.now_ms() - started_ms if started_ms is not None
                       else (time.monotonic() - launched) * 1000)
            if elapsed >= limit:
                error = f"TASK_TIMEOUT: task exceeded {limit} ms"
            elif not process.is_alive() and not receive.poll():
                error = f"GENERATION_WORKER_EXITED: exit {process.exitcode}"
    except Exception as exc:
        error = f"GENERATION_PROCESS_ERROR: {type(exc).__name__}: {exc}"
    finally:
        # No completion marker can be saved until every writer is stopped.
        if tree is not None:
            try:
                tree.terminate()
            except Exception:
                pass
        if process.is_alive():
            try:
                process.kill()
            except OSError:
                pass
        if process.pid is not None:
            process.join()
        if tree is not None:
            try:
                tree.close()
            except Exception:
                pass
        while True:
            try:
                if not receive.poll():
                    break
                kind, value = receive.recv()
            except (EOFError, OSError):
                break
            if kind == "event" or (kind in {"result", "error"} and result is None and error is None):
                consume(kind, value)
        receive.close()
        send.close()
        process.close()
        cancellation_errors = _cancel_requests(shared_config, requests)
    if cancellation_errors:
        error = (error or "GENERATION_CLEANUP_ERROR") + "; " + "; ".join(cancellation_errors)
    if result is not None and error is None:
        return result
    # The process is dead: it is now safe for the parent to finish its event file.
    event = dict(type="CASE_ABORT", time=utc_timestamp(),
                 case_time_ms=events[-1]["case_time_ms"] if events else 0,
                 detail=dict(reason=error or "GENERATION_WORKER_EXITED"))
    with (directory / "events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, ensure_ascii=False) + "\n")
    (directory / "llm.jsonl").touch(exist_ok=True)
    from runtime.case_runner import _compute_stats
    return dict(case_id=case_id, method=method_name, status="abort", failure_reason=event["detail"]["reason"],
                checks=[], metrics=None, stats=_compute_stats(events, method_log=directory / "log" / f"{method_name}.jsonl"),
                max_parallel_cases=shared_config["experiment"]["max_parallel_cases"],
                events_file=str(directory / "events.jsonl"), llm_file=str(directory / "llm.jsonl"),
                pipeline_path=None, input_dir=str(directory / "workspace/inputs"))
