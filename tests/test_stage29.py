"""Offline stage 29 acceptance. Replace every worker and reviewer boundary."""

import asyncio
from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastmcp import Client

from orchestrator import git as run_git, read_object, run_environment
from orchestrator_mcp import create_server, write_json
from orchestrator_series import directory, operation
from orchestrator_sessions import cancellable_review

import unittest
from unittest.mock import Mock, patch


def git(repo, *args):
    return run_git(repo, *args, env=run_environment())


class SeriesFixture(unittest.IsolatedAsyncioTestCase):
    files = ('a.py', 'b.py', 'c.py')

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = self.root / 'config.json'
        self.jobs = self.root / 'jobs'
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init')
        files = list(self.files)
        for name in files:
            (self.repo / name).write_bytes(b'x = 0\n')
        git(self.repo, 'add', '.')
        git(self.repo, '-c', 'user.name=Test', '-c', 'commit.gpgsign=false',
            '-c', 'user.email=test@example.invalid', 'commit', '-m', 'base')
        self.head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        self.entry = dict(
            path=str(self.repo), worker_files=files, graph_auto_files=files,
            container_checks={'unit': ['python', 'unit.py']},
            isolation={'backend': 'docker'},
        )
        self.settings = dict(
            repositories={'demo': self.entry},
            model='proxyapi/deepseek/deepseek-v4.1-flash-1214',
        )
        write_json(self.config, self.settings)
        self.client = Client(create_server(self.config, self.jobs))
        self.request = dict(
            request_id='first', repo='demo', wait_seconds=0,
            items=[
                dict(id=f[0], files=[f], checks=['unit'], risk='low',
                     requires_investigation=False, goal=f'- Fix {f} value',
                     depends_on=['a', 'b'] if f == 'c.py' else [])
                for f in files
            ],
            limits=dict(budget_rub=150, max_worker_runs=3, max_cli_calls=3),
            authorized=True, review_authorized=True,
        )
        self.sent = []
        self.failure = None
        self.unknown = False
        self.worker = self.mock('orchestrator_mcp.start_worker', self.fake_job)
        self.cli = self.mock('orchestrator_sessions.Reviewer.run', self.fake_cli)
        self.mock('orchestrator_sessions.codex', AssertionError('No CLI'))
        self.mock('orchestrator_mcp.final_checks').return_value = [
            dict(name='unit', status='passed'),
        ]
        for module in ('orchestrator_mcp', 'orchestrator_graph_review'):
            self.mock(module + '.review', self.fake_review)

    def mock(self, name, effect=None):
        target = patch(name, side_effect=effect)
        self.addCleanup(target.stop)
        return target.start()

    def tearDown(self):
        self.assertEqual(git(self.repo, 'status', '--porcelain'), b'')
        self.assertEqual(git(self.repo, 'rev-parse', 'HEAD').decode().strip(),
                         self.head)

    def fake_review(self, config, folder, report, **kwargs):
        return dict(files=report['worker_files'],
                    patch_sha256=report['patch_sha256'])

    def fake_cli(self, key, prompt, schema, **kwargs):
        return dict(answer=dict.fromkeys(schema, 'PASS'),
                    generation=uuid4().hex, turn=1, resumed=False,
                    usage=dict(input_tokens=100, output_tokens=10))

    def fake_job(self, argv, **kwargs):
        job = Path(argv[-1])
        task = read_object(job / 'task.json')
        files = read_object(job / 'repository.json')['worker_files']
        name, = files
        self.sent.append((name, task['base_ref']))
        folder = self.root / '.orchestrator/runs' / (
            'orchestrator-' + job.name[:12])
        folder.mkdir(parents=True)
        data = (f'--- a/{name}\n+++ b/{name}\n'
                '@@ -1 +1 @@\n-x = 0\n+x = 1\n').encode()
        if task['previous_runs']:
            data = data.replace(b'+x = 1', b'+x = 2')
        archive = folder / 'changes.patch'
        archive.write_bytes(data)
        status = 'failed' if name == self.failure else 'ready_for_review'
        checks = [dict(name='unit', status='passed')]
        output = folder / 'report.json'
        write_json(output, dict(
            id=folder.name, repo='demo', status=status, isolation='docker',
            isolation_image='fixture', worker_files=files, check_names=['unit'],
            patch=str(archive), patch_sha256=sha256(data).hexdigest(),
            cost_rub=3, cost_incomplete=self.unknown,
            baseline=dict(status='passed', checks=checks),
            attempts=[dict(worker='passed', checks=checks, cost_rub=3)],
        ))
        write_json(job / 'status.json', dict(
            state='finished', outcome=status, report_path=str(output)))
        return Mock(poll=lambda: None)

    async def queue(self):
        with patch('orchestrator_series.launch') as launch:
            async with self.client:
                result = await self.client.call_tool('run_series', self.request)
            launch.assert_called_once()
        key = result.data['series_id']
        return create_server(self.config, self.jobs, series_id=key)

    async def execute(self):
        runner = await self.queue()
        await runner.run()
        return operation(self.jobs, runner.key)


class SeriesTest(SeriesFixture):
    async def test_three_graphs_parallel_join_and_receipts(self):
        runner = await self.queue()
        with patch.object(runner, 'review', wraps=runner.review) as review:
            await runner.run()
        state = operation(self.jobs, runner.key)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual([len(c.args[0]) for c in review.call_args_list],
                         [2, 2, 1, 1])
        self.assertEqual(state['costs']['completed'], 3)
        self.assertEqual(state['costs']['proxy_rub'], 9)
        self.assertEqual(state['costs']['review_turns'], 3)
        self.assertEqual(self.sent[:2], [('a.py', self.head),
                                        ('b.py', self.head)])
        tip = self.sent[2][1]
        for name in ['a.py', 'b.py']:
            self.assertEqual(git(self.repo, 'show', f'{tip}:{name}'),
                             b'x = 1\n')
        self.assertEqual(git(self.repo, 'show', f'{tip}:c.py'), b'x = 0\n')
        async with Client(create_server(self.config, self.jobs)) as client:
            repeated = await client.call_tool(
                'run_series', dict(self.request, compact=False))
            self.assertEqual(repeated.data, state)
            changed = await client.call_tool(
                'run_series', dict(self.request, base_ref=self.head),
                raise_on_error=False)
            self.assertTrue(changed.is_error)
        self.assertEqual(self.worker.call_count, 3)

    async def test_parent_failure_blocks_only_dependents(self):
        self.failure = 'a.py'
        result = await self.execute()
        self.assertEqual(result['status'], 'incomplete', result)
        self.assertEqual(result['graphs']['c']['status'], 'blocked')
        self.assertEqual(result['graphs']['b']['status'], 'accepted')
        self.assertEqual(self.worker.call_count, 2)

    async def test_budget_accounts_for_parallel_reservations(self):
        self.request['limits']['budget_rub'] = 51
        result = await self.execute()
        self.assertEqual(result['status'], 'budget_exhausted', result)
        self.assertEqual(self.worker.call_count, 1)

    async def test_unknown_cost_stops_next_wave(self):
        self.unknown = True
        result = await self.execute()
        self.assertEqual(result['status'], 'cost_unknown', result)
        self.cli.assert_not_called()
        self.assertEqual(self.worker.call_count, 2)

    async def test_cancel_before_dispatch(self):
        runner = await self.queue()
        async with self.client:
            await self.client.call_tool('cancel_series',
                                        dict(series_id=runner.key))
        await runner.run()
        self.assertEqual(operation(self.jobs, runner.key)['status'],
                         'cancelled')
        self.worker.assert_not_called()

    async def test_revoked_scope_cannot_cancel_queued_series(self):
        runner = await self.queue()
        self.entry['worker_files'] = []
        write_json(self.config, self.settings)
        async with self.client:
            denial = await self.client.call_tool(
                'cancel_series', dict(series_id=runner.key), raise_on_error=False)
            self.assertTrue(denial.is_error)
        self.assertFalse((runner.folder / 'cancel.requested').exists())
        self.worker.assert_not_called()

    async def test_series_checks_revalidated_when_command_changes(self):
        runner = await self.queue()
        self.entry['container_checks']['unit'] = ['python', 'other.py']
        write_json(self.config, self.settings)
        async with self.client:
            denial = await self.client.call_tool(
                'get_series_result', dict(series_id=runner.key), raise_on_error=False)
            self.assertTrue(denial.is_error)
        self.worker.assert_not_called()

    async def test_mismatched_task_charges_stop_before_review(self):
        def incorrect(argv, **kwargs):
            job = self.fake_job(argv, **kwargs)
            path = Path(read_object(Path(argv[-1]) / 'status.json')['report_path'])
            write_json(path, dict(read_object(path), cost_rub=-1))
            return job

        self.worker.side_effect = incorrect
        result = await self.execute()
        self.assertEqual(result['status'], 'cost_unknown')
        self.assertTrue(result['costs']['cost_incomplete'])
        self.assertEqual(result['costs']['worker_runs'], 2)
        self.cli.assert_not_called()

    async def test_restart_unknown_does_not_repeat(self):
        runner = await self.queue()
        runner.review = Mock(side_effect=RuntimeError('lost reply'))
        await runner.run()
        self.assertEqual(operation(self.jobs, runner.key)['status'],
                         'uncertain')
        again = create_server(self.config, self.jobs, series_id=runner.key)
        await again.run()
        self.assertEqual(self.worker.call_count, 2)
        self.cli.assert_not_called()

    async def test_invalid_plans_are_rejected_before_launch(self):
        with patch('orchestrator_series.launch') as launch:
            async with self.client:
                for change in [
                    dict(authorized=False), dict(review_authorized=False),
                    dict(base_ref='stale'),
                    dict(items=[dict(self.request['items'][0], **delta)
                                for delta in [dict(id='x'), dict(id='y')]]),
                    *[dict(items=[dict(self.request['items'][0], **delta)])
                      for delta in [dict(depends_on=['a']),
                                    dict(files=['outside.py']),
                                    dict(checks=['missing']),
                                    dict(risk='high'),
                                    dict(requires_investigation=True)]],
                ]:
                    reply = await self.client.call_tool(
                        'run_series', dict(self.request, **change),
                        raise_on_error=False)
                    self.assertTrue(reply.is_error, change)
            launch.assert_not_called()

    async def test_cancel_active_workers_and_read_only_status(self):
        runner = await self.queue()
        pending = []

        def hold(argv, **kwargs):
            folder = Path(argv[-1])
            pending.append(folder)
            return Mock(poll=lambda: None)

        self.worker.side_effect = hold
        task = asyncio.create_task(runner.run())
        async with self.client:
            for _ in range(100):
                await asyncio.sleep(.05)
                if len(pending) == 2:
                    break
            self.assertEqual(len(pending), 2)
            args = dict(series_id=runner.key)
            with patch('orchestrator_series.launch') as launch:
                again = await self.client.call_tool('run_series', self.request)
                self.assertEqual(again.data['status'], 'running')
                launch.assert_not_called()
            for _ in range(2):
                live = await self.client.call_tool('get_series_result', args)
                self.assertEqual(live.data['status'], 'running')
            await self.client.call_tool('cancel_series', args)
            for folder in pending:
                for _ in range(80):
                    if (folder / 'cancel.requested').is_file():
                        break
                    await asyncio.sleep(.05)
                self.assertTrue((folder / 'cancel.requested').exists())
                write_json(folder / 'status.json', dict(
                    state='finished', outcome='cancelled'))
        await asyncio.wait_for(task, 8)
        row = operation(self.jobs, runner.key)
        self.assertEqual(row['status'], 'cancelled')
        self.assertEqual(self.worker.call_count, 2)
        self.cli.assert_not_called()

    async def test_recover_after_crash_before_final_status(self):
        runner = await self.queue()
        await runner.run()
        state = operation(self.jobs, runner.key)
        self.assertEqual(state['status'], 'completed')
        state['status'] = 'running'
        state['graphs']['c']['status'] = 'running'
        write_json(runner.folder / 'status.json', state)
        again = create_server(self.config, self.jobs, series_id=runner.key)
        await again.run()
        state = operation(self.jobs, runner.key)
        self.assertEqual(state['status'], 'completed')
        self.assertEqual(state['graphs']['c']['status'], 'accepted')
        self.assertEqual(self.cli.call_count, 3)
        self.assertEqual(self.worker.call_count, 3)
        from orchestrator_gui import series_rows
        _, key, values = series_rows(self.jobs)[0]
        self.assertEqual(key, runner.key)
        self.assertIn('3/3', values[3])

    async def test_policy_change_stops_dispatch(self):
        runner = await self.queue()
        self.entry['graph_auto_files'] = []
        write_json(self.config, self.settings)
        await runner.run()
        result = operation(self.jobs, runner.key)
        self.assertEqual(result['status'], 'configuration_changed')
        self.worker.assert_not_called()

    async def test_no_cli_without_review_allowance(self):
        self.request.update(review_authorized=False)
        self.request['limits'].update(max_cli_calls=0)
        state = await self.execute()
        self.assertEqual(state['status'], 'incomplete')
        self.assertEqual(state['graphs']['a']['status'], 'ready_for_review')
        self.assertEqual(state['graphs']['c']['status'], 'blocked')
        self.cli.assert_not_called()

    def confirmed_defect(self):
        def confirm(config, graph, folder, entry, result):
            if result['status'] == 'rework':
                result['counterexamples'] = {
                    'group-1': dict(status='confirmed', source='manual',
                                    id='case'),
                }

        def defect(key, prompt, schema, **options):
            result = self.fake_cli(key, prompt, schema)
            if self.cli.call_count == 1:
                result['answer'] = dict.fromkeys(schema, 'missing field')
            return result

        self.cli.side_effect = defect
        self.mock('orchestrator_graph_review.verify_counterexamples', confirm)
        self.mock('orchestrator_graph_review.regressions').return_value = [
            ('case', {}, ['local-probe']),
        ]
        self.mock('orchestrator_graph_review.reproduce').return_value = (
            'mismatch')
        self.request['items'] = self.request['items'][:1]
        self.request['limits'].update(auto_repair=True)

    async def test_automatic_repair_obeys_worker_and_review_limits(self):
        self.confirmed_defect()
        self.request['limits'].update(max_worker_runs=1)
        result = await self.execute()
        self.assertEqual(result['status'], 'budget_exhausted', result)
        self.assertEqual(self.worker.call_count, 1)
        self.assertEqual(self.cli.call_count, 1)

    async def test_confirmed_defect_runs_one_replacement_and_review(self):
        self.confirmed_defect()
        result = await self.execute()
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(result['costs']['completed'], 1)
        self.assertEqual(result['costs']['proxy_rub'], 6)
        self.assertEqual(result['costs']['review_turns'], 2)
        self.assertEqual(len(result['graphs']['a']['tasks']), 2)
        decisions = [e for e in result['events'] if e['event'] == 'verdict']
        self.assertEqual([d['status'] for d in decisions],
                         ['ready_for_review', 'rework', 'accepted'])
        self.assertNotEqual(decisions[1]['patch_sha256'],
                            decisions[2]['patch_sha256'])

    async def test_crash_in_review_keeps_unknown_result_without_resubmit(self):
        runner = await self.queue()
        self.cli.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await runner.run()
        again = create_server(self.config, self.jobs, series_id=runner.key)
        await again.run()
        result = operation(self.jobs, runner.key)
        self.assertEqual(result['status'], 'uncertain')
        self.assertTrue(result['costs']['cost_incomplete'])
        self.assertEqual(self.worker.call_count, 2)
        self.assertEqual(self.cli.call_count, 1)

    async def test_workflow_deadline_reaps_command_and_cleans_checkout(self):
        self.entry.pop('isolation')
        self.entry['checks'] = {
            'slow': [sys.executable, '-c', 'import time; time.sleep(20)'],
        }
        write_json(self.config, self.settings)
        with patch('orchestrator_series.launch'):
            async with self.client:
                queued = await self.client.call_tool('run_workflow', dict(
                    request_id='deadline', repo='demo', name='slow',
                    timeout_seconds=2, wait_seconds=0))
        key = queued.data['workflow_id']
        runner = create_server(self.config, self.jobs, series_id=key)
        await asyncio.wait_for(runner.run(), timeout=8)
        result = operation(self.jobs, key)
        self.assertEqual(result['status'], 'timed_out', result)
        self.assertEqual(result['checks'][0]['status'], 'cancelled')
        self.assertEqual(git(self.repo, 'worktree', 'list',
                             '--porcelain').count(b'worktree '), 1)
        self.worker.assert_not_called()
        self.cli.assert_not_called()

    def test_review_cancellation_stops_local_process(self):
        interrupt = Mock(side_effect=[False, True])
        with (self.root / 'out').open('wb') as log:
            with self.assertRaises(InterruptedError):
                cancellable_review(
                    [sys.executable, '-c', 'import time; time.sleep(20)'],
                    'local fixture', log, log, interrupt,
                )
        self.assertEqual(interrupt.call_count, 2)

    async def test_workflow_rejects_unregistered_commands(self):
        with patch('orchestrator_series.launch') as launch:
            async with self.client:
                reply = await self.client.call_tool(
                    'run_workflow', dict(request_id='bad', repo='demo',
                                         name='python unregistered.py'),
                    raise_on_error=False)
            self.assertTrue(reply.is_error)
            launch.assert_not_called()

    async def test_graph_budget_blocks_unapproved_cli_calls(self):
        self.request['limits'].update(max_cli_calls=1)
        result = await self.execute()
        self.assertEqual(result['status'], 'budget_exhausted', result)
        self.assertEqual(self.worker.call_count, 2)
        self.cli.assert_not_called()

    async def test_workflow_survives_client_exit(self):
        marker = self.root / 'local-only.txt'
        script = (
            'from pathlib import Path\nimport time\n'
            'time.sleep(.4)\n'
            'Path("a.py").write_text("only in worktree")\n'
            f'with Path({str(marker)!r}).open("a") as f: f.write("once")'
        )
        self.entry.pop('isolation')
        self.entry['checks'] = {'unit': [sys.executable, '-c', script]}
        self.entry['workflows'] = {'local': ['unit']}
        write_json(self.config, self.settings)
        args = dict(request_id='detached', repo='demo', name='local',
                    wait_seconds=0)
        async with self.client:
            result = (await self.client.call_tool('run_workflow', args)).data
        self.assertEqual(result['status'], 'queued')
        key = result['workflow_id']
        for _ in range(150):
            await asyncio.sleep(.2)
            result = operation(self.jobs, key)
            if result['status'] not in ('queued', 'running'):
                break
        folder = directory(self.jobs, key)
        self.assertEqual(result['status'], 'completed',
                         (result, (folder / 'coordinator.log').read_text()))
        async with Client(create_server(self.config, self.jobs)) as client:
            receipt = await client.call_tool(
                'get_workflow_result', dict(workflow_id=key, compact=False))
            self.assertEqual(receipt.data, result)
            repeated = await client.call_tool(
                'run_workflow', dict(args, compact=False))
            self.assertEqual(repeated.data, result)
        self.assertEqual(marker.read_text(), 'once')
        self.assertEqual(result['checks'][0]['exit_code'], 0)
        self.worker.assert_not_called()
        self.cli.assert_not_called()
