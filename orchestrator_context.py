"""Bounded local discovery and short MCP responses."""

import ast
import codecs
from hashlib import sha256
from pathlib import PurePosixPath
import re

from orchestrator import git, run_environment


MAX_FILES = 64
MAX_BLOB = 256 * 1024
PAGE = 8000


def words(value):
    return {w for w in re.findall(r'[^\W_]+', value.casefold()) if len(w) > 2}


def python_names(repo, base, path):
    env = run_environment()
    ref = f'{base}:{path}'
    if int(git(repo, 'cat-file', '-s', ref, env=env)) > MAX_BLOB:
        return None
    try:
        source = git(repo, 'cat-file', 'blob', ref, env=env)
        tree = ast.parse(source.decode('utf-8-sig'))
    except (SyntaxError, ValueError, RecursionError, LookupError):
        return None
    definitions, imports = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            definitions.update(words(node.name))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split('.')[-1])
            imports.update(alias.name.split('.')[-1] for alias in node.names)
    return definitions, imports


def discover(repo, base, paths, goal, seeds, limit):
    """Rank paths, symbols and one-hop Python import candidates."""
    terms = words(goal)
    scores = {p: len(terms & words(p)) * 3 for p in paths}
    ordered = sorted(paths, key=lambda p: (p not in seeds, -scores[p], p))
    names = {}
    skipped = 0
    for path in ordered[:MAX_FILES]:
        if not path.endswith('.py'):
            continue
        result = python_names(repo, base, path)
        if result is None:
            skipped += 1
            continue
        definitions, imports = result
        scores[path] += len(terms & definitions) * 2
        names[path] = imports
    roots = seeds or sorted(
        (p for p in ordered if scores[p]), key=lambda p: -scores[p],
    )[:3]
    stems = {PurePosixPath(p).stem for p in roots} - {'__init__'}
    dependencies = set().union(*(names.get(p, set()) for p in roots))
    links = {}
    for p in ordered:
        stem = PurePosixPath(p).stem
        if p in seeds:
            links[p] = 'selected'
        elif stem in dependencies:
            links[p] = 'import'
        elif names.get(p, set()) & stems:
            links[p] = 'imports_target'
        elif (stem.removeprefix('test_').removesuffix('_test') in stems
              and stem not in stems):
            links[p] = 'test_name'
        if p in links:
            scores[p] += 5
    matches = sorted((p for p in ordered if scores[p]),
                     key=lambda p: (p not in seeds, -scores[p], p))
    return {
        'candidates': [
            {'file': p, 'match': links.get(p, 'keyword'),
             'test': bool(re.search(r'(^|/)(tests?/|test_)|_test\.py$', p))}
            for p in matches[:limit]
        ],
        'more': max(0, len(matches) - limit),
        'partial': bool(skipped or len(paths) > MAX_FILES),
    }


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
    for key in ('elapsed_seconds', 'patch_sha256', 'cost_rub', 'stop_reason',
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
