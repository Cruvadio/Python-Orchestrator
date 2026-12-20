"""Bounded local discovery and short MCP responses."""

import codecs
from hashlib import sha256
import re


PAGE = 8000


def summary(report):
    def checks(row):
        return {c['name']: c['status'] for c in row.get('checks', [])}

    baseline = report.get('baseline')
    result = {
        'status': report['status'],
        'baseline': checks(baseline) if baseline else None,
        'attempts': [
            {'model': a.get('model', report.get('model')),
             'worker': a.get('worker'), 'checks': checks(a)}
            for a in report.get('attempts', [])
        ],
        'has_patch': bool(report.get('diff_stat')),
    }
    if report.get('pro_review'):
        result['pro_review'] = {
            k: v for k, v in report['pro_review'].items()
            if k in ('accepted', 'cost_rub', 'status')
        }
    if report.get('quality'):
        from orchestrator_quality import brief
        result['quality'] = brief(report['quality'])
    for key in ('learning', 'elapsed_seconds', 'patch_sha256', 'cost_rub', 'stop_reason',
                'cost_incomplete', 'review', 'applied', 'cleaned', 'commit'):
        if report.get(key) is not None:
            result[key] = report[key]
    return result


def page(data, offset):
    if not 0 <= offset <= len(data):
        raise ValueError('Offset outside selected diff')
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    block = data[offset:offset + PAGE]
    more = offset + len(block) < len(data)
    text = decoder.decode(block, final=not more)
    pending, _ = decoder.getstate()
    end = offset + len(block) - len(pending)
    return {'diff': text, 'offset': offset,
            'next_offset': end if more else None}


def header_path(raw):
    # Git quotes paths with non-ASCII bytes using C octal escapes.
    raw = raw.rstrip(b'\t')
    if raw.startswith(b'"'):
        raw = codecs.escape_decode(raw[1:-1])[0]
    return raw[2:].decode('utf-8') if raw.startswith((b'a/', b'b/')) else None


def relevant(data, file, hunk, offset):
    for section in re.split(rb'(?m)(?=^diff --git )', data):
        parts = re.split(rb'(?m)(?=^@@ )', section)
        if len(parts) < 2:
            continue
        paths = re.findall(rb'(?m)^(?:---|\+\+\+) (.+)$', parts[0])
        if {header_path(p) for p in paths} - {None} != {file}:
            continue
        if hunk is not None and not 1 <= hunk < len(parts):
            raise ValueError('Invalid hunk number (starts at 1)')
        selected = section if hunk is None else parts[0] + parts[hunk]
        return {
            'file': file, 'hunk': hunk, 'hunks': len(parts) - 1,
            'partial': True, 'patch_sha256': sha256(data).hexdigest(),
            **page(selected, offset),
        }
    raise ValueError('No matching text diff. Use get_task_diff.')
