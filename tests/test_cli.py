import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import unittest

from orchestrator import run_task


CLI = Path(__file__).resolve().parents[1] / 'orchestrator.py'
WORKER = '''import json
import os
from pathlib import Path
import sys
import time

mode, *args = sys.argv[1:]
model = 'proxyapi/deepseek/deepseek-v4.1-flash-1214' if mode == 'proxy' else (
    'deepseek/deepseek-flash'
)
assert args[:7] == [
    'run', '--standalone', '--format', 'json',
    '--model', model, '--',
]
if mode == 'proxy':
    assert os.environ['PROXYAPI_API_KEY'] == 'test-proxy-key'
    assert 'DEEPSEEK_API_KEY' not in os.environ
else:
    assert os.environ['DEEPSEEK_API_KEY'] == 'test-key'
    assert 'PROXYAPI_API_KEY' not in os.environ
assert 'UNRELATED_TEST_SECRET' not in os.environ
policies = json.loads(os.environ['OPENCODE_CONFIG_CONTENT'])['policies']
shell_policy = {'action': 'tool.use', 'resource': 'shell:*', 'effect': 'deny'}
assert shell_policy in policies
assert Path('.git').is_file()
if mode == 'error':
    print(json.dumps({'type': 'error'}))
    sys.exit(0)
if mode == 'timeout':
    time.sleep(20)
if 'diagnostic from check' in args[-1] and mode == 'repair':
    Path('tracked.txt').write_text('fixed')
    Path('added.bin').write_bytes(b'\\x00\\x01')
    Path('delete.txt').unlink()
elif mode == 'proxy':
    Path('tracked.txt').write_text('fixed')
elif mode != 'empty':
    Path('tracked.txt').write_text('broken')
print(json.dumps({'type': 'text'}))
'''
CHECK = '''import os
from pathlib import Path
import sys

assert 'DEEPSEEK_API_KEY' not in os.environ
assert 'PROXYAPI_API_KEY' not in os.environ
assert 'UNRELATED_TEST_SECRET' not in os.environ
if Path('tracked.txt').read_text() == 'broken':
    print('diagnostic from check', file=sys.stderr)
    sys.exit(1)
'''


class OrchestratorTest(unittest.TestCase):
    def setUp(self):
        test_dir = Path(__file__).resolve().parents[1] / '.orchestrator'
        test_dir.mkdir(exist_ok=True)
        temp = TemporaryDirectory(prefix='test-', dir=test_dir)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'source repo'
        self.repo.mkdir()
        self.git(self.repo, 'init')
        (self.repo / 'tracked.txt').write_text('original', encoding='utf-8')
        (self.repo / 'delete.txt').write_text('delete me', encoding='utf-8')
        self.git(self.repo, 'add', '.')
        self.git(
            self.repo, '-c', 'user.name=Test', '-c',
            'user.email=test@example.invalid', '-c', 'commit.gpgsign=false',
            'commit', '-m', 'Initial',
        )
        (self.repo / 'tracked.txt').write_text('local edit', encoding='utf-8')
        self.worker = self.root / 'fake worker.py'
        self.worker.write_text(WORKER, encoding='utf-8')
        self.task = {
            'repo': 'fixture', 'base_ref': 'HEAD',
            'goal': 'Change the fixture',
            'acceptance': ['Checks pass'], 'checks': ['unit'],
        }

    def git(self, directory, *args):
        return subprocess.check_output(
            ['git', '-C', str(directory), *args], stderr=subprocess.PIPE,
        )

    def test_legacy_mcp_job_cannot_fall_back_to_host_execution(self):
        repository = {
            'path': self.repo.name,
            'checks': {'unit': [sys.executable, '-c', CHECK]},
            'worker_files': ['tracked.txt'],
        }
        config = self.root / 'orchestrator.json'
        config.write_text(json.dumps({
            'repositories': {'fixture': dict(
                repository, isolation={'backend': 'docker'},
                container_checks={},
            )},
        }), encoding='utf-8')
        task = self.root / 'task.json'
        task.write_text(json.dumps(self.task), encoding='utf-8')

        with self.assertRaisesRegex(ValueError, 'Every check.*registered'):
            run_task(task, config, repository=repository)

    def run_cli(self, mode, check=None):
        config = {
            'repositories': {'fixture': {
                'path': self.repo.name,
                'checks': {'unit': check or [sys.executable, '-c', CHECK]},
            }},
            'opencode_command': [sys.executable, str(self.worker), mode],
            'runs_dir': 'runs', 'worktrees_dir': 'worktrees',
            'worker_timeout_seconds': 1 if mode == 'timeout' else 30,
        }
        if mode == 'proxy':
            config.update(
                model='proxyapi/deepseek/deepseek-v4.1-flash-1214',
                provider_env_vars=['PROXYAPI_API_KEY'],
            )
        (self.root / 'orchestrator.json').write_text(
            json.dumps(config), encoding='utf-8',
        )
        (self.root / 'task.json').write_text(
            json.dumps(self.task), encoding='utf-8-sig',
        )
        env = dict(os.environ, DEEPSEEK_API_KEY='test-key',
                   PROXYAPI_API_KEY='test-proxy-key',
                   UNRELATED_TEST_SECRET='test-secret')
        result = subprocess.run(
            [sys.executable, str(CLI), 'run', 'task.json'],
            cwd=self.root, env=env, capture_output=True, timeout=30,
        )
        reports = list(self.root.glob('runs/*/report.json'))
        report = json.loads(reports[0].read_text('utf-8')) if reports else None
        return result, report

    def test_repairs_once_and_exports_full_patch(self):
        result, report = self.run_cli('repair')
        self.assertEqual(result.returncode, 0, (result.stderr, report))
        self.assertEqual(report['status'], 'ready_for_review')
        self.assertEqual([attempt['checks'][0]['status']
                          for attempt in report['attempts']],
                         ['failed', 'passed'])
        self.assertEqual((self.repo / 'tracked.txt').read_text(), 'local edit')
        self.assertFalse((self.repo / 'added.bin').exists())
        worktree = Path(report['worktree'])
        expected = b' M tracked.txt'
        source_status = self.git(self.repo, 'status', '--porcelain')
        source_status = source_status.rstrip(b'\r\n')
        self.assertEqual(source_status, expected)
        self.assertEqual(self.git(worktree, 'diff', '--cached'), b'')
        patch = Path(report['patch'])
        self.assertIn(b'GIT binary patch', patch.read_bytes())
        other = self.root / 'pristine'
        self.git(self.repo, 'worktree', 'add', '--detach', str(other), 'HEAD')
        self.git(other, 'apply', str(patch))
        self.assertEqual((other / 'added.bin').read_bytes(), b'\x00\x01')
        self.assertEqual((other / 'tracked.txt').read_text(), 'fixed')
        self.assertFalse((other / 'delete.txt').exists())

    def test_stops_after_second_failure(self):
        result, report = self.run_cli('broken')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report['status'], 'checks_failed')
        self.assertEqual(len(report['attempts']), 2)
        self.assertIn(b'+broken', Path(report['patch']).read_bytes())

    def test_custom_provider_key_is_available_only_to_worker(self):
        result, report = self.run_cli('proxy')
        self.assertEqual(result.returncode, 0, (result.stderr, report))
        self.assertEqual(report['status'], 'ready_for_review')
        self.assertEqual(len(report['attempts']), 1)

    def test_provider_error_event_with_zero_exit(self):
        result, report = self.run_cli('error')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report['status'], 'worker_event_error')
        self.assertEqual(report['attempts'][0]['checks'], [])
        self.assertEqual(len(report['attempts']), 1)

    def test_worker_timeout_keeps_report(self):
        result, report = self.run_cli('timeout')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report['status'], 'worker_timed_out')
        self.assertEqual(len(report['attempts']), 1)

    def test_empty_patch_requires_review_of_task(self):
        result, report = self.run_cli('empty')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report['status'], 'no_changes')
        self.assertEqual(Path(report['patch']).read_bytes(), b'')

    def test_check_launch_error_does_not_trigger_repair(self):
        result, report = self.run_cli('broken', ['missing-test-executable'])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report['status'], 'check_error')
        self.assertEqual(len(report['attempts']), 1)

    def test_baseline_failure_stops_before_opening_the_worker(self):
        self.task['baseline'] = True
        command = [
            sys.executable, '-c',
            'from pathlib import Path; '
            'assert Path("tracked.txt").read_text() == "fixed", '
            '"baseline deliberately fails"',
        ]
        result, report = self.run_cli('error', command)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report['status'], 'baseline_failed')
        self.assertEqual(report['baseline']['checks'][0]['exit_code'], 1)
        self.assertEqual(report['attempts'], [])
        self.assertIsNone(report['patch'])
        self.assertIsNone(report['worktree'])
        self.assertFalse(list(self.root.glob('runs/*/worker-1.jsonl')))
        worktrees = self.git(self.repo, 'worktree', 'list', '--porcelain')
        self.assertEqual(worktrees.count(b'worktree '), 1)

    def test_unknown_check_is_rejected_before_worktree_creation(self):
        self.task['checks'] = ['arbitrary-command']
        result, report = self.run_cli('repair')
        self.assertEqual(result.returncode, 2)
        self.assertIsNone(report)
        self.assertFalse((self.root / 'worktrees').exists())
