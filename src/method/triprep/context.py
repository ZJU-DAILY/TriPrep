"""Natural-language Agent context rendering, local checkpoints and token budgeting."""

from __future__ import annotations

import copy
import json
import re
import threading
from functools import lru_cache
from pathlib import Path

from runtime.errors import MethodFailure

# Execution paths are framework bookkeeping.  They must never be rendered into
# an Agent message, even when a nested diagnostic has already formatted a
# response as Markdown text.
_INTERNAL_FIELD_NAMES = {
    'record_path', 'path', 'input_dir', 'output_dir', 'expected_path',
    'builder_path', 'content_ref', 'page_index', 'cached_from', 'cache_key',
    'assumptions', 'assumption_ids', 'prediction_dependency', 'branch_id', 'origin_branch', 'selected_branch',
}
# Prose written by Agents or the framework is shown as text, not as a quoted literal.
_PROSE_FIELDS = {'message', 'question', 'reason', 'note', 'text', 'subject', 'description'}
_CATALOG_NOTES = {
    'fact_catalog': "These Facts are not linked to any Requirement. Read an entry's read_path file if you need the full Fact; your work then depends on it.",
    'requirement_catalog': "These Requirements are not part of your work. Read an entry's read_path file if you need the full Requirement; your work then depends on it.",
}
_INTERNAL_PATH = re.compile(r"(?i)[A-Z]:[\\/][^\s`\"']+|(?<!\w)/(?:[^\s`\"']+/)*(?:result|workspace|branches|query_jobs|validation)/[^\s`\"']*")


def _redact_internal_text(value):
    """Remove framework paths from prose while preserving user/source values."""
    text = str(value)
    # A rendered diagnostic can contain a complete ``record_path`` line.
    text = re.sub(r"(?im)^\s*(?:-\s*)?(?:\*\*)?record_path(?:\*\*)?\s*:\s*[^\n]*(?:\n|$)", "", text)
    return _INTERNAL_PATH.sub("<internal execution path omitted>", text)


def _label(value):
    """Turn an internal field name into readable prose."""
    return str(value).replace("_", " ").strip().capitalize()


def literal(value):
    """A Markdown code span with an unambiguous original string representation."""
    text = repr(value) if isinstance(value, str) else str(value)
    fence = '`' * (1 + max((len(m.group()) for m in re.finditer(r'`+', text)), default=0))
    return fence + ' ' + text + ' ' + fence


def _scalar(value):
    if value is None:
        return 'none'
    if isinstance(value, bool):
        return 'yes' if value else 'no'
    if isinstance(value, str):
        if (not value or value != value.strip() or any(ord(c) < 32 for c in value)
                or value in {'yes', 'no', 'none', 'null', 'true', 'false', 'no items', 'no fields', 'NaN', 'Infinity'}
                or re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?', value)):
            return literal(_redact_internal_text(value))
        return _redact_internal_text(value)
    return str(value)


def _sequence(values):
    return ', '.join(literal(v) if isinstance(v, str) else _scalar(v) for v in values) or 'no items'


def _clip(text, limit=1800):
    text = str(text or "").strip()
    if len(text) <= limit:
        return text
    return truncate_text(text, limit)


def truncate_text(text, limit):
    """Deliver text inline, explicitly marking a size-limited prefix."""
    if len(text) <= limit:
        return text
    notice = '\n\n[Truncated because the content is too long.]'
    return text[:max(0, limit - len(notice))] + notice


def _inline(value, limit=700):
    """Render a small value without exposing JSON syntax to an Agent."""
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, str):
        return _clip(_scalar(value), limit)
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        parts = []
        for key, item in value.items():
            parts.append(f"{key}: {_inline(item, max(80, limit // 3))}")
        return _clip("; ".join(parts), limit)
    if isinstance(value, (list, tuple, set)):
        parts = [_inline(item, max(60, limit // 3)) for item in list(value)[:12]]
        if len(value) > 12:
            parts.append(f"[Truncated because the content is too long: {len(value) - 12} more items.]")
        return _clip(", ".join(parts), limit)
    return _clip(str(value), limit)


def query_observation(content):
    """Project the execution envelope, preserving every key inside query data."""
    if not isinstance(content, dict):
        return copy.deepcopy(content)
    return {key: copy.deepcopy(value) for key, value in content.items()
            if key not in {'record_path', 'duration_ms', 'cached_from', 'content_ref', 'page_index'}}


def summarize_query_result(content, limit=1800):
    """Produce a compact natural-language Evidence summary.

    The complete execution response remains on disk behind ``content_ref``;
    this representation is what is delivered in a Task Profile or tool reply.
    """
    if content.get("ok") is False:
        return _clip(f"The source query failed: {content['error']}", limit)
    result = content['result']
    parts = []
    if result is not None:
        if isinstance(result, dict) and "columns" in result and "rows" in result:
            columns = list(result.get("columns") or [])
            rows = result.get("rows") if isinstance(result.get("rows"), list) else []
            sample = ""
            if rows:
                sample = f" First rows: {_inline(rows[:3], max(260, limit // 3))}."
            parts.append(
                f"The query returned a table-shaped result with {len(rows)} rows and "
                f"{len(columns)} columns ({', '.join(map(str, columns))}).{sample}"
            )
        else:
            parts.append(f"The query returned {_inline(result, max(500, limit // 2))}.")
    if not parts:
        parts.append("The query completed without a reported value.")
    return _clip("\n".join(parts), limit)


def summarize_evidence(kind, content, source_ref=None, limit=1800):
    """Summarize an external Evidence item accompanying task knowledge."""
    if kind == "query_result":
        return summarize_query_result(content, limit)
    if kind == "source_schema":
        columns = content.get("columns", []) if isinstance(content, dict) else []
        table = ""
        if isinstance(source_ref, dict):
            table = source_ref.get("table_id") or source_ref.get("filename") or ""
        return _clip(
            f"Source table {table or 'the input table'} has columns "
            f"{', '.join(map(str, columns))}. Cells are read as original strings, preserving empty strings "
            "and whitespace; this does not determine their semantic types.",
            limit,
        )
    if kind == "target_schema":
        tables = content if isinstance(content, list) else [content]
        parts = []
        for table in tables:
            if not isinstance(table, dict):
                parts.append(_inline(table))
                continue
            tid = table.get("target_id", "the target table")
            columns = table.get("columns", [])
            cols = ", ".join(
                f"{c.get('name')} ({c.get('type')})" if isinstance(c, dict) else str(c)
                for c in columns
            )
            parts.append(f"Target table {tid} has columns {cols}.")
        # A truncated combined schema can make later target columns invisible
        # and lead the Agent to ask about columns the target does not contain.
        return "\n".join(parts)
    if kind == "user_answer" and isinstance(content, dict):
        return next((str(content[key]) for key in ('selected_option', 'text', 'answer')
                     if content.get(key) is not None), '')
    if isinstance(content, str):
        # Instructions and user answers are themselves authoritative natural
        # language. Do not silently shorten a qualifier from either source.
        return content
    return _clip(_inline(content, limit), limit)


def _source_label(source_ref):
    if isinstance(source_ref, str):
        return source_ref
    if not isinstance(source_ref, dict):
        return ""
    if "request_id" in source_ref:
        request = source_ref.get("request") or {}
        purpose = request.get("purpose") if isinstance(request, dict) else ""
        return f"query {source_ref['request_id']}" + (f" ({purpose})" if purpose else "")
    table = source_ref.get("table_id") or source_ref.get("filename")
    return f"source table {table}" if table else ""


def render_preview(preview):
    lines = [f"  - Initial sample: first {len(preview)} data row(s), shown as original strings; "
             "this is only a sample, not a complete scan."]
    for index, row in enumerate(preview, 1):
        cells = ', '.join(f"{name}={literal(value) if isinstance(value, str) else _scalar(value)}"
                          for name, value in row.items())
        lines.append(f"    - row {index}: {cells}")
    return lines


def fit_source_preview(preview, limit, table_id):
    """Keep only as many leading sample rows as the character budget allows.

    A sample over the budget falls back to three rows, then one; a row that
    still exceeds it cannot be delivered as a sample and ends the run.
    """
    counts = []
    for count in (len(preview), 3, 1):
        if 0 < count <= len(preview) and count not in counts:
            counts.append(count)
    for count in counts:
        sample = preview[:count]
        if limit is None or len('\n'.join(render_preview(sample))) <= limit:
            return sample
    raise MethodFailure(f"Source sample of {table_id} exceeds {limit} characters in a single row and "
                        "cannot be delivered without consuming the task context.")


def render_task(task):
    lines = ["# Task", "", "## User instruction",
             str(task.get("instruction", "")).strip()]
    lines.extend(["", "## Source tables"])
    if task.get('source_tables'):
        lines.append("Cells are read as original strings; empty strings and whitespace are preserved. "
                     "Column meanings and formats still need to be determined.")
    for source in task.get("source_tables", []):
        location = ('read-only file `sources/' + source['filename'] + '`'
                    if task.get('source_file_access') else source.get('filename'))
        lines.append(f"- **{source.get('table_id')}**: {location}")
        columns = task.get("source_columns", {}).get(source.get("table_id"))
        if columns is not None:
            lines.append("  - Columns: " + ", ".join(f"`{c}`" for c in columns))
        metadata = task.get('source_metadata', {}).get(source.get('table_id'))
        if metadata:
            if 'rows' in metadata and 'row_column' in metadata:
                rows = f"{metadata['rows']} rows" if metadata['rows'] is not None else 'Row count pending source initialization'
                lines.append(f"  - {rows}; SQL row-position column: `{metadata['row_column']}` (metadata only).")
            preview = metadata.get('preview') or []
            if preview:
                lines.extend(render_preview(preview))
    lines.extend(["", "## Target schemas"])
    for table in task.get("target_schemas", []):
        lines.append(f"- **{table.get('target_id')}**")
        for column in table.get("columns", []):
            lines.append(f"  - {column.get('name')} ({column.get('type')})")
    return "\n".join(lines)


def render_evidence(evidence_id, evidence):
    kind = evidence.get("kind", "evidence")
    summary = evidence.get("content")
    if not isinstance(summary, str):
        summary = summarize_evidence(kind, summary, evidence.get("source_ref"))
    scope = evidence.get("scope") or {}
    scope = {k:v for k,v in scope.items() if k not in {'source_contents', 'fact_contents', 'prediction_dependency'}}
    if scope.get('coverage') == 'conditional_answer':scope['coverage'] = 'answer_to_question'
    origin = _source_label(evidence.get("source_ref"))
    suffix = ""
    if origin:
        suffix += f" Source: {origin}."
    if scope:
        suffix += '\n' + '\n'.join(render_generic({'Scope': scope}, indent=2))
    return f"- **{evidence_id}** ({kind}): {summary}{suffix}"


def render_node(kind, nid, record):
    if kind == 'evidence':
        return render_evidence(nid, record)
    if kind in {'facts', 'requirements'}:
        text = f"- **{nid}**: {record['subject']}. {record['text']}"
        if 'status' in record:text += ' Status: ' + record['status'] + '.'
        if record.get('type')=='format':
            several = len(record['columns']) > 1
            text += (f"\n  - Format of {record['table']} column{'s' if several else ''} {', '.join(record['columns'])}; "
                     f"reported count: {record['count']}{' in each column' if several else ''}.")
        return text
    if kind == 'edges':
        arrow = '--' if record['kind'] == 'consistency' else '->'
        return f"- **{nid}** ({record['kind']}): {record['source']} {arrow} {record['target']}. {record['description']}"
    return f"- **{nid}**: " + (f"{record['table_id']}.{record['column_name']} ({record['dtype']})" if record['column_name'] else 'target table')


def render_profile(profile, title="Task Profile", limit=None):
    version = profile.get('version')
    lines = [f"## {title}" + (f" (version {version})" if version is not None else "")]
    for kind in ("evidence", "facts", "requirements", "targets", "edges"):
        if not profile.get(kind):
            continue
        lines.extend(["", "### " + ("Supporting Evidence (outside Task Profile)" if kind == 'evidence' else _label(kind))])
        content = '\n'.join(render_node(kind, nid, record) for nid, record in profile.get(kind, {}).items())
        lines.append(truncate_text(content, limit) if limit is not None else content)
    for key, collection in (("fact_catalog", "facts"), ("requirement_catalog", "requirements")):
        value = {nid: record for nid, record in profile.get(key, {}).items() if nid not in profile.get(collection, {})}
        if value:
            lines.extend(["", "### " + _label(key), _CATALOG_NOTES[key]])
            lines.extend(render_generic(value))
    return "\n".join(lines)

def render_profile_diff(diff, limit=None):
    changes = copy.deepcopy(diff['changes'])
    for catalog, collection in (('fact_catalog', 'facts'), ('requirement_catalog', 'requirements')):
        if catalog not in changes:
            continue
        detailed = changes.get(collection, {})
        repeated = []
        for action in ('added', 'updated'):
            for nid in list(changes[catalog][action]):
                if nid in detailed.get('added', {}) or nid in detailed.get('updated', {}):
                    del changes[catalog][action][nid]
                    repeated.append(nid)
        if repeated:
            changes[catalog]['already_detailed_ids'] = repeated
    previous = diff.get('base_version')
    number = diff.get('version')
    lines = [f"## Task Profile updates ({previous} -> {number})" if previous is not None and number is not None
             else "## Task Profile updates"]
    for kind, delta in changes.items():
        section = []
        for action, items in delta.items():
            if action in {'added', 'updated'} and isinstance(items, dict):
                for nid, record in items.items():
                    if kind == 'evidence':
                        text = render_evidence(nid, record)
                    elif kind in {'facts', 'requirements', 'targets', 'edges'}:
                        text = render_node(kind, nid, record)
                    else:
                        text = '\n'.join(render_generic({nid:record}))
                    section.append(('Added: ' if action == 'added' else 'Updated: ') + text)
            else:
                if items:
                    label = {'deleted': 'Withdrawn nodes', 'out_of_view': 'Outside this delivered view, still published',
                             'already_detailed_ids': 'Nodes already described above'}.get(action, action)
                    section.extend(render_generic({label:items}))
        content = '\n'.join(section)
        if content:
            lines.extend(['### ' + ('Supporting Evidence (outside Task Profile)' if kind == 'evidence' else _label(kind)), truncate_text(content, limit) if limit is not None else content])
    if len(lines) == 1:
        return ''
    return '\n'.join(lines)

_ENCODED_FIELDS = {'table': {'type', 'columns', 'rows'}, 'string': {'type', 'value'}, 'number': {'type', 'value'},
                   'bool': {'type', 'value'}, 'null': {'type'}, 'sequence': {'type', 'items'}, 'mapping': {'type', 'items'}}
_TABLE_LEGEND = '# is the 0-based row position; strings are quoted, numbers, null, true and false are not.'


def _encoded(value):
    """A typed comparison value as produced by the execution boundary."""
    return (isinstance(value, dict) and isinstance(value.get('type'), str)
            and _ENCODED_FIELDS.get(value['type']) == set(value))


def _sample_tables(value):
    """Input or output tables summarized as row counts with typed row samples."""
    return isinstance(value, dict) and bool(value) and all(
        isinstance(item, dict) and isinstance(item.get('rows'), int) and _encoded(item.get('sample'))
        and item['sample']['type'] == 'table' for item in value.values())


def _cell(value):
    """One typed value on one line, escaped for a Markdown table cell."""
    kind = value['type']
    if kind == 'string':
        text = literal(value['value'])
    elif kind == 'number':
        text = str(value['value'])
    elif kind == 'bool':
        text = 'true' if value['value'] else 'false'
    elif kind == 'null':
        text = 'null'
    elif kind == 'sequence':
        text = '[' + ', '.join(_cell(v) for v in value['items']) + ']'
    elif kind == 'mapping':
        text = '{' + ', '.join(literal(k) + ': ' + _cell(v) for k, v in value['items'].items()) + '}'
    else:
        text = f"table with {len(value['rows'])} rows and columns " + ', '.join(literal(c) for c in value['columns'])
    return text.replace('|', '&#124;')


def _row_table(columns, rows, prefix, start=0):
    """Rows under a # column, with all-empty-string columns listed instead of shown."""
    blank = [i for i, name in enumerate(columns)
             if rows and all(row[i] == dict(type='string', value='') for row in rows)]
    shown = [i for i in range(len(columns)) if i not in blank]
    if blank:
        yield prefix + 'Columns empty (`\'\'`) in every row shown: ' + ', '.join(literal(columns[i]) for i in blank) + '.'
    if rows and shown:
        yield prefix + '| # | ' + ' | '.join(literal(columns[i]).replace('|', '&#124;') for i in shown) + ' |'
        yield prefix + '| --- |' + ' --- |' * len(shown)
        for number, row in enumerate(rows, start):
            yield prefix + f'| {number} | ' + ' | '.join(_cell(row[i]) for i in shown) + ' |'
    elif not blank:
        yield prefix + 'Columns: ' + (', '.join(literal(c) for c in columns) or 'none') + '.'


def _encoded_lines(key, value, prefix):
    """A typed value under its field name: scalars inline, containers as tables or lists."""
    kind = value['type']
    if kind == 'table':
        rows = value['rows']
        yield f"{prefix}- **{key}:** table with {len(rows)} row{'' if len(rows) == 1 else 's'}. " + _TABLE_LEGEND
        yield from _row_table(value['columns'], rows, prefix + '  ')
    elif kind in {'sequence', 'mapping'}:
        items = (list(enumerate(value['items'])) if kind == 'sequence' else list(value['items'].items()))
        yield f"{prefix}- **{key}:** {kind} with {len(items)} item{'' if len(items) == 1 else 's'}" + (
            '; keys are quoted.' if kind == 'mapping' else '; # is the 0-based position.')
        for name, item in items:
            yield from _encoded_lines(f'#{name}' if kind == 'sequence' else literal(name), item, prefix + '  ')
    else:
        yield f"{prefix}- **{key}:** " + ('null' if kind == 'null' else f'{kind} ' + _cell(value))


def _sample_lines(key, value, prefix):
    """Row counts and samples of input or output tables."""
    yield f'{prefix}- **{key}:**'
    for table, item in value.items():
        rows, sample = item['rows'], item['sample']
        shown = len(sample['rows'])
        extent = ('all rows' if shown == rows else f'first {shown} of {rows} rows')
        yield f'{prefix}  - **{table}:** {rows} row{"" if rows == 1 else "s"}' + (
            f'; {extent} shown. ' + _TABLE_LEGEND if shown else '.')
        if item.get('schema'):
            yield f'{prefix}    Column dtypes: ' + ', '.join(f'{literal(c)} {t}' for c, t in item['schema'].items()) + '.'
        if shown:
            yield from _row_table(sample['columns'], sample['rows'], prefix + '    ')


def markdown_lines(value, indent=0):
    """Stream complete Markdown; preserve empty collections and exact data literals."""
    prefix = " " * indent
    if isinstance(value, dict):
        if not value:
            yield prefix + '- no fields'
        for key, item in value.items():
            if key in _INTERNAL_FIELD_NAMES:
                continue
            if _encoded(item):
                yield from _encoded_lines(key, item, prefix)
            elif key in {'inputs', 'outputs'} and _sample_tables(item):
                yield from _sample_lines(key, item, prefix)
            elif key == "arguments" and isinstance(item, str):
                try: parsed = json.loads(item)
                except json.JSONDecodeError: parsed = item
                yield f"{prefix}- **Arguments:**"
                yield from markdown_lines(parsed, indent+2)
            elif key == 'stdout' and isinstance(item, str) and item:
                try:
                    parsed = json.loads(item)
                except json.JSONDecodeError:
                    parsed = item
                yield f'{prefix}- **Observed output:**'
                yield from markdown_lines(parsed, indent+2)
            elif key == 'code' and isinstance(item, str):
                # Code starts at column 0, so copied lines match the saved file exactly.
                yield f'{prefix}- **{key}:**'
                fence = '`' * max(3, 1 + max((len(m.group()) for m in re.finditer(r'`+', item)), default=0))
                yield fence + 'python'
                yield from item.splitlines()
                yield fence
            elif key in _PROSE_FIELDS and isinstance(item, str) and '\n' in item:
                yield f"{prefix}- **{key}:**"
                for line in _redact_internal_text(item).strip('\n').splitlines():
                    yield prefix + '  ' + line
            elif isinstance(item, (list,tuple)) and all(not isinstance(v, (dict,list,tuple)) for v in item):
                yield f"{prefix}- **{key}:** " + _sequence(item)
            elif isinstance(item, (dict,list,tuple)):
                yield f"{prefix}- **{key}:**"
                yield from markdown_lines(item, indent+2)
            else:
                yield f"{prefix}- **{key}:** {_scalar(item)}"
    elif isinstance(value, (list,tuple)):
        if not value:
            yield prefix + '- no items'
        for number, item in enumerate(value, 1):
            if isinstance(item, (dict,list,tuple)):
                yield f'{prefix}{number}.'
                yield from markdown_lines(item, indent+3)
            else:
                yield f'{prefix}{number}. ' + (literal(item) if isinstance(item, str) else _scalar(item))
    else:
        yield prefix + _scalar(value)


def render_generic(value, indent=0):
    return list(markdown_lines(value, indent))


def render_system_feedback(value):
    """Render an envelope's useful explanation as prose, leaving data intact."""
    if not isinstance(value, dict):
        return '\n'.join(render_generic(value))
    body = {key: item for key, item in value.items() if key != 'note'}
    lines = render_generic(body) if body else []
    if value.get('note'):
        lines.append(str(value['note']))
    return '\n'.join(lines)

_DELIVERY_LABELS = {
    'events': 'New results and messages', 'reports': 'Open task reports',
    'pending_external': 'Awaiting user answers or source queries',
    'pending_source_queries': 'Awaiting source queries',
    'pending_user_questions': 'Questions awaiting user answers',
    'source_coverage': 'Source format coverage', 'active_failures': 'Validation failures to address',
    'affected_test_ids': 'Tests to review after task knowledge changed',
    'uncovered_requirement_ids': 'Requirements still needing tests',
    'pending_disputes': 'Test objections to resolve', 'test_contract_errors': 'Test interface errors to repair',
    'verification': 'Knowledge confirmation', 'verification_update': 'Changed knowledge confirmations',
    'assistants': 'Delegated source-data questions', 'assistants_update': 'Changes to delegated source-data questions',
    'decision_scopes': 'Targets each semantic Requirement constrains',
    'decision_scopes_update': 'Changed Targets of semantic Requirements',
    'resolved_reports': 'Answered reports',
    'resolved_reports_update': 'Changed answered reports',
    'cleared_failure_ids': 'Failures removed from your list (not a pass)',
    'test_merge_conflict_ids': 'Tests with conflicting versions',
    'profile_conflicts': 'Conflicting versions of task knowledge',
    'profile_conflicts_update': 'Changes to conflicting versions of task knowledge',
    'pipeline': 'Your reported pipeline',
    'tests': 'Your tests and their cases', 'tests_update': 'Changed tests',
    'requirement_id': 'Your assigned Requirement',
    'profiler_finalized': 'Task Profile finalized',
}

_NOTICE_LABELS = {
    'problems': 'Still open', 'action': 'What to do', 'selected_deleted': 'Test currently deleted',
    'unconfirmed_adopted_facts': 'Hypothesis Facts that tests or the pipeline rely on',
    'adopted_by': 'Hypothesis Facts that tests or the pipeline rely on',
    'affected_tests': _DELIVERY_LABELS['affected_test_ids'], 'pending_objections': _DELIVERY_LABELS['pending_disputes'],
    **{key: _DELIVERY_LABELS[key] for key in ('source_coverage', 'uncovered_requirement_ids',
                                              'test_merge_conflict_ids', 'test_contract_errors')},
}


def _notice_lines(body, indent=0):
    """Notice fields under readable headings; the data inside keeps its own field names."""
    prefix, lines = ' ' * indent, []
    for key, value in body.items():
        label = _NOTICE_LABELS.get(key)
        if label is None:
            lines.extend(markdown_lines({key: value}, indent))
        elif isinstance(value, (list, dict)) and not value:
            continue
        elif key == 'problems' and isinstance(value, dict):
            lines.append(f'{prefix}- **{label}:**')
            lines.extend(_notice_lines(value, indent + 2))
        elif key == 'problems':
            lines.append(f'{prefix}- **{label}:**')
            for problem in value:
                first, *rest = _redact_internal_text(problem).strip('\n').split('\n')
                lines.append(f'{prefix}  - {first}')
                lines.extend(f'{prefix}    {line}' for line in rest)
        elif key in {'unconfirmed_adopted_facts', 'adopted_by'}:
            lines.append(f'{prefix}- **{label}:**')
            lines.extend(f"{prefix}  - {fid}: used by {', '.join(users)}" for fid, users in value.items())
        elif key == 'affected_tests':
            lines.extend(markdown_lines({label: [test['test_id'] for test in value]}, indent))
        else:
            lines.extend(markdown_lines({label: value}, indent))
    return lines


def render_work_batch(payload, limit=20000):
    lines = []
    for key,value in payload.items():
        if key == "profile": text = render_profile(value, limit=limit)
        elif key == "profile_diff": text = render_profile_diff(value, limit=limit)
        elif key == "_keep_tests": continue
        elif key in {'resolved_reports', 'resolved_reports_update'}:
            changed = value.get('changed', []) if isinstance(value, dict) else value
            removed = value.get('removed_ids', []) if isinstance(value, dict) else []
            report_lines = [f"- {report['report_id']}: answered." for report in changed]
            report_lines.extend(f"- {report_id}: no longer in the answered report list." for report_id in removed)
            text = '## Answered report changes\n' + '\n'.join(report_lines) if report_lines else ''
        elif key == 'reports':
            # Each report's text arrives with its own event; the inventory names what is still open.
            text = '## ' + _DELIVERY_LABELS[key] + '\n' + ('\n'.join(
                f"- {report['report_id']} from {report['origin']}" for report in value) or 'None outstanding.')
        else:
            title = _DELIVERY_LABELS.get(key, _label(key))
            text = '## ' + title + '\n' + render_delivery(value, limit,
                separate_items=key in {'events', 'active_failures', 'messages'})
        if text:
            lines.append(text)
    return '# New task information\n\n' + '\n\n'.join(lines) if lines else ''


def render_delivery(value, limit, *, separate_items=False):
    # Separate notifications keep their own IDs and truncation notices even
    # when an earlier query or message is large.
    if separate_items and isinstance(value, list):
        return '\n\n'.join(truncate_text(render_notification(item), limit) for item in value) if value else 'None outstanding.'
    if value is None or isinstance(value, (list, dict)) and not value:
        return 'None outstanding.'
    return truncate_text(render_system_feedback(value), limit)


def render_event(event, payload, limit=20000):
    if event == "task_received":
        return render_task(payload)
    if event == "work_batch":
        return render_work_batch(payload, limit)
    if event in {'execution_results', 'messages'}:
        return render_delivery(payload.get('events', payload.get('messages', [])), limit, separate_items=True)
    if event == 'assignment':
        return '# Assigned source analysis\n' + '\n'.join(render_generic(payload))
    lines = [f"# Event: {event.replace('_', ' ')}"]
    for key, value in payload.items():
        lines.extend([f'## {_label(key)}', render_delivery(value, limit,
            separate_items=key in {'events', 'messages'})])
    return "\n".join(lines)


def render_notification(item):
    if not isinstance(item, dict):
        return '\n'.join(render_generic(item))
    if item.get('event') == 'query_completed' or 'query_id' in item and 'result' in item:
        return render_query_content(item)
    if item.get('event') == 'user_answer_received':
        lines = [f"### User answer · {item['answer_id']}"]
        if 'question' in item:
            lines.extend(['Question: ' + item['question'], 'Options:'])
            lines.extend(f"{i}. {option}" for i,option in enumerate(item['options'], 1))
        lines.extend(['Answer:', summarize_evidence('user_answer', item['result'])])
        return '\n'.join(lines)
    event = item.get('event')
    if event == 'report_replied':
        # Only a Validator replies, and only to an objection to its tests.
        tests = ', '.join(item['test_ids'])
        if item['kept']:
            return (f"### Objection answered · {item['report_id']}\n"
                    f"The Validator reviewed your objection to {tests} in validation {item['validation_id']} and kept "
                    f"the tests unchanged:\n{item['message']}\n"
                    'If that failure still applies, it is listed again under "Validation failures to address". Fix the '
                    'pipeline, or object again only with cells' +
                    (' not cited before.' if item.get('plain') else ' or Requirements not cited before.'))
        return (f"### Reply to a closed objection · {item['report_id']}\n"
                f"The Validator of {tests} adds:\n{item['message']}\n"
                'The objection was already closed; this reply changes nothing and needs no answer.')
    if event == 'report_resolved_by_profile':
        return (f"### Task Profile updated for report · {item['report_id']}\n"
                "The Profiler resolved this report by editing the Task Profile. "
                + ("Changed IDs: " + ', '.join(item.get('changed_ids', [])) + ". " if item.get('changed_ids') else "")
                + "Review the updated Task Profile; file a new report if the question remains open."
                + (' The objection you passed on with this report is closed. If the update changed knowledge your '
                   'tests use, they are listed under "Tests to review after task knowledge changed".'
                   if item['report'].get('related_test_report_ids') else ''))
    if event == 'assistant_finished':
        return (f"### Subagent report · {item['agent_id']}\n{item['message']}\n"
                'Selected Evidence: ' + (', '.join(item['evidence_ids']) or 'none'))
    if event == 'report_received':
        report = item['report']
        if report.get('kind') == 'test_review':
            # The objection itself, with its stored case, is listed under pending_disputes.
            return (f"### New objection · {report['report_id']}\n"
                    f"The Synthesizer objects to {', '.join(report['test_ids'])} in validation "
                    f"{report['validation_id']}. It is listed in full under \"Test objections to resolve\".")
        lines = [f"### Report · {report['report_id']}",
                 'From: ' + report['origin'], report['message']]
        for key in ('validation_id', 'test_ids', 'requirement_ids'):
            if key in report:
                lines.extend(render_generic({key: report[key]}))
        return '\n'.join(lines)
    title = {
        'agent_message': 'Message from another Agent', 'external_result': 'User answer received',
        'profile_changed': 'Task Profile changed', 'validation_failed': 'Validation failed',
        'test_work_remaining': 'Unfinished test work', 'task_review_remaining': 'Unfinished task verification', 'completion_feedback': 'Work still to complete',
        'assistant_failed': 'Subagent failed', 'test_disputed': 'New objection to your test',
        'test_merge_conflict': 'Test with conflicting versions', 'downstream_premises_unconfirmed': 'Work relies on hypothesis Facts',
    }.get(event, _label(event) if event else '')
    lines = _notice_lines({k:v for k,v in item.items() if k not in {'event', 'note', 'plain'}})
    if item.get('note'):
        lines.append(str(item['note']))
    return ('### ' + title + '\n' if title else '') + '\n'.join(lines)


def render_tool_result(result):
    """Render a tool result as readable prose instead of a JSON envelope."""
    if result is None:
        return "The operation completed without additional information."
    if isinstance(result, dict):
        # A query answer arrives as SQL plus the returned rows. Render it as the
        # table its own reader was written for instead of the generic walker.
        if isinstance(result.get("sql"), str) and ("result" in result or "error" in result):
            return render_query_content(result)
        if result.get("error"):
            failure = result["error"]
            detail = dict(failure, **result) if isinstance(failure, dict) else result
            if isinstance(failure, dict):
                failure = failure.get("error") or failure.get("message") or failure.get("stage") or "unknown failure"
            lines = ["The operation failed: " + str(failure)]
            recovery = {key: detail[key] for key in (
                "recovery", "current_test_files", "current_pipeline_file",
            ) if key in detail}
            if recovery:
                lines.extend(render_generic(recovery))
            if detail.get('note'):
                lines.append(str(detail['note']))
            return "\n".join(lines)
        if "ok" in result and "content" in result:
            return "Source query result:\n" + render_query_content(result['content'])
        # Some internal callbacks wrap an execution response under ``result``.
        # Keep that wrapper readable without exposing the response's raw rows.
        nested = result.get("result")
        if isinstance(nested, dict) and "ok" in nested and "content" in nested:
            prefix = []
            if result.get("request_id"):
                prefix.append(f"Request {result['request_id']}.")
            if result.get("evidence_id"):
                prefix.append(f"Evidence {result['evidence_id']}.")
            prefix.append("Source query result:")
            return " ".join(prefix) + "\n" + render_query_content(nested['content'])
        if "content" in result and isinstance(result.get("content"), str):
            if 'start_line' in result:
                return (f"Read from line {result['start_line']}; next_line: {result['next_line']}; "
                        f"total_lines: {result['total_lines']}\n" + result['content'])
            identity = ('\n'.join(render_generic({k:result[k] for k in ('test_id', 'revision', 'module') if k in result})) + '\n'
                        if 'test_id' in result else '')
            return identity + (f"Page at {result.get('offset', 0)}; next_offset: {result.get('next_offset')}; "
                    f"total_chars: {result.get('total_chars', len(result['content']))}\n" + result["content"])
        if "facts" in result and "requirements" in result:
            return render_profile(result, title="Relevant task profile")
        return render_system_feedback(result)
    if isinstance(result, str):
        return _redact_internal_text(result)
    return '\n'.join(render_generic(result))


def render_query_content(content):
    """Render original query observations before applying delivery limits."""
    if isinstance(content, dict) and 'sql' in content:
        sql = content['sql']
        fence = '`' * max(3, 1 + max((len(part) for part in re.findall('`+', sql)), default=0))
        lines = [f"### Query {content['query_id']} completed" if 'query_id' in content else '### Source query',
                 fence + 'sql', sql, fence]
        observation = content.get('result')
        if isinstance(observation, dict) and 'ok' in observation:
            envelope = observation
            observation = envelope.get('result')
        else:
            envelope = content
        if envelope.get('ok') is False:
            lines.append('Query failed: ' + str(envelope['error']))
        elif isinstance(observation, dict) and 'columns' in observation and 'rows' in observation:
            lines.append(f"Returned {len(observation['rows'])} rows. Original string values are quoted.")
            lines.extend(query_table_lines(observation))
        else:
            lines.extend(render_generic(observation))
        return '\n'.join(lines)
    if isinstance(content, dict) and 'stdout' in content and 'result' in content:
        content = dict(content)
        try:
            printed = json.loads(content['stdout'])
        except (TypeError, json.JSONDecodeError):
            pass
        else:
            content['stdout'] = printed
    return '\n'.join(render_generic(content))


def query_table_lines(table):
    """Compact rows without losing empty strings, whitespace or column names."""
    def cell(value):
        return (literal(value) if isinstance(value, str) else _scalar(value)).replace('|', '&#124;')
    yield '| ' + ' | '.join(cell(c) for c in table['columns']) + ' |'
    yield '| ' + ' | '.join('---' for c in table['columns']) + ' |'
    for row in table['rows']:
        yield '| ' + ' | '.join(cell(v) for v in row) + ' |'


def render_tool_feedback(result, memory, max_result_chars):
    """Deliver feedback directly; long feedback ends with a truncation notice."""
    text = render_tool_result(memory.model_record(result))
    return truncate_text(text, max_result_chars)


def render_checkpoint(checkpoint, limit=20000):
    lines = ["# Context checkpoint", checkpoint.get("instructions", "")]
    if checkpoint.get("assignment"):
        lines.extend(["", "## Assigned source analysis"] + render_generic(checkpoint["assignment"]))
    if checkpoint.get("profile"):
        lines.append(render_profile(checkpoint["profile"], limit=limit))
    if checkpoint.get("work_state"):
        lines.extend(["", "## Retained task obligations and feedback"])
        work = dict(checkpoint["work_state"])
        work.pop('active_failure_ids', None)
        profile = checkpoint.get('profile') or {}
        verification = work.get('verification')
        if verification and all(key in profile and profile[key] == value
                                for key, value in verification.items()):
            del work['verification']
        for key, value in work.items():
            lines.extend([f'### {_DELIVERY_LABELS.get(key, _label(key))}', render_delivery(value, limit)])
    if checkpoint.get("owned_artifact"):
        lines.extend(["", "## Owned artifact"])
        lines.append(render_delivery(checkpoint["owned_artifact"], limit))
    if checkpoint.get("received_events"):
        lines.extend(["", "## Received events"])
        lines.append(render_delivery(checkpoint["received_events"], limit, separate_items=True))
    if checkpoint.get("addressed_failures"):
        lines.extend(["", "## Addressed failures", render_delivery(checkpoint["addressed_failures"], limit, separate_items=True)])
    if checkpoint.get("reports"):
        lines.extend(["", "## Reports and objections you filed"])
        lines.append(render_delivery(checkpoint["reports"], limit, separate_items=True))
    if checkpoint.get("latest_operations"):
        lines.extend(["", "## Latest operations"])
        lines.append(render_delivery(checkpoint["latest_operations"], limit, separate_items=True))
    if checkpoint.get("source_queries"):
        lines.extend(["", "## Source query observations"])
        lines.append(render_delivery(checkpoint["source_queries"], limit, separate_items=True))
    return "\n".join(lines)


_TOKENIZER_LOCK = threading.Lock()


@lru_cache(maxsize=4)
def load_token_counter(identifier):
    """Cache tokenizer metadata files (never model weights) inside the workspace."""
    import httpx

    with _TOKENIZER_LOCK:
        root = Path(__file__).resolve().parents[3] / ".cache" / "tokenizers" / identifier
        root.mkdir(parents=True, exist_ok=True)
        for filename in ("tokenizer.json", "tokenizer_config.json"):
            path = root / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                response = httpx.get(
                    f"https://huggingface.co/{identifier}/resolve/main/{filename}",
                    follow_redirects=True,
                    timeout=60,
                )
                response.raise_for_status()
                tmp = path.with_name(f".{filename}.{os.getpid()}.{threading.get_ident()}.tmp")
                try:
                    tmp.write_bytes(response.content)
                    os.replace(tmp, path)
                finally:
                    tmp.unlink(missing_ok=True)
        return TokenCounter(root)


class TokenCounter:
    def __init__(self, root):
        from jinja2.sandbox import ImmutableSandboxedEnvironment
        from tokenizers import Tokenizer

        self.tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
        data = json.loads((root / "tokenizer_config.json").read_text(encoding="utf-8"))
        env = ImmutableSandboxedEnvironment(trim_blocks=True, lstrip_blocks=True)
        env.filters["tojson"] = lambda value, **kwargs: json.dumps(value, ensure_ascii=False, **kwargs)

        def raise_exception(message):
            raise ValueError(message)

        env.globals["raise_exception"] = raise_exception
        self.template = env.from_string(data["chat_template"])

    def count(self, messages, tools, effort):
        # Chat templates consume decoded tool arguments, unlike the wire format.
        normalized = copy.deepcopy(messages)
        for message in normalized:
            if message.get("content") is None:
                message["content"] = ""
            for call in message.get("tool_calls") or []:
                args = call["function"]["arguments"]
                if isinstance(args, str):
                    try:
                        call["function"]["arguments"] = json.loads(args)
                    except json.JSONDecodeError:
                        # Protocol recovery must still be budgetable and retain the error.
                        call["function"]["arguments"] = {"invalid_arguments": args}
        rendered = self.template.render(
            messages=normalized, tools=tools, add_generation_prompt=True,
            reasoning_effort=effort, enable_thinking=effort != "none",
        )
        return len(self.tokenizer.encode(rendered, add_special_tokens=False).ids)


DURABLE_EVENTS = {'user_answer_received', 'assistant_finished', 'assistant_failed', 'agent_message',
                  'report_received', 'report_replied', 'report_resolved_by_profile'}


class ContextMemory:
    """Only delivered knowledge enters this memory; pending inboxes stay private."""

    def __init__(self):
        self.batch = {}
        self.profile = None
        self.artifact = None
        self.full_artifact = None
        self.events = {}
        self.operations = {}
        self.addressed_failures = {}
        self.source_queries = {}
        self.reports = {}
        self.delivered_state = {}
        self.delivered_failures = {}
        self.assignment = None

    def evidence_manifest(self, record):
        result = self.model_record(record)
        return result

    def model_record(self, record):
        """Keep comparison snapshots in framework logs, outside role-readable archives."""
        fields = {'source_contents', 'fact_contents', 'source_content', 'declaration_content',
                  'task_id', 'benchmark', 'benchmark_source', 'checklist', 'user_profile',
                  'content_value', 'code_content', 'basis_content_key', 'read_content',
                  'construction_content', 'observation_content',
                  'input_contents', 'input_content', 'expected_content', 'generation_content', 'pipeline_content',
                  'pipeline_file_content', 'cache_key', 'cache_hit', 'duration_ms', 'signature',
                  'input_dir', 'output_dir', 'expected_path', 'record_path',
                  'cached_from', 'path', 'builder_path', 'content_ref', 'page_index', 'user_time_ms',
                  'branch_id', 'origin_branch', 'selected_branch', 'assumptions', 'assumption_ids', 'prediction_dependency',
                  'revision', 'pipeline_revision', 'tests_revision', 'reviewed_version', 'current_revision', 'retained_revision'}
        def project(value):
            if isinstance(value, dict):
                data_fields = {'content', 'expected', 'actual', 'inputs', 'outputs', 'sources',
                               'source_rows', 'result'}
                result = {k:copy.deepcopy(v) if k in data_fields else project(v)
                          for k,v in value.items() if k not in fields}
                if result.get('coverage') == 'conditional_answer':result['coverage'] = 'answer_to_question'
                return result
            if isinstance(value, list):
                return [project(v) for v in value]
            return copy.deepcopy(value)
        return project(record)

    def artifact_manifest(self, artifact):
        if artifact is None:
            return None
        if artifact["kind"] == "joint":
            return dict(kind="joint", pipeline=self.artifact_manifest(artifact["pipeline"]),
                        tests=self.artifact_manifest(artifact["tests"]))
        result = copy.deepcopy(artifact)
        if result['kind']=='pipeline':
            for field in ('basis_ids','target_ids','ready_target_ids','global_basis','revision'):
                result.pop(field,None)
            result['path']='pipeline.py'
        storage_fields = {"path", "builder_path", "code_content", "basis_content_key", "read_content"}
        for item in [result] + result.get("tests", []):
            if item.get('kind')=='test':
                for key in ('construction_content','observation_content','revision','basis_ids','target_ids','global_basis'):
                    item.pop(key,None)
            # Applicability is conveyed by needs_review; a silent numeric rebase
            # alone must not resend every unchanged test in the next work batch.
            item.pop('reviewed_version', None)
            for key in storage_fields:
                item.pop(key, None)
        if "cases" in result:
            result["cases"] = self.model_record(result["cases"])
        if result['kind']=='pipeline':result['file']='pipeline.py'
        if result['kind']=='tests':result.pop('revision',None)
        return result

    def feedback(self, record):
        return self.model_record(record)

    def remember_event(self, event):
        result = self.model_record(event)
        if isinstance(result.get('report'), dict) and result['report'].get('report_id'):
            self.reports[result['report']['report_id']] = copy.deepcopy(result['report'])
        if result.get('report_id') and result.get('message') and result.get('event') == 'report_replied':
            report = self.reports.get(result['report_id'])
            if report is not None:
                report.setdefault('replies', []).append(dict(sender=result.get('sender'), message=result['message']))
        if result['event'] in {'query_completed'}:
            self.source_queries[result['query_id']] = copy.deepcopy(result)
        record = result.get('validation')
        identity = (result['event'], record['validation_id'] if record else
                    next((result[key] for key in ('query_id', 'answer_id', 'test_id',
                         'result_id', 'request_id', 'validation_id', 'report_id') if key in result), result.get('message', result.get('agent_id', 'latest'))),
                    tuple(result.get('test_ids', [])))
        self.events[identity] = copy.deepcopy(result)
        return result

    def receive_execution_results(self, payload):
        return dict(events=[self.remember_event(event) for event in payload['events']])

    def receive_messages(self, payload):
        messages = []
        for message in payload['messages']:
            event = dict(message, event='query_completed' if 'query_id' in message else 'agent_message')
            messages.append(self.remember_event(event))
        return dict(messages=messages)

    def receive_batch(self, payload):
        result = copy.deepcopy(payload)
        previous_state = copy.deepcopy(self.delivered_state)
        for report in result.get('reports', []):
            self.reports[report['report_id']] = copy.deepcopy(report)

        # Current active failures are supplied afresh; never replay stale repair
        # instructions. Answers and messages stay for the compression checkpoint.
        self.events = {key: event for key, event in self.events.items() if key[0] in DURABLE_EVENTS}
        if "active_failures" in result:
            result["active_failures"] = [self.feedback(r) for r in result["active_failures"]]
        def evidence_previews(value):
            if isinstance(value, dict):
                if 'kind' in value and 'source_ref' in value and 'content' in value:
                    value.update(self.evidence_manifest(value))
                    for key in ('content_ref', 'page_index', 'content_value'):
                        value.pop(key, None)
                for child in value.values():
                    evidence_previews(child)
            elif isinstance(value, list):
                for child in value:
                    evidence_previews(child)
        evidence_previews(result)
        for key in ("pipeline", "tests"):
            if key in result:
                result[key] = self.artifact_manifest(result[key])
        if 'reports' in result:
            resolved = [g for g in result['reports'] if g['status'] == 'resolved']
            result['reports'] = [g for g in result['reports'] if g['status'] != 'resolved']
            if resolved:
                result['resolved_reports'] = resolved
        for event in result.get("events", []):
            if event.get('incoming_test') is not None:
                event['incoming_test'] = self.artifact_manifest(event['incoming_test'])
            record = event.get("validation")
            if record is not None:
                event["validation"] = self.feedback(record)
                if event['validation'] in result.get('active_failures', []):
                    event['validation_id'] = record['validation_id']
                    del event['validation']
            event.update(self.remember_event(event))
        self.batch = {k: copy.deepcopy(v) for k, v in result.items()
                      if k not in {"profile", "profile_diff", "task_information", "pipeline", "tests", "events",
                                   "profile_done", "_keep_tests"}}
        if 'active_failures' in result:
            current = {r['validation_id']:r for r in result['active_failures']}
            result['active_failure_ids'] = list(current)
            self.batch['active_failure_ids'] = list(current)
            cleared = sorted(self.delivered_failures.keys() - current.keys())
            if cleared:
                result['cleared_failure_ids'] = cleared
            result['active_failures'] = [r for vid,r in current.items() if self.delivered_failures.get(vid) != r]
            # No new diagnostics means no failure notification, not "all passed".
            # The full unresolved set stays in batch memory for compression.
            if not result['active_failures']:
                del result['active_failures']
            self.delivered_failures = copy.deepcopy(current)
        # Append only changes to bulky delivered state. The complete current
        # manifests remain in memory/checkpoints and the raw batch stays logged.
        for key in ('pipeline', 'tests', 'assistants', 'verification',
                    'decision_scopes', 'resolved_reports', 'pending_disputes', 'test_contract_errors', 'profile_conflicts'):
            if key not in result:
                continue
            value = result[key]
            previous = self.delivered_state.get(key)
            seen = key in self.delivered_state
            self.delivered_state[key] = copy.deepcopy(value)
            if seen and value == previous:
                del result[key]
            elif key == 'profile_conflicts':
                previous = previous or {}
                delta = dict(changed={nid:self.model_record(record) for nid,record in value.items() if previous.get(nid)!=record},
                             removed_ids=sorted(previous.keys()-value.keys()))
                del result[key]
                if delta['changed'] or delta['removed_ids']:result['profile_conflicts_update'] = delta
            elif seen and key == 'tests' and value is not None and previous is not None:
                old = {t['test_id']:t for t in previous['tests']}
                new = {t['test_id']:t for t in value['tests']}
                delta = {k:v for k,v in value.items() if k not in {'tests', 'cases'}}
                delta.update(changed_tests=[t for tid,t in new.items() if old.get(tid) != t],
                             removed_test_ids=sorted(old.keys() - new.keys()))
                if value['cases'] != previous['cases']:
                    delta.update(cases=value['cases'])
                result['tests_update'] = delta
                del result[key]
            elif seen and key=='verification':
                old,new=previous['statuses'],value['statuses']
                result['verification_update']=dict(statuses={nid:c for nid,c in new.items() if old.get(nid)!=c},
                    removed_ids=sorted(old.keys()-new.keys()),pending_reviews=value['pending_reviews'])
                del result[key]
            elif seen and key in {'assistants', 'decision_scopes', 'resolved_reports'}:
                id_key = {'assistants': 'agent_id', 'decision_scopes': 'requirement_id',
                          'resolved_reports': 'report_id'}[key]
                old = {item[id_key]:item for item in previous}
                new = {item[id_key]:item for item in value}
                result[key + '_update'] = dict(changed=[item for nid,item in new.items() if old.get(nid) != item],
                    removed_ids=sorted(old.keys() - new.keys()))
                del result[key]
        for key in ('reports', 'pending_external', 'pending_source_queries', 'pending_user_questions', 'source_coverage',
                    'affected_test_ids', 'test_merge_conflict_ids', 'uncovered_requirement_ids',
                    'active_failure_ids', 'requirement_id', 'profiler_finalized'):
            if key not in result:
                continue
            value = result[key]
            seen = key in self.delivered_state
            previous = self.delivered_state.get(key)
            self.delivered_state[key] = copy.deepcopy(value)
            if seen and previous == value or not seen and (value is None or value == [] or value == {} or value is False):
                del result[key]
        if 'profile' in result or 'profile_diff' in result or 'task_information' in result:
            result['events'] = [e for e in result.get('events', []) if e['event'] != 'profile_changed']
        if not result.get('events'):
            result.pop('events', None)
        if result.get('profile_diff') and not render_profile_diff(result['profile_diff']):
            del result['profile_diff']
        # Empty initial inventories carry no new work. A previously nonempty
        # inventory becoming empty remains an explicit clearing notification.
        for key in ('active_failures', 'pending_disputes', 'test_contract_errors', 'assistants',
                    'decision_scopes', 'pipeline', 'tests'):
            # A Validator must see that its owned test inventory is empty on
            # first assignment.  Dropping that explicit empty snapshot makes
            # the model infer that the delivery was incomplete and often
            # triggers an unnecessary read_test round-trip.
            empty_validator_tests = key == 'tests' and ('requirement_id' in result or result.get('_keep_tests'))
            if (key in result and not result[key] and key not in previous_state
                    and not self.delivered_failures and not empty_validator_tests):
                del result[key]
        result.pop('profile_done', None)
        result.pop('_keep_tests', None)
        # Failure membership is framework bookkeeping; diagnostics already
        # identify the failures requiring action. Do not resend a status list.
        result.pop('active_failure_ids', None)
        return self.model_record(result)

    def update_state(self, profile, artifact):
        # The scheduler supplies the role's frozen view, including its own writes.
        self.profile = copy.deepcopy(profile)
        self.artifact = self.artifact_manifest(artifact)
        self.full_artifact = copy.deepcopy(artifact)

    def tool_exchange(self, calls, results):
        for call in calls:
            name = call["function"]["name"]
            raw = call["function"]["arguments"]
            try:
                args = json.loads(raw)
            except json.JSONDecodeError:
                args = dict(invalid_arguments=raw)
            record = dict(name=name, arguments=self.model_record(args), result=results.get(call["id"], ""))
            self.operations[name] = record
            if name == 'query':
                self.source_queries[call["id"]] = record
            if name in {'dispute_test', 'reply'}:
                # Retain which failures have been addressed, including batched disputes.
                result = results.get(call["id"], "")
                try:
                    failed = isinstance(json.loads(result), dict) and "error" in json.loads(result)
                except json.JSONDecodeError:
                    failed = result.startswith(("ERROR:", "The operation failed:"))
                if not failed:
                    key = ((name, args.get('report_id'), args.get('message')) if name == 'reply' else
                           (name, args.get("validation_id"), tuple(args.get("test_ids", []))))
                    self.addressed_failures[key] = record

    def checkpoint(self, include_code=False):
        profile = copy.deepcopy(self.profile)
        if profile:
            profile['evidence'] = {eid:self.evidence_manifest(e) for eid,e in profile['evidence'].items()}
        return self.model_record(dict(event="context_checkpoint", assignment=self.assignment, profile=profile,
                    work_state=self.batch, owned_artifact=self.full_artifact if include_code else self.artifact,
                    received_events=list(self.events.values()), reports=list(self.reports.values()),
                    latest_operations=list(self.operations.values()),
                    addressed_failures=list(self.addressed_failures.values()),
                    source_queries=list(self.source_queries.values()),
                    instructions="This checkpoint summarizes already-delivered history after context compression; it is not a new task or a request to repeat completed operations. Resume from retained task knowledge, owned work, unresolved questions and failure decisions. Explicit truncation means omitted content, not absence. Failures removed from your list need no action unless they return. The delivery timing and tool access defined in your role instructions remain unchanged; retrieve missing relevant content only through your tools."))


def latest_exchange(messages):
    """Retain a whole assistant/tool exchange, never a dangling tool reply."""
    for index in range(len(messages) - 1, 1, -1):
        if messages[index]["role"] == "assistant":
            tail = messages[index:]
            expected = {c["id"] for c in tail[0].get("tool_calls", [])}
            actual = {m["tool_call_id"] for m in tail if m["role"] == "tool"}
            if expected != actual:
                raise ValueError("context compression requires completed tool exchanges")
            # The checkpoint already contains delivered work batches. Replaying an
            # older profile diff after it would reapply a superseded update.
            return copy.deepcopy([m for m in tail if m["role"] in {"assistant", "tool"}
                                  or m.get("content", "").startswith("Tool protocol error:")])
    return []
