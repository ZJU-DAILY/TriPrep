"""Thread-safe terminal progress reporting for complete experiments."""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from runtime.clock import utc_now


_TERMINAL_STATES = frozenset({"pass", "fail", "abort", "generated"})
_LATEST_ROWS = 20


@dataclass
class JobProgress:
    """Mutable display state for one Method x case run."""

    method_name: str
    display_name: str
    case_id: str
    state: str = "queued"
    stage: str = "queued"
    detail: str = "waiting for an execution slot"
    started_at: float | None = None
    finished_at: float | None = None
    method_llm_calls: int = 0
    simulator_llm_calls: int = 0
    active_method_llm: int = 0
    active_simulator_llm: int = 0
    questions: int = 0
    awaiting_user: bool = False
    checks_passed: int | None = None
    checks_total: int | None = None
    failure_reason: str | None = None
    case_elapsed_ms: int | None = None
    active_calls: dict[str, str] = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str]:
        return self.method_name, self.case_id


class ExperimentProgress:
    """Render one coherent view of all concurrent experiment jobs.

    Interactive terminals receive an in-place dashboard. Redirected output
    receives append-only milestone lines so CI logs and captured files remain
    readable without ANSI processing.
    """

    def __init__(
        self,
        jobs: list[tuple[str, str]],
        method_display_names: dict[str, str],
        *,
        max_parallel_cases: int,
        reused_results: list[dict] | None = None,
        stream: TextIO | None = None,
        interactive: bool | None = None,
        refresh_interval_seconds: float = 1.0,
        log_heartbeat_interval_seconds: float = 30.0,
    ) -> None:
        self._stream = stream or sys.stderr
        detected_interactive = _supports_live_terminal(self._stream)
        self._interactive = (
            detected_interactive if interactive is None else interactive
        )
        self._max_parallel_cases = max_parallel_cases
        self._refresh_interval_seconds = refresh_interval_seconds
        self._log_heartbeat_interval_seconds = log_heartbeat_interval_seconds
        self._method_order = list(dict.fromkeys(method for method, _ in jobs))
        self._jobs = {
            (method_name, case_id): JobProgress(
                method_name=method_name,
                display_name=method_display_names.get(method_name, method_name),
                case_id=case_id,
            )
            for method_name, case_id in jobs
        }
        self._reused_count = len(reused_results or [])
        for result in reused_results or []:
            job = self._jobs[(result["method"], result["case_id"])]
            job.state = result["status"]
            job.stage = "reused"
            job.detail = "reused saved result"
            job.failure_reason = result["failure_reason"]
            job.case_elapsed_ms = round(result["metrics"]["end_to_end_ms"])
            job.method_llm_calls = result["stats"]["llm_calls"].get("method", 0)
            job.simulator_llm_calls = result["stats"]["llm_calls"].get("simulator", 0)
            job.questions = result["stats"]["questions"]
            job.checks_total = len(result["checks"])
            job.checks_passed = sum(check["passed"] for check in result["checks"])
        self._lock = threading.RLock()
        self._stop_refresh = threading.Event()
        self._wake_refresh = threading.Event()
        self._refresh_thread: threading.Thread | None = None
        self._experiment_id = ""
        self._started_at: float | None = None
        self._finished = False
        self._interrupted = False
        self._rendered_lines = 0
        self._last_render_at = 0.0
        self._recent_results: deque[str] = deque(maxlen=_LATEST_ROWS)

    def start(self, experiment_id: str) -> None:
        with self._lock:
            self._experiment_id = experiment_id
            self._started_at = time.monotonic()
            if self._interactive:
                self._render_locked(force=True)
            else:
                self._emit_line_locked(
                    "EXPERIMENT",
                    f"{experiment_id} | jobs={len(self._jobs)} | "
                    f"reused={self._reused_count} | pending={len(self._jobs) - self._reused_count} | "
                    f"parallel={self._max_parallel_cases}",
                )
            self._refresh_thread = threading.Thread(
                target=self._refresh_loop,
                name="experiment-progress",
                daemon=True,
            )
            self._refresh_thread.start()

    def job_started(self, method_name: str, case_id: str, *, stage: str = "initializing") -> None:
        with self._lock:
            job = self._job(method_name, case_id)
            job.state = "running"
            job.stage = stage
            job.detail = ("executing saved pipeline and checklist" if stage == "evaluation"
                          else "creating task, clients, workspace, and logs")
            if job.started_at is None:
                job.started_at = time.monotonic()
            if not self._interactive:
                self._emit_line_locked("START", self._job_label(job))
            else:
                self._wake_refresh.set()

    def on_event(self, method_name: str, case_id: str, event: dict) -> None:
        """Consume one framework event without ever affecting the experiment."""

        try:
            with self._lock:
                job = self._job(method_name, case_id)
                event_type = event.get("type")
                detail = event.get("detail") or {}
                force_render = self._apply_event(job, event_type, detail)
                if not self._interactive:
                    self._emit_noninteractive_event(job, event_type, detail)
                elif force_render:
                    self._wake_refresh.set()
        except Exception:
            # Progress output is observational and must never turn a case into
            # ABORT. The experiment logs remain the source of truth.
            return

    def job_finished(self, result: dict) -> None:
        with self._lock:
            job = self._job(result["method"], result["case_id"])
            status = str(result["status"]).lower()
            job.state = status if status in _TERMINAL_STATES else "abort"
            job.stage = job.state
            job.finished_at = time.monotonic()
            job.awaiting_user = False
            job.active_method_llm = 0
            job.active_simulator_llm = 0
            job.active_calls.clear()
            job.failure_reason = result.get("failure_reason")
            stats = result.get("stats") or {}
            job.method_llm_calls = stats.get("llm_calls", {}).get("method", job.method_llm_calls)
            job.simulator_llm_calls = stats.get("llm_calls", {}).get("simulator", job.simulator_llm_calls)
            job.questions = stats.get("questions", job.questions)
            metrics = result.get("metrics") or {}
            elapsed = metrics.get("end_to_end_ms")
            if isinstance(elapsed, (int, float)):
                job.case_elapsed_ms = round(elapsed)

            checks = result.get("checks") or []
            if checks:
                job.checks_total = len(checks)
                job.checks_passed = sum(bool(check.get("passed")) for check in checks)

            if job.state == "pass":
                job.detail = _checks_detail(job) or "all checks passed"
            elif job.state == "fail":
                check_summary = _checks_detail(job)
                failed_checks = _failed_checks_detail(checks)
                job.detail = "; ".join(
                    part
                    for part in (check_summary, failed_checks)
                    if part is not None
                ) or (job.failure_reason or "failed")
            elif job.state == "generated":
                job.detail = "pipeline saved; awaiting evaluation"
            else:
                job.detail = job.failure_reason or "aborted"

            result_line = (
                f"{job.state.upper():5} {self._job_label(job)} | "
                f"{_job_duration(job)} | LLM {job.method_llm_calls}/"
                f"{job.simulator_llm_calls} | Q {job.questions}"
            )
            if job.detail:
                result_line += f" | {_panel_text(job.detail)}"
            self._recent_results.append(result_line)

            if not self._interactive:
                counts = self._overall_counts()
                completed = counts["completed"]
                total = len(self._jobs)
                percent = completed / total * 100 if total else 100.0
                eta = self._eta_text(time.monotonic())
                self._emit_line_locked(
                    job.state.upper(),
                    f"{completed}/{total} ({percent:.1f}%) | "
                    f"PASS={counts['pass']} FAIL={counts['fail']} "
                    f"GEN={counts['generated']} ABORT={counts['abort']} RUN={counts['running']} | "
                    f"ETA={eta} | {result_line}",
                )
            else:
                self._wake_refresh.set()

    def write_message(self, message: str) -> None:
        """Keep a one-line notice. The full traceback stays in the case log."""

        notice = _panel_text(message)
        if not notice:
            return
        with self._lock:
            if self._interactive:
                return
            self._safe_write(notice + "\n")

    def finish(self, report_path: Path | None = None) -> None:
        self._stop_refresh.set()
        self._wake_refresh.set()
        thread = self._refresh_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self._refresh_interval_seconds + 1.0)
        with self._lock:
            self._finished = True
            self._render_locked(force=True)
            if not self._interactive:
                counts = self._overall_counts()
                message = (
                    f"PASS={counts['pass']} FAIL={counts['fail']} "
                    f"GEN={counts['generated']} ABORT={counts['abort']} | elapsed="
                    f"{_format_duration(self._elapsed_seconds(time.monotonic()))}"
                )
                if report_path is not None:
                    message += f" | report={report_path}"
                self._emit_line_locked("FINISHED", message)

    def interrupt(self, message: str) -> None:
        """Stop refresh after an unexpected experiment-level interruption."""

        self._interrupted = True
        self._stop_refresh.set()
        self._wake_refresh.set()
        thread = self._refresh_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self._refresh_interval_seconds + 1.0)
        with self._lock:
            if self._interactive:
                self._clear_dashboard_locked()
            self._safe_write(f"Experiment interrupted: {_one_line(message)}\n")

    def _apply_event(self, job: JobProgress, event_type: object, detail: dict) -> bool:
        if event_type == "TASK_STARTED":
            job.stage = "method"
            job.detail = "method running"
            return True
        if event_type == "LLM_CALL_STARTED":
            role = _llm_role(detail.get("role"))
            call_id = str(detail.get("call_id") or "")
            if call_id:
                job.active_calls[call_id] = role
            if role == "simulator":
                job.simulator_llm_calls += 1
                job.active_simulator_llm += 1
                job.detail = f"simulator LLM call {job.simulator_llm_calls}"
            else:
                job.method_llm_calls += 1
                job.active_method_llm += 1
                model = detail.get("model") or "model"
                job.detail = f"{model} call {job.method_llm_calls}"
            return True
        if event_type == "LLM_CALL_FINISHED":
            call_id = str(detail.get("call_id") or "")
            role = job.active_calls.pop(call_id, _llm_role(detail.get("role")))
            if role == "simulator":
                job.active_simulator_llm = max(0, job.active_simulator_llm - 1)
            else:
                job.active_method_llm = max(0, job.active_method_llm - 1)
            duration_ms = detail.get("duration_ms")
            outcome = "cancelled" if detail.get('cancelled') else "finished" if detail.get("ok") else "failed"
            job.detail = f"{role} LLM {outcome}{_duration_suffix(duration_ms)}"
            return not bool(detail.get("ok") or detail.get('cancelled'))
        if event_type == "USER_QUESTION_ASKED":
            job.questions += 1
            job.awaiting_user = True
            job.stage = "waiting user"
            job.detail = f"Q{job.questions}: {_one_line(detail.get('question', ''))}"
            return True
        if event_type == "USER_ANSWER_RECEIVED":
            job.awaiting_user = False
            job.stage = "method"
            job.detail = f"answer received for Q{job.questions}"
            return True
        if event_type == "TASK_COMPLETED":
            job.stage = "finalizing"
            job.detail = "pipeline submitted"
            return True
        if event_type == "TASK_ABORT":
            job.stage = "aborting"
            job.detail = _panel_text(detail.get("error") or detail.get("reason") or "task abort")
            return True
        if event_type == "PIPELINE_RUN_STARTED":
            job.stage = "pipeline"
            job.detail = "running submitted pipeline"
            return True
        if event_type == "PIPELINE_RUN_FINISHED":
            job.stage = "pipeline"
            state = "succeeded" if detail.get("ok") else "failed"
            suffix = _duration_suffix(detail.get("duration_ms"))
            job.detail = f"pipeline {state}{suffix}"
            return True
        if event_type == "PIPELINE_RUN_ABORT":
            job.stage = "pipeline error"
            job.detail = _panel_text(detail.get("reason") or "pipeline runner aborted")
            return True
        if event_type == "CHECKLIST_STARTED":
            job.stage = "checklist"
            total = detail.get("total_checks")
            if isinstance(total, int):
                job.checks_total = total
            job.detail = (
                f"running {total} checks"
                if total is not None
                else "running checks"
            )
            return True
        if event_type == "CHECKLIST_FINISHED":
            job.stage = "checklist"
            summary = str(detail.get("summary") or "checklist finished")
            parsed = _parse_check_summary(summary)
            if parsed is not None:
                job.checks_passed, job.checks_total = parsed
            job.detail = _panel_text(summary.split(";", 1)[0])
            return True
        if event_type == "CHECKLIST_ABORT":
            job.stage = "checklist error"
            job.detail = _panel_text(detail.get("reason") or "checklist aborted")
            return True
        if event_type == "CASE_ABORT":
            job.stage = "aborting"
            job.detail = _panel_text(detail.get("reason") or "case abort")
            return True
        return False

    def _emit_noninteractive_event(
        self, job: JobProgress, event_type: object, detail: dict
    ) -> None:
        if event_type == "LLM_CALL_STARTED":
            total = job.method_llm_calls + job.simulator_llm_calls
            if total == 1 or total % 10 == 0:
                self._emit_line_locked(
                    "LLM",
                    f"{self._job_label(job)} | method={job.method_llm_calls} "
                    f"simulator={job.simulator_llm_calls}",
                )
            return
        labels = {
            "USER_QUESTION_ASKED": "USER",
            "PIPELINE_RUN_STARTED": "PIPELINE",
            "CHECKLIST_STARTED": "CHECKLIST",
        }
        label = labels.get(event_type)
        if label is not None:
            self._emit_line_locked(
                label,
                f"{self._job_label(job)} | {_one_line(job.detail)}",
            )

    def _refresh_loop(self) -> None:
        interval = (
            self._refresh_interval_seconds
            if self._interactive
            else self._log_heartbeat_interval_seconds
        )
        while not self._stop_refresh.is_set():
            event_received = self._wake_refresh.wait(interval)
            self._wake_refresh.clear()
            if self._stop_refresh.is_set():
                break
            with self._lock:
                if self._interactive:
                    self._render_locked(force=True)
                elif not event_received:
                    self._emit_status_line_locked()

    def _emit_status_line_locked(self) -> None:
        counts = self._overall_counts()
        completed = counts["completed"]
        total = len(self._jobs)
        percent = completed / total * 100 if total else 100.0
        active = [
            f"{self._job_label(job)}:{_job_phase(job)} "
            f"({_job_duration(job)}, "
            f"LLM={job.method_llm_calls}/{job.simulator_llm_calls}, "
            f"active={job.active_method_llm}/{job.active_simulator_llm}, "
            f"Q={job.questions}, {_one_line(job.detail)})"
            for job in self._jobs.values()
            if job.state == "running"
        ]
        meter = _meter(completed, total, 24, "#", "-")
        message = (
            f"[{meter}] {percent:5.1f}%  {completed}/{total} | "
            f"PASS={counts['pass']} FAIL={counts['fail']} "
            f"GEN={counts['generated']} ABORT={counts['abort']} RUN={counts['running']} "
            f"QUEUE={counts['queued']} | ETA={self._eta_text(time.monotonic())}"
        )
        if active:
            message += " | active=" + ", ".join(active)
        self._emit_line_locked("STATUS", message)

    def _render_locked(self, *, force: bool) -> None:
        if not self._interactive or self._started_at is None:
            return
        now = time.monotonic()
        if not force and now - self._last_render_at < 0.1:
            return
        lines = self._dashboard_lines(now)
        frame = []
        if self._rendered_lines:
            frame.append(f"\x1b[{self._rendered_lines}F")
        line_count = max(self._rendered_lines, len(lines))
        for index in range(line_count):
            text = lines[index] if index < len(lines) else ""
            frame.append(f"\x1b[2K{text}\n")
        self._safe_write("".join(frame))
        self._safe_flush()
        self._rendered_lines = line_count
        self._last_render_at = now

    def _dashboard_lines(self, now: float) -> list[str]:
        terminal_width = shutil.get_terminal_size(fallback=(120, 30)).columns
        # Keep every rendered row narrower than the terminal so automatic
        # wrapping cannot invalidate cursor-based in-place refresh.
        width = max(20, terminal_width - 1)
        snapshot = self._panel_snapshot(now)
        if width < 48:
            return [_fit(line, width) for line in snapshot["plain"]]
        glyphs = _panel_glyphs(self._stream)
        return _boxed_panel(snapshot, glyphs, width)

    def _clear_dashboard_locked(self) -> None:
        if not self._rendered_lines:
            return
        self._safe_write(f"\x1b[{self._rendered_lines}F\x1b[J")
        self._safe_flush()
        self._rendered_lines = 0

    def _overall_counts(self) -> dict[str, int]:
        return _counts(list(self._jobs.values()))

    def _eta_text(self, now: float) -> str:
        counts = self._overall_counts()
        completed = counts["completed"]
        remaining = len(self._jobs) - completed
        if remaining <= 0:
            return "00:00"
        elapsed = self._elapsed_seconds(now)
        executed = completed - self._reused_count
        if executed <= 0 or elapsed <= 0:
            return "--:--"
        return "~" + _format_duration(elapsed / executed * remaining)

    def _elapsed_seconds(self, now: float) -> float:
        return max(0.0, now - self._started_at) if self._started_at is not None else 0.0

    def _job(self, method_name: str, case_id: str) -> JobProgress:
        return self._jobs[(method_name, case_id)]

    @staticmethod
    def _job_label(job: JobProgress) -> str:
        return f"{job.display_name}/{job.case_id}"

    def _emit_line_locked(self, label: str, message: str) -> None:
        timestamp = utc_now().strftime("%H:%M:%S")
        self._safe_write(f"[{timestamp}] [{label:<10}] {message}\n")
        self._safe_flush()

    def _panel_snapshot(self, now: float) -> dict:
        counts = self._overall_counts()
        total = len(self._jobs)
        completed = counts["completed"]
        percent = completed / total * 100 if total else 100.0
        if self._interrupted:
            state = "INTERRUPTED"
        elif self._finished:
            state = "FINISHED"
        else:
            state = "RUNNING"
        elapsed = _format_duration(self._elapsed_seconds(now))
        eta = self._eta_text(now)
        methods = []
        for method_name in self._method_order:
            method_jobs = [
                job for job in self._jobs.values() if job.method_name == method_name
            ]
            method_counts = _counts(method_jobs)
            display_name = method_jobs[0].display_name if method_jobs else method_name
            methods.append(
                {
                    "name": display_name,
                    "completed": method_counts["completed"],
                    "total": len(method_jobs),
                    "pass": method_counts["pass"],
                    "fail": method_counts["fail"],
                    "generated": method_counts["generated"],
                    "abort": method_counts["abort"],
                    "running": method_counts["running"],
                    "queued": method_counts["queued"],
                }
            )
        active = []
        for job in sorted(
            (job for job in self._jobs.values() if job.state == "running"),
            key=lambda item: item.started_at or now,
        ):
            active.append(
                {
                    "label": self._job_label(job),
                    "phase": _job_phase(job),
                    "duration": _job_duration(job, now),
                    "method_calls": job.method_llm_calls,
                    "simulator_calls": job.simulator_llm_calls,
                    "active_method": job.active_method_llm,
                    "active_simulator": job.active_simulator_llm,
                    "questions": job.questions,
                    "detail": _panel_text(job.detail),
                    "waiting": job.awaiting_user,
                    "busy": bool(job.active_method_llm or job.active_simulator_llm),
                }
            )
        return {
            "state": state,
            "title": f"TriPrep {self._experiment_id}",
            "status": f"{state} {elapsed}",
            "completed": completed,
            "total": total,
            "percent": percent,
            "eta": eta,
            "counts": counts,
            "reused": self._reused_count,
            "parallel": self._max_parallel_cases,
            "methods": methods,
            "active": active,
            "recent": list(self._recent_results),
            "plain": _plain_panel_lines(
                title=f"TriPrep {self._experiment_id}",
                status=f"{state} {elapsed}",
                completed=completed,
                total=total,
                percent=percent,
                eta=eta,
                counts=counts,
                reused=self._reused_count,
                parallel=self._max_parallel_cases,
                methods=methods,
                active=active,
                recent=list(self._recent_results),
            ),
        }

    def _safe_write(self, text: str) -> None:
        try:
            self._stream.write(text)
        except (OSError, ValueError, UnicodeError):
            self._interactive = False

    def _safe_flush(self) -> None:
        try:
            self._stream.flush()
        except (OSError, ValueError):
            self._interactive = False


def _supports_live_terminal(stream: TextIO) -> bool:
    try:
        is_tty = stream.isatty()
    except (AttributeError, OSError):
        return False
    if not is_tty:
        return False
    if os.name == "nt":
        # PowerShell hosts may export TERM=dumb even when the underlying
        # Windows console supports virtual-terminal cursor control.
        return _enable_windows_virtual_terminal(stream)
    return os.environ.get("TERM") != "dumb"


def _enable_windows_virtual_terminal(stream: TextIO) -> bool:
    """Enable ANSI cursor control for a Windows console when available."""

    try:
        import ctypes
        import msvcrt

        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = ctypes.c_ulong()
        kernel32 = ctypes.windll.kernel32
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        enable_virtual_terminal_processing = 0x0004
        return bool(
            kernel32.SetConsoleMode(
                handle,
                mode.value | enable_virtual_terminal_processing,
            )
        )
    except (AttributeError, OSError, ValueError):
        return False


def _counts(jobs: list[JobProgress]) -> dict[str, int]:
    result = {
        "pass": 0,
        "fail": 0,
        "abort": 0,
        "generated": 0,
        "running": 0,
        "queued": 0,
        "completed": 0,
    }
    for job in jobs:
        state = job.state if job.state in result else "queued"
        result[state] += 1
        if job.state in _TERMINAL_STATES:
            result["completed"] += 1
    return result


def _job_phase(job: JobProgress) -> str:
    if job.awaiting_user:
        if job.active_simulator_llm:
            return "WAITING USER (LLM)"
        return "WAITING USER"
    if job.stage == "method" and job.active_method_llm:
        return f"METHOD LLM x{job.active_method_llm}"
    return job.stage.upper()


def _job_duration(job: JobProgress, now: float | None = None) -> str:
    if job.case_elapsed_ms is not None:
        return f"E2E {_format_duration(job.case_elapsed_ms / 1000.0)}"
    if job.started_at is None:
        return "wall --:--"
    end = job.finished_at if job.finished_at is not None else now or time.monotonic()
    return _format_duration(max(0.0, end - job.started_at))


def _checks_detail(job: JobProgress) -> str | None:
    if job.checks_total is None or job.checks_passed is None:
        return None
    return f"checks {job.checks_passed}/{job.checks_total}"


def _failed_checks_detail(checks: list[dict]) -> str | None:
    failures = []
    for check in checks:
        if bool(check.get("passed")):
            continue
        failures.append(str(check.get("id") or "unknown"))
    if not failures:
        return None
    visible = failures[:3]
    if len(failures) > len(visible):
        visible.append(f"+{len(failures) - len(visible)} more")
    return "failed: " + ", ".join(visible)


def _parse_check_summary(text: str) -> tuple[int, int] | None:
    first = text.split(" ", 1)[0]
    parts = first.split("/", 1)
    if len(parts) != 2:
        return None
    try:
        passed, total = (int(value) for value in parts)
    except ValueError:
        return None
    return passed, total


def _llm_role(value: object) -> str:
    return "simulator" if value == "simulator" else "method"


def _duration_suffix(value: object) -> str:
    if not isinstance(value, (int, float)):
        return ""
    return f" in {value / 1000.0:.1f}s"


def _one_line(value: object) -> str:
    return " ".join(str(value).replace("\r", " ").replace("\n", " ").split())


def _panel_text(value: object, limit: int = 80) -> str:
    """One short panel phrase. Error pages and long bodies stay in the case log."""

    text = _one_line(value)
    lowered = text.lower()
    if "<html" in lowered or "<!doctype" in lowered or text.lstrip().startswith("<"):
        return "upstream error"
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3] + "..."


def _fit(text: str, width: int) -> str:
    if len(text) <= width:
        return text
    if width <= 3:
        return text[:width]
    return text[: width - 3] + "..."


def _format_duration(seconds: float) -> str:
    total = max(0, round(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


_PANEL_GLYPHS = {
    "tl": "+",
    "tr": "+",
    "bl": "+",
    "br": "+",
    "ml": "+",
    "mr": "+",
    "v": "|",
    "h": "-",
}


def _panel_glyphs(_stream: TextIO) -> dict[str, str]:
    return _PANEL_GLYPHS


def _meter(completed: int, total: int, slots: int, fill: str = "=", empty: str = "-") -> str:
    if slots <= 0:
        return ""
    if total <= 0:
        filled = slots
    else:
        filled = round(slots * completed / total)
        filled = min(slots, max(0, filled))
    return fill * filled + empty * (slots - filled)


def _colored_meter(completed: int, total: int, slots: int) -> str:
    plain = _meter(completed, total, slots)
    filled = plain.count("=")
    return f"\x1b[32m{'=' * filled}\x1b[90m{'-' * (slots - filled)}\x1b[0m"


def _paint(text: str, code: str) -> str:
    return f"\x1b[{code}m{text}\x1b[0m"


def _strip_ansi(text: str) -> str:
    pieces: list[str] = []
    index = 0
    while index < len(text):
        if text[index] == "\x1b" and index + 1 < len(text) and text[index + 1] == "[":
            index += 2
            while index < len(text) and text[index] != "m":
                index += 1
            index += 1
            continue
        pieces.append(text[index])
        index += 1
    return "".join(pieces)


def _visible_len(text: str) -> int:
    return len(_strip_ansi(text))


def _edge(glyphs: dict[str, str], width: int, left: str, right: str, left_label: str = "", right_label: str = "") -> str:
    inner = max(0, width - 2)
    rule = glyphs["h"]
    if inner == 0:
        return (left + right)[:width]
    if not left_label and not right_label:
        return left + rule * inner + right
    left_part = f" {left_label} " if left_label else ""
    right_part = f" {right_label} " if right_label else ""
    if len(left_part) + len(right_part) <= inner:
        gap = inner - len(left_part) - len(right_part)
        return left + left_part + rule * gap + right_part + right
    text = _fit(f"{left_label}  {right_label}".strip(), inner)
    return left + text + rule * (inner - len(text)) + right


def _panel_row(glyphs: dict[str, str], content: str, width: int) -> str:
    inner = max(0, width - 4)
    if "\n" in content or "\r" in content:
        content = _one_line(content)
    if _visible_len(content) > inner:
        content = _fit(_strip_ansi(content), inner)
    pad = inner - _visible_len(content)
    return f"{glyphs['v']} {content}{' ' * pad} {glyphs['v']}"


def _count_line(counts: dict[str, int], reused: int) -> str:
    def token(label: str, value: int, code: str | None = None) -> str:
        text = f"{label} {value}"
        return _paint(text, code) if code else text

    return "   ".join((
        token("PASS", counts["pass"], "32"),
        token("FAIL", counts["fail"]),
        token("GEN", counts["generated"], "33"),
        token("ABORT", counts["abort"], "31"),
        token("RUN", counts["running"], "36"),
        token("QUEUE", counts["queued"], "90"),
        token("REUSED", reused, "90"),
    ))


def _bar_line(completed: int, total: int, percent: float, eta: str, inner: int) -> str:
    meta = f"  {percent:5.1f}%   {completed}/{total}   ETA {eta}"
    slots = inner - len(meta) - 2
    if slots < 8:
        meta = f"  {percent:5.1f}%  {completed}/{total}"
        slots = max(0, inner - len(meta) - 2)
    meter = _colored_meter(completed, total, slots)
    return f"\x1b[36m[\x1b[0m{meter}\x1b[36m]\x1b[0m{meta}"


def _method_line(method: dict, inner: int) -> str:
    name = str(method["name"])[:18]
    slots = 12 if inner >= 72 else 8
    meter = _colored_meter(method["completed"], method["total"], slots)
    text = (
        f"{name:<18} [{meter}]  {method['completed']:>4}/{method['total']:<4}"
        f"  P {method['pass']:<3} F {method['fail']:<3}"
        f"  G {method['generated']:<3} A {method['abort']:<3}"
        f"  run {method['running']:<2} wait {method['queued']:<3}"
    )
    return text


def _active_line(job: dict) -> str:
    phase = f"{job['phase']:<18}"
    if job["waiting"]:
        phase = _paint(phase, "33")
    elif job["busy"]:
        phase = _paint(phase, "36")
    calls = f"LLM {job['method_calls']}/{job['simulator_calls']} ({job['active_method']}/{job['active_simulator']})"
    return (
        f"{job['label']:<22}  {phase}  {job['duration']:>8}  "
        f"{calls:<18}  Q {job['questions']:<3}  {job['detail']}"
    )


def _result_line(text: str) -> str:
    if text.startswith("PASS"):
        return _paint(text, "32")
    if text.startswith("ABORT"):
        return _paint(text, "31")
    return text


def _plain_panel_lines(
    *,
    title: str,
    status: str,
    completed: int,
    total: int,
    percent: float,
    eta: str,
    counts: dict[str, int],
    reused: int,
    parallel: int,
    methods: list[dict],
    active: list[dict],
    recent: list[str],
) -> list[str]:
    lines = [
        f"{title}  {status}",
        f"[{_meter(completed, total, 24)}] {percent:5.1f}%  {completed}/{total}  ETA {eta}",
        _strip_ansi(_count_line(counts, reused)),
        f"parallel {parallel}",
        "METHODS",
    ]
    for method in methods:
        lines.append(_strip_ansi(_method_line(method, 80)))
    lines.append("RUNNING")
    if not active:
        lines.append("idle")
    for job in active:
        lines.append(_strip_ansi(_active_line(job)))
    lines.append("LATEST")
    lines.extend(recent[-_LATEST_ROWS:] or ["no finished cases"])
    return lines


def _boxed_panel(snapshot: dict, glyphs: dict[str, str], width: int) -> list[str]:
    state_color = {"RUNNING": "33", "FINISHED": "32", "INTERRUPTED": "31"}.get(snapshot["state"], "37")
    lines = [
        _paint(
            _edge(glyphs, width, glyphs["tl"], glyphs["tr"], snapshot["title"], snapshot["status"]),
            state_color,
        ),
        _panel_row(
            glyphs,
            _bar_line(snapshot["completed"], snapshot["total"], snapshot["percent"], snapshot["eta"], width - 4),
            width,
        ),
        _panel_row(glyphs, _count_line(snapshot["counts"], snapshot["reused"]), width),
        _panel_row(glyphs, f"parallel {snapshot['parallel']}", width),
        _paint(_edge(glyphs, width, glyphs["ml"], glyphs["mr"], "METHODS"), "90"),
    ]
    for method in snapshot["methods"]:
        lines.append(_panel_row(glyphs, _method_line(method, width - 4), width))
    lines.append(_paint(_edge(glyphs, width, glyphs["ml"], glyphs["mr"], "RUNNING"), "90"))
    if not snapshot["active"]:
        lines.append(_panel_row(glyphs, "idle", width))
    for job in snapshot["active"]:
        lines.append(_panel_row(glyphs, _active_line(job), width))
    lines.append(_paint(_edge(glyphs, width, glyphs["ml"], glyphs["mr"], "LATEST"), "90"))
    recent = snapshot["recent"][-_LATEST_ROWS:]
    slots = recent + [""] * (_LATEST_ROWS - len(recent))
    if not recent:
        slots[0] = "no finished cases"
    inner = max(0, width - 4)
    for text in slots:
        shown = _fit(text, inner) if text else ""
        lines.append(_panel_row(glyphs, _result_line(shown) if shown else "", width))
    lines.append(_edge(glyphs, width, glyphs["bl"], glyphs["br"]))
    return lines
