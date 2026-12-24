"""Offline advisory routing tests. No submissions or model subprocesses."""

import asyncio
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastmcp import Client

from benchmarks import stage35
from benchmarks.stage34_sim import FLASH, simulate
from benchmarks.stage35_sim import configure
from orchestrator import read_object
from orchestrator_forecast import diagnosis, directory, predict, validation
from orchestrator_mcp import create_server, run_job
from orchestrator_router import cli_route


def sample(credits, api=0):
    return dict(credits=credits, main=credits, cli=0, api_rub=api,
                responses=2, cached_tokens=10, new_tokens=10, retries=0,
                seconds=10, local_seconds=0, manual_minutes=0,
                interventions=0, polls=0, summary_bytes=0,
                api_source='simulation', phases={'support': credits},
                fallback=False)


def profile(key='test'):
    rows = [dict(id=str(n), direct=sample(10), delegate=sample(cost, 9),
                 accepted=dict(direct=10, delegate=10),
                 issues=[], exceeded=[]) for n, cost in enumerate((2, 4, 6))]
    return dict(class_id=key, size=10, source='simulation', confirmed=False,
                comparable=True, rows=rows, tasks='a'*64, threads=['train'],
                policy='v1')


class ForecastTest(unittest.TestCase):
    def test_mean_range_and_risk(self):
        data = profile()
        data['rows'][0]['delegate'].update(retries=2, fallback=True)
        forecast = predict(data, 10, [])
        self.assertEqual(forecast['recommendation'], 'delegate')
        self.assertEqual(forecast['delegate']['credits'], 4)
        self.assertEqual(forecast['delegate']['range'], [2, 6])
        self.assertAlmostEqual(forecast['delegate']['retry_rate'], 1/3)
        self.assertAlmostEqual(forecast['delegate']['fallback_rate'], 1/3)
        self.assertFalse(forecast['auto_select'])
        data.update(confirmed=True, source='measured')
        self.assertFalse(predict(data, 10, [])['auto_select'])
        self.assertTrue(predict(data, 10, [])['confirmed'])
        loss = dict(negative=True, error=9, regression=True, fallback_reason='no_saving')
        self.assertFalse(predict(data, 10, [loss])['confirmed'])
        data.update(source='simulation')
        self.assertFalse(predict(data, 10, [])['confirmed'])

    def test_no_extrapolation_or_quality_bypass(self):
        for fault in ('few', 'quality', 'limits', 'order'):
            data = profile()
            if fault == 'few':
                data['rows'].pop()
            elif fault == 'quality':
                data['rows'][0]['issues'].append('failed_acceptance')
            elif fault == 'limits':
                data['rows'][1]['exceeded'].append('experiment.seconds')
            else:
                data['comparable'] = False
            self.assertIsNone(predict(data, 10, [])['recommendation'], fault)

    def test_direct_and_local(self):
        data = profile()
        result = predict(data, 8, [])
        self.assertEqual(result['recommendation'], 'direct')
        self.assertEqual(result['excluded'], {'delegate': 'budget'})
        for row in data['rows']:
            row['local'] = sample(1)
        self.assertEqual(predict(data, 10, [])['recommendation'], 'local')
        data['rows'][0].pop('local')
        self.assertNotIn('local', predict(data, 10, []))
        for row in data['rows']:
            row['delegate'] = sample(11)
        self.assertEqual(predict(data, 10, [])['recommendation'], 'direct')

    def test_chat_vs_cli_pressure(self):
        for main, cli, action in [(2, 7, 'check_review_batch_and_retries'),
                                  (6, 1, 'reduce_chat_calls_and_reloads'),
                                  (5, 1, 'within_target')]:
            result = diagnosis(sample(10), dict(main=main, cli=cli,
                                                 credits=main+cli))
            self.assertEqual(result['action'], action)
            self.assertEqual(result['target_main'], 6-cli)

    def test_outcome_failures_are_visible(self):
        data = profile()
        forecast = predict(data, 10, [])
        good, bad, incomplete = data['rows']
        bad['delegate'] = sample(12)
        incomplete.pop('delegate')
        incomplete['issues'] = ['failed_acceptance']
        records = [stage35.score(forecast, r) for r in data['rows']]
        self.assertEqual(records[0]['error'], -2)
        self.assertEqual(records[1]['error'], 8)
        self.assertIsNone(records[2]['error'])
        summary = validation(records)
        self.assertEqual(summary['mae'], 5)
        self.assertEqual(summary['scored'], 2)
        self.assertEqual(summary['negative'], 1)
        self.assertEqual(summary['regressions'], 2)
        self.assertEqual(predict(data, 10, records)['recommendation'], None)

    def test_optional_local_requires_equivalent_result(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'local.json'
            row = dict(direct=dict(results={'order01': dict(patch_sha256='abc')}))
            limits = dict(seconds=5, interventions=0, manual_minutes=0)
            stage35.save(path, dict(**limits, operation='normalize',
                                    patches={'order01': 'abc'},
                                    complete_history=True, independent_tests=True,
                                    no_regressions=True,
                                    responses={'r': dict(input_tokens=100,
                                                         cached_input_tokens=0,
                                                         output_tokens=10)}))
            result = stage35.local_sample(path, row, 'normalize', limits)
            self.assertEqual(result['credits'], .0075)
            self.assertIsNone(stage35.local_sample(path, row, 'other', limits))
            row['direct']['results']['order01']['patch_sha256'] = 'changed'
            self.assertIsNone(stage35.local_sample(path, row, 'normalize', limits))


class IntegrationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / 'config.json'
        entry = dict(path=str(self.root), worker_files=['orders.py', 'auth.py'],
                     isolation={'backend': 'docker'},
                     container_checks={'orders': ['python', 'test.py']},
                     forecast=dict(revision='v1', model='fake', reasoning='medium'))
        self.settings = dict(model=FLASH, repositories={'orders': entry})
        self.task = dict(repo='orders', files=['orders.py'], checks=['orders'],
                         routing=dict(task_type='small_fix', risk='low',
                                      complexity='small', has_tests=True,
                                      requires_investigation=False, batch_size=10))
        stage35.save(self.config, self.settings)
        self.key = self.route()['forecast']['class_id']
        self.folder = directory(self.config, self.key)

    def route(self):
        return cli_route(self.settings, self.config, self.task)

    async def test_mcp_cli_execution_and_denied_scope(self):
        before = self.route()
        self.assertEqual(before['forecast']['reason'], 'no_matching_history')
        data = profile(self.key)
        for row in data['rows']:
            row['delegate'] = sample(12)
        stage35.save(self.folder / 'profile.json', data)
        args = dict(repo='orders', files=['orders.py'], checks=['orders'],
                    **self.task['routing'])
        with patch('orchestrator_mcp.start_worker') as start:
            async with Client(create_server(self.config, self.root / 'jobs')) as client:
                decision = (await client.call_tool('route_task', args)).data
                self.assertEqual(decision, self.route())
                self.assertEqual(decision['forecast']['recommendation'], 'direct')
                self.assertTrue(decision['delegate'])
                self.assertEqual(decision['model'], FLASH)
                for overrides in [dict(files=['auth.py']), dict(risk='high'),
                                  dict(requires_investigation=True)]:
                    result = await client.call_tool('route_task', dict(args, **overrides))
                    self.assertFalse(result.data['delegate'])
                    self.assertEqual(result.data['forecast']['reason'], 'policy_blocked')
                start.assert_not_called()
                goal = '\n'.join(f'[{i}] Fix' for i in range(10))
                with patch('orchestrator_mcp.repository_files',
                           return_value=('base', self.task['files'])):
                    queued = await client.call_tool(
                        'submit_task', dict(self.task, goal=goal, acceptance=['Pass']),
                    )
                start.assert_called_once()
        job = self.root / 'jobs' / queued.data['task_id']
        self.assertEqual(read_object(job / 'task.json')['route'], decision)
        # A new observation after submission cannot rewrite the pinned forecast.
        stage35.save(self.folder / 'results' / 'later.json', dict(
            class_id=self.key, results=[dict(negative=True, error=5,
                                           regression=True, fallback_reason='timeout')],
        ))
        self.assertIsNone(self.route()['forecast']['recommendation'])
        with patch('orchestrator_mcp.run_task') as execute:
            execute.return_value = (job, dict(status='ready_for_review', stages=['saving']))
            run_job(job, self.config)
            execute.assert_called_once()
        self.assertEqual(read_object(job / 'report.json')['route'], decision)
        self.assertEqual(dict(decision, forecast=None), dict(before, forecast=None))
        self.assertFalse(self.config.with_suffix('.budget.json').exists())

    def test_class_separation(self):
        stage35.save(self.folder / 'profile.json', profile(self.key))
        for key, value in [('batch_size', 1), ('task_type', 'crud'),
                           ('flash_only', True)]:
            with patch.dict(self.task['routing'], {key: value}):
                self.assertEqual(self.route()['forecast']['reason'], 'no_matching_history')
        entry = self.settings['repositories']['orders']
        for field in ('revision', 'model', 'reasoning'):
            with patch.dict(entry['forecast'], {field: 'new'}):
                self.assertEqual(self.route()['forecast']['samples'], 0)
        entry['container_checks']['orders'].append('-v')
        self.assertEqual(self.route()['forecast']['samples'], 0)

    def test_corrupt_profile_does_not_change_permissions(self):
        stage35.save(self.folder / 'profile.json', {'class_id': self.key})
        result = self.route()
        self.assertTrue(result['delegate'])
        self.assertEqual(result['forecast']['reason'], 'invalid_history')

    def test_frozen_prediction_and_held_out_regression(self):
        data = profile(self.key)
        stage35.save(self.folder / 'profile.json', data)
        frozen = stage35.run(self.config, self.task)
        new = deepcopy(data)
        args = dict(check=self.root, forecast_id=frozen['forecast_id'])
        with patch.object(stage35, 'observations', return_value=new):
            for change in [{}, dict(tasks='b'*64),
                           dict(threads=['test'], policy='changed'),
                           dict(policy='v1', source='measured')]:
                new.update(change)
                with self.assertRaises(ValueError):
                    stage35.run(self.config, self.task, **args)
            new.update(source='simulation')
            new['rows'][2]['delegate'].update(fallback=True, credits=15)
            result = stage35.run(self.config, self.task, **args)
            self.assertEqual(result['summary']['negative'], 1)
            self.assertEqual(result['summary']['fallback_reasons'], ['returned_to_codex'])
            with self.assertRaises(ValueError):
                stage35.run(self.config, self.task, **args)
        after = self.route()['forecast']
        self.assertEqual(after['reason'], 'validation_regression')
        self.assertIsNone(after['recommendation'])
        self.assertFalse(after['auto_select'])


class PilotTest(unittest.TestCase):
    def test_real_stage34_reader_no_charge_or_extrapolation(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            baseline = root / 'pilot'
            asyncio.run(simulate(baseline, pilot_only=True))
            task = configure(root, baseline, size=3)
            preview = stage35.run(root / 'config.json', task, train=baseline)
            self.assertEqual(preview['reason'], 'insufficient_pairs')
            self.assertEqual(preview['source'], 'simulation')
            self.assertFalse(preview['confirmed'])
            self.assertEqual(preview['samples'], 1)
            self.assertEqual(preview['delegate']['retries'], 1)
            self.assertEqual(preview['delegate']['cli'], .3525)
            self.assertAlmostEqual(sum(preview['delegate']['phases'].values()),
                                   preview['delegate']['credits'])
            config = read_object(root / 'config.json')
            config['repositories']['orders']['forecast']['reasoning'] = 'high'
            stage35.save(root / 'other.json', config)
            with self.assertRaisesRegex(ValueError, 'effort'):
                stage35.run(root / 'other.json', task, train=baseline)
