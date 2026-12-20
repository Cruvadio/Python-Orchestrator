"""Local, revocable examples derived from accepted Python patches."""

import ast
import re
from collections import Counter
from pathlib import Path
from subprocess import SubprocessError
from tempfile import TemporaryDirectory

from orchestrator import (
    check_digest,
    git,
    read_object,
    run_environment,
    safe_worker_path,
)
from orchestrator_feedback import field, public
from orchestrator_review import archive, inspect_patch
from orchestrator_router import SENSITIVE_PATH

ERRORS = {
    'KeyError',
    'IndexError',
    'AssertionError',
    'AttributeError',
    'TypeError',
    'ValueError',
    'NameError',
    'RuntimeError',
    'ZeroDivisionError',
    'StopIteration',
    'digit_limit',
    'broad_exception',
    'mutable_default',
    'silent_exception',
    'dynamic_code',
    'syntax_error',
    'unreadable_python',
}
INVALID = (
    OSError,
    SubprocessError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    IndexError,
    SyntaxError,
    RecursionError,
    RuntimeError,
)


def categories(report):
    """Count each class at most once per run, including failed attempts."""
    kinds = {issue['rule'] for issue in report.get('quality', {}).get('issues', [])}
    for attempt in report['attempts']:
        kinds.update(item['error'] for item in attempt.get('diagnostics', []))
        if attempt.get('worker') != 'passed':
            kinds.add('worker_failed')
        if any(c['status'] != 'passed' for c in attempt.get('checks', [])):
            kinds.add('checks_failed')
    if report['status'] in ('no_changes', 'cancelled', 'baseline_failed'):
        kinds.add(report['status'])
    return kinds & (
        ERRORS
        | {
            'checks_failed',
            'worker_failed',
            'no_changes',
            'cancelled',
            'baseline_failed',
        }
    )


def passed(report):
    names = report['check_names']

    def green(stage):
        return [c['name'] for c in stage['checks']] == names and all(
            c['status'] == 'passed' for c in stage['checks']
        )

    baseline = report.get('baseline')
    return bool(
        names
        and report['status'] == 'ready_for_review'
        and baseline
        and baseline['status'] == 'passed'
        and green(baseline)
        and report['attempts']
        and report['attempts'][-1]['worker'] == 'passed'
        and green(report['attempts'][-1])
    )


def confirmed(folder, report):
    def receipt(name):
        path = folder / name
        if path.is_symlink():
            raise ValueError('Redirected receipt')
        return read_object(path) if path.exists() else {}

    sha = report['patch_sha256']
    review = receipt('review.json')
    if review.get('decision') == 'rework':
        return False
    choice = receipt('learning.json')
    if (folder / 'learning.json').exists():
        return (
            choice.get('enabled') is True
            and choice.get('patch_sha256') == sha
            and choice.get('base_commit') == report['base_commit']
        )
    applied = receipt('applied.json')
    return (
        applied.get('patch_sha256') == sha
        and applied.get('repo') == report['repo']
        and applied.get('base_commit') == report['base_commit']
    ) or (review.get('decision') == 'accepted' and review.get('patch_sha256') == sha)


def functions(data):
    if len(data) > 262144:
        raise ValueError('Large source')
    module = ast.parse(data.decode('utf-8-sig'))
    return {
        f.name: f
        for f in ast.walk(module)
        if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def shapes(fn):
    for node in ast.walk(fn):
        pair = field(node)
        if pair:
            yield f"{pair[0]}['{pair[1]}']"
        if isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and public(func.value.id)
                and public(func.attr)
            ):
                yield f'{func.value.id}.{func.attr}(...)'


def extract(repo, base, files, folder, report):
    """Reconstruct only from verified bytes. Never execute archived code."""
    old = report['base_commit']
    if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', old):
        raise ValueError('Invalid revision')
    data = archive(folder, report)
    if len(data) > 262144:
        raise ValueError('Large patch')
    with TemporaryDirectory() as temp:
        patch = Path(temp) / 'approved.patch'
        patch.write_bytes(data)
        env = dict(
            run_environment(),
            GIT_INDEX_FILE=str(Path(temp) / 'index'),
            GIT_LITERAL_PATHSPECS='1',
        )

        def read(*args):
            return git(repo, *args, env=env)

        changed = inspect_patch(repo, old, set(files), patch, env)
        if old != base:
            paths = (
                read('diff', '--name-only', '-z', '--no-renames', old, base, '--')
                .decode()
                .split('\0')
            )
            if any(
                p and p not in changed and not p.endswith(('.md', '.rst'))
                for p in paths
            ):
                return None
            if set(paths).intersection(changed) and read(
                'diff', '--cached', '--name-only', base, '--', *changed
            ):
                return None
        hints = set()
        for name in changed:
            if not name.endswith('.py'):
                continue
            before = functions(read('show', old + ':' + name))
            after = functions(read('show', ':' + name))
            current = functions(read('show', base + ':' + name))
            visible = {s for fn in current.values() for s in shapes(fn)}
            failures = [
                (d.get('test'), d.get('key'))
                for a in report['attempts'][:-1]
                for d in a.get('diagnostics', [])
                if d.get('file') == name and d.get('error') == 'KeyError'
            ]
            for key, fn in after.items():
                if key in before and ast.dump(fn) == ast.dump(before[key]):
                    continue
                used = set(shapes(fn)) & visible
                fields = {field(n) for n in ast.walk(fn) if field(n)}
                failed_keys = {bad for test, bad in failures if test == key}
                if failed_keys:
                    if len(fields) != 1 or None in failed_keys:
                        continue
                    var, label = fields.pop()
                    example = f"{var}['{label}']"
                    if label not in failed_keys and example in used:
                        hints.add('KeyError: check the field against ' + example)
                elif used:
                    hints.add('Accepted usage: ' + min(used))
        repair = report.get('quality', {}).get('repair') or {}
        if (
            repair.get('accepted') is True
            and repair.get('rule') == 'digit_limit'
            and repair.get('file') in changed
        ):
            hints.add('Check long digit strings before integer conversion.')
        return hints


def lessons(runs, settings, entry, repo, alias, base, files, names, task_type, goal):
    result = {
        'matched': 0,
        'errors': {},
        'stale': 0,
        'unconfirmed': 0,
        'invalid': 0,
        'confirmed': 0,
        'examples': [],
    }
    if (
        settings.get('learning', True) is not True
        or entry.get('learning', True) is not True
        or not task_type
        or not files
        or set(files) - set(entry.get('worker_files') or [])
        or any(not safe_worker_path(p) or SENSITIVE_PATH.search(p) for p in files)
    ):
        return dict(result, disabled=True)
    digest = check_digest(entry, names)
    counts = Counter()
    candidates = {}
    inspected = 0
    history = sorted(
        runs.glob('orchestrator-*/report.json'),
        key=lambda p: p.stat().st_mtime_ns,
        reverse=True,
    )
    if len(history) > 200:
        result['truncated'] = True
    for path in history[:200]:
        folder = path.parent
        if not re.fullmatch('orchestrator-[a-f0-9]{12}', folder.name):
            continue
        try:
            if path.resolve() != path or path.stat().st_size > 1048576:
                continue
            row = read_object(path)
            if (
                row.get('id') != folder.name
                or row.get('repo') != alias
                or row.get('repository_path') != str(repo.resolve())
                or row.get('isolation') != 'docker'
                or set(row.get('worker_files') or []) != set(files)
                or row.get('route', {}).get('routing', {}).get('task_type') != task_type
            ):
                continue
            result['matched'] += 1
            counts.update(categories(row))
            if not passed(row) or not confirmed(folder, row):
                result['unconfirmed'] += 1
                continue
            if row.get('check_digest') != digest or row['check_names'] != names:
                result['stale'] += 1
                continue
            if inspected >= 5:
                result['truncated'] = True
                continue
            inspected += 1
            hints = extract(repo, base, files, folder, row)
            if hints is None:
                result['stale'] += 1
                continue
            result['confirmed'] += 1
            for hint in sorted(hints):
                candidates.setdefault(
                    hint,
                    {
                        'run_id': folder.name,
                        'patch_sha256': row['patch_sha256'],
                        'hint': hint,
                    },
                )
        except INVALID:
            result['invalid'] += 1
    result['errors'] = dict(sorted(counts.items()))
    words = set(re.findall('[a-z0-9]+', goal.lower()))

    def rank(hint):
        return (
            hint.startswith('KeyError:'),
            len(words.intersection(re.findall('[a-z0-9]+', hint.lower()))),
        )

    result['examples'] = [
        candidates[h] for h in sorted(candidates, key=rank, reverse=True)[:3]
    ]
    return result
