"""Task content allowed in agent sessions and executable artifacts."""
from __future__ import annotations

from copy import deepcopy


def execution_task(task):
    """Keep table I/O declarations; experiment identity stays with the owner."""
    return {
        'source_tables': [{key: source[key] for key in ('table_id', 'filename')}
                          for source in task['source_tables']],
        'target_schemas': [dict(target_id=target['target_id'], columns=[
            {key: column[key] for key in ('name', 'type')} for column in target['columns']])
            for target in task['target_schemas']],
    }


def agent_task(task, **metadata):
    """Project public task content before it enters any role's session."""
    result = execution_task(task)
    result['instruction'] = task['instruction']
    for key in ('source_columns', 'source_metadata', 'source_file_access'):
        if key in metadata:
            result[key] = deepcopy(metadata[key])
    return result
