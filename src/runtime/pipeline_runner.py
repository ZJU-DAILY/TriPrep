"""Execute submitted Python pipelines."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class PipelineRunResult:
    ok: bool
    stderr: str
    duration_ms: int
    error: str | None
    output_dir: str
    output_files: list[str]


def _reset_output_dir(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()
    path.mkdir(parents=True)


def _terminate_process_group(process: subprocess.Popen[str]) -> str:
    if os.name == "nt":
        if process.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5.0,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                process.kill()
        _, stderr = process.communicate()
        return stderr or ""

    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        _, stderr = process.communicate(timeout=1.0)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        _, stderr = process.communicate()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return stderr or ""


def run_pipeline(
    pipeline_path: str | Path,
    input_dir: str | Path,
    output_dir: str | Path,
    timeout_ms: int,
) -> PipelineRunResult:
    """Run one pipeline against a freshly cleared output directory."""

    pipeline_path = Path(pipeline_path)
    input_dir = Path(input_dir)
    output_dir = Path(output_dir)
    _reset_output_dir(output_dir)

    started = time.monotonic()
    process_options: dict[str, object] = {}
    if os.name == "nt":
        process_options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        process_options["start_new_session"] = True
    process = subprocess.Popen(
        [sys.executable, "-X", "utf8", str(pipeline_path), str(input_dir), str(output_dir)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **process_options,
    )
    try:
        _, stderr = process.communicate(timeout=timeout_ms / 1000.0)
    except subprocess.TimeoutExpired as exc:
        prior = exc.stderr
        if isinstance(prior, bytes):
            prior = prior.decode("utf-8", errors="replace")
        elif not isinstance(prior, str):
            prior = ""
        after = _terminate_process_group(process)
        stderr = prior + after
        duration_ms = round((time.monotonic() - started) * 1000)
        return PipelineRunResult(
            ok=False,
            stderr=stderr,
            duration_ms=duration_ms,
            error="TIMEOUT",
            output_dir=str(output_dir),
            output_files=sorted(path.name for path in output_dir.glob("*.csv")),
        )
    except BaseException:
        _terminate_process_group(process)
        raise

    duration_ms = round((time.monotonic() - started) * 1000)
    output_files = sorted(path.name for path in output_dir.glob("*.csv"))
    error = f"EXIT_{process.returncode}" if process.returncode != 0 else None

    return PipelineRunResult(
        ok=error is None,
        stderr=stderr or "",
        duration_ms=duration_ms,
        error=error,
        output_dir=str(output_dir),
        output_files=output_files,
    )
