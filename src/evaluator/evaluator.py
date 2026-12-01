"""Checklist-driven correctness evaluation.

Correctness requires successful pipeline execution, target-schema compliance,
and satisfaction of every requirement in the case checklist. The evaluator
loads ``task.json``, source CSVs, and output CSVs, then runs the case checklist
in list order without reading the agent workspace.
"""

from __future__ import annotations

import csv
import importlib.util
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

from evaluator.numeric import numeric_output_syntax_valid, parse_plain_number
from runtime.events import EventLogger
from runtime.pipeline_runner import PipelineRunResult


def parse_value(text: str, col_type: str) -> bool:
    """Whether a non-empty cell parses as the declared schema type."""
    if col_type == "string":
        return True
    if col_type == "number":
        try:
            parse_plain_number(text)
        except (TypeError, ValueError):
            return False
        return True
    return False


class Table:
    """A CSV table of string cells with lazy row loading and chunked streaming."""

    def __init__(
        self,
        columns: list[str],
        rows: list[dict[str, str]] | None = None,
        *,
        path: str | Path | None = None,
    ) -> None:
        self.columns: list[str] = list(columns)
        self._rows: list[dict[str, str]] | None = (
            list(rows) if rows is not None else None
        )
        self._path: Path | None = Path(path) if path is not None else None

    @property
    def rows(self) -> list[dict[str, str]]:
        """Return all rows as string dicts, loading from disk on first access."""
        if self._rows is None:
            if self._path is None:
                self._rows = []
            else:
                self._rows = _read_csv_rows(self._path)
        return self._rows

    @rows.setter
    def rows(self, value: list[dict[str, str]]) -> None:
        self._rows = value
        self._path = None

    def iter_chunks(
        self,
        *,
        usecols: list[str] | tuple[str, ...] | None = None,
        dtype: object = str,
        chunksize: int = 1_000_000,
    ) -> Iterator[object]:
        """Stream this table in bounded pandas DataFrame chunks.

        Empty CSV cells stay empty strings to match the materialized row format.
        """
        import pandas as pd

        if self._path is not None:
            path = self._path

            def _from_disk() -> Iterator[object]:
                with pd.read_csv(
                    path,
                    usecols=usecols,
                    dtype=dtype,
                    keep_default_na=False,
                    na_filter=False,
                    chunksize=chunksize,
                ) as reader:
                    yield from reader

            return _from_disk()

        def _from_memory() -> Iterator[object]:
            selected = list(usecols) if usecols is not None else list(self.columns)
            data = self._rows or []
            for start in range(0, len(data), chunksize):
                batch = data[start : start + chunksize]
                frame = pd.DataFrame(
                    ({col: row.get(col, "") for col in selected} for row in batch),
                    columns=selected,
                )
                if isinstance(dtype, dict):
                    frame = frame.astype(
                        {col: dt for col, dt in dtype.items() if col in frame.columns}
                    )
                elif dtype is not None:
                    frame = frame.astype(dtype)
                yield frame

        return _from_memory()

    def __repr__(self) -> str:
        if self._rows is not None:
            return f"Table(columns={self.columns!r}, rows=<{len(self._rows)} loaded>)"
        return f"Table(columns={self.columns!r}, path={str(self._path)!r})"


def _read_csv_rows(path: Path) -> list[dict[str, str]]:
    """Read every row of a CSV file as string dicts; missing cells become ''."""
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        columns = list(reader.fieldnames or [])
        rows: list[dict[str, str]] = []
        for raw in reader:
            if None in raw:
                raise ValueError(
                    f"{path}: CSV row {reader.line_num} has more fields than its header"
                )
            rows.append({column: raw[column] or "" for column in columns})
    return rows


def open_csv(path: str | Path) -> Table:
    """Open a CSV lazily: read only the header now and load rows on demand."""
    csv_path = Path(path)
    with open(csv_path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        columns = list(next(reader, []))
    return Table(columns=columns, path=csv_path)


def load_csv(path: str | Path) -> Table:
    """Load a CSV keeping every cell as a string; missing cells become ''."""
    csv_path = Path(path)
    with open(csv_path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        columns = list(reader.fieldnames or [])
        rows: list[dict[str, str]] = []
        for raw in reader:
            if None in raw:
                raise ValueError(
                    f"{csv_path}: CSV row {reader.line_num} has more fields than its header"
                )
            rows.append({column: raw[column] or "" for column in columns})
    return Table(columns=columns, rows=rows, path=csv_path)


@dataclass
class EvaluationContext:
    """Everything a checklist item may inspect."""

    task: dict
    sources: dict[str, Table]
    outputs: dict[str, Table]


@dataclass
class CheckResult:
    check_id: str
    passed: bool
    detail: str | None


@dataclass
class EvaluationResult:
    status: str
    failure_reason: str | None
    checks: list[CheckResult] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.status == "pass"


def _load_checklist(case_dir: Path) -> list[tuple[str, str, Callable]]:
    path = case_dir / "checklist.py"
    spec = importlib.util.spec_from_file_location(f"checklist_{case_dir.name}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load checklist: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    checklist = getattr(module, "CHECKLIST", None)
    if not isinstance(checklist, list) or not checklist:
        raise ImportError(
            f"checklist.py must define a non-empty CHECKLIST list: {path}"
        )
    seen_ids: set[str] = set()
    for index, item in enumerate(checklist):
        if not isinstance(item, tuple) or len(item) != 3:
            raise ImportError(f"CHECKLIST item {index} must be a 3-tuple: {path}")
        check_id, description, fn = item
        if not isinstance(check_id, str) or not check_id:
            raise ImportError(f"CHECKLIST item {index} has an invalid id: {path}")
        if check_id in seen_ids:
            raise ImportError(f"CHECKLIST contains duplicate id {check_id!r}: {path}")
        if not isinstance(description, str) or not description:
            raise ImportError(
                f"CHECKLIST item {check_id!r} has an invalid description: {path}"
            )
        if not callable(fn):
            raise ImportError(f"CHECKLIST item {check_id!r} is not callable: {path}")
        seen_ids.add(check_id)
    return checklist


def _validate_output_csvs(
    task: dict, output_dir: Path
) -> tuple[str | None, str | None]:
    """Stream each present output CSV to validate row width and numeric syntax.

    Returns ``(load_error, numeric_error)``. Sources and nonnumeric columns are
    untouched; missing tables or columns remain schema-check responsibilities.
    """
    for target in task["target_schemas"]:
        numeric_columns = [
            c["name"] for c in target["columns"] if c["type"] == "number"
        ]
        path = output_dir / f"{target['target_id']}.csv"
        if not path.is_file():
            continue
        try:
            with path.open(encoding="utf-8-sig", newline="") as stream:
                reader = csv.DictReader(stream)
                present = [
                    c for c in numeric_columns if c in (reader.fieldnames or [])
                ]
                for row_index, row in enumerate(reader):
                    if None in row:
                        return (
                            f"OUTPUT_LOAD_FAILED: ValueError: {path}: CSV row "
                            f"{reader.line_num} has more fields than its header",
                            None,
                        )
                    for column in present:
                        value = row[column] or ""
                        if not numeric_output_syntax_valid(value):
                            return (
                                None,
                                f"{target['target_id']} row {row_index}, {column}: "
                                f"invalid numeric syntax {value!r}",
                            )
        except (OSError, UnicodeError, csv.Error) as exc:
            return (
                f"OUTPUT_LOAD_FAILED: {type(exc).__name__}: {exc}",
                None,
            )
    return None, None


def evaluate(
    pipeline_result: PipelineRunResult,
    case_dir: str | Path,
    event_logger: EventLogger | None = None,
) -> EvaluationResult:
    """Run the full checklist against the outputs of an executed pipeline."""
    if not pipeline_result.ok:
        return EvaluationResult(status="fail", failure_reason="EXECUTION_FAILED")

    case_dir = Path(case_dir)
    output_dir = Path(pipeline_result.output_dir)

    try:
        task = json.loads((case_dir / "task.json").read_text(encoding="utf-8"))
        checklist = _load_checklist(case_dir)
    except Exception as exc:
        reason = f"EVALUATOR_SETUP_ERROR: {type(exc).__name__}: {exc}"
        if event_logger is not None:
            event_logger.log("CHECKLIST_ABORT", {"reason": reason})
        return EvaluationResult(
            status="abort",
            failure_reason=reason,
        )

    if event_logger is not None:
        event_logger.log("CHECKLIST_STARTED", {"total_checks": len(checklist)})

    load_error, numeric_error = _validate_output_csvs(task, output_dir)
    if load_error is not None:
        if event_logger is not None:
            event_logger.log(
                "CHECKLIST_FINISHED",
                {
                    "passed": False,
                    "summary": f"0/{len(checklist)} passed",
                    "failures": [
                        {"check_id": "output_loading", "reason": load_error}
                    ],
                },
            )
        return EvaluationResult(status="fail", failure_reason=load_error)

    if numeric_error is not None:
        failed = CheckResult("numeric_output_syntax", False, numeric_error)
        if event_logger is not None:
            event_logger.log(
                "CHECKLIST_FINISHED",
                {
                    "passed": False,
                    "summary": "Numeric output syntax failed",
                    "failures": [{"check_id": failed.check_id, "reason": numeric_error}],
                },
            )
        return EvaluationResult("fail", "CHECKLIST_FAILED", [failed])

    try:
        sources = {
            st["table_id"]: open_csv(case_dir / st["filename"])
            for st in task["source_tables"]
        }
    except Exception as exc:
        reason = f"EVALUATOR_SETUP_ERROR: {type(exc).__name__}: {exc}"
        if event_logger is not None:
            event_logger.log("CHECKLIST_ABORT", {"reason": reason})
        return EvaluationResult(status="abort", failure_reason=reason)

    try:
        outputs: dict[str, Table] = {}
        for ts in task["target_schemas"]:
            csv_path = output_dir / f"{ts['target_id']}.csv"
            if csv_path.is_file():
                outputs[ts["target_id"]] = open_csv(csv_path)
    except Exception as exc:
        reason = f"OUTPUT_LOAD_FAILED: {type(exc).__name__}: {exc}"
        if event_logger is not None:
            event_logger.log(
                "CHECKLIST_FINISHED",
                {
                    "passed": False,
                    "summary": f"0/{len(checklist)} passed",
                    "failures": [
                        {"check_id": "output_loading", "reason": reason}
                    ],
                },
            )
        return EvaluationResult(status="fail", failure_reason=reason)

    ctx = EvaluationContext(task=task, sources=sources, outputs=outputs)
    checks: list[CheckResult] = []
    for check_id, _, fn in checklist:
        try:
            result = fn(ctx)
            if not isinstance(result, tuple) or len(result) != 2:
                raise TypeError("check must return a (passed, detail) tuple")
            passed, detail = result
            if type(passed) is not bool:
                raise TypeError("check passed value must be bool")
            if detail is not None and not isinstance(detail, str):
                raise TypeError("check detail must be a string or None")
        except Exception as exc:
            detail = f"EXCEPTION: {type(exc).__name__}: {exc}"
            if any(not check.passed for check in checks):
                checks.append(
                    CheckResult(check_id=check_id, passed=False, detail=detail)
                )
                if event_logger is not None:
                    event_logger.log(
                        "CHECKLIST_FINISHED",
                        {
                            "passed": False,
                            "summary": (
                                f"{sum(check.passed for check in checks)}/"
                                f"{len(checks)} completed checks passed"
                            ),
                            "failures": [
                                {
                                    "check_id": check.check_id,
                                    "reason": check.detail
                                    or "check failed without detail",
                                }
                                for check in checks
                                if not check.passed
                            ],
                        },
                    )
                return EvaluationResult(
                    status="fail",
                    failure_reason="CHECKLIST_FAILED",
                    checks=checks,
                )
            reason = f"CHECKLIST_ERROR [{check_id}]: {detail}"
            if event_logger is not None:
                event_logger.log(
                    "CHECKLIST_ABORT",
                    {
                        "completed_checks": len(checks),
                        "total_checks": len(checklist),
                        "check_id": check_id,
                        "reason": reason,
                    },
                )
            return EvaluationResult(
                status="abort",
                failure_reason=reason,
                checks=checks,
            )
        check = CheckResult(
            check_id=check_id,
            passed=passed,
            detail=detail or None,
        )
        checks.append(check)

    all_passed = all(c.passed for c in checks)
    if event_logger is not None:
        passed_count = sum(check.passed for check in checks)
        event_logger.log(
            "CHECKLIST_FINISHED",
            {
                "passed": all_passed,
                "summary": f"{passed_count}/{len(checks)} passed",
                "failures": [
                    {
                        "check_id": check.check_id,
                        "reason": check.detail or "check failed without detail",
                    }
                    for check in checks
                    if not check.passed
                ],
            },
        )
    return EvaluationResult(
        status="pass" if all_passed else "fail",
        failure_reason=None if all_passed else "CHECKLIST_FAILED",
        checks=checks,
    )
