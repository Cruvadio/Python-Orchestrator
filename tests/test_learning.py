import json
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastmcp import Client
from fastmcp.exceptions import ToolError

from orchestrator import check_digest, git, run_environment, run_task
from orchestrator_learning import categories, lessons
from orchestrator_mcp import create_server


class LearningTest(unittest.IsolatedAsyncioTestCase):
    def git(self, *args):
        return git(self.repo, *args, env=run_environment())

    def commit(self):
        self.git('add', '.')
        self.git(
            '-c',
            'user.name=Test',
            '-c',
            'user.email=t@example.org',
            'commit',
            '--no-gpg-sign',
            '-m',
            'fixture',
        )
        return self.git('rev-parse', 'HEAD').decode().strip()

    def save(self):
        (self.folder / 'report.json').write_text(json.dumps(self.row))

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init')
        self.name = 'test_order.py'
        self.target = self.repo / self.name
        source = b"def test_old(plan): assert plan['labels']\n"
        self.target.write_bytes(source)
        self.base = self.commit()
        self.new = (
            source + b"def test_new(plan): assert plan['labels'] == 'DO_NOT_SEND'\n"
        )
        self.target.write_bytes(self.new)
        data = self.git('diff', '--binary')
        self.target.write_bytes(source)
        self.entry = {
            'path': str(self.repo),
            'worker_files': [self.name],
            'isolation': {'backend': 'docker'},
            'container_checks': {'unit': ['python', '-m', 'pytest']},
        }
        self.settings = {
            'model': 'proxyapi/deepseek/deepseek-v4.1-flash-1214',
            'repositories': {'demo': self.entry},
            'worktrees_dir': 'trees',
            'runs_dir': 'runs',
        }
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps(self.settings))
        self.folder = self.root / 'runs' / 'orchestrator-111111111111'
        self.folder.mkdir(parents=True)
        path = self.folder / 'changes.patch'
        path.write_bytes(data)
        green = [{'name': 'unit', 'status': 'passed'}]
        self.routing = {
            'task_type': 'unit_test',
            'complexity': 'small',
            'risk': 'low',
            'has_tests': True,
            'requires_investigation': False,
        }
        self.row = {
            'id': self.folder.name,
            'repo': 'demo',
            'repository_path': str(self.repo),
            'base_commit': self.base,
            'patch': str(path),
            'patch_sha256': sha256(data).hexdigest(),
            'isolation': 'docker',
            'worker_files': [self.name],
            'route': {'routing': self.routing},
            'check_names': ['unit'],
            'check_digest': check_digest(self.entry, ['unit']),
            'status': 'ready_for_review',
            'baseline': {'status': 'passed', 'checks': green},
            'attempts': [
                {
                    'worker': 'passed',
                    'diagnostics': [
                        {
                            'file': self.name,
                            'test': 'test_new',
                            'error': 'KeyError',
                            'key': 'headers',
                        }
                    ],
                },
                {'worker': 'passed', 'checks': green},
            ],
        }
        self.save()

    def preview(self):
        return lessons(
            self.root / 'runs',
            self.settings,
            self.entry,
            self.repo,
            'demo',
            self.base,
            [self.name],
            ['unit'],
            'unit_test',
            'labels',
        )

    def accept(self):
        (self.folder / 'applied.json').write_text(
            json.dumps(
                {k: self.row[k] for k in ('patch_sha256', 'base_commit', 'repo')}
            )
        )

    async def test_confirmation_and_revocation(self):
        args = {
            'repo': 'demo',
            'files': [self.name],
            'checks': ['unit'],
            'task_type': 'unit_test',
        }
        choice = {
            'task_id': self.folder.name,
            'enabled': True,
            'patch_sha256': self.row['patch_sha256'],
        }
        async with Client(create_server(self.config, self.root / 'jobs')) as client:
            result = (await client.call_tool('get_task_lessons', args)).data
            self.assertEqual(result['errors'], {'KeyError': 1})
            self.assertFalse(result['examples'])
            with self.assertRaises(ToolError):
                await client.call_tool('set_task_learning', choice)
            with self.assertRaises(ToolError):
                await client.call_tool(
                    'set_task_learning', dict(choice, reviewed=True, patch_sha256='bad')
                )
            await client.call_tool('set_task_learning', dict(choice, reviewed=True))
            self.assertIn("plan['labels']", self.preview()['examples'][0]['hint'])
            self.assertFalse(self.git('status', '--porcelain'))
            self.accept()
            await client.call_tool('set_task_learning', dict(choice, enabled=False))
            self.assertFalse(self.preview()['examples'])

    def test_freshness(self):
        self.accept()
        self.target.write_bytes(self.new)
        self.base = self.commit()
        self.assertEqual(self.preview()['confirmed'], 1)
        (self.repo / 'README.md').write_text('doc')
        self.base = self.commit()
        self.assertEqual(self.preview()['confirmed'], 1)
        (self.repo / 'other.py').write_text('pass')
        self.base = self.commit()
        self.assertEqual(self.preview()['stale'], 1)

    def test_fail_closed(self):
        self.accept()
        self.entry['container_checks']['unit'].append('-q')
        self.assertEqual(self.preview()['stale'], 1)
        self.entry['container_checks']['unit'].pop()
        self.entry['worker_files'] = []
        self.assertTrue(self.preview()['disabled'])
        self.entry['worker_files'] = [self.name]
        self.row['status'] = 'checks_failed'
        self.save()
        self.assertFalse(self.preview()['examples'])
        self.row['status'] = 'ready_for_review'
        self.save()
        (self.folder / 'changes.patch').write_bytes(b'changed')
        self.assertEqual(self.preview()['invalid'], 1)
        (self.folder / 'review.json').write_text('{"decision":"rework"}')
        self.assertEqual(self.preview()['unconfirmed'], 1)
        self.row['quality'] = {'issues': [{'rule': 'digit_limit'}, {'rule': 'unknown'}]}
        self.assertEqual(categories(self.row), {'digit_limit', 'KeyError'})

    def test_ambiguous_fix_and_quality_repair(self):
        self.accept()
        self.row['attempts'][0]['diagnostics'][0]['key'] = 'labels'
        self.save()
        self.assertFalse(self.preview()['examples'])
        self.row['quality'] = {
            'issues': [{'rule': 'digit_limit'}],
            'repair': {'file': self.name, 'rule': 'digit_limit', 'accepted': True},
        }
        self.save()
        self.assertIn('digit strings', self.preview()['examples'][0]['hint'])

    def test_prompt(self):
        self.accept()
        task = self.root / 'task.json'
        task.write_text(
            json.dumps(
                {
                    'repo': 'demo',
                    'base_ref': 'HEAD',
                    'checks': ['unit'],
                    'files': [self.name],
                    'goal': 'Test labels',
                    'routing': self.routing,
                    'acceptance': ['Check labels'],
                }
            )
        )
        with (
            patch('orchestrator.DockerIsolation.verify_image'),
            patch(
                'orchestrator.run_baseline', return_value=self.row['baseline']['checks']
            ),
            patch('orchestrator.model_environment', return_value={}),
            patch('orchestrator.execute', return_value='no_changes') as run,
        ):
            _, report = run_task(task, self.config)
            self.assertEqual(report['learning']['sources'], [self.folder.name])
            prompt = run.call_args.args[6]
            self.assertIn("plan['labels']", prompt)
            self.assertNotIn('DO_NOT_SEND', prompt)
            self.assertNotIn('headers', prompt)
            self.settings['learning'] = False
            self.config.write_text(json.dumps(self.settings))
            run_task(task, self.config)
            self.assertNotIn('Reviewed examples', run.call_args.args[6])
