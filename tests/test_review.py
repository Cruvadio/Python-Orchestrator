from functools import partial
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from orchestrator import check_digest, git as run_git, run_environment
from orchestrator_review import commit_applied, review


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

    def test_commit_applied_rejects_changed_head(self):
        self.make_patch()
        applied = review(self.config, self.folder, self.report, apply=True)
        (self.folder / 'applied.json').write_text(json.dumps(applied))
        self.commit()
        advanced = git(self.repo, 'rev-parse', 'HEAD')
        with self.assertRaisesRegex(ValueError, 'HEAD changed'):
            commit_applied(self.config, self.folder, self.report,
                           'Should not commit')
        self.assertEqual(git(self.repo, 'rev-parse', 'HEAD'), advanced)
        digest = sha256((self.repo / 'target.py').read_bytes()).hexdigest()

        def hashes(value, near_target=False):
            if isinstance(value, str):
                is_hash = (len(value) == 64 and
                           all(c in '0123456789abcdefABCDEF' for c in value))
                return [value] if near_target and is_hash else []
            if isinstance(value, dict):
                direct_target = near_target or any(
                    isinstance(key, str) and 'target.py' in key
                    for key in value) or any(
                    isinstance(item, str) and 'target.py' in item
                    for item in value.values())
                found = []
                for key, item in value.items():
                    key_target = isinstance(key, str) and 'target.py' in key
                    child_target = (key_target if isinstance(
                        item, (dict, list, tuple)) else
                        direct_target or key_target)
                    found.extend(hashes(item, child_target))
                return found
            if isinstance(value, (list, tuple)):
                return [item_hash for item in value
                        for item_hash in hashes(item, near_target)]
            return []

        def all_hashes(value):
            if isinstance(value, str):
                is_hash = (len(value) == 64 and
                           all(c in '0123456789abcdefABCDEF' for c in value))
                return [value] if is_hash else []
            if isinstance(value, dict):
                return [item_hash for item in value.values()
                        for item_hash in all_hashes(item)]
            if isinstance(value, (list, tuple)):
                return [item_hash for item in value
                        for item_hash in all_hashes(item)]
            return []

        stored = hashes(applied)
        if stored:
            self.assertEqual(set(stored), {digest})
        else:
            self.assertIn(digest, all_hashes(applied))

    def test_checks_and_permissions(self):
        self.make_patch()
        checks = self.report['attempts'][0]['checks']
        checks[0]['status'] = 'failed'
        self.blocked('Final checks')
        checks[0]['status'] = 'passed'
        self.report['worker_files'] = []
        self.blocked('permissions')
