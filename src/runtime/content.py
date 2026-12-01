"""Exact reversible content keys and independent opaque IDs; no hashing."""
import base64
import json
import re
import threading
from pathlib import Path


def content_key(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def file_content(path):
    return base64.b64encode(Path(path).read_bytes()).decode('ascii')


_ids = {}
_lock = threading.Lock()
_named_ids = {}
_named_counts = {}


def reference_name(label):
    """Readable file-safe names; the label carries purpose, never content digests."""
    return re.sub(r'[^\w.-]+', '-', str(label), flags=re.ASCII).strip('-.') or 'details'


def named_id(value, label):
    """Register exact content under a readable purpose and a local ordinal."""
    label = reference_name(label)
    key = (label, content_key(value))
    with _lock:
        if key not in _named_ids:
            _named_counts[label] = _named_counts.get(label, 0) + 1
            _named_ids[key] = f'{label}-{_named_counts[label]}'
        return _named_ids[key]


def content_id(value):
    """Deduplicate exact values within this process; IDs encode no content."""
    key = content_key(value)
    with _lock:
        if key not in _ids:
            _ids[key] = 'i' + str(len(_ids) + 1)
        return _ids[key]
