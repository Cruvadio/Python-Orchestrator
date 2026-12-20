from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastmcp import Client

from benchmarks.stage14 import (
    FILES, GOAL, HERE, control, fixture, verify_fixture,
)
from benchmarks.run import MODEL
from orchestrator import read_object
from orchestrator_mcp import create_server, write_json


class Stage14Test(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = self.root / 'config.json'
        self.jobs = self.root / 'jobs'
        self.repo = self.root / 'repo'
        fixture(self.repo)
        self.entry = dict(
            path=str(self.repo), worker_files=list(FILES),
            isolation=dict(backend='docker'),
            container_checks={'orders': ['python', 'orders_checks.py']},
        )
        self.save()
        self.client = Client(create_server(self.config, self.jobs))

    def save(self):
        write_json(self.config, dict(
            model=MODEL, repositories={'orders': self.entry},
        ))

    def test_control_and_fixture_pin(self):
        stored = read_object(HERE / 'orders-control.json')
        with patch('benchmarks.stage14.DockerIsolation') as docker:
            docker.return_value.image = stored['image']
            self.assertEqual(control(), stored)
            docker.return_value.image = 'changed'
            with self.assertRaises(ValueError):
                control()
        verify_fixture(self.repo)
        (self.repo / 'report.py').write_text('unexpected')
        with self.assertRaises(ValueError):
            verify_fixture(self.repo)

    def finish(self, task, status='ready_for_review'):
        job = self.jobs / task
        job.mkdir(exist_ok=True)
        if not (job / 'task.json').exists():
            write_json(job / 'task.json', {})
        run_id = 'orchestrator-' + task[:12]
        folder = self.root / '.orchestrator/runs' / run_id
        scope = job / 'repository.json'
        files = read_object(scope)['worker_files'] if scope.exists() else []
        folder.mkdir(parents=True)
        report = folder / 'report.json'
        write_json(job / 'status.json', dict(
            state='finished', outcome=status, report_path=str(report),
        ))
        write_json(report, dict(
            id=folder.name, repo='orders', status=status,
            isolation_image='image', worker_files=files,
            check_names=['orders'],
            patch_sha256='abc', baseline=dict(status='passed', checks=[]),
            attempts=[dict(worker='passed', checks=[
                dict(name='orders', status='failed' if status ==
                     'checks_failed' else 'passed', log='run.log'),
            ], diagnostics=[dict(error='AssertionError')])],
            repair_context=dict(fragments=[dict(code='assert 1')]),
        ))
        (folder / 'run.log').write_text('private log data')

    async def test_details_and_meter(self):
        task = uuid4().hex
        self.finish(task, 'checks_failed')
        async with self.client:
            async def get(**opts):
                result = await self.client.call_tool(
                    'get_task_result', dict(task_id=task, **opts))
                return result.data

            self.assertIn('private log data', str(await get()))
            self.assertEqual(await get(compact=True),
                             await get(detail='summary'))
            issues = await get(detail='issues')
            self.assertEqual(issues['failed'], ['orders'])
            self.assertIn('assert 1', str(issues))
            self.assertNotIn('private log data', str(issues))
            brief = await get(detail='status')
            self.assertEqual(brief['status'], 'checks_failed')
            self.assertNotIn('report', brief)
            usage = (await self.client.call_tool('get_context_usage')).data
            self.assertEqual(usage['totals']['calls'], 5)
            self.assertGreater(usage['totals']['text_bytes'], 0)
            self.assertNotIn('private log data', str(usage))
            self.assertEqual(
                usage, (await self.client.call_tool('get_context_usage')).data,
            )

    async def test_parallel_resume_and_combined_failure(self):
        args = dict(repo='orders', files=list(FILES), goal=GOAL, risk='low',
                    checks=['orders'], requires_investigation=False,
                    wait_seconds=0, auto_accept=True, authorized=True)
        async with self.client:
            async def call(tool, **kw):
                return (await self.client.call_tool(tool, kw)).data

            def review(config, folder, report, **kw):
                return dict(files=report['worker_files'], patch_sha256='abc')

            with (patch('orchestrator_mcp.start_worker') as start,
                  patch('orchestrator_mcp.integrate',
                        side_effect=lambda r, b, *a: b),
                  patch('orchestrator_mcp.review', side_effect=review),
                  patch('orchestrator_mcp.final_checks') as final):
                start.return_value.poll.return_value = None
                run = await call('execute_task_graph', **args)
                self.assertEqual(start.call_count, 2)
                for node in run['nodes'][:2]:
                    self.finish(node['task_id'])
                resume = dict(graph_id=run['graph_id'], wait_seconds=0,
                              auto_accept=True)
                run = await call('resume_task_graph', **resume)
                self.assertEqual(run['status'], 'needs_review')
                self.assertEqual(start.call_count, 2)
                self.entry['graph_auto_files'] = list(FILES)
                self.save()
                job = self.jobs / run['nodes'][0]['task_id']
                path = Path(read_object(job / 'status.json')['report_path'])
                checked = read_object(path)
                write_json(path, dict(checked, quality=dict(
                    level='independent', issues=[dict(rule='broad_exception')],
                )))
                held = await call('resume_task_graph', **resume)
                self.assertEqual(held['status'], 'needs_review')
                self.assertEqual(held['nodes'][0]['quality']['level'],
                                 'independent')
                self.assertEqual(start.call_count, 2)
                write_json(path, checked)
                run = await call('resume_task_graph', **resume)
                self.assertEqual(start.call_count, 3)
                self.finish(run['nodes'][2]['task_id'])
                final.return_value = [dict(name='orders', status='failed')]
                result = await call('resume_task_graph', **resume)
                self.assertEqual(result['status'], 'checks_failed')
                self.assertNotIn('patch_sha256', result)
                self.assertEqual(start.call_count, 3)
