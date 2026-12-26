"""Only local fixture setup and fake transports. Archived code runs only in Docker."""

import json
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import AsyncMock, patch

from benchmarks import stage41 as bench
from benchmarks import stage41_dispatch as driver
from benchmarks import stage41_flash as flash
from benchmarks import stage41_live as live
from benchmarks import stage41_report as report
from benchmarks.stage41_rehearsal import archived_source
from orchestrator import read_object
from orchestrator_mcp import write_json


class MeasuredPilot(unittest.TestCase):
    def setUp(self):
        self.data = read_object(Path(report.__file__).with_name('stage41-pilot-v4.json'))

    def test_accounting_and_stop(self):
        result = report.replay(self.data)
        self.assertEqual(result['accepted'], [3, 1])
        self.assertEqual([result[k] for k in ('D', 'M', 'L', 'E')], [0.8341, 0, 0.99485, 0.99485])
        self.assertEqual(result['credits'], 1.82895)
        self.assertEqual(result['calls'], 8)
        self.assertEqual(result['rub'], '0.2826316')
        self.assertEqual(result['remaining_credits'], 381.475465)
        self.assertEqual(result['remaining_rub'], '626.3699348')
        self.assertIsNone(result['saving_pct'])
        self.assertFalse(result['advance'])
        with self.assertRaisesRegex(ValueError, 'already measured'):
            live.require_unused_pilot(v4=True)

    def test_no_extra_turn_or_double_counted_review(self):
        experiment = self.data['experiment']
        experiment['samples'] = self.data['direct']['samples']
        with self.assertRaises(ValueError):
            report.replay(self.data)
        experiment['samples'] = []
        experiment['review_samples'] *= 2
        with self.assertRaises(ValueError):
            report.replay(self.data)

    def test_no_credit_for_pending_review(self):
        result = self.data['experiment']['results']['order03']
        self.assertEqual(result['exit_codes'], [0, 0])
        result['accepted'] = True
        with self.assertRaises(ValueError):
            report.replay(self.data)

    def test_reject_changed_price(self):
        self.data['workers'][0]['rub'] = '0'
        with self.assertRaises(ValueError):
            report.replay(self.data)


class Edges(unittest.TestCase):
    def test_examples_are_local_to_the_requested_file(self):
        for stubs in (bench.FILES, bench.HOLDOUT):
            for name, hints in {
                'amounts.py': ['4500', '640-digit', '12,305', '-0.005', '1000'],
                'duplicates.py': ['type(rev) is int', 'Rev(1)', 'True', 'negative'],
                'report.py': ['cancelled=1', 'ßx', 'retain', 'USD'],
            }.items():
                body = json.loads(flash.body(name, stubs[name]))
                text = body['messages'][0]['content']
                for hint in hints:
                    self.assertIn(hint, text)
                self.assertNotIn('regression.py', text)
                self.assertNotIn('test_long_digits', text)
                self.assertNotIn('test_exact_revision', text)

    def test_archive_has_all_and_only_the_six_v3_outputs(self):
        source = Path(bench.__file__).parent
        measured = read_object(source / 'stage41-pilot-v3.json')
        archive = read_object(source / 'stage41-v3-failures.json')
        self.assertEqual(set(archive), {w['file'] for w in measured['workers']})
        for name in archive:
            self.assertTrue(archived_source(name))
        self.assertEqual(len({record['patch_sha256'] for record in archive.values()}), 6)

    def test_v3_cannot_authorize_v4(self):
        with (
            patch.object(live, 'REPEAT', dict(live.PAIR, rub=27, credits=25.425315)),
            self.assertRaises(ValueError),
        ):
            live.require_unused_pilot()


class Dispatch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / 'pilot'
        self.pair = next(bench.schedule())
        self.plan = bench.prepare(self.root, self.pair)
        self.send = AsyncMock(side_effect=AssertionError('unexpected submission'))
        self.options = {
            'source': 'simulation',
            'approved_digest': driver.preview(self.root, self.pair),
            'authorized': True,
            'review_authorized': True,
            'balance': lambda: 27,
            'credits': 2,
            'reserved': 0,
            'deadline': time() + 1800,
            'send': self.send,
        }

    async def dispatch(self, **edits):
        return await driver.dispatch(self.root, self.pair, **{**self.options, **edits})

    async def test_no_submission_without_explicit_approval_and_budget(self):
        for edits in (
            {'authorized': False},
            {'authorized': 1},
            {'review_authorized': False},
            {'reserved': 1},
            {'balance': lambda: 26.99},
            {'balance': lambda: None},
            {'deadline': time() - 1},
            {'deadline': time() + 10},
            {'credits': 30},
            {'credits': None},
            {'approved_digest': 'other'},
            {'source': 'measured'},
            {'send': driver.send_mcp},
            {'send': None},
        ):
            with self.subTest(fields=edits.keys()), self.assertRaises(ValueError):
                await self.dispatch(**edits)
        self.send.assert_not_awaited()
        self.assertFalse((self.root / 'dispatch.json').exists())

    async def test_changes_to_scope_or_settings_invalidate_approval(self):
        for file in ('request.json', 'config.json'):
            path = self.root / file
            saved = read_object(path)
            write_json(path, dict(saved, authorized=True))
            with self.assertRaises(ValueError):
                await self.dispatch()
            write_json(path, saved)
        (self.root / 'repo/order01/edges.py').write_bytes(b'')
        with self.assertRaises(ValueError):
            await self.dispatch()
        self.send.assert_not_awaited()

    async def test_no_retry_after_transport_interruption(self):
        self.send.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await self.dispatch()
        with self.assertRaisesRegex(ValueError, 'Already attempted'):
            await self.dispatch()
        self.send.assert_awaited_once()
        self.assertEqual(self.send.call_args.args[1]['limits']['review_credit_threshold'], 28)
        self.assertNotIn('returned', read_object(self.root / 'dispatch.json'))

    async def test_foreign_receipt_cannot_be_accepted(self):
        self.send.side_effect = None
        self.send.return_value = {'series_id': 'a' * 32}
        with self.assertRaisesRegex(ValueError, 'Foreign'):
            await self.dispatch()

    async def test_unreconciled_charge_blocks_completion(self):
        key = sha256(self.plan['request_id'].encode()).hexdigest()[:32]
        costs = {
            'completed': 0,
            'worker_runs': 1,
            'worker_attempts': 1,
            'review_turns': 0,
            'cli_credits': 0,
            'proxy_rub': 0.1,
            'cost_incomplete': False,
        }

        async def submit(folder, request):
            write_json(folder / 'config.budget.json', {'one': {'rub': '0.1', 'reserved': False}})
            return {
                'series_id': key,
                'status': 'incomplete',
                'accepted': 0,
                'total': 3,
                'costs': costs,
            }

        state = {
            'status': 'incomplete',
            'costs': costs,
            'base_ref': self.plan['base_ref'],
            'total': 3,
            'cli_reserved': 0,
        }
        with (
            patch.object(driver, 'operation', return_value=state),
            self.assertRaisesRegex(ValueError, 'Reconcile'),
        ):
            await self.dispatch(send=submit)
        self.assertNotIn('returned', read_object(self.root / 'dispatch.json'))
