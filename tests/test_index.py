import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastmcp import Client

from orchestrator import git, run_environment, run_task
from orchestrator_index import MAX_BYTES, MAX_HINT, worker_context
from orchestrator_mcp import create_server


class IndexTest(unittest.IsolatedAsyncioTestCase):
    def git(self, *args):
        return git(self.repo, *args, env=run_environment()).decode().strip()

    def commit(self):
        self.git('add', '.')
        self.git('-c', 'user.name=Index', '-c', 'user.email=i@example.org',
                 'commit', '--no-gpg-sign', '-m', 'fixture')
        return self.git('rev-parse', 'HEAD')

    def save(self):
        self.config.write_text(json.dumps(self.settings), encoding='utf8')

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init')
        sources = {
            'pkg/engine.py': (
                'from .util import convert as parse\n'
                'class Engine:\n'
                '    def helper(self, value): return parse(value)\n'
                '    async def run(self, value="DO_NOT_COPY"):\n'
                '        return self.helper(value)\n'
                'def main(): return Engine()\n'),
            'pkg/util.py': 'def convert(x): return x\n',
            'tests/test_flow.py': (
                'import pkg.engine as e\ndef test_order(): e.main()\n'),
            'tests/test_engine.py': 'def test_something(): pass',
            'pkg/auth.py': 'def forbidden(): pass',
            'bad.py': 'def syntax(',
            'big.py': '#' * (MAX_BYTES + 1),
            'local.py': 'def local_only(): pass',
            'ignored.py': 'def unavailable(): pass',
        }
        for path, source in sources.items():
            dest = self.repo / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(source.encode())
        self.base = self.commit()
        self.config = self.root / 'config.json'
        self.entry = dict(
            path=str(self.repo), isolation={'backend': 'docker'},
            container_checks={'unit': ['python', '-m', 'pytest']},
            worker_files=list(sources)[:-2], index_files=['local.py'],
        )
        self.settings = dict(
            model='proxyapi/deepseek/deepseek-v4.1-flash-1214',
            repositories={'demo': self.entry},
            worktrees_dir='trees', runs_dir='runs',
        )
        self.save()
        self.client = Client(create_server(self.config, self.root / 'jobs'))

    async def call(self, tool, **params):
        return (await self.client.call_tool(tool, dict(repo='demo',
                                                        **params))).data

    async def test_relations_permissions_and_preview(self):
        async with self.client:
            stats = await self.call('index_repository')
            self.assertEqual(stats['indexed'], 5)
            self.assertEqual(stats['skipped'], 2)
            result = await self.call('inspect_code', file='pkg/engine.py')
            self.assertEqual(result['tests'],
                             ['tests/test_engine.py', 'tests/test_flow.py'])
            calls = {(r['caller'], r['symbol']) for r in result['records']
                     if r['kind'] in ('call', 'caller')}
            self.assertEqual(calls, {
                ('Engine.helper', 'convert'), ('Engine.run', 'Engine.helper'),
                ('test_order', 'main'), ('main', 'Engine'),
            })
            hit = await self.call('find_symbol', name='Engine.run')
            self.assertEqual(hit['matches'][0]['kind'], 'method')
            self.assertEqual(hit['matches'][0]['line'], 4)
            self.assertTrue((await self.call('find_symbol', name='local_only'))
                            ['matches'])
            for name in ['forbidden', 'unavailable']:
                self.assertFalse((await self.call('find_symbol', name=name))
                                 ['matches'])
            preview = await self.call(
                'analyze_task', goal='Engine run', files=['pkg/engine.py'],
                preview_context=True)
            hint = preview['context']
            self.assertIn('Engine.run(self, value)', hint)
            for hidden in ('convert', 'DO_NOT_COPY', 'util.py', 'test_order'):
                self.assertNotIn(hidden, hint)
            self.assertLessEqual(len(hint), MAX_HINT)
            denied = await self.client.call_tool(
                'analyze_task', dict(repo='demo', files=['local.py'],
                                     goal='local'), raise_on_error=False)
            self.assertTrue(denied.is_error)

    async def test_incremental_checkout_and_revocation(self):
        async with self.client:
            await self.call('index_repository')
            (self.repo / 'pkg/util.py').write_text('def updated(): pass')
            with patch('orchestrator_index.parse',
                       side_effect=AssertionError('reparsed')):
                warm = await self.call('index_repository')
                self.assertEqual(warm['refreshed'], 0)
            (self.repo / 'local.py').unlink()
            self.commit()
            new = await self.call('index_repository')
            self.assertEqual((new['refreshed'], new['removed']), (1, 1))
            self.assertFalse((await self.call('find_symbol', name='convert'))
                             ['matches'])
            previous = await self.call('find_symbol', name='convert',
                                       base_ref=self.base)
            self.assertEqual(len(previous['matches']), 1)
            self.entry['worker_files'].remove('pkg/util.py')
            self.save()
            self.assertFalse((await self.call(
                'find_symbol', name='convert', base_ref=self.base))['matches'])

    async def test_beyond_old_scan_limit(self):
        for i in range(70):
            path = f'm{i:02}.py'
            self.entry['worker_files'].append(path)
            (self.repo / path).write_text(f'def unique{i}(): pass')
        self.commit()
        self.save()
        async with self.client:
            result = await self.call('analyze_task', goal='unique69')
            self.assertEqual(result['candidates'][0]['file'], 'm69.py')
            self.assertGreater(result['index']['indexed'], 64)

    async def test_static_loader_and_mounted_package(self):
        name = 'tests/test_runtime.py'
        (self.repo / name).write_text(
            'from custom.repo.pkg.util import convert as convert_num\n'
            'import importlib.util\nfrom pathlib import Path\n'
            'spec = importlib.util.spec_from_file_location("under_test",\n'
            '    Path(__file__).resolve().parents[1] / "pkg/engine.py")\n'
            'engine = importlib.util.module_from_spec(spec)\n'
            'raise RuntimeError("do not execute")\n'
            'def test_runtime(): convert_num(engine.main())\n'
        )
        self.commit()
        self.entry['worker_files'].append(name)
        self.save()
        async with self.client:
            data = await self.call('inspect_code', file=name)
            self.assertEqual({r['symbol'] for r in data['records']
                              if r['kind'] == 'call'}, {'convert', 'main'})
            for path in ['pkg/engine.py', 'pkg/util.py']:
                result = await self.call('inspect_code', file=path)
                self.assertIn(name, result['tests'])

    def test_worker_prompt_is_scoped(self):
        files = ['pkg/engine.py']
        task = self.root / 'task.json'
        goal = 'Fix Engine.run'
        routing = dict(task_type='small_fix', risk='low', complexity='small',
                       has_tests=True, requires_investigation=False)
        task.write_text(json.dumps(dict(
            repo='demo', base_ref='HEAD', checks=['unit'], files=files,
            goal=goal, routing=routing, acceptance=['Keep the API'],
        )))
        with (patch('orchestrator.DockerIsolation.verify_image'),
              patch('orchestrator.run_baseline',
                    return_value=[dict(name='unit', status='passed')]),
              patch('orchestrator.model_environment', return_value={}),
              patch('orchestrator.execute', return_value='no_changes') as run):
            _, report = run_task(task, self.config)
            self.assertTrue(run.called, report)
            prompt = run.call_args.args[6]
            self.assertIn('Engine.run(self, value)', prompt)
            self.assertNotIn('DO_NOT_COPY', prompt)
            self.assertNotIn('convert', prompt)
            self.assertEqual(report['worker_files'], files)
            self.entry['index_context'] = False
            self.save()
            run_task(task, self.config)
            self.assertEqual(run.call_count, 2)
            self.assertNotIn('Engine.run(self, value)', run.call_args.args[6])
        hint, _ = worker_context(self.root, self.repo, self.base, self.entry,
                                 ['local.py'], goal)
        self.assertEqual(hint, '')
