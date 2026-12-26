"""No provider, real file locks. All tariff and usage examples are simulations."""

import io
import json
import socketserver
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from time import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

from benchmarks.stage44 import profile
from orchestrator import update_budget
from orchestrator_flash_budget import (
    Budget,
    Denied,
    Policy,
    digest,
    monitor,
    preflight,
    read_ledger,
    reconcile,
)
from orchestrator_mcp import write_json


class Accounting(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / 'config.json'
        self.setup_policy()

    def setup_policy(self, **overrides):
        params = {**profile(), **overrides}
        self.settings = {
            'repositories': {'sample': {'isolation': {'flash_budget': params}}},
            'automation': {'task_usd': 0.03, 'monthly_usd': 1, 'rub_per_usd': 100},
        }
        write_json(self.config, self.settings)
        self.plan = {
            'config_hash': digest(self.settings),
            'flash_budget': params,
            'limits': {'budget_rub': 30},
            'attempts_per_worker': 3,
            'repo': 'sample',
            'id': 'series',
        }

    def job(
        self,
        name='first',
        node='a',
        graph='one',
        phase='implementation',
        series='series',
        attempt=1,
        deadline=None,
        cancelled=lambda: False,
    ):
        task = {
            'repo': 'sample',
            'model': profile()['model'],
            'graph_id': graph,
            'node_id': node,
            'series_id': series,
            'phase': phase,
        }
        plan = dict(self.plan, id=series)
        gate = Budget(self.config, plan, task, name, deadline or time() + 100, cancelled)
        gate.start_attempt(attempt)
        return gate

    def send(self, budget, cost=0.1):
        with budget.dispatch(4096, 8192) as rows:
            rows.append({'cost_rub': cost})
        return budget.ops[-1]

    def test_rounding_caps_and_inclusive_boundary(self):
        self.setup_policy(balance_rub=0.925696)
        b = self.job()
        self.assertEqual(b.policy.price(4096, 8192), Decimal('0.925696'))
        self.assertEqual(
            Policy(**dict(profile(), surcharge_rub=0.00000001)).price(4096, 8192),
            Decimal('0.9256961'),
        )
        self.send(b, 0.925696)
        with self.assertRaises(Denied):
            self.send(b)
        for args in [(0, 2), (8193, 1), (1024, 8193), (True, 1)]:
            with self.assertRaises(Denied):
                b.policy.price(*args)

    def test_every_ceiling_is_independent(self):
        for key in ['graph_rub', 'balance_rub', 'key_rub', 'experiment_rub', 'series']:
            with self.subTest(key=key):
                if key == 'series':
                    self.setup_policy()
                    self.plan['limits']['budget_rub'] = 0.9256959
                else:
                    self.setup_policy(**{key: 0.9256959})
                with self.assertRaises(Denied):
                    self.send(self.job())
                self.assertEqual(read_ledger(self.config), {})

    def test_task_and_graph_and_expense_across_series(self):
        self.setup_policy(graph_rub=3.3, experiment_rub=4)
        b = self.job()
        for _ in range(3):
            self.send(b, 0.8)
        with self.assertRaisesRegex(Denied, 'task'):
            self.send(b)
        with self.assertRaises(Denied):
            self.send(self.job('other', 'b'))
        self.send(self.job('other', 'b', series='two'), 0.8)
        with self.assertRaisesRegex(Denied, 'experiment'):
            self.send(self.job('last', 'c', series='three'))

    def test_race_one_slot_then_refund(self):
        self.setup_policy(key_rub=1.1)
        barrier = Barrier(2)
        release = Event()

        def spend(name):
            gate = self.job(name, series=name)
            barrier.wait(timeout=10)
            try:
                with gate.dispatch(4096, 8192) as receipts:
                    if not release.wait(10):
                        raise AssertionError('Network wait held the account lock')
                    receipts.append({'cost_rub': 0.1})
                return True
            except Denied:
                release.set()
                return False

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(spend, ['one', 'two'])), [False, True])
        self.assertEqual(len(read_ledger(self.config)), 1)
        self.send(self.job('third'))
        self.assertEqual(
            sum(Decimal(r['rub']) for r in read_ledger(self.config).values()), Decimal('0.2')
        )

    def test_count_all_phases_and_preserve_across_workers(self):
        for i in range(3):
            for j in range(15):
                gate = self.job(
                    f'{i}-{j}',
                    str(j),
                    str(i),
                    ['implementation', 'context', 'plan', 'self_review'][j % 4],
                )
                self.send(gate)
            with self.assertRaisesRegex(Denied, 'call limit'):
                self.send(self.job('extra', 'extra', str(i)))
        with self.assertRaisesRegex(Denied, 'call limit'):
            self.send(self.job('last', 'last', 'four'))
        self.assertEqual(len(read_ledger(self.config)), 45)

    def test_limits_attempts_and_repairs_survive_replacement(self):
        for n in range(1, 4):
            self.send(self.job(attempt=n))
        with self.assertRaises(Denied):
            self.send(self.job(attempt=4))
        with self.assertRaisesRegex(Denied, 'Node attempt'):
            self.send(self.job('replacement', phase='repair'))
        for i in range(3):
            self.send(self.job(f'repair{i}', str(i), phase='repair'))
        with self.assertRaisesRegex(Denied, 'Repair limit'):
            self.send(self.job('repair4', 'other', phase='repair'))

    def test_cancel_between_reservation_and_intent(self):
        flag = Mock(side_effect=[False, True])
        with self.assertRaises(Denied):
            self.send(self.job(cancelled=flag))
        (row,) = read_ledger(self.config).values()
        self.assertEqual((row['state'], row['rub'], row['reserved']), ('released', '0', False))
        self.assertFalse(any(e['state'] == 'sent' for e in row['events']))

    def test_cancel_during_call_preserves_charge_and_prevents_next(self):
        cancelled = Event()
        b = self.job(cancelled=cancelled.is_set)
        with b.dispatch(4096, 8192) as receipts:
            cancelled.set()
            with self.assertRaises(BlockingIOError):
                reconcile(self.config, b.ops[-1], '0.1', 'too early')
            receipts.append({'cost_rub': 0.1})
        self.assertEqual(b.spent, Decimal('0.1'))
        with self.assertRaises(Denied):
            self.send(b)

    def test_timeout_unknown_manual_reconciliation_and_duplicate(self):
        b = self.job()
        with self.assertRaises(TimeoutError), b.dispatch(4096, 8192):
            raise TimeoutError
        op = b.ops[0]
        self.assertTrue(b.unknown)
        row = read_ledger(self.config)[op]
        self.assertEqual(row['state'], 'uncertain')
        self.assertTrue(row['reserved'])
        with self.assertRaises(Denied):
            self.send(self.job('other'))
        reconcile(self.config, op, '0.08', 'verified-1')
        reconcile(self.config, op, '0.08', 'verified-1')
        self.assertEqual(read_ledger(self.config)[op]['rub'], '0.08')
        with self.assertRaises(Denied):
            reconcile(self.config, op, '0', 'verified-2')
        with self.assertRaisesRegex(Denied, 'Duplicate'):
            self.send(self.job())
        self.send(self.job('other'))

    def test_invalid_missing_conflicting_and_overpriced_receipt(self):
        for usage in [
            [],
            [{}],
            [{'cost_rub': -1}],
            [{'cost_rub': 1}],
            [{'cost_rub': 0.2}, {'cost_rub': 0.1}],
            [{'cost_rub': 0.1, 'prompt_tokens': 4097}],
        ]:
            with self.subTest(usage=usage):
                key = str(len(read_ledger(self.config)))
                b = self.job(key, node=key)
                with b.dispatch(4096, 8192) as receipts:
                    receipts.extend(usage)
                self.assertTrue(b.unknown)
                self.assertTrue(read_ledger(self.config)[b.ops[0]]['reserved'])
                reconcile(self.config, b.ops[0], '0', 'synthetic')

    def test_deadline_and_tariff(self):
        with self.assertRaises(Denied):
            self.send(self.job(deadline=time() - 1))
        b = self.job()
        self.setup_policy(tariff='updated')
        with self.assertRaisesRegex(Denied, 'Configuration changed'):
            self.send(b)
        self.setup_policy(valid_until=time() - 1)
        with self.assertRaises(Denied):
            self.send(self.job())
        self.assertFalse(read_ledger(self.config))

    def test_owner_lost_after_intent_keeps_slot_until_confirmed(self):
        b = self.job()
        script = """
import json, os, sys
from pathlib import Path
from time import time
from orchestrator_flash_budget import Budget
plan,task=json.loads(sys.argv[2])
b=Budget(Path(sys.argv[1]),plan,task,'first',time()+60,lambda:False)
b.start_attempt(1)
with b.dispatch(4096,8192):
    os._exit(17)
"""
        child = subprocess.run(
            [sys.executable, '-c', script, str(self.config), json.dumps([self.plan, b.task])],
            timeout=30,
            check=False,
        )
        self.assertEqual(child.returncode, 17)
        op, row = next(iter(read_ledger(self.config).items()))
        self.assertTrue(row['reserved'])
        self.assertEqual(row['state'], 'sent')
        with self.assertRaisesRegex(Denied, 'Abandoned'):
            self.send(self.job('other'))
        with self.assertRaisesRegex(Denied, 'Abandoned'):
            update_budget(self.config, 'sample', 'legacy')
        with self.assertRaisesRegex(Denied, 'Duplicate'):
            self.send(b)
        reconcile(self.config, op, '0.08', 'verified after restart')
        self.send(self.job('other'))

    def test_balance_snapshot_and_task_cap_survive_new_worker(self):
        self.send(self.job(), 0.9)
        self.setup_policy(balance_rub=1)
        other = self.job('other')
        self.send(other, 0.9)
        with self.assertRaisesRegex(Denied, 'Account'):
            self.send(other)
        self.setup_policy()
        replacement = self.job('replacement', phase='repair')
        self.send(replacement, 0.9)
        with self.assertRaisesRegex(Denied, 'task'):
            self.send(replacement)

    def test_owner_lost_before_intent_refunds_call_slot(self):
        self.setup_policy(graph_calls=1)
        b = self.job()
        from orchestrator_flash_budget import write_ledger

        def persist_then_interrupt(config, rows):
            write_ledger(config, rows)
            raise InterruptedError

        with (
            patch('orchestrator_flash_budget.write_ledger', persist_then_interrupt),
            self.assertRaises(InterruptedError),
        ):
            self.send(b)
        (op,) = read_ledger(self.config)
        with self.assertRaisesRegex(Denied, 'No dispatch intent'):
            reconcile(self.config, op, '0.1', 'invalid')
        reconcile(self.config, op, '0', 'never sent')
        reconcile(self.config, op, '0', 'never sent')
        self.assertEqual(read_ledger(self.config)[op]['state'], 'released')
        self.send(self.job('other'))

    def test_price_exceeded_freezes_at_least_reported_cost(self):
        b = self.job()
        op = self.send(b, 1.1)
        row = read_ledger(self.config)[op]
        self.assertEqual(row['state'], 'uncertain')
        self.assertEqual(row['rub'], '1.1')
        self.assertTrue(b.unknown)
        with self.assertRaisesRegex(Denied, 'Unresolved'):
            self.send(self.job('other'))

    def test_reasoning_requires_permission_and_progress(self):
        for flag in (False, True):
            self.setup_policy(minimal_after_progress=flag)
            b = self.job()
            self.assertEqual(b.effort, 'none')
            b.start_attempt(2, {'decision': 'retry', 'diagnostics': ['bad']})
            self.assertEqual(b.effort, 'none')
            b.start_attempt(3, {'decision': 'retry', 'resolved': ['fixed'], 'diagnostics': ['bad']})
            self.assertEqual(b.effort, 'minimal' if flag else 'none')

    def test_preflight_separates_task_cap_and_series_minimum(self):
        p = Policy(**profile())
        preflight(self.config, self.settings, 'sample', p, [3, 3, 3], 10)
        with self.assertRaises(Denied):
            preflight(self.config, self.settings, 'sample', p, [3, 3, 3], 9)
        self.assertEqual(read_ledger(self.config), {})

    def test_broker_stream_deduplicates_before_next_dispatch(self):
        self.setup_policy(graph_calls=2)
        b = self.job()
        quote = b'FLASH_QUOTE 4096 8192\n'
        line = (
            json.dumps(
                {'model': b.policy.model.split('/', 1)[1], 'usage': {'cost_rub': 0.1}}
            ).encode()
            + b'\n'
        )
        stream = b'READY\n' + (quote + line + line + b'FLASH_DONE\n') * 2 + quote
        pipe = SimpleNamespace(stdout=io.BytesIO(stream), stdin=io.BytesIO())
        log = self.root / 'usage'
        monitor(pipe, log, b)
        self.assertEqual(pipe.stdin.getvalue(), b'ALLOW\nALLOW\nDENY\n')
        self.assertEqual(log.read_bytes().count(b'REQUEST_STARTED'), 2)
        self.assertEqual((b.calls, b.spent), (2, Decimal('0.2')))
        self.assertEqual(len(read_ledger(self.config)), 2)

    def test_incomplete_stream_after_usage_keeps_reserve(self):
        b = self.job()
        line = json.dumps({'model': b.policy.model.split('/', 1)[1], 'usage': {'cost_rub': 0.1}})
        pipe = SimpleNamespace(
            stdout=io.BytesIO(b'FLASH_QUOTE 4096 8192\n' + line.encode()),
            stdin=io.BytesIO(),
            kill=Mock(),
        )
        monitor(pipe, self.root / 'usage', b)
        pipe.kill.assert_called_once()
        self.assertTrue(b.unknown)
        self.assertEqual(read_ledger(self.config)[b.ops[0]]['state'], 'uncertain')

    def test_observed_reasoning_stops_after_settling(self):
        b = self.job()
        with b.dispatch(4096, 8192) as receipts:
            receipts.append(
                {'cost_rub': 0.1, 'completion_tokens_details': {'reasoning_tokens': 10}}
            )
        row = read_ledger(self.config)[b.ops[0]]
        self.assertEqual((row['state'], row['reasoning_status']), ('settled', 'observed'))
        with self.assertRaisesRegex(Denied, 'Unexpected reasoning'):
            self.send(b)

    def test_billed_http_error_is_settled(self):
        from benchmarks import stage41_flash as flash

        b = self.job()
        body = json.dumps({'max_tokens': 512, 'reasoning_effort': 'none'}).encode()
        with patch.object(flash, 'HTTPSConnection') as transport:
            response = transport.return_value.getresponse.return_value
            response.status = 400
            response.read.return_value = b'{"usage":{"cost_rub":0.01}}'
            with (
                self.assertRaisesRegex(ValueError, 'returned an error'),
                b.dispatch(4096, 512) as receipts,
            ):
                flash.complete(body, 'fixture', 5, io.StringIO(), budget=b, receipts=receipts)
        self.assertEqual(b.spent, Decimal('0.01'))
        self.assertFalse(b.unknown)

    def test_broker_requires_grant_and_caps_output(self):
        with patch.object(socketserver, 'UnixStreamServer', object, create=True):
            from isolation.relay import Request
        request = Mock()
        request.server = SimpleNamespace(
            dynamic=True,
            calls=0,
            effort='none',
            output_limit=512,
            ollama=False,
            remaining=None,
            key='fake',
            run_id='sim',
        )
        with (
            patch('isolation.relay.HTTPSConnection') as transport,
            patch('sys.stdin', io.StringIO('DENY\nALLOW\n')),
            patch('sys.stdout', io.StringIO()) as events,
        ):
            Request.forward_request(request, {'model': 'flash'})
            transport.assert_not_called()
            Request.forward_request(request, {'model': 'flash', 'max_tokens': 4096})
            body = json.loads(transport.return_value.request.call_args.args[2])
            self.assertEqual((body['max_tokens'], body['reasoning_effort']), (512, 'none'))
            self.assertEqual(events.getvalue().count('FLASH_QUOTE'), 2)
