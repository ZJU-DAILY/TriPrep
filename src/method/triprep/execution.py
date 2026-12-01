"""Process-isolated source queries, synthetic cases and black-box validation."""

from __future__ import annotations
from runtime.content import content_id, content_key

import ast
import copy
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from collections import OrderedDict
from decimal import Decimal
from pathlib import Path

import pandas as pd

from method.triprep.artifacts import ADAPTER
from method.triprep.task_data import execution_task
from method.triprep.cancellation import BranchCancelled
from runtime.process_tree import ProcessTree
from method.triprep.profile_graph import save_json

_adapter = {}
exec(ADAPTER, _adapter)
read_sources = _adapter["read_sources"]
collect_outputs = _adapter["collect_outputs"]
write_outputs = _adapter["write_outputs"]


def serialize_result(value):
    if isinstance(value, pd.DataFrame):
        return dict(columns=value.columns.tolist(), schema={k: str(v) for k, v in value.dtypes.items()}, rows=value.to_dict(orient="records"))
    if isinstance(value, pd.Series):
        return dict(name=value.name, dtype=str(value.dtype), index=value.index.tolist(), values=value.to_list())
    return str(value)


def encode_value(value):
    """Lossless comparison values; strings are never coerced to numbers."""
    import math
    import numbers
    if isinstance(value, pd.DataFrame):
        if not value.columns.is_unique or any(not isinstance(c, str) for c in value.columns):
            raise ValueError("observed table columns must have unique string names")
        return dict(type="table", columns=list(value.columns),
                    rows=[[encode_value(v) for v in row] for row in value.itertuples(index=False, name=None)])
    if isinstance(value, pd.Series):
        return encode_value(value.to_frame())
    if value is None or value is pd.NA or value is pd.NaT:
        return dict(type="null")
    if isinstance(value, (bool,)) or type(value).__name__ == "bool_":
        return dict(type="bool", value=bool(value))
    if isinstance(value, numbers.Integral):
        return dict(type="number", value=int(value))
    if isinstance(value, Decimal):
        if not value.is_finite(): raise ValueError("nonfinite observed number")
        return dict(type="number", value=str(value))
    if isinstance(value, numbers.Real):
        if math.isnan(value): return dict(type="null")
        if not math.isfinite(value): raise ValueError("nonfinite observed number")
        return dict(type="number", value=float(value))
    if isinstance(value, str): return dict(type="string", value=value)
    if isinstance(value, (list, tuple)): return dict(type="sequence", items=[encode_value(v) for v in value])
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return dict(type="mapping", items={k:encode_value(v) for k,v in value.items()})
    raise TypeError(f"unsupported comparison value: {type(value).__name__}")

def encode_rows(frame):
    """Typed table cells for feedback; a missing value is null, as the output schema check admits it."""
    return dict(type="table", columns=list(frame.columns),
                rows=[[dict(type="null") if pd.api.types.is_scalar(v) and pd.isna(v) else encode_value(v) for v in row]
                      for row in frame.itertuples(index=False, name=None)])


# Rows of each stored source table shown in a construction receipt.
RECEIPT_ROWS = 30


def blank(value):
    """A null and an empty string write the same empty CSV cell."""
    return value["type"] == "null" or value["type"] == "string" and value["value"] == ""


def compare_values(expected, actual):
    if blank(expected) and blank(actual): return True
    if expected["type"] != actual["type"]: return False
    kind = expected["type"]
    if kind == "number":
        return Decimal(str(expected["value"])) == Decimal(str(actual["value"]))
    if kind == "table":
        if set(expected["columns"]) != set(actual["columns"]) or len(expected["rows"]) != len(actual["rows"]):
            return False
        order = [actual["columns"].index(c) for c in expected["columns"]]
        remaining = [[row[i] for i in order] for row in actual["rows"]]
        # Small generated cases; preserve duplicates and avoid ordering mixed typed values.
        for row in expected["rows"]:
            match = next((i for i,r in enumerate(remaining) if all(compare_values(a,b) for a,b in zip(row,r))), None)
            if match is None: return False
            remaining.pop(match)
        return not remaining
    if kind == "mapping":
        return expected["items"].keys() == actual["items"].keys() and all(compare_values(v,actual["items"][k]) for k,v in expected["items"].items())
    if kind == "sequence":
        return len(expected["items"]) == len(actual["items"]) and all(compare_values(a,b) for a,b in zip(expected["items"],actual["items"]))
    return expected.get("value") == actual.get("value")


def comparison_detail(expected, actual, limit=6):
    """Bounded exact differences, without inventing correspondence between unordered rows."""
    details = []

    def describe(value):
        rendered = str(value.get('value')) if value['type'] == 'number' else repr(value.get('value'))
        text = value['type'] + (' ' + rendered if 'value' in value else '')
        return text if len(text) <= 140 else text[:137] + '...'

    def unmatched(left, right):
        remaining = list(right)
        missing = []
        for item in left:
            match = next((i for i, other in enumerate(remaining) if compare_values(item, other)), None)
            if match is None:
                missing.append(item)
            else:
                remaining.pop(match)
        return missing, remaining

    def samples(values):
        return ', '.join(describe(v) for v in values[:3]) + (' ...' if len(values) > 3 else '')

    def visit(left, right, path):
        if len(details) >= limit or compare_values(left, right):
            return
        kind = left['type']
        if kind != right['type']:
            details.append(f'{path}: expected {kind}, received {right["type"]}; '
                           f'expected {describe(left)}, actual {describe(right)}.')
        elif kind == 'table':
            missing = sorted(set(left['columns']) - set(right['columns']))
            extra = sorted(set(right['columns']) - set(left['columns']))
            if missing or extra:
                details.append(f'{path}: missing columns {missing}; extra columns {extra}.')
            if len(left['rows']) != len(right['rows']):
                details.append(f'{path}: expected {len(left["rows"])} rows, actual {len(right["rows"])} rows.')
            for name in left['columns']:
                if name not in right['columns'] or len(details) >= limit:
                    continue
                li, ri = left['columns'].index(name), right['columns'].index(name)
                absent, surplus = unmatched([r[li] for r in left['rows']], [r[ri] for r in right['rows']])
                if absent or surplus:
                    details.append(f'{path} column {name!r}: unmatched expected values [{samples(absent)}]; '
                                   f'unmatched actual values [{samples(surplus)}] (multiplicity preserved).')
            if not missing and not extra and len(details) < limit:
                order = [right['columns'].index(c) for c in left['columns']]
                absent, surplus = unmatched(
                    [dict(type='sequence', items=r) for r in left['rows']],
                    [dict(type='sequence', items=[r[i] for i in order]) for r in right['rows']])
                def row_sample(rows):
                    if not rows:
                        return 'none'
                    cells = rows[0]['items']
                    return ', '.join(f'{c}={describe(v)}' for c, v in zip(left['columns'][:6], cells[:6])) + (
                        ' ...' if len(cells) > 6 else '')
                details.append(f'{path}: {len(absent)} unmatched expected rows; {len(surplus)} unmatched actual rows. '
                               f'Independent row samples (not paired): expected [{row_sample(absent)}]; '
                               f'actual [{row_sample(surplus)}]. Row order is ignored.')
        elif kind == 'mapping':
            missing = sorted(left['items'].keys() - right['items'].keys())
            extra = sorted(right['items'].keys() - left['items'].keys())
            if missing or extra:
                details.append(f'{path}: missing keys {missing}; extra keys {extra}.')
            for key in left['items'].keys() & right['items'].keys():
                visit(left['items'][key], right['items'][key], f'{path}[{key!r}]')
        elif kind == 'sequence':
            if len(left['items']) != len(right['items']):
                details.append(f'{path}: expected {len(left["items"])} items, actual {len(right["items"])} items.')
            for i, (a, b) in enumerate(zip(left['items'], right['items'])):
                visit(a, b, f'{path}[{i}]')
        else:
            details.append(f'{path}: expected {describe(left)}, actual {describe(right)}.')

    visit(expected, actual, 'At observation root')
    return '\n'.join(details[:limit])


def load_module(path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def observation_container(path):
    """Prove a literal return container; unknown Python expressions stay unknown."""
    tree = ast.parse(Path(path).read_text(encoding='utf-8'))
    function = next(
        (node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'observe'),
        None,
    )
    if function is None or function.decorator_list:
        return None
    returns = []
    class Returns(ast.NodeVisitor):
        def visit_Return(self, node):
            returns.append('mapping' if isinstance(node.value, ast.Dict) else
                           'sequence' if isinstance(node.value, (ast.List, ast.Tuple)) else None)
            self.generic_visit(node)
        def visit_FunctionDef(self, node): pass
        def visit_AsyncFunctionDef(self, node): pass
        def visit_ClassDef(self, node): pass
        def visit_Lambda(self, node): pass
        def visit_Yield(self, node): returns.append(None)
        def visit_YieldFrom(self, node): returns.append(None)
    visitor = Returns()
    for statement in function.body:
        visitor.visit(statement)
    # Falling through returns None. Require an explicit final return too.
    if not isinstance(function.body[-1], ast.Return) or not returns or None in returns:
        return None
    return returns[0] if len(set(returns)) == 1 else None


def run_job(job: dict) -> dict:
    root = Path(job["root"])
    root.mkdir(parents=True, exist_ok=True)
    task = job["task"]
    partial = job.get("partial", False)
    if job['action'] == 'query':
        from method.triprep.source_sql import query
        # The read-only database was imported once from the case source tables.
        try:
            return dict(ok=True,result=query(job['database'],job['sql']))
        except Exception as exc:
            # The database message, without this module's stack.
            return dict(ok=False,error=''.join(traceback.format_exception_only(exc)).strip())
    if job["action"] == "build":
        builder = load_module(job["builder"], "test_builder")
        cases = builder.build_cases(job["profile"])
        if not isinstance(cases, list) or not cases:
            raise ValueError("build_cases must return a non-empty list")
        ids, result, receipt = set(), [], []
        container = observation_container(Path(job['builder']))
        for case in cases:
            cid = case["case_id"]
            if not isinstance(cid, str) or not cid or cid in ids:
                raise ValueError("case_id must be a unique non-empty string")
            ids.add(cid)
            unknown = set(case["sources"]) - {s["table_id"] for s in task["source_tables"]}
            if unknown:
                raise ValueError(f"unknown synthetic source tables: {sorted(unknown)}")
            case_dir = root / content_id(cid)
            case_dir.mkdir(parents=True)
            for source in task["source_tables"]:
                columns = job["source_columns"][source["table_id"]]
                frame = case["sources"].get(source["table_id"], pd.DataFrame(columns=columns))
                if not isinstance(frame, pd.DataFrame):
                    raise TypeError("constructed sources must be pandas DataFrames")
                if not frame.columns.is_unique or not set(frame.columns) <= set(columns):
                    raise ValueError(f"{cid}: duplicate or unknown synthetic source columns")
                # Declared synthetic-input contract: omitted tables are empty;
                # omitted columns in supplied rows are raw empty strings.
                frame = frame.reindex(columns=columns, fill_value="")
                frame.to_csv(case_dir / source["filename"], index=False)
            # Same CSV-to-string boundary as the original inputs; no special typed test path.
            normalized = read_sources(case_dir, task)
            input_content = content_key({s: f.to_dict(orient="split") for s, f in normalized.items()})
            expected = encode_value(case["expected"])
            if container and container != expected['type']:
                raise ValueError(f'{cid}: observation contract error: observe always returns a literal '
                    f'{container}, but fixed expected has type {expected["type"]}. '
                    'Return the observed value in the same structure as the independently fixed expectation. '
                    'Do not put an expected value or verdict inside the observer or use a placeholder expectation.')
            expected_path = case_dir / "expected.json"
            save_json(expected_path, expected)
            result.append(dict(case_id=cid, input_dir=str(case_dir), input_content=input_content,
                               source_rows={tid:len(frame) for tid,frame in normalized.items()},
                               test_ids=job["test_ids"],
                               expected_path=str(expected_path), expected_content=content_key(expected)))
            # The Validator checks what was stored, as the pipeline will read it.
            receipt.append(dict(case_id=cid, inputs={tid: dict(rows=len(frame), sample=encode_rows(frame.head(RECEIPT_ROWS)))
                                                     for tid, frame in normalized.items()}, expected=expected))
        return dict(ok=True, cases=result, saved_cases=receipt)
    if job["action"] != "validate":
        raise ValueError("unknown execution action")
    stage = "source_read"
    checks = []
    input_summary = {}
    expected = None
    try:
        sources = read_sources(job["case"]["input_dir"], task)
        input_summary = {s: dict(rows=len(f), sample=encode_rows(f)) for s, f in sources.items()}
        # Read the independently fixed expectation before loading candidate code.
        stage = "expectation_read"
        expected = json.loads(Path(job["case"]["expected_path"]).read_text(encoding="utf-8"))
        stage = "pipeline"
        pipeline = load_module(job["pipeline"], "candidate_pipeline")
        raw_outputs = pipeline.transform({k: v.copy(deep=True) for k, v in sources.items()})
        stage = "output_schema"
        outputs = collect_outputs(raw_outputs, task, partial=partial)
        write_outputs(outputs, root / "outputs")
        summary = {t: dict(rows=len(f), schema={k: str(v) for k, v in f.dtypes.items()},
                           sample=encode_rows(f.head(12))) for t, f in outputs.items()}
        for test in job["tests"]:
            stage = "observation"
            try:
                observer = load_module(test["path"], "observation_" + content_id(test["test_id"]))
                actual = encode_value(observer.observe({k: v.copy(deep=True) for k,v in sources.items()},
                                                      {k: v.copy(deep=True) for k,v in outputs.items()}))
                passed = compare_values(expected, actual)
                check = dict(test_id=test["test_id"], requirement_id=test["requirement_id"],
                             passed=passed, expected=expected, actual=actual)
                if not passed:
                    check["comparison_detail"] = comparison_detail(expected, actual)
                    # Outputs always enter observe as a target-ID-to-DataFrame mapping.
                    # A container mismatch needs the test author to review the observation
                    # interface; it does not authorize changing any expected values.
                    containers = {"table", "mapping", "sequence"}
                    if expected["type"] != actual["type"] and ({expected["type"], actual["type"]} & containers):
                        check.update(observation_error=True, error=check["comparison_detail"] +
                            " Review build_cases.expected and observe's return structure together. "
                            "observe receives outputs as a mapping from target IDs to DataFrames. "
                            "Preserve the independently justified expected behavior.")
                        check['interface_diagnostic'] = dict(stage='observation', kind='return_structure_mismatch',
                            expected_type=expected['type'], observed_type=actual['type'])
                checks.append(check)
            except Exception as exc:
                checks.append(dict(test_id=test["test_id"], requirement_id=test["requirement_id"],
                                   passed=False, expected=expected, error=traceback.format_exc(), observation_error=True,
                                   interface_diagnostic=dict(stage='observation', kind='observer_exception',
                                       exception_type=type(exc).__name__)))
        passed = all(c["passed"] for c in checks)
        result = dict(ok=passed, execution_ok=True, checks=checks, outputs=summary,
                      output_dir=str(root / "outputs"))
        if not passed:
            result["inputs"] = input_summary
        return result
    except Exception:
        failure = dict(ok=False, execution_ok=False, stage=stage, checks=checks,
                       inputs=input_summary, error=traceback.format_exc())
        if expected is not None:
            failure["expected"] = expected
        return failure


class ExecutionRunner:
    # Cached executions hold complete result sets. Bound both the number of rows
    # and the number of entries so a case that asks several wide questions cannot
    # accumulate every row it ever read; a miss simply re-executes.
    CACHE_MAX_ROWS = 20000
    CACHE_MAX_ENTRIES = 32

    def __init__(self, task: dict, inputs: Path, config: dict, source_identity: str):
        self.task, self.inputs, self.config = execution_task(task), inputs, config
        # Source identity is local to this runner and its execution cache.
        self.source_identity = source_identity
        self._cache = OrderedDict()
        self._cache_rows = 0
        self._cache_lock = threading.Lock()

    @staticmethod
    def _cached_rows(result):
        """Rough row count of a cached execution, used only for the cache bound."""
        if isinstance(result.get('result'), dict):
            return len(result['result'].get('rows') or ())
        return sum(len(c.get('expected', {}).get('rows') or ()) + len(c.get('actual', {}).get('rows') or ())
                   for c in result.get('checks') or ())

    def _agent_result(self, result, root):
        """Keep raw diagnostics in the audit, not experiment paths in feedback."""
        locations = [(str(Path(root).resolve()), '<execution>'),
                     (str(self.inputs.resolve()), '<source inputs>'),
                     (str(self.inputs.parent.resolve()), '<workspace>')]
        locations.sort(key=lambda item: len(item[0]), reverse=True)

        def error_text(text):
            text = re.sub(r'File "([^"\n]+)", line (\d+)',
                          lambda match: f'File "{Path(match[1]).name}", line {match[2]}', text)
            for path, label in locations:
                for spelling in {path, path.replace('\\', '/')}:
                    text = text.replace(spelling, label)
            return text

        def project(value):
            if isinstance(value, dict):
                return {key: error_text(item) if key in {'error', 'stderr', 'partial_stderr'} and isinstance(item, str)
                        else copy.deepcopy(item) if key in {'expected', 'actual', 'inputs', 'outputs', 'sources', 'rows'}
                        else project(item) for key, item in value.items()}
            if isinstance(value, list):
                return [project(item) for item in value]
            return copy.deepcopy(value)

        return project(result)

    def _cache_key(self, action, payload):
        """Cache executable content, separately from branch-local task endorsements."""
        from runtime.content import file_content
        if action == 'query':
            return content_key(dict(action=action,sql=payload['sql'],sources=self.source_identity))
        if action == 'validate':
            case = payload['case']
            sources = {s['table_id']: file_content(Path(case['input_dir']) / s['filename'])
                       for s in self.task['source_tables']}
            expectation = (case['expected_content'], file_content(case['expected_path']))
            observers = [(t['test_id'], t['requirement_id'], file_content(t['path'])) for t in payload['tests']]
            return content_key(dict(action=action, pipeline=file_content(payload['pipeline']),
                               sources=sources, expected=expectation, observers=observers,
                               partial=bool(payload.get('partial', False)),
                               target_schemas=self.task['target_schemas']))
        # Test construction executes anew.
        return None

    def execute(self, action: str, root: Path, *, cancellation=None, cache_scope=None, **payload) -> dict:
        if cancellation is not None:
            cancellation.check()
        root.mkdir(parents=True, exist_ok=True)
        request = root / "request.json"
        response = root / "response.json"
        save_json(request, dict(action=action, task=self.task, input_dir=str(self.inputs),
                                root=str(root), **payload))
        # One BLAS thread per child keeps each process's committed buffers small;
        # several executions and the scheduler share the same host memory.
        src_root = str(Path(__file__).resolve().parents[2])
        existing_pythonpath = os.environ.get("PYTHONPATH")
        pythonpath = src_root + (os.pathsep + existing_pythonpath if existing_pythonpath else "")
        env = {**os.environ, "PYTHONPATH": pythonpath,
               "PYTHONIOENCODING": "utf-8", "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1",
               "MKL_NUM_THREADS": "1"}
        # Source queries read complete tables; synthetic constructions and
        # validations have their own limits.
        timeout = self.config["source_timeout_ms" if action == "query" else
                              "test_timeout_ms" if action == "build" else "pipeline_timeout_ms"]
        started = time.monotonic()
        cache_key = self._cache_key(action, payload)
        if cache_key is not None and cache_scope is not None:
            cache_key = content_key([cache_scope,cache_key])
        with self._cache_lock:
            cached = copy.deepcopy(self._cache.get(cache_key)) if cache_key is not None else None
        if cached is not None:
            if cancellation is not None:
                cancellation.check()
            cached.update(cache_hit=True, cache_key=cache_key, cached_from=cached['record_path'],
                          duration_ms=round((time.monotonic() - started) * 1000), record_path=str(response))
            save_json(response, cached)
            return self._agent_result(cached, root)
        try:
            with subprocess.Popen([sys.executable, "-m", "method.triprep.execution", str(request), str(response)],
                                  cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                  start_new_session=os.name != "nt",
                                  creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0) as process:
                tree = None
                try:
                    # The child waits on stdin until its entire process tree is cancellable.
                    tree = ProcessTree(process)
                    if cancellation is not None:
                        cancellation.register(tree.terminate)
                        cancellation.check()
                    stdout, stderr = process.communicate(input="1", timeout=timeout / 1000)
                    if cancellation is not None:
                        cancellation.check()
                finally:
                    if tree is not None:
                        if cancellation is not None:
                            cancellation.unregister(tree.terminate)
                        tree.close()
                    else:
                        process.kill()
                    process.communicate()
            (root / "stdout.txt").write_text(stdout, encoding="utf-8")
            (root / "stderr.txt").write_text(stderr, encoding="utf-8")
            result = json.loads(response.read_text(encoding="utf-8")) if response.exists() else dict(
                ok=False, error=stderr, returncode=process.returncode)
            if process.returncode != 0:
                result = dict(ok=False, error=stderr, returncode=process.returncode)
        except BranchCancelled:
            result = dict(ok=False, cancelled=True, error="owning branch was cancelled")
        except subprocess.TimeoutExpired:
            result = dict(ok=False, error=f"{action} timed out after {timeout} ms", timeout=True)
        result.update(duration_ms=round((time.monotonic() - started) * 1000), record_path=str(response))
        save_json(response, result)
        cacheable = (action == 'query' and result['ok'] or
                     action == 'validate' and result.get('execution_ok')
                     and not any(c.get('observation_error') for c in result['checks']))
        current_key = None
        if cache_key is not None and cacheable:
            current_key = self._cache_key(action, payload)
            if current_key is not None and cache_scope is not None:
                current_key = content_key([cache_scope,current_key])
        rows = self._cached_rows(result)
        if (cache_key is not None and cacheable and cache_key == current_key
                and rows <= self.CACHE_MAX_ROWS):
            with self._cache_lock:
                previous = self._cache.pop(cache_key, None)
                if previous is not None:
                    self._cache_rows -= self._cached_rows(previous)
                self._cache[cache_key] = copy.deepcopy(result)
                self._cache_rows += rows
                while self._cache and (self._cache_rows > self.CACHE_MAX_ROWS
                                       or len(self._cache) > self.CACHE_MAX_ENTRIES):
                    _, evicted = self._cache.popitem(last=False)
                    self._cache_rows -= self._cached_rows(evicted)
        return self._agent_result(result, root)


if __name__ == "__main__":
    request_path, response_path = map(Path, sys.argv[1:])
    if sys.stdin.read(1) != "1":
        raise SystemExit("execution was not released by its owner")
    try:
        answer = run_job(json.loads(request_path.read_text(encoding="utf-8")))
    except Exception:
        answer = dict(ok=False, error=traceback.format_exc())
    save_json(response_path, json.loads(json.dumps(answer, default=serialize_result)))
