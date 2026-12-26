"""No provider, Docker, real Codex thread or CLI required."""

import json
import unittest
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from benchmarks import stage41 as bench
from benchmarks import stage41_flash as flash
from benchmarks import stage41_live as live
from benchmarks import stage41_report as report
from orchestrator import read_object, task_charges, update_budget
from orchestrator_mcp import write_json

if __package__:
    from .test_stage29 import SeriesFixture
else:
    from test_stage29 import SeriesFixture


class Reservations(SeriesFixture):
    def setUp(self):
        super().setUp()
        self.settings['reviewer'] = {'joint': True, 'batch_size': 3}
        self.settings['automation'] = {'task_usd': 0.03, 'attempts': 1, 'escalate': False}
        write_json(self.config, self.settings)
        for item in self.request['items']:
            item['depends_on'] = []
        self.request['limits'].update(
            single_review_per_wave=True, max_parallel=3, max_cli_calls=1, budget_rub=30
        )

    async def test_one_review_for_disjoint_scopes(self):
        runner = await self.queue()
        plan = deepcopy(runner.plan)
        await runner.run()
        self.assertEqual(runner.plan, plan)
        self.assertEqual(runner.state['status'], 'completed')
        self.assertEqual(runner.state['cli_reserved'], 1)
        self.assertEqual(runner.state['costs']['review_turns'], 1)
        self.cli.assert_called_once()
        self.assertEqual(len(self.cli.call_args.args[2]), 3)

    async def test_oversize_stops_before_first_call(self):
        from orchestrator_graph_review import render

        def oversize(packets):
            if len(packets) > 1:
                raise ValueError('Too large')
            return render(packets)

        with patch('orchestrator_graph_review.render', oversize):
            result = await self.execute()
        self.assertNotEqual(result['status'], 'completed')
        self.cli.assert_not_called()

    async def test_threshold_stops_next_wave(self):
        self.request['limits'].update(
            max_parallel=2, max_cli_calls=2, review_credit_threshold=0.001
        )
        result = await self.execute()
        self.assertEqual(result['status'], 'budget_exhausted')
        self.assertEqual(self.worker.call_count, 2)
        self.cli.assert_called_once()

    async def test_plan_refuses_incompatible_waves(self):
        with patch('orchestrator_series.launch') as launch:
            async with self.client:
                for change in ({'max_parallel': 2}, {'auto_repair': True}):
                    request = deepcopy(self.request)
                    request['limits'].update(change)
                    response = await self.client.call_tool(
                        'run_series', request, raise_on_error=False
                    )
                    self.assertTrue(response.is_error)
            launch.assert_not_called()


class Stand(unittest.TestCase):
    def test_budget_and_unknown_residual(self):
        pairs = list(bench.schedule())
        self.assertEqual(
            [sum(p[k] for p in pairs) for k in ('rub', 'credits', 'flash', 'reviews')],
            [630, 390, 189, 25],
        )
        args = {'balance': 27, 'reserved': 0, 'credits': 2, 'charged': 0, 'flash': 0, 'reviews': 0}
        self.assertEqual(bench.remaining(pairs[0], **args)['reserve_rub'], 27)
        for k, v in [
            ('balance', None),
            ('balance', 26),
            ('credits', 30),
            ('reviews', 2),
            ('flash', 10),
            ('reserved', 0.1),
            ('charged', float('nan')),
        ]:
            with self.assertRaises(ValueError):
                bench.remaining(pairs[0], **{**args, k: v})

    def test_unsettled_reserve_blocks_next_worker(self):
        with TemporaryDirectory() as temp:
            config = Path(temp) / 'config.json'
            write_json(
                config,
                {'repositories': {'orders': {'path': temp}}, 'automation': {'task_usd': 0.03}},
            )
            reserve = update_budget(config, 'orders', 'one')
            update_budget(config, 'orders', 'one', spent=reserve, unresolved=True)
            self.assertTrue(read_object(config.with_suffix('.budget.json'))['one']['reserved'])
            with self.assertRaises(ValueError):
                update_budget(config, 'orders', 'two')
            update_budget(config, 'orders', 'one', spent=Decimal('.12'))
            self.assertEqual(update_budget(config, 'orders', 'two'), 3)

    def invoke(self, usage, *, finish='stop', source=None):
        with TemporaryDirectory() as temp, patch.object(flash, 'HTTPSConnection') as conn:
            tree = Path(temp).resolve()
            path = tree / 'order01' / 'amounts.py'
            path.parent.mkdir()
            path.write_text(source or bench.FILES[path.name], encoding='utf8')
            events = tree / 'worker-1.jsonl'
            result = conn.return_value.getresponse.return_value
            result.status = 200
            result.read.return_value = json.dumps(
                {
                    'usage': usage,
                    'choices': [{'finish_reason': finish, 'message': {'content': 'x = 1'}}],
                }
            ).encode()
            status, _ = flash.run(
                tree,
                ['order01/amounts.py'],
                flash.FLASH,
                'fixture',
                events,
                120,
                lambda: False,
                Decimal(3),
            )
            conn.return_value.request.assert_called_once()
            self.assertEqual(path.read_text().strip() == 'x = 1', status == 'passed')
            return status, task_charges(tree)

    def test_one_charge_even_when_truncated(self):
        for finish in ('stop', 'length'):
            status, (cost, unknown, _) = self.invoke({'cost_rub': 0.11}, finish=finish)
            self.assertEqual(status == 'passed', finish == 'stop')
            self.assertEqual(cost, Decimal('.11'))
            self.assertFalse(unknown)

    def test_unknown_or_excessive_cost_is_not_zero(self):
        for usage in ({}, {'cost_rub': -1}, {'cost_rub': 5}):
            status, (cost, unknown, _) = self.invoke(usage)
            self.assertTrue(unknown)
            self.assertEqual(status, 'failed')
            if usage.get('cost_rub') == 5:
                self.assertEqual(cost, 5)

    def test_arbitrary_text_prohibited(self):
        with self.assertRaises(ValueError):
            self.invoke({}, source='unapproved text')

    def test_replay_never_promotes_simulation(self):
        with self.assertRaises(ValueError):
            bench.reconcile({'plan': {}, 'decision': {'status': 'simulation'}})

    def test_pilot_receipts(self):
        data = read_object(Path(bench.__file__).with_name('stage41-pilot.json'))
        result = report.replay(data)
        self.assertEqual(result['accepted'], [3, 0])
        self.assertEqual(result['calls'], 7)
        self.assertEqual(result['rub'], '1.6487632')
        self.assertEqual(result['credits'], 2.819585)
        self.assertIsNone(result['saving_pct'])
        self.assertFalse(result['advance'])
        self.assertAlmostEqual(
            result['initial'] + result['intermediate'] + result['final'], result['M']
        )
        data['workers'].append(data['workers'][0])
        with self.assertRaises(ValueError):
            report.replay(data)

    def test_repeat_receipts_include_previous_spend(self):
        data = read_object(Path(bench.__file__).with_name('stage41-pilot-v2.json'))
        result = report.replay(data)
        self.assertEqual(result['accepted'], [3, 0])
        self.assertIsNone(result['saving_pct'])
        self.assertFalse(result['advance'])
        self.assertEqual(result['rub'], '1.4919964')
        self.assertEqual(result['failed_rub'], '0.7246624')
        self.assertEqual(result['flash_reasoning'], 13460)
        self.assertEqual(result['credits'], 1.7551)
        self.assertEqual(result['M'], result['initial'])
        self.assertEqual(result['final'], 0)
        self.assertEqual(result['remaining_credits'], 385.425315)
        self.assertEqual(result['remaining_rub'], '626.8592404')
        data['workers'][0]['reasoning_effort'] = 'high'
        with self.assertRaises(ValueError):
            report.replay(data)

    def test_v3_debits_stopped_controller_and_separate_probe(self):
        data = read_object(Path(bench.__file__).with_name('stage41-pilot-v3.json'))
        result = report.replay(data)
        self.assertEqual(result['accepted'], [3, 0])
        self.assertEqual(result['calls'], 6)
        self.assertEqual(result['flash_reasoning'], 0)
        self.assertEqual(result['rub'], '0.182798')
        self.assertEqual(result['failed_rub'], '0.045644')
        self.assertEqual(result['initial'], 0.6312)
        self.assertEqual(result['final'], 0.6351)
        self.assertEqual(result['M'], 1.2663)
        self.assertEqual(result['credits'], 2.1209)
        self.assertEqual(result['remaining_rub'], '626.6525664')
        self.assertEqual(result['remaining_credits'], 383.304415)
        self.assertFalse(result['advance'])
        self.assertIsNone(result['saving_pct'])
        for field, value in [('rub', '0'), ('reasoning', 1), ('reasoning_status', 'unknown')]:
            changed = deepcopy(data)
            changed['workers'][0][field] = value
            with self.assertRaises(ValueError):
                report.replay(changed)
        data['experiment']['samples'].pop(0)
        with self.assertRaises(ValueError):
            report.replay(data)

    def test_missed_usage_notice(self):
        current = {
            'inputTokens': 100,
            'cachedInputTokens': 0,
            'outputTokens': 10,
            'reasoningOutputTokens': 5,
        }
        event = {'last': current, 'total': current}
        self.assertEqual(live.usage([event])['credits'], 0.0075)
        with self.assertRaises(ValueError):
            live.usage([event, {'last': current, 'total': dict(current, inputTokens=300)}])

    def test_no_paid_repeat(self):
        with patch.object(live, 'balance', side_effect=AssertionError):
            for side in ('direct', 'experiment'):
                with self.assertRaisesRegex(ValueError, 'already measured'):
                    live.chat(side)
