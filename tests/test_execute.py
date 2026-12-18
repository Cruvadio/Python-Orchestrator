from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fastmcp import Client
from fastmcp.exceptions import ToolError

from orchestrator import check_digest, git, read_object, run_environment
from orchestrator_mcp import create_server, write_json
from orchestrator_review import added_tests


class ExecuteTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.repo = root / 'repo'
        self.repo.mkdir()
        self.file = self.repo / 'test_value.py'
        self.old = b'def value():\n    return 1\n'
        self.new = self.old + b'\n\ndef test_new():\n    assert value() == 1\n'
        self.file.write_bytes(self.old)
        self.git('init')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'commit.gpgsign', 'false')
        self.git('add', '.')
        self.git('commit', '-m', 'base')
        self.base = self.git('rev-parse', 'HEAD')
        self.run = root / 'runs' / 'orchestrator-123456abcdef'
        self.run.mkdir(parents=True)
        self.config = root / 'config.json'
        self.entry = dict(
            path=str(self.repo), worker_files=[self.file.name],
            isolation={'backend': 'docker'},
            container_checks={'unit': ['python', '-m', 'pytest']},
            auto_review=dict(files=[self.file.name], calls=['value'],
                             apply=True, commit=True),
        )
        self.params = dict(
            repo='fixture', files=[self.file.name], goal='Add test_new',
            acceptance=['Check value'], checks=['unit'],
            routing=dict(task_type='unit_test', complexity='small',
                         risk='low', requires_investigation=False,
                         has_tests=True),
        )
        self.count = 2

    def git(self, *args):
        return git(self.repo, *args, env=run_environment()).decode().strip()

    def worker(self, command, **kwargs):
        job = Path(command[-1])
        task = read_object(job / 'task.json')
        self.assertTrue(task['baseline'])
        self.assertTrue(task['route']['routing']['flash_only'])
        self.file.write_bytes(self.new)
        data = git(self.repo, 'diff', '--full-index', '--', self.file.name,
                   env=run_environment())
        self.file.write_bytes(self.old)
        archive = self.run / 'changes.patch'
        archive.write_bytes(data)

        def checks(name, n):
            (self.run / name).write_text(f'{n} passed in 0.1s\n')
            return [dict(name='unit', log=name, status='passed')]

        path = self.run / 'report.json'
        write_json(path, dict(
            id=self.run.name, repo='fixture', repository_path=str(self.repo),
            status='ready_for_review', route=task['route'],
            model=task['model'],
            worker_files=[self.file.name], base_commit=self.base,
            check_names=['unit'], check_digest=check_digest(self.entry,
                                                            ['unit']),
            baseline=dict(status='passed', checks=checks('before', 1)),
            attempts=[dict(worker='passed',
                           checks=checks('after', self.count))],
            patch=str(archive), patch_sha256=sha256(data).hexdigest(),
            diff_stat='added test',
        ))
        write_json(job / 'status.json', dict(state='finished',
                                             report_path=str(path)))
        return Mock()

    async def execute(self, **flags):
        write_json(self.config, dict(
            model='proxyapi/deepseek/deepseek-flash', runs_dir='runs',
            repositories={'fixture': self.entry},
        ))
        server = create_server(self.config, self.config.parent / 'jobs')
        with patch('orchestrator_mcp.start_worker', self.worker):
            async with Client(server) as client:
                return (await client.call_tool(
                    'execute_task', dict(self.params, **flags),
                )).data

    async def test_default_and_invalid_flags(self):
        with self.assertRaises(ToolError):
            await self.execute(commit=True)
        result = await self.execute()
        self.assertTrue(result['requires_review'])
        self.assertEqual(self.file.read_bytes(), self.old)

    async def test_missing_tests_stop_application(self):
        self.count = 1
        result = await self.execute(auto_review=True, apply=True,
                                    expected_tests=['test_new'])
        self.assertIn('count', result['reason'])
        self.assertEqual(self.file.read_bytes(), self.old)

    async def test_accept_without_writing(self):
        result = await self.execute(auto_review=True,
                                    expected_tests=['test_new'])
        self.assertEqual(result['status'], 'accepted', result)
        self.assertFalse(result['requires_review'])
        self.assertEqual(self.file.read_bytes(), self.old)
        self.assertTrue(read_object(self.run / 'review.json')['automatic'])

    async def test_prepare_combined_review_from_archive(self):
        result = await self.execute()
        path = self.run / 'report.json'
        write_json(path, dict(read_object(path), goal='Add test_new',
                              acceptance=['Check value']))
        server = create_server(self.config, self.config.parent / 'jobs')
        args = dict(task_id=result['task_id'], expected_tests=['test_new'],
                    patch_sha256=result['patch_sha256'])
        async with Client(server) as client:
            req = (await client.call_tool('prepare_test_review', args)).data
            self.assertIn('assert value() == 1', req['prompt'])
            self.assertNotIn('return 1', req['prompt'])
            self.assertEqual(req['schema'], {'test_new': 'string'})
            with self.assertRaises(ToolError):
                await client.call_tool('prepare_test_review',
                                       dict(args, patch_sha256='wrong'))
        self.assertFalse((self.run / 'applied.json').exists())

    async def test_lint_blocks_undefined_name(self):
        self.new = self.new.replace(b'value() == 1', b'missing == 1')
        result = await self.execute(auto_review=True, apply=True,
                                    expected_tests=['test_new'])
        self.assertTrue(result['requires_review'])
        self.assertIn('ruff', result['reason'].lower())
        self.assertEqual(self.file.read_bytes(), self.old)

    async def test_commit_only_authorized_test(self):
        other = self.repo / 'other.txt'
        other.write_bytes(b'staged')
        self.git('add', other.name)
        other.write_bytes(b'local')
        result = await self.execute(auto_review=True, apply=True, commit=True,
                                    expected_tests=['test_new'])
        self.assertEqual(result['status'], 'committed', result)
        self.assertEqual(result['commit'], self.git('rev-parse', 'HEAD'))
        self.assertEqual(self.git('diff', '--name-only', self.base, 'HEAD'),
                         self.file.name)
        self.assertEqual(self.git('show', ':other.txt'), 'staged')
        self.assertEqual(other.read_bytes(), b'local')

    async def test_policy_blocks_commit(self):
        self.entry['auto_review']['commit'] = False
        result = await self.execute(auto_review=True, apply=True, commit=True,
                                    expected_tests=['test_new'])
        self.assertIn('not authorized', result['reason'])
        self.assertEqual(self.file.read_bytes(), self.old)

    def test_guard_rejects_weakening_and_unexpected_calls(self):
        for edit in ('assert True', 'assert open("file") == 1',
                     'assert value() == 1  # noqa', 'import os'):
            with self.assertRaises(ValueError):
                added_tests('', f'def test_a():\n    {edit}',
                            ['test_a'], {'value'})
        with self.assertRaises(ValueError):
            added_tests('def test_old(): pass', self.new.decode(),
                        ['test_new'], {'value'})
