"""Durable batch selections with one self-contained record per method and case."""

from __future__ import annotations

import json
import math
import os
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from config import ConfigError
from runtime.clock import utc_timestamp


def resolved_path(path: Path) -> Path:
    """Resolve links and normalize equivalent Windows extended paths."""
    resolved = path.resolve()
    if os.name == "nt":
        text = str(resolved)
        if text.startswith("\\\\?\\UNC\\"):
            return Path("\\\\" + text[8:])
        if text.startswith("\\\\?\\") and len(text) > 5 and text[5] == ":":
            return Path(text[4:])
    return resolved


def atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def write_json(path: Path, value: dict) -> None:
    atomic_write(path, (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8"))


def _ensure_writable(path: str | Path) -> None:
    mode = os.stat(path).st_mode
    add = stat.S_IWUSR | (stat.S_IRUSR | stat.S_IXUSR if stat.S_ISDIR(mode) else 0)
    os.chmod(path, mode | add)


def _make_writable(function, path, exc):
    if not isinstance(exc, PermissionError):
        raise exc
    parent = os.path.dirname(path)
    if parent and os.path.exists(parent) and not os.path.islink(parent):
        _ensure_writable(parent)
    if os.path.exists(path) and not os.path.islink(path):
        _ensure_writable(path)
    function(path)


def _make_writable_legacy(function, path, excinfo):
    _make_writable(function, path, excinfo[1])


def remove_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        if path.parent.exists() and not path.parent.is_symlink():
            _ensure_writable(path.parent)
        if path.exists() and not path.is_symlink():
            _ensure_writable(path)
        path.unlink()


def remove_tree(path: Path) -> None:
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_make_writable)
    else:
        shutil.rmtree(path, onerror=_make_writable_legacy)


@contextmanager
def batch_lock(directory: Path):
    """An OS lock survives the lock file and releases on process exit."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ConfigError(f"batch is already running: {directory.name}") from exc
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _number(value) -> bool:
    try:
        return type(value) in {int, float} and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _valid_result(value, method: str, case_id: str) -> bool:
    if not isinstance(value, dict):
        return False
    if (value.get("method"), value.get("case_id")) != (method, case_id):
        return False
    if "attempt" in value or "evaluation_attempt" in value:
        return False
    if not isinstance(value.get("status"), str) or value["status"] not in {"pass", "fail", "abort"}:
        return False
    if not {"failure_reason", "checks", "metrics", "stats", "events_file", "llm_file"}.issubset(value):
        return False
    if value["failure_reason"] is not None and not isinstance(value["failure_reason"], str):
        return False
    if not isinstance(value["checks"], list) or any(
        not isinstance(c, dict) or not isinstance(c.get("id"), str)
        or type(c.get("passed")) is not bool or "detail" not in c
        or (c["detail"] is not None and not isinstance(c["detail"], str))
        for c in value["checks"]
    ):
        return False
    if any(not isinstance(value[k], str) for k in ("events_file", "llm_file")):
        return False
    if value["status"] != "abort":
        metrics = value["metrics"]
        stats = value["stats"]
        if not isinstance(metrics, dict) or any(not _number(metrics.get(k)) for k in ("end_to_end_ms", "user_waiting_ms")):
            return False
        if {'user_waiting_interval_count', 'average_user_waiting_ms'} & metrics.keys():
            count = metrics.get('user_waiting_interval_count')
            if type(count) is not int or count < 1 or not _number(metrics.get('average_user_waiting_ms')):
                return False
        if not isinstance(stats, dict) or not _number(stats.get("questions")):
            return False
        for key in ("llm_calls", "llm_duration_ms"):
            if not isinstance(stats.get(key), dict) or any(not _number(v) for v in stats[key].values()):
                return False
        if any(v is not None and not _number(v) for k, v in stats.items()
               if k not in {"llm_calls", "llm_duration_ms"}):
            return False
    return True


def _read_result(path: Path, method: str, case_id: str):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if _valid_result(value, method, case_id) else None


def _valid_generation(value, method: str, case_id: str) -> bool:
    if not isinstance(value, dict) or value.get("status") not in ("generated", "fail", "abort"):
        return False
    common = dict(value, status="pass" if value["status"] == "generated" else value["status"])
    if not _valid_result(common, method, case_id):
        return False
    if value["status"] in {"abort", "fail"}:
        return True
    try:
        pipeline = Path(value["pipeline_path"])
        inputs = Path(value["input_dir"])
        return (pipeline.is_absolute() and inputs.is_absolute() and inputs.is_dir()
                and pipeline.is_file())
    except (KeyError, TypeError, OSError, ValueError):
        return False


class Batch:
    def __init__(self, directory: Path):
        self.directory = resolved_path(directory)
        self.jobs: list[tuple[str, str]] = []

    def prepare(self, config_path: Path, jobs: list[tuple[str, str]]) -> None:
        if any(not isinstance(m, str) or not m.isidentifier()
               or not isinstance(c, str) or len(c) != 4
               or not c.isascii() or not c.isdigit() for m, c in jobs):
            raise ConfigError("invalid method/case job identifier (case IDs must be 4 digits)")
        manifest_path = self.directory / "batch.json"
        manifest = {"version": 2}
        if manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                self.jobs = [(job["method"], job["case_id"]) for job in manifest["jobs"]]
                if (manifest["version"] != 2 or len(set(self.jobs)) != len(self.jobs)
                        or any(not isinstance(m, str) or not m.isidentifier()
                               or not isinstance(c, str) or len(c) != 4
                               or not c.isascii() or not c.isdigit() for m, c in self.jobs)):
                    raise ValueError("invalid batch manifest")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise ConfigError("invalid batch.json; resolve the existing batch before continuing") from exc
        configs = self.directory / "configs"
        sources = [config_path] + [config_path.parent / f"{m}.toml" for m in dict.fromkeys(m for m, _ in self.jobs + jobs)]
        # The batch name is the identity. Keep a copy of configs seen for the
        # first time, and do not reject a later run whose settings differ.
        missing = []
        for source in sources:
            saved = configs / source.name
            if not saved.exists():
                missing.append((saved, source.read_bytes()))
        for path, content in missing:
            atomic_write(path, content)
        self.jobs = list(dict.fromkeys(self.jobs + jobs))
        manifest["jobs"] = [{"method": m, "case_id": c} for m, c in self.jobs]
        write_json(manifest_path, manifest)

    def record_execution(self, stage: str, max_parallel_cases: int, jobs: list[tuple[str, str]],
                         *, method_parallelism: dict[str, int] | None = None) -> None:
        path = self.directory / "batch.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest.setdefault("executions", []).append({
            "started_at": utc_timestamp(), "stage": stage,
            "max_parallel_cases": max_parallel_cases,
            "jobs": [{"method": method, "case_id": case_id} for method, case_id in jobs],
        })
        if method_parallelism:
            manifest["executions"][-1]["method_parallelism"] = dict(method_parallelism)
        write_json(path, manifest)

    def case_directory(self, method: str, case_id: str) -> Path:
        if (not isinstance(method, str) or not method.isidentifier()
                or not isinstance(case_id, str) or len(case_id) != 4
                or not case_id.isascii() or not case_id.isdigit()):
            raise ValueError("invalid method/case")
        directory = self.directory / method / case_id
        if not resolved_path(directory).is_relative_to(self.directory):
            raise ConfigError("case directory escapes batch")
        return directory

    def check_paths(self, value: dict, directory: Path) -> None:
        """Reject references outside this case, including symlink escapes."""
        expected = self.case_directory(value["method"], value["case_id"])
        if directory != expected:
            raise ConfigError("record directory does not match method/case")
        for key in ("events_file", "llm_file", "pipeline_path", "input_dir",
                    "evaluation_events_file", "evaluation_input_dir", "output_dir"):
            raw = value.get(key)
            if raw is None:
                continue
            if not isinstance(raw, str) or not raw:
                raise ConfigError(f"invalid result path: {key}")
            path = Path(raw)
            if not path.is_absolute() or not resolved_path(path).is_relative_to(resolved_path(expected)):
                raise ConfigError(f"{key} must be inside {expected}; cross-case/batch references are forbidden")

    def latest(self, method: str, case_id: str):
        directory = self.case_directory(method, case_id)
        value = _read_result(directory / "result.json", method, case_id)
        if value is not None:
            self.check_paths(value, directory)
            if value["status"] != "abort":
                generation = self.generation(method, case_id)
                if generation is None or generation["status"] == "abort":
                    return None
        return value

    def generation(self, method: str, case_id: str):
        directory = self.case_directory(method, case_id)
        try:
            value = json.loads((directory / "generation.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(value, dict) and (value.get("method"), value.get("case_id")) == (method, case_id):
            self.check_paths(value, directory)
        if not _valid_generation(value, method, case_id):
            return None
        value.pop("pipeline_content", None)
        value.pop("artifacts", None)
        return value

    def save_generation(self, generation: dict, directory: Path) -> dict:
        self.check_paths(generation, directory)
        if not _valid_generation(generation, generation["method"], generation["case_id"]):
            raise ValueError("cannot save an incomplete generation record")
        value = {k: v for k, v in generation.items()
                 if k not in {"pipeline_content", "artifacts", "generation_content"}}
        write_json(directory / "generation.json", value)
        return value

    def reset_evaluation(self, directory: Path) -> Path:
        if directory != self.case_directory(directory.parent.name, directory.name):
            raise ValueError("invalid evaluation directory")
        # Invalidate the old result before touching its logs or output.
        remove_file(directory / "result.json")
        evaluation = directory / "evaluation"
        if not resolved_path(evaluation).is_relative_to(resolved_path(directory)):
            raise ConfigError("evaluation directory escapes case")
        if evaluation.exists():
            remove_tree(evaluation)
        evaluation.mkdir(parents=True)
        return evaluation

    def reset_generation(self, method: str, case_id: str) -> Path:
        directory = self.case_directory(method, case_id)
        # Remove completion markers first so interruption cannot reuse stale work.
        for name in ("result.json", "generation.json"):
            remove_file(directory / name)
        if directory.exists():
            remove_tree(directory)
        directory.mkdir(parents=True)
        return directory

    def save_result(self, result: dict, directory: Path) -> dict:
        self.check_paths(result, directory)
        if not _valid_result(result, result["method"], result["case_id"]):
            raise ValueError("cannot save an incomplete case result")
        value = {k: v for k, v in result.items()
                 if k not in {"pipeline_content", "artifacts", "generation_content"}}
        generation = self.generation(value["method"], value["case_id"])
        if value["status"] != "abort":
            if generation is None or generation["status"] == "abort":
                raise ValueError("cannot save a completed result without a valid generation")
        write_json(directory / "result.json", value)
        return value

    def results(self) -> list[dict]:
        results = []
        for method, case_id in self.jobs:
            result = self.latest(method, case_id)
            if result is None:
                generation = self.generation(method, case_id)
                if generation is not None:
                    if generation["status"] == "generated":
                        generation = dict(generation, status="awaiting_evaluation",
                                          failure_reason="EVALUATION_NOT_COMPLETED")
                    results.append(generation)
                    continue
                directory = self.case_directory(method, case_id)
                result = dict(method=method, case_id=case_id, status="pending",
                              failure_reason="INTERRUPTED_OR_INVALID_RESULT" if directory.exists() else "NOT_RUN",
                              checks=[], metrics=None, stats=None,
                              events_file=str(directory / "events.jsonl"), llm_file=str(directory / "llm.jsonl"))
            results.append(result)
        return results
