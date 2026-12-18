import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fastmcp import Client

from orchestrator import git, run_environment
from orchestrator_context import relevant
from orchestrator_mcp import create_server


class ContextTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        repo = self.repo = root / 'repo'
        repo.mkdir()

        def run(*args):
            return git(repo, *args, env=run_environment())

        run('init')
        sources = {
            'parser.py': 'import helpers\ndef decode_excel(): pass',
            'helpers.py': 'value = 1',
            'test_parser.py': 'from parser import decode_excel',
            'private.py': 'def excel(): pass',
            'auth.py': 'def excel(): pass',
        }
        for name, source in sources.items():
            (repo / name).write_bytes(source.encode())
        run('add', '.')
        run('-c', 'user.name=Test', '-c', 'user.email=a@b.invalid',
            'commit', '--no-gpg-sign', '-m', 'test')
        self.base = run('rev-parse', 'HEAD').decode().strip()
        config = root / 'settings.json'
        config.write_text(json.dumps({
            'model': 'proxyapi/deepseek/deepseek-v4.1-flash-1214',
            'repositories': {'demo': {
                'path': str(repo),
                'worker_files': sorted(set(sources) - {'private.py'}),
                'isolation': {'backend': 'docker'},
                'container_checks': {'unit': ['python', '-m', 'pytest']},
            }},
        }))
        self.jobs = root / 'jobs'
        self.client = Client(create_server(config, self.jobs))

    async def test_local_discovery(self):
        (self.repo / 'parser.py').write_text('not valid python')
        async with self.client:
            args = dict(repo='demo', goal='excel')
            data = (await self.client.call_tool('analyze_task', args)).data
            self.assertEqual(data['base_ref'], self.base)
            self.assertEqual(data['checks'], ['unit'])
            paths = {c['file']: c for c in data['candidates']}
            self.assertEqual(set(paths), {'parser.py', 'helpers.py',
                                          'test_parser.py'})
            self.assertTrue(paths['test_parser.py']['test'])
            self.assertNotIn('decode_excel', json.dumps(data))
            for path in ('private.py', 'auth.py', '../parser.py'):
                error = await self.client.call_tool(
                    'analyze_task', dict(args, files=[path]),
                    raise_on_error=False,
                )
                self.assertTrue(error.is_error)
        self.assertEqual(list(self.jobs.iterdir()), [])

    async def test_draft_pins_scope_and_respects_router(self):
        args = dict(
            repo='demo', goal='Fix parser', acceptance=['Pass unit tests'],
            files=['parser.py'], checks=['unit'], base_ref=self.base,
            routing=dict(task_type='small_fix', risk='low', complexity='small',
                         has_tests=True, requires_investigation=False),
        )
        async with self.client:
            async def prepare():
                return (await self.client.call_tool('prepare_task', args)).data

            result = await prepare()
            draft = result['submission']
            self.assertEqual(draft['files'], args['files'])
            self.assertEqual(draft['base_ref'], self.base)
            self.assertTrue(draft['baseline'])
            self.assertIn('flash', draft['model'])
            args['routing']['risk'] = 'high'
            self.assertFalse((await prepare())['delegate'])
            args['routing']['risk'] = 'low'
            (self.repo / 'parser.py').write_text('local edit')
            self.assertFalse((await prepare())['delegate'])
        self.assertEqual(list(self.jobs.iterdir()), [])

    def test_scoped_diff_pages(self):
        header = 'diff --git a/a b/a\n--- a/a\n+++ b/a\n'
        change = '@@ -8 +8 @@\n-old\n+' + 'я' * 9000 + '\n'
        patch = (header + '@@ -1 +1 @@\n-first\n+other\n' + change
                 + 'diff --git a/b b/b\n--- a/b\n+++ b/b\n'
                 + '@@ -1 +1 @@\n-old\n+unrelated\n').encode()
        offset = 0
        text = ''
        while offset is not None:
            result = relevant(patch, 'a', 2, offset)
            self.assertEqual(result['hunks'], 2)
            self.assertTrue(result['partial'])
            text += result['diff']
            offset = result['next_offset']
        self.assertEqual(text, header + change)
        with self.assertRaises(ValueError):
            relevant(patch, 'a', 3, 0)
        with self.assertRaises(ValueError):
            relevant(patch, 'missing', None, 0)
