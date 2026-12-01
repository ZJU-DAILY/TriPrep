"""Immutable code artifacts and the standalone table I/O boundary."""

from __future__ import annotations

import ast
from pathlib import Path
from method.triprep.task_data import execution_task


# Embedded verbatim into the submitted pipeline: no repository import is needed.
ADAPTER = '''
import math
import numbers
import re
from decimal import Decimal
from pathlib import Path
import pandas as pd

def read_sources(input_dir, task):
    return {s['table_id']: pd.read_csv(Path(input_dir) / s['filename'],
            dtype=str, keep_default_na=False, na_filter=False, skip_blank_lines=False)
            for s in task['source_tables']}

def collect_outputs(outputs, task, *, partial=False):
    schemas = {t['target_id']: t['columns'] for t in task['target_schemas']}
    if not isinstance(outputs, dict) or not set(outputs) <= set(schemas) or (not partial and set(outputs) != set(schemas)):
        raise ValueError('Output target IDs do not match target schemas')
    collected = {}
    for tid, frame in outputs.items():
        if not isinstance(frame, pd.DataFrame):
            raise TypeError('transform must return pandas DataFrame values')
        columns = schemas[tid]
        names = {c['name'] for c in columns}
        if (not frame.columns.is_unique or not set(frame.columns) <= names or
                (not partial and set(frame.columns) != names)):
            raise ValueError(f'{tid}: output columns differ from declared schema: {frame.columns}')
        for col in columns:
            if col['type'] not in ('number', 'string'):
                raise ValueError(f'Unsupported target type: {col["type"]}')
            if col['name'] not in frame.columns:
                continue
            for row, value in enumerate(frame[col['name']]):
                if pd.api.types.is_scalar(value) and pd.isna(value):
                    continue
                if col['type'] == 'string':
                    valid = isinstance(value, str)
                else:
                    valid = (not isinstance(value, bool) and type(value).__name__ != 'bool_' and
                             isinstance(value, (numbers.Real, Decimal)))
                    if valid:
                        valid = (True if isinstance(value, numbers.Integral) else
                                 value.is_finite() if isinstance(value, Decimal) else math.isfinite(value))
                    if valid and re.fullmatch(
                            '[+-]?(?:[0-9]+(?:[.][0-9]*)?|[.][0-9]+)(?:[eE][+-]?[0-9]+)?', str(value)) is None:
                        raise ValueError(f'{tid}.{col["name"]} row {row}: numeric output serializes as '
                                         f'{str(value)!r}; CSV requires decimal or scientific numeric text. '
                                         'Choose an explicit numeric representation in transform; '
                                         'the adapter does not convert values or choose rounding.')
                if not valid:
                    raise ValueError(f'{tid}.{col["name"]} row {row}: expected {col["type"]} or null, '
                                     f'received {type(value).__name__} {repr(value)[:120]}; '
                                     'output values are not coerced')
        collected[tid] = frame[[c['name'] for c in columns if c['name'] in frame.columns]]
    return collected

def write_outputs(outputs, output_dir):
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    for tid, frame in outputs.items():
        frame.to_csv(directory / (tid + '.csv'), index=False)
'''


def require_function(code: str, name: str, parameters: tuple[str, ...], *, location=None) -> str:
    if not isinstance(code, str) or not code.strip():
        raise ValueError("code must be non-empty Python source")
    label = location or name
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        lines = code.splitlines()
        line = exc.lineno or 1
        start, end = max(1, line - 2), min(len(lines), line + 2)
        excerpt = '\n'.join(f'{n}: {lines[n-1]}' +
            ('\n' + ' ' * (len(str(n)) + 2 + max(0, (exc.offset or 1)-1)) + '^' if n == line else '')
            for n in range(start, end + 1))
        raise ValueError(f'{label}: {type(exc).__name__}: {exc.msg}; line {line}, column {exc.offset}.\n'
                         f'{excerpt}\nRepair this code field; no code was installed.') from exc
    functions = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name]
    if len(functions) != 1 or isinstance(functions[0], ast.AsyncFunctionDef):
        raise ValueError(f"define exactly one synchronous {name}{parameters}")
    args = functions[0].args
    if (tuple(a.arg for a in args.posonlyargs + args.args) != parameters or
            args.vararg or args.kwarg or args.kwonlyargs or args.defaults):
        raise ValueError(f"expected signature {name}{parameters}")
    return code.strip() + "\n"


def _split_future_imports(code: str) -> tuple[str, str]:
    """Hoist leading ``from __future__ import`` lines above prepended runtime code."""
    tree = ast.parse(code)
    lines = code.splitlines(keepends=True)
    future_ranges: list[tuple[int, int]] = []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            future_ranges.append((node.lineno, node.end_lineno or node.lineno))
        elif (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            continue
        else:
            break
    if not future_ranges:
        return "", code
    future_set = {ln for start, end in future_ranges for ln in range(start, end + 1)}
    future_lines = [line for idx, line in enumerate(lines, 1) if idx in future_set]
    body_lines = [line for idx, line in enumerate(lines, 1) if idx not in future_set]
    return "".join(future_lines), "".join(body_lines)


def write_pipeline(path: Path, code: str, task: dict) -> None:
    code = require_function(code, "transform", ("sources",))
    future_imports, body = _split_future_imports(code)
    task = execution_task(task)
    text = (
        '"""Generated TriPrep data preparation pipeline."""\n'
        + future_imports
        + ADAPTER
        + "\n"
        + body
        + "\nif __name__ == '__main__':\n"
        + "    import sys\n"
        + f"    task = {task!r}\n"
        + "    outputs = collect_outputs(transform(read_sources(sys.argv[1], task)), task)\n"
        + "    write_outputs(outputs, sys.argv[2])\n"
    )
    compile(text, str(path), "exec")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def write_code(path: Path, code: str, function: str, parameters: tuple[str, ...], *, location=None):
    code = require_function(code, function, parameters, location=location)
    future_imports, body = _split_future_imports(code)
    text = future_imports + "import pandas as pd\n" + body
    compile(text, str(path), "exec")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_code_parts(code: str):
    """Keep one authored module while comparing construction and observation separately."""
    require_function(code, "build_cases", ("profile_view",), location="test.code")
    require_function(code, "observe", ("sources", "outputs"), location="test.code")
    tree = ast.parse(code)
    lines = code.splitlines(keepends=True)

    def without(name):
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
        start = min([node.lineno] + [d.lineno for d in node.decorator_list]) - 1
        projected = "".join(lines[:start] + lines[node.end_lineno:])
        other = ast.parse(projected)
        dynamic_names = {name, "globals", "locals", "eval", "exec", "getattr", "__import__"}
        if any(
            (isinstance(n, ast.Name) and n.id in dynamic_names)
            or (isinstance(n, ast.Attribute) and n.attr == "__globals__")
            for n in ast.walk(other)
        ):
            return code
        return projected

    return without("observe"), without("build_cases")
