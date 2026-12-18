"""Local checks and guarded application of archived task patches."""

from hashlib import sha256
from pathlib import Path
import re
from tempfile import TemporaryDirectory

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


def review(config, folder, report, *, apply=False, graph_base=False):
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
