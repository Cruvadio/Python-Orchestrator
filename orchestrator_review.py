"""Local checks and guarded application of archived task patches."""

import ast
from hashlib import sha256
from pathlib import Path
import re
import shutil
import subprocess
import sysconfig
from tempfile import TemporaryDirectory

from orchestrator_assertions import review_request, row_issues
from orchestrator import (
    check_digest, check_field, config_path, configured_repositories,
    git, read_object,
    resolve_base, run_environment, safe_worker_path, snapshot,
)


DEPENDENCY = re.compile(
    r'(requirements.*\.txt|constraints.*\.txt|pyproject\.toml|setup\.py|'
    r'setup\.cfg|pipfile|.*\.lock|package.*\.json|pnpm-lock\.yaml|'
    r'go\.(mod|sum)|cargo\.toml|pom\.xml|.*\.gradle(?:\.kts)?|'
    r'composer\.json|gemfile|\.git.*|\.npmrc|\.pypirc|.*\.(key|pem|pfx|p12))',
    re.I,
)
SECRET = re.compile(
    r'-----BEGIN [\w ]*PRIVATE KEY-----|(?:sk-|gh[pousr]_|github_pat_)'
    r'[\w-]{16,}|AKIA[A-Z0-9]{16}|Bearer\s+[\w.-]{12,}|'
    r"""(?:api[_-]?key|password|passwd|secret|token)["']?\s*[:=]\s*"""
    r"""["']?[^\s"']{6,}""", re.I,
)


def target(config, report):
    settings = read_object(config)
    entry = configured_repositories(settings).get(report['repo'])
    if not entry or not report.get('repository_path'):
        raise ValueError('Missing repository binding. Run a new task.')
    repo = config_path(entry['path'], config.parent, 'repository')
    if (repo != Path(report['repository_path'])
            or git(repo, 'rev-parse', '--show-prefix',
                   env=run_environment()).strip()):
        raise ValueError('Repository path changed')
    return repo, entry


def archive(folder, report):
    path = folder / 'changes.patch'
    if path.resolve() != path or str(path) != report.get('patch'):
        raise ValueError('Unexpected patch path')
    data = path.read_bytes()
    if sha256(data).hexdigest() != report.get('patch_sha256'):
        raise ValueError('Patch checksum mismatch')
    return data


def inspect_patch(repo, base, allowed, patch, env):
    # Parse paths and modes with Git, without touching the actual index.
    git(repo, 'read-tree', base, env=env)
    git(repo, 'apply', '--cached', '--whitespace=nowarn', str(patch), env=env)
    raw = git(repo, 'diff', '--cached', '--raw', '-z', '--no-renames',
              '--no-ext-diff', base, '--', env=env)
    fields = raw.decode('utf-8').split('\0')
    files = []
    for meta, name in zip(fields[::2], fields[1::2]):
        old, new, _, _, status = meta.split()
        if (status != 'M' or old != ':' + new
                or new not in ('100644', '100755')):
            raise ValueError('Only edits to existing regular files allowed')
        if name not in allowed or not safe_worker_path(name):
            raise ValueError('Change outside selected files')
        if DEPENDENCY.fullmatch(Path(name).name):
            raise ValueError('Dependency or sensitive file requires review')
        path = repo / name
        if path.resolve() != path or not path.is_file():
            raise ValueError('Missing file or redirected path')
        files.append(name)
    if not files:
        raise ValueError('Empty patch')
    return files


def appended_tests(before, after, names):
    """Relocate plain top-level insertions only if the rest is identical."""
    if after.startswith(before):
        return after
    lines = after.splitlines(keepends=True)
    functions = [n for n in ast.parse(after).body
                 if isinstance(n, ast.FunctionDef) and n.name in names]
    if (len(functions) != len(names)
            or {n.name for n in functions} != set(names)
            or any(n.decorator_list for n in functions)):
        raise ValueError('Unexpected inserted functions')
    parts = []
    for fn in reversed(functions):
        start, end = fn.lineno - 1, fn.end_lineno
        parts.append(''.join(lines[start:end]))
        if lines[end:end + 2] == ['\n', '\n']:
            end += 2
        del lines[start:end]
    if ''.join(lines) != before:
        raise ValueError('Review changes to existing tests separately')
    return before + '\n\n' + '\n\n'.join(reversed(parts))


def test_review_input(config, folder, report, names, *, relocate=False,
                      scope=None):
    """Derive review input from the archived diff in a private index."""
    repo, entry = target(config, report)
    allowed = set(entry.get('worker_files') or [])
    allowed &= set(report.get('worker_files') or [])
    data = archive(folder, report)
    if (len(allowed) != 1 or len(data) > 64000
            or report['status'] not in ('ready_for_review', 'checks_failed')
            or not 1 <= len(names) <= 10
            or any(not re.fullmatch(r'test_\w+', n) for n in names)
            or any(SECRET.search(line) for line in data.decode().splitlines()
                   if line.startswith('+'))):
        raise ValueError('Outside scoped test review')
    base = report['base_commit']
    with TemporaryDirectory(dir=folder) as temp:
        patch = Path(temp) / 'verified.patch'
        patch.write_bytes(data)
        private = dict(run_environment(), GIT_INDEX_FILE=str(Path(temp)
                                                              / 'index'))
        name, = inspect_patch(repo, base, allowed, patch, private)
        if not re.fullmatch(r'(?:.*/)?test_\w+\.py', name):
            raise ValueError('Expected a pytest module')
        before = git(repo, 'show', base + ':' + name, env=private).decode()
        after = git(repo, 'show', ':' + name, env=private).decode()
    if relocate:
        after = appended_tests(before, after, names)
    if not after.startswith(before):
        raise ValueError('Review changes to existing tests separately')
    return review_request(
        after[len(before):], names, report['goal'], report['acceptance'],
        report['attempts'][-1].get('diagnostics'), scope=scope,
    )


def file_hashes(repo, files):
    hashes = {}
    for name in files:
        path = repo / name
        if path.resolve() != path or not path.is_file():
            raise ValueError('Missing file or redirected path')
        hashes[name] = sha256(path.read_bytes()).hexdigest()
    return hashes


def commit_applied(config, folder, report, message):
    receipt = folder / 'applied.json'
    if not receipt.is_file():
        raise ValueError('Apply the reviewed patch first')
    applied = read_object(receipt)
    if not applied.get('file_hashes'):
        raise ValueError('Application receipt has no file hashes')
    for key in ('patch_sha256', 'base_commit', 'repo'):
        if applied.get(key) != report.get(key):
            raise ValueError('Application receipt does not match the report')
    repo, entry = target(config, report)
    data = archive(folder, report)
    allowed = set(report.get('worker_files') or [])
    allowed &= set(entry.get('worker_files') or [])
    base = report['base_commit']
    env = dict(run_environment(), GIT_LITERAL_PATHSPECS='1')
    if resolve_base(repo, 'HEAD', env) != base:
        raise ValueError('HEAD changed since applying the patch')
    with TemporaryDirectory(dir=folder) as temp:
        patch = Path(temp) / 'verified.patch'
        patch.write_bytes(data)
        private = dict(env, GIT_INDEX_FILE=str(Path(temp) / 'index'))
        files = inspect_patch(repo, base, allowed, patch, private)
        if files != applied.get('files'):
            raise ValueError('Applied files do not match the patch')
        expected = git(repo, 'write-tree', env=private).strip()
        git(repo, 'add', '-u', '--', *files, env=private)
        if (git(repo, 'write-tree', env=private).strip() != expected
                or file_hashes(repo, files) != applied['file_hashes']):
            raise ValueError('Target files changed after applying the patch')
        if git(repo, 'diff', '--cached', '--name-only', base, '--',
               *files, env=env):
            raise ValueError('Staged changes in target files')
        git(repo, 'commit', '--only', '-m', message, '--', *files, env=env)
    commit = resolve_base(repo, 'HEAD', env)
    tree = git(repo, 'rev-parse', f'{commit}^{{tree}}', env=env).strip()
    parent = git(repo, 'rev-list', '--parents', '-n', '1', commit, env=env)
    if tree != expected or parent.decode().split() != [commit, base]:
        raise ValueError(f'Commit {commit} differs from reviewed patch')
    return {'commit': commit, 'files': files,
            'patch_sha256': applied['patch_sha256']}


def added_tests(before, after, expected, calls):
    """Only plain appended pytest functions. Never execute candidate code."""
    if not after.startswith(before) or len(after) - len(before) > 16000:
        raise ValueError('Only small append-only test additions allowed')
    suffix = after[len(before):]
    if len(suffix.splitlines()) > 160 or re.search(
        r'#.*(?:noqa|type:|ruff:|pragma:)', suffix, re.I,
    ):
        raise ValueError('Large patch or suppression directive')
    old = ast.parse(before)
    new = ast.parse(after)
    additions = new.body[len(old.body):]
    if (not expected or len(set(expected)) != len(expected)
            or len(additions) != len(expected)
            or any(not isinstance(n, ast.FunctionDef) for n in additions)
            or {n.name for n in additions} != set(expected)
            or any(getattr(n, 'name', '') in expected for n in old.body)
            or any(ast.dump(a) != ast.dump(b)
                   for a, b in zip(old.body, new.body))):
        raise ValueError('Expected exactly the requested new tests')
    for fn in additions:
        issues = row_issues(fn)
        if issues:
            raise ValueError(f'{fn.name}: {issues[0]}')
        if (not fn.name.startswith('test_') or fn.decorator_list
                or fn.returns or fn.args.defaults or fn.args.kw_defaults
                or getattr(fn, 'type_params', [])
                or any(a.annotation for a in ast.walk(fn.args)
                       if isinstance(a, ast.arg))):
            raise ValueError('Unsafe test signature')
        if not any(
            isinstance(n, ast.Assert) and isinstance(n.test, ast.Compare)
            and len(n.test.ops) == 1
            and isinstance(n.test.ops[0], (ast.Eq, ast.Is))
            and any(isinstance(x, (ast.Name, ast.Call))
                    for x in ast.walk(n.test.left))
            and ast.dump(n.test.left) != ast.dump(n.test.comparators[0])
            for n in fn.body
        ):
            raise ValueError('Missing direct comparison assertion')
        for node in ast.walk(fn):
            if isinstance(node, ast.ImportFrom) and (
                node.module == 'decimal' and not node.level
                and all(a.name == 'Decimal' and not a.asname
                        for a in node.names)
            ):
                continue
            if (isinstance(node, (ast.Import, ast.ImportFrom, ast.Global,
                                  ast.Nonlocal, ast.Try, ast.Return, ast.With,
                                  ast.Lambda, ast.ClassDef,
                                  ast.AsyncFunctionDef,
                                  ast.Yield, ast.YieldFrom, ast.Delete))
                    or isinstance(node, ast.FunctionDef) and node is not fn
                    or isinstance(node, ast.Attribute)
                    and node.attr.startswith('_')
                    or isinstance(node, (ast.Attribute, ast.Subscript))
                    and isinstance(node.ctx, ast.Store)
                    or isinstance(node, ast.Call)
                    and ast.unparse(node.func) not in calls):
                raise ValueError('Test operation requires manual review')


def automatic_check(repo, entry, folder, report, files, private, expected,
                    apply, commit):
    if report.get('quality', {}).get('level', 'local') != 'local':
        raise ValueError('Additional review required by quality checks')
    route = report['route']['routing']
    if (route['task_type'] != 'unit_test' or route['risk'] != 'low'
            or route['complexity'] != 'small' or route.get('pro_review')
            or len(expected) != route.get('batch_size', 1)
            or files != report['worker_files'] or len(files) != 1
            or not re.fullmatch(r'(?:.*/)?test_\w+\.py', files[0])
            or not entry.get('isolation')
            or set(report['check_names']) != set(entry['container_checks'])
            or (report.get('baseline') or {}).get('status') != 'passed'):
        raise ValueError('Outside automatic test policy')
    policy = entry.get('auto_review', {})
    if not isinstance(policy, dict) or not isinstance(
        policy.get('calls', []), list,
    ) or not all(isinstance(s, str) for s in policy.get('calls', [])):
        raise ValueError('Invalid automatic review policy')
    if apply and (not isinstance(policy.get('files'), list)
                  or files[0] not in policy['files']
                  or policy.get('apply') is not True
                  or commit and policy.get('commit') is not True):
        raise ValueError('Automatic writes not authorized for this file')
    counts = []
    for stage in (report['baseline'], report['attempts'][-1]):
        counts.append({})
        for check in stage['checks']:
            log = folder / check['log']
            if log.resolve().parent != folder or check['status'] != 'passed':
                raise ValueError('Invalid check evidence')
            match = re.search(r'^(\d+) passed in [\d.]+s\s*\Z',
                              log.read_text('utf8'), re.M)
            if match:
                counts[-1][check['name']] = int(match[1])
    if not any(counts[1].get(k) == v + len(expected)
               for k, v in counts[0].items()):
        raise ValueError('Cannot confirm pytest count increase')
    name = files[0]
    before = git(repo, 'show', report['base_commit'] + ':' + name,
                 env=private).decode()
    after = git(repo, 'show', ':' + name, env=private).decode()
    calls = {'len', 'list', 'isinstance', 'all', 'Decimal', 'type'}
    added_tests(before, after, expected, calls.union(policy.get('calls', [])))
    ruff = (shutil.which('ruff', path=sysconfig.get_path('scripts'))
            or shutil.which('ruff'))
    if not ruff:
        raise ValueError('Ruff unavailable')
    subprocess.run([ruff, 'check', '--isolated', '--no-cache', '--select',
                    'E9,F', '-'], input=after.encode(), capture_output=True,
                   timeout=15, check=True, env=run_environment())


def review(config, folder, report, *, apply=False, graph_base=False,
           expected_tests=None, commit=False):
    if (report['status'] != 'ready_for_review'
            or not report.get('attempts')):
        raise ValueError('Task is not ready for review')
    final = report['attempts'][-1]
    checks = final['checks']
    if (final['worker'] != 'passed' or not checks
            or [c['name'] for c in checks] != report.get('check_names')
            or any(c['status'] != 'passed' for c in checks)):
        raise ValueError('Final checks did not pass')
    decision = folder / 'review.json'
    if decision.exists() and read_object(decision)['decision'] == 'rework':
        raise ValueError('Patch was rejected')
    if (folder / 'applied.json').exists():
        raise ValueError('Already applied')
    repo, entry = target(config, report)
    allowed = report.get('worker_files')
    if not allowed or set(allowed) - set(entry.get('worker_files') or []):
        raise ValueError('Missing or revoked file permissions')
    names = report['check_names']
    if (set(names) - entry.get(check_field(entry), {}).keys()
            or check_digest(entry, names) != report.get('check_digest')):
        raise ValueError('Configured checks changed')
    base = report['base_commit']
    env = dict(run_environment(), GIT_LITERAL_PATHSPECS='1')
    if not graph_base and resolve_base(repo, 'HEAD', env) != base:
        raise ValueError('HEAD changed since submission')
    data = archive(folder, report)
    text = data.decode('utf-8')
    if 'GIT binary patch' in text or '\0' in text:
        raise ValueError('Binary patch')
    if any(SECRET.search(line) for line in text.splitlines()
           if line.startswith('+')):
        raise ValueError('Possible secret in added lines')
    with TemporaryDirectory(dir=folder) as temp:
        patch = Path(temp) / 'verified.patch'
        patch.write_bytes(data)
        private = dict(env, GIT_INDEX_FILE=str(Path(temp) / 'index'))
        files = inspect_patch(repo, base, allowed, patch, private)
        if expected_tests is not None:
            automatic_check(repo, entry, folder, report, files, private,
                            expected_tests, apply, commit)
        if graph_base:
            if apply:
                raise ValueError('Graph review cannot apply patches')
            return {'files': files, 'patch_sha256': report['patch_sha256'],
                    'base_commit': base, 'repo': report['repo']}
        if git(repo, 'diff', '--cached', '--name-only', base, '--',
               *files, env=env):
            raise ValueError('Staged changes in target files')
        # A fresh index forces Git to compare working files to the base.
        git(repo, 'read-tree', base, env=private)
        git(repo, 'add', '-u', '--', *files, env=private)
        if git(repo, 'diff', '--cached', '--name-only', base, '--',
               *files, env=private):
            raise ValueError('Local changes in target files')
        args = ('apply', '--index', '--whitespace=nowarn')
        git(repo, *args, '--check', str(patch), env=private)
        if apply:
            git(repo, *args, str(patch), env=private)
    details = {'files': files, 'patch_sha256': report['patch_sha256'],
               'base_commit': base, 'repo': report['repo']}
    if apply:
        details['file_hashes'] = file_hashes(repo, files)
    return details


def cleanup(config, folder, report):
    repo, _ = target(config, report)
    root = config_path(
        read_object(config).get('worktrees_dir', '~/.codex/worktrees'),
        config.parent, 'worktrees_dir',
    )
    tree = root / folder.name / repo.name
    if (tree.resolve() != tree or tree == repo
            or str(tree) != report.get('worktree')):
        raise ValueError('Unexpected worktree location')
    env = run_environment()
    base = report['base_commit']
    records = git(repo, 'worktree', 'list', '--porcelain', '-z', env=env)
    prefix = f'worktree {tree.as_posix()}\0HEAD {base}\0detached\0'
    if not any((row + b'\0').decode().startswith(prefix)
               for row in records.split(b'\0\0')):
        raise ValueError('Expected registered detached worktree at base')
    if (git(tree, 'ls-files', '--others', env=env)
            or git(tree, 'diff', '--cached', '--name-only', base, env=env)):
        raise ValueError('Worktree contains untracked or staged files')
    data = archive(folder, report)
    with TemporaryDirectory(dir=folder) as temp:
        current, _ = snapshot(tree, base, Path(temp), env)
    if current != data:
        raise ValueError('Worktree changed since the patch was saved')
    git(repo, 'worktree', 'remove', '--force', str(tree), env=env)
