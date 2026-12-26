"""Model-free local work, retries, revocation and isolated meter comparisons."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from fastmcp import Client

from benchmarks import stage38
from benchmarks.stage36_cases import COMMAND, command
from orchestrator import read_object, run_checks, run_environment
from orchestrator_mcp import create_server, write_json
from orchestrator_series import Operations, directory, operation
from orchestrator_summary import SUMMARY_LIMIT
from orchestrator_usage_links import exchange_delta

import unittest
from unittest.mock import patch


class LocalTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo, self.config, self.jobs, self.checks = stage38.fixture(self.root)
        self.settings = read_object(self.config)
        self.entry = self.settings['repositories']['demo']
        self.args = {'request_id': 'example', 'repo': 'demo', 'name': 'suite',
                     'wait_seconds': 0}
        for target in ('orchestrator_sessions.Reviewer.run',
                       'orchestrator_mcp.start_worker',
                       'orchestrator_diagnostics.generate',
                       'http.client.HTTPConnection.request'):
            guard = patch(target, side_effect=AssertionError)
            spy = guard.start()
            self.addCleanup(guard.stop)
            self.addCleanup(spy.assert_not_called)

    def client(self):
        return Client(create_server(self.config, self.jobs))

    async def queue(self, client):
        with patch('orchestrator_series.launch'):
            reply = await client.call_tool('run_workflow', self.args)
        return reply.data['workflow_id']

    def runner(self, key):
        return create_server(self.config, self.jobs, series_id=key)

    async def test_uncommitted_checks_and_checkpoint_are_distinct(self):
        async with self.client() as client:
            key = await self.queue(client)
            await self.runner(key).run()
            path = self.repo / 'workbook.py'
            original = path.read_bytes()
            path.write_bytes(b'def sheet(rows): return []\n')
            call = client.call_tool
            local = (await call('get_settings', {'repo': 'demo'})).data
            scope = local['repositories']['demo']['local']
            self.assertEqual(scope['current_checks'], 'direct')
            actual = run_checks(self.checks, self.repo, self.root, 'edits',
                                10, run_environment())
            self.assertNotEqual(actual[0]['exit_code'], 0)
            self.assertEqual(path.read_bytes(), b'def sheet(rows): return []\n')
            pinned = (await call('get_workflow_result', {'workflow_id': key})).data
            self.assertEqual(pinned['scope'], 'revision_only')
            self.assertEqual(pinned['status'], 'completed')
            saved = (await call('save_checkpoint', {
                'repo': 'demo', 'workflow_id': key, 'task_id': 'edited',
                'summary': {'goal': 'fix', 'acceptance': ['pass'], 'next_step': 'verify'},
                'files': ['workbook.py'], 'checks': list(self.checks),
            })).data
            self.assertCountEqual(saved['missing_checks'], self.checks)
            ref = {'repo': 'demo', 'checkpoint_id': saved['checkpoint_id']}
            resumed = (await call('resume_checkpoint', ref)).data
            self.assertIn('workflow_revision_only', resumed['stale'])
            self.assertFalse(resumed['authorized'])
            self.assertEqual(resumed['artifacts'], {})
            command(self.repo, 'add', 'workbook.py')
            path.write_bytes(original)
            staged = (await call('get_settings', {'repo': 'demo'})).data
            self.assertTrue(staged['repositories']['demo']['local']['dirty'])
            self.assertIn('index_changed', (await call('resume_checkpoint', ref)).data['stale'])

    async def test_preflight_bounds(self):
        (self.repo / 'untracked.py').write_text('private = True\n')
        async with self.client() as client:
            result = (await client.call_tool('get_settings', {'repo': 'demo'})).data
            self.assertNotIn('untracked.py', str(result))
            self.assertNotIn('raise AssertionError', str(result))
            self.assertEqual(result['repositories']['demo']['local']['current_checks'],
                             'direct')
            for name, args in [
                ('get_settings', {'repo': 'other'}),
                ('inspect_task_context', {'repo': 'demo', 'files': ['unlisted.py'],
                                          'goal': 'read'}),
                ('run_workflow', {**self.args, 'name': 'arbitrary'}),
                ('run_workflow', {**self.args, 'base_ref': 'a' * 40}),
            ]:
                with patch('orchestrator_series.launch') as launch:
                    result = await client.call_tool(name, args, raise_on_error=False)
                    self.assertTrue(result.is_error)
                    launch.assert_not_called()

    async def test_lost_reply_both_sides_of_id_and_meter_restart(self):
        marker = self.root / 'calls'
        self.entry['checks']['count'] = [
            *COMMAND, f'with open({str(marker)!r}, "a") as f: f.write("1")',
        ]
        write_json(self.config, self.settings)
        self.args['name'] = 'count'
        async with stage38.local_coordinators() as started:
            async with self.client() as first:
                before = (await first.call_tool('get_context_usage')).data
                # Discard the first response as if transport failed before delivery.
                await first.call_tool('run_workflow', self.args)
                key = (await first.call_tool('run_workflow', self.args)).data['workflow_id']
                self.assertEqual(started.call_count, 1)
                conflict = await first.call_tool(
                    'run_workflow', {**self.args, 'name': 'suite'}, raise_on_error=False)
                self.assertTrue(conflict.is_error)
            async with self.client() as second:
                reply = await second.call_tool('get_workflow_result', {
                    'workflow_id': key, 'wait_seconds': 10,
                })
                self.assertEqual(reply.data['status'], 'completed')
                after = (await second.call_tool('get_context_usage')).data
                self.assertEqual(after['totals']['calls'], 1)
                recovered = [read_object(p) for p in (self.root / 'jobs-usage').glob('*.json')]
                delta = exchange_delta(before, after, recovered + recovered)
                self.assertTrue(delta['gap'])
                self.assertIsNone(delta['context_bytes'])
                self.assertEqual(delta['recovered']['calls'], 4)
                self.assertGreater(delta['recovered']['text_bytes'], 0)
                final = await second.call_tool('run_workflow', self.args)
                self.assertEqual(final.data['workflow_id'], key)
                self.assertEqual(started.call_count, 1)
        self.assertEqual(marker.read_text(), '1')

    async def test_cancel_then_wait_for_terminal_state(self):
        async with self.client() as client:
            key = await self.queue(client)
            args = {'workflow_id': key}
            pending = (await client.call_tool('cancel_workflow', args)).data
            self.assertTrue(pending['cancel_requested'])
            self.assertEqual(pending['status'], 'queued')
            with patch('orchestrator_series.run_baseline') as checks:
                await self.runner(key).run()
                checks.assert_not_called()
            result = await client.call_tool('get_workflow_result', {
                **args, 'wait_seconds': 2,
            })
            self.assertEqual(result.data['status'], 'cancelled')
            self.assertEqual(result.data['skipped'], 2)

    async def test_zero_exit_with_skips_or_truncation_blocks_success(self):
        samples = {
            'empty': 'Ran 0 tests in 0.1s\nOK',
            'skipped': 'Ran 2 tests in 0.1s\nOK (skipped=2)',
            'pytest': '2 skipped in 0.01s',
            'no_collection': '=== no tests ran in 0.02s ===',
            'cut': '[truncated]\n1 passed in 0.1s',
        }
        self.entry['checks'] = {
            k: [*COMMAND, f'print({text!r})'] for k, text in samples.items()
        }
        self.entry['workflows'] = {'suite': list(samples)}
        write_json(self.config, self.settings)
        async with self.client() as client:
            key = await self.queue(client)
            await self.runner(key).run()
            ref = {'workflow_id': key}
            result = (await client.call_tool('get_workflow_result', ref)).data
            self.assertEqual(result['status'], 'failed')
            issues = {r['check']: r['issues'] for r in result['blockers'] if 'check' in r}
            self.assertEqual(issues, {
                name: ['truncated' if name == 'cut' else 'no_tests'] for name in samples
            })
            self.assertEqual([r['exit_code'] for r in result['results']], [0] * len(samples))
            report = (await client.call_tool('get_check_diagnostics', ref)).data
            self.assertFalse(report['ok'])
            self.assertFalse(any(c['ok'] for c in report['checks']))

    async def test_changed_command_or_workflow_cannot_reuse_old_success(self):
        async with self.client() as client:
            key = await self.queue(client)
            await self.runner(key).run()
            saved = (await client.call_tool('save_checkpoint', {
                'repo': 'demo', 'workflow_id': key, 'task_id': 'example',
                'summary': {'goal': 'fix', 'acceptance': ['pass'], 'next_step': 'verify'},
                'files': ['workbook.py'], 'checks': list(self.checks),
            })).data
            for field, name, changed in [('workflows', 'suite', ['values']),
                                         ('checks', 'values', [*COMMAND, 'print(42)'])]:
                with patch.dict(self.entry[field], {name: changed}):
                    write_json(self.config, self.settings)
                    for tool in ('get_workflow_result', 'get_check_diagnostics'):
                        reply = await client.call_tool(tool, {'workflow_id': key}, raise_on_error=False)
                        self.assertTrue(reply.is_error)
                    ref = dict(repo='demo', checkpoint_id=saved['checkpoint_id'])
                    result = (await client.call_tool('resume_checkpoint', ref)).data
                    self.assertEqual(result['status'], 'stale')
                    self.assertFalse(result['artifacts'])

    async def test_stalled_workflow_one_bounded_read(self):
        async with self.client() as client:
            key = await self.queue(client)
            with patch('orchestrator_series.launch') as start:
                status = (await asyncio.wait_for(client.call_tool(
                    'get_workflow_result', {'workflow_id': key, 'wait_seconds': 1},
                ), timeout=5)).data
                start.assert_not_called()
            self.assertEqual(status['status'], 'queued')
            usage = (await client.call_tool('get_context_usage')).data
            self.assertEqual(usage['tools']['get_workflow_result']['calls'], 1)

    async def test_permissions_rechecked_on_return_and_before_recovery(self):
        async with self.client() as client:
            key = await self.queue(client)

            async def revoke(ops, received, kind, seconds):
                self.entry['checks'].pop('values')
                write_json(self.config, self.settings)
                return operation(self.jobs, received, kind)

            with patch.object(Operations, 'wait', revoke):
                result = await client.call_tool('get_workflow_result', {
                    'workflow_id': key, 'wait_seconds': 1,
                }, raise_on_error=False)
                self.assertTrue(result.is_error)
            async with self.client() as another:
                with patch('orchestrator_series.launch') as launch:
                    for name, args in [('run_workflow', self.args),
                                       ('cancel_workflow', {'workflow_id': key})]:
                        reply = await another.call_tool(name, args, raise_on_error=False)
                        self.assertTrue(reply.is_error)
                    launch.assert_not_called()
            self.assertFalse((directory(self.jobs, key) / 'cancel.requested').exists())

    async def test_wait_and_page_are_separate_and_bounded(self):
        async with self.client() as client:
            key = await self.queue(client)
            await self.runner(key).run()
            args = {'workflow_id': key}
            call = client.call_tool
            name = 'get_workflow_result'
            short = (await call(name, args)).data
            page = {**args, 'cursor': short['cursor']}
            self.assertTrue((await call(name, page)).data['details'])
            meter = (await call('get_context_usage')).data
            self.assertEqual(meter['totals']['detail_reads'], 1)
            for request in [{**page, 'wait_seconds': 1}, {**args, 'wait_seconds': -1},
                            {**args, 'wait_seconds': 3601}, {**page, 'compact': False}]:
                self.assertTrue((await call(name, request, raise_on_error=False)).is_error)


class ComparisonTest(unittest.TestCase):
    def test_incomplete_or_conflicting_receipts(self):
        old = {'id': 'e' * 32, 'text_bytes': 3}
        delta = exchange_delta({}, {}, [old, old])
        self.assertTrue(delta['gap'])
        self.assertEqual(delta['recovered'], {'calls': 1, 'text_bytes': 3})
        with self.assertRaises(ValueError):
            exchange_delta({}, {}, [old, {**old, 'text_bytes': 10}])

    def test_isolated_comparison(self):
        report = asyncio.run(stage38.simulate())
        self.assertTrue(report['simulation'])
        self.assertFalse(report['confirmed'])
        self.assertTrue(report['quality']['correct'])
        self.assertLessEqual(report['summary_bytes'], SUMMARY_LIMIT)
        cases = {row['case']: row for row in report['cases']}
        for name in ('related', 'checks', 'diagnostics'):
            row = cases[name]['mcp']
            self.assertEqual(row['calls'], 1)
            self.assertEqual(row['detail_reads'], 0)
            self.assertEqual(row['rereads'], 0)
        self.assertLess(cases['checks']['bytes_saved'], 0)
        self.assertGreater(cases['diagnostics']['bytes_saved'], 0)
