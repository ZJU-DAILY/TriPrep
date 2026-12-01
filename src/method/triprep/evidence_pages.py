"""Indexed UTF-8 Evidence pages; offsets count characters, not bytes."""
from __future__ import annotations

import json
import re
from pathlib import Path

PAGE_CHARS = 16384


def lines(value, indent=0):
    """Stream generic rendering without building a full text copy."""
    from method.triprep.context import markdown_lines, query_table_lines
    if isinstance(value, dict) and 'columns' in value and 'rows' in value:
        yield from query_table_lines(value)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key == 'sql':
                fence = '`' * max(3, 1 + max((len(part) for part in re.findall('`+', item)), default=0))
                yield fence + 'sql'
                yield item
                yield fence
            elif isinstance(item, (dict, list)):
                yield '## ' + key.replace('_', ' ').capitalize()
                yield from lines(item, indent)
            else:
                yield from markdown_lines({key: item}, indent)
    else:
        yield from markdown_lines(value, indent)


def write_pages(root, content):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    buffer, total, number = '', 0, 0

    def emit(text):
        nonlocal buffer, total, number
        total += len(text)
        for start in range(0, len(text), PAGE_CHARS):
            buffer += text[start:start + PAGE_CHARS]
            while len(buffer) >= PAGE_CHARS:
                (root / f'{number:08d}.txt').write_text(buffer[:PAGE_CHARS], encoding='utf-8', newline='')
                buffer = buffer[PAGE_CHARS:]
                number += 1

    for line in lines(content): emit(line + '\n')
    if buffer:
        (root / f'{number:08d}.txt').write_text(buffer, encoding='utf-8', newline='')
    index = root / 'index.json'
    index.write_text(json.dumps(dict(total_chars=total, page_chars=PAGE_CHARS),
                               ensure_ascii=False), encoding='utf-8')
    return str(index.resolve())


def read_page(index_path, offset, limit):
    if offset < 0: raise ValueError('offset must be nonnegative')
    index_path = Path(index_path)
    index = json.loads(index_path.read_text(encoding='utf-8'))
    start, total = 0, index['total_chars']
    if offset > total: raise ValueError(f'offset exceeds selected Evidence length {total}')
    end = min(total, offset + limit)
    result, position = [], start + offset
    while position < start + end:
        page, within = divmod(position, index['page_chars'])
        with (index_path.parent / f'{page:08d}.txt').open(encoding='utf-8', newline='') as handle:
            text = handle.read()
        take = min(len(text) - within, start + end - position)
        if take <= 0: raise ValueError('Evidence page is incomplete')
        result.append(text[within:within + take])
        position += take
    return dict(content=''.join(result), offset=offset, next_offset=end if end < total else None,
                total_chars=total)
