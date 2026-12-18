from functools import partial
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from orchestrator import check_digest, git as run_git, run_environment
from orchestrator_review import review


git = partial(run_git, env=run_environment())


class ReviewTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.repo = root / 'repo'
        self.repo.mkdir()
        self.folder = root / 'run'
        self.folder.mkdir()
        self.config = root / 'config.json'
        files = ['target.py', 'requirements.txt', 'other.py']
        self.config.write_text(json.dumps({'repositories': {'test': {
            'path': str(self.repo), 'worker_files': files,
            'checks': {'unit': ['python', '-V']},
        }}}))
        git(self.repo, 'init')
        for name in files:
            (self.repo / name).write_bytes(b'old\n')
        git(self.repo, 'add', '.')
        self.commit()
        base = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        entry = json.loads(self.config.read_text())['repositories']['test']
        self.report = {
            'check_digest': check_digest(entry, ['unit']),
            'repo': 'test', 'repository_path': str(self.repo),
            'base_commit': base,
            'worker_files': files[:2], 'check_names': ['unit'],
            'status': 'ready_for_review', 'attempts': [{
                'worker': 'passed',
                'checks': [{'name': 'unit', 'status': 'passed'}],
            }],
        }

    def commit(self):
        git(self.repo, '-c', 'user.name=Test', '-c', 'user.email=a@b.invalid',
            'commit', '--allow-empty', '--no-gpg-sign', '-m', 'test')

    def make_patch(self, name='target.py', data=b'new\n'):
        file = self.repo / name
        file.write_bytes(data)
        patch = git(self.repo, 'diff', '--binary', '--full-index')
        file.write_bytes(b'old\n')
        path = self.folder / 'changes.patch'
        path.write_bytes(patch)
        self.report.update(patch=str(path),
                           patch_sha256=sha256(patch).hexdigest())

    def blocked(self, reason):
        with self.assertRaisesRegex(ValueError, reason):
            review(self.config, self.folder, self.report, apply=True)

    def test_scope_and_dependency(self):
        self.make_patch('other.py')
        self.blocked('outside selected')
        self.make_patch('requirements.txt')
        self.blocked('Dependency')

    def test_secret_and_binary(self):
        self.make_patch(data=b'API_KEY = "abcdefghijk"\n')
        self.blocked('Possible secret')
        self.make_patch(data=b'new\0')
        self.blocked('Binary patch')

    def test_staged_changes_and_new_head(self):
        self.make_patch()
        path = self.repo / 'target.py'
        path.write_bytes(b'mine\n')
        git(self.repo, 'add', 'target.py')
        path.write_bytes(b'old\n')
        self.blocked('Staged changes')
        self.commit()
        self.blocked('HEAD changed')

    def test_checks_and_permissions(self):
        self.make_patch()
        checks = self.report['attempts'][0]['checks']
        checks[0]['status'] = 'failed'
        self.blocked('Final checks')
        checks[0]['status'] = 'passed'
        self.report['worker_files'] = []
        self.blocked('permissions')
