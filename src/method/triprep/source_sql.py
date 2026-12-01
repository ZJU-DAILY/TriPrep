"""Raw-text source database and explicit read-only query execution."""
from __future__ import annotations
import csv
from pathlib import Path
import sys
import duckdb
import pandas as pd


def _ensure_large_csv_limit():
    limit = min(sys.maxsize, 2**31 - 1)
    if csv.field_size_limit() < limit:
        csv.field_size_limit(limit)


def identifier(value):
    return '"' + value.replace('"', '""') + '"'


def build_database(path, input_dir, sources, *, cancellation=None):
    """Import original strings, including empty physical rows, without type inference."""
    _ensure_large_csv_limit()
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    metadata = {}
    if path.exists():
        path.unlink()
    wal = path.with_name(path.name + '.wal')
    if wal.exists():
        wal.unlink()
    with duckdb.connect(str(path)) as db:
        db.execute('BEGIN TRANSACTION')
        for source in sources:
            if cancellation is not None:cancellation.check()
            with (Path(input_dir) / source['filename']).open(encoding='utf-8-sig', newline='') as handle:
                reader = csv.reader(handle)
                columns = next(reader, None)
                if not columns:
                    raise ValueError(f"Source CSV has no header row: {source['filename']}")
                row_column = '_row_id'
                while row_column in columns:
                    row_column += '_'
                table = identifier(source['table_id'])
                db.execute('CREATE TABLE ' + table + ' (' + identifier(row_column) + ' BIGINT, ' +
                           ', '.join(identifier(c) + ' VARCHAR NOT NULL' for c in columns) + ')')
                buffer, count = [], 0
                for count, row in enumerate(reader, 1):
                    if len(row) > len(columns):
                        raise ValueError('Source row has more fields than its header')
                    buffer.append([count] + row + [''] * (len(columns) - len(row)))
                    if len(buffer) == 10000:
                        if cancellation is not None:cancellation.check()
                        db.append(source['table_id'], pd.DataFrame.from_records(buffer, columns=[row_column] + columns))
                        buffer.clear()
                if buffer:
                    db.append(source['table_id'], pd.DataFrame.from_records(buffer, columns=[row_column] + columns))
            # Keep metadata for every imported table, including empty tables.
            # The position column may acquire a suffix to avoid a source name.
            metadata[source['table_id']] = dict(columns=columns, rows=count, row_column=row_column)
        db.execute('COMMIT')
    if cancellation is not None:cancellation.check()
    return metadata


def query(database, statement):
    """Real read-only execution; stdout from arbitrary scripts never becomes Evidence."""
    with duckdb.connect(str(database), read_only=True, config={'enable_external_access': False}) as db:
        statements = db.extract_statements(statement)
        if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
            raise ValueError('Source analysis accepts one SELECT/WITH query per execution')
        cursor = db.execute(statement)
        result=dict(columns=[c[0] for c in cursor.description], rows=cursor.fetchall())
        return result

