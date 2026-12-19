import json
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from fastmcp import Client
from orchestrator_router import cli_route, ollama_available

from orchestrator_mcp import create_server, run_job
from orchestrator import (
    RunControl, execute, save_automation, task_charges, update_budget,
)


FLASH = 'proxyapi/deepseek/deepseek-v4.1-flash-1214'
PRO = 'proxyapi/deepseek/deepseek-v4-pro-0813'
LOCAL = 'ollama/qwen3:8b'


class RoutingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.files = [f'f{i}.py' for i in range(11)]
        self.repo = {
            'path': str(self.root),
            'isolation': {'backend': 'docker'},
            'worker_files': self.files + ['auth.py'],
            'container_checks': {'unit': ['python', '-m', 'pytest']},
        }
        self.config = {
            'model': PRO, 'additional_models': [FLASH],
            'repositories': {'fixture': self.repo},
        }
        self.settings = self.root / 'config.json'
        self.save()
        self.jobs = self.root / 'jobs'
        self.client = Client(create_server(self.settings, self.jobs))
        self.inputs = dict(
            repo='fixture', files=self.files[:1], checks=['unit'],
            task_type='unit_test', complexity='small', risk='low',
            requires_investigation=False, has_tests=True,
        )

    def save(self):
        self.settings.write_text(json.dumps(self.config), encoding='utf-8')

    async def route(self, **overrides):
        result = await self.client.call_tool(
            'route_task', dict(self.inputs, **overrides),
        )
        return result.data

    async def test_auto_and_local_only(self):
        self.repo['automation'] = dict(simple='auto', medium='auto')
        self.config['additional_models'].append(LOCAL)
        self.save()
        async with self.client:
            with patch('orchestrator_router.ollama_available') as probe:
                probe.return_value = True
                decision = await self.route()
                self.assertEqual(decision['model'], LOCAL)
                self.assertIsNone(decision['retry_model'])
                task = dict(repo='fixture', files=self.files[:1],
                            checks=['unit'], routing=decision['routing'])
                self.assertEqual(cli_route(self.config, self.settings, task),
                                 decision)
                self.assertEqual((await self.route(risk='medium'))['model'],
                                 PRO)
                self.assertFalse((await self.route(risk='high'))['delegate'])
                flash = await self.route(flash_only=True)
                self.assertEqual(flash['model'], FLASH)
                self.assertIsNone(flash['retry_model'])
                probe.return_value = False
                self.assertEqual((await self.route())['model'], FLASH)
                self.assertFalse((await self.route(local_only=True))
                                 ['delegate'])
                self.config['allow_cloud'] = False
                self.repo['allow_cloud'] = True
                self.save()
                self.assertFalse((await self.route())['delegate'])
                self.assertFalse((await self.route(risk='medium'))['delegate'])

    async def test_history_is_per_task_and_model(self):
        self.repo['automation'] = dict(simple='auto')
        self.config['additional_models'].append(LOCAL)
        self.save()
        root = self.root / '.orchestrator/runs'
        async with self.client:
            with patch('orchestrator_router.ollama_available',
                       return_value=True):
                for i in range(5):
                    folder = root / f'orchestrator-{i}'
                    folder.mkdir(parents=True)
                    row = dict(repo='fixture', status='no_changes',
                               route=dict(routing=dict(task_type='unit_test')),
                               attempts=[dict(model=LOCAL, worker='passed',
                                              checks=[dict(status='passed')])])
                    (folder / 'report.json').write_text(json.dumps(row))
                    expected = FLASH if i == 4 else LOCAL
                    self.assertEqual((await self.route())['model'], expected)
                other = await self.route(task_type='small_fix')
                self.assertEqual(other['model'], LOCAL)

    def test_remote_weights_rejected(self):
        with patch('orchestrator_router.HTTPConnection') as conn:
            reply = conn.return_value.getresponse.return_value
            reply.status = 200
            reply.read.side_effect = [
                b'{"models":[{"name":"qwen3:8b"}]}',
                b'{"capabilities":["tools"],"remote_host":"external"}',
            ]
            self.assertFalse(ollama_available(LOCAL))
            self.assertFalse(ollama_available('ollama/foo:cloud'))

    def test_local_relay_sends_no_key(self):
        # Docker types are unavailable in Windows Python.
        with patch('socketserver.UnixStreamServer', object, create=True):
            from isolation.relay import Request
        request = MagicMock()
        request.server.calls = 0
        request.server.remaining = None
        request.server.ollama = True
        with patch('isolation.relay.HTTPConnection') as conn:
            Request.forward_request(request, dict(model='qwen3:8b'))
            conn.assert_called_once_with('host.docker.internal', 11434,
                                         timeout=180)
            headers = conn.return_value.request.call_args.args[-1]
            self.assertEqual(headers, {'Content-Type': 'application/json'})

    async def test_decisions_without_execution(self):
        async with self.client:
            for count, model in ((1, FLASH), (3, FLASH), (4, PRO), (10, PRO)):
                decision = await self.route(files=self.files[:count])
                self.assertEqual(decision['model'], model)
                self.assertEqual(decision['max_attempts'], 2)
            for change in (
                dict(task_type='refactor'), dict(complexity='medium'),
                dict(risk='medium'), dict(task_type='traceback_fix'),
                dict(task_type='integration'),
            ):
                self.assertEqual((await self.route(**change))['model'], PRO)
            for change in (
                dict(files=self.files), dict(files=['auth.py']),
                dict(files=['other.py']), dict(files_count=2),
                dict(task_type='architecture'), dict(task_type='production'),
                dict(risk='high'), dict(requires_investigation=True),
                dict(has_tests=False), dict(checks=['unknown']),
                dict(complexity='large'), dict(repo='unknown'),
            ):
                decision = await self.route(**change)
                self.assertFalse(decision['delegate'], change)
                self.assertTrue(decision['reason'])
            self.config['additional_models'] = []
            self.save()
            self.assertFalse((await self.route())['delegate'])
            del self.repo['isolation']
            self.save()
            self.assertFalse((await self.route(risk='medium'))['delegate'])
            self.assertEqual(list(self.jobs.iterdir()), [])

    async def test_flash_only_never_escalates(self):
        async with self.client:
            result = await self.route(flash_only=True)
            self.assertEqual(result['model'], FLASH)
            self.assertIsNone(result['retry_model'])
            for overrides in (dict(risk='medium'), dict(pro_review=True)):
                denied = await self.route(flash_only=True, **overrides)
                self.assertFalse(denied['delegate'])

    async def test_submit_rechecks_and_pins_route(self):
        async with self.client:
            decision = await self.route()
            args = dict(
                repo='fixture', goal='Add test', acceptance=['Pass'],
                checks=['unit'], files=self.files[:1],
                routing=decision['routing'], model=FLASH,
            )
            with patch('orchestrator_mcp.subprocess.Popen') as launch:
                self.repo['worker_files'] = []
                self.save()
                denied = await self.client.call_tool(
                    'submit_task', args, raise_on_error=False,
                )
                self.assertTrue(denied.is_error)
                launch.assert_not_called()
                self.repo['worker_files'] = self.files
                self.save()
                with patch('orchestrator_mcp.repository_files',
                           return_value=('abc', self.files)):
                    queued = await self.client.call_tool('submit_task', args)
                launch.assert_called_once()
            path = self.jobs / queued.data['task_id'] / 'task.json'
            task = json.loads(path.read_text('utf-8'))
            self.assertEqual(task['route'], decision)
            self.assertTrue(task['baseline'])
            self.assertEqual(task['model'], FLASH)
            self.assertEqual(task['base_ref'], 'abc')
            report_dir = self.root / 'report'
            report_dir.mkdir()
            with patch('orchestrator_mcp.run_task') as execute:
                execute.return_value = (report_dir, {
                    'status': 'ready_for_review', 'stages': ['saving'],
                })
                run_job(path.parent, self.settings)
                execute.assert_called_once()
                report = json.loads(
                    (report_dir / 'report.json').read_text('utf-8'),
                )
                self.assertEqual(report['route'], decision)
                self.repo['worker_files'] = []
                self.save()
                run_job(path.parent, self.settings)
                execute.assert_called_once()
                status = json.loads(
                    (path.parent / 'status.json').read_text('utf-8'),
                )
                self.assertEqual(status['state'], 'failed')

    async def test_live_rules_and_budget_reservations(self):
        async with self.client:
            save_automation(self.settings, None, {}, {
                'simple_files': 1, 'monthly_usd': 1, 'task_usd': 0.6,
                'rub_per_usd': 90, 'attempts': 3,
            })
            self.assertEqual((await self.route())['retry_model'], PRO)
            medium = await self.route(files=self.files[:2])
            self.assertEqual(medium['model'], PRO)
            self.assertEqual(medium['max_attempts'], 3)
            save_automation(self.settings, 'fixture', {}, {'escalate': False})
            self.assertIsNone((await self.route())['retry_model'])
            self.assertEqual(update_budget(self.settings, 'fixture', 'a'), 54)
            self.assertEqual(update_budget(self.settings, 'fixture', 'b'), 36)
            self.assertFalse((await self.route())['delegate'])
            update_budget(self.settings, 'fixture', 'a', spent=Decimal('2.5'))
            self.assertTrue((await self.route())['delegate'])
            save_automation(self.settings, 'fixture', {'escalate': False},
                            {'enabled': False})
            self.assertFalse((await self.route())['delegate'])

    async def test_retry_uses_pro_with_remaining_budget(self):
        async with self.client:
            route = await self.route()
        report = {'route': route, 'attempts': [], 'worker_files': ['f0.py'],
                  'reserved_rub': '5'}
        calls = []

        class FakeDocker:
            remaining = Decimal(5)

            def run_worker(self, tree, files, prompt, model, key, policy,
                           folder, events, *args):
                calls.append((model, self.remaining))
                events.write_text('{"type":"text","text":"edited"}\n')
                usage = folder / (events.stem + '-proxyapi.jsonl')
                usage.write_text(
                    'REQUEST_STARTED\n{"usage":{"cost_rub":1.25}}\n',
                )
                return 'passed', 0

        failed = {'status': 'failed', 'name': 'unit', 'exit_code': 1}
        with patch('orchestrator.run_checks',
                   side_effect=[[failed], [{'status': 'passed'}]]):
            status = execute(
                self.root, self.root, [], FLASH, {}, (30, 30), 'test',
                report, {}, {}, {}, RunControl(), FakeDocker(),
            )
        self.assertEqual(status, 'ready_for_review')
        self.assertEqual(calls, [(FLASH, 5), (PRO, Decimal('3.75'))])
        self.assertEqual(task_charges(self.root), (Decimal('2.5'), False,
                                                   False))
        log = self.root / 'worker-3-proxyapi.jsonl'
        log.write_text('REQUEST_STARTED\nBUDGET_STOP\n')
        self.assertEqual(task_charges(self.root), (Decimal('2.5'), True, True))
