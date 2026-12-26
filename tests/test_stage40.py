"""Model-free preparation, interrupted collection and adversarial protocol replay."""

import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from benchmarks import stage39, stage40
from benchmarks.stage40_audit import audit, digest_file, inventory
from orchestrator import read_object


async def offline(root, one=False):
    # The Windows event loop needs a local socket pair during its own startup.
    with patch('socket.socket.connect', side_effect=AssertionError), \
            patch('http.client.HTTPConnection.request', side_effect=AssertionError):
        return await stage40.simulate(root, one=one)


@contextmanager
def changed(path, replacement=None):
    before = path.read_bytes()
    try:
        if replacement is None:
            path.unlink()
        else:
            path.write_bytes(replacement)
        yield
    finally:
        path.write_bytes(before)


class RehearsalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name).resolve() / 'w'
        cls.ready = stage40.prepare(cls.root)
        cls.report = asyncio.run(offline(cls.root))
        cls.path = cls.root / 'protocol.json'
        cls.pilot = cls.root / 'orders-3-1'

    def replay(self):
        with patch('subprocess.Popen', side_effect=AssertionError), \
                patch('socket.socket.connect', side_effect=AssertionError), \
                patch.object(stage40.sim, 'run_side', side_effect=AssertionError):
            return audit(self.root)

    def rejected(self, reason):
        report = self.replay()
        self.assertIn(reason, report['issues'])
        self.assertFalse(report['confirmed'] or report['auto_select'] or report.get('criteria_met'))
        self.assertIsNone(report.get('ten'))

    def test_series_replay_without_jobs_or_writes(self):
        before = inventory(self.root)
        result = self.replay()
        self.assertEqual(self.report, result)
        self.assertEqual(before, inventory(self.root))
        self.assertTrue(self.ready['ready'])
        self.assertEqual(len(self.ready['missing']), 8)
        self.assertTrue(result['complete'] and result['criteria_met'])
        self.assertEqual(result['issues'], [])
        self.assertEqual([p['count'] for p in result['pairs']], [3, 10, 10, 10])
        self.assertEqual([p['first'] for p in result['pairs']], ['direct', 'experiment'] * 2)
        self.assertTrue(all(result['mechanisms'][k]['ok'] for k in (
            'waiting', 'mcp', 'resume', 'logs', 'delegation')))
        self.assertEqual(result['ten']['pairs'], 3)
        self.assertGreater(result['ten']['saving_pct'], 40)
        self.assertEqual(result['ten']['E'], round(sum(r['E'] for r in result['pairs'][1:]), 8))
        self.assertEqual(result['forecast']['samples'], 3)
        for data in (result, result['forecast']):
            self.assertFalse(data['auto_select'])
            self.assertFalse(data['confirmed'])
        for row in result['pairs']:
            self.assertEqual(row['stage35']['delegate']['retries'], 1)
            self.assertEqual(row['stage35']['direct']['credits'], row['D'])
            self.assertEqual(row['stage35']['delegate']['credits'], row['E'])
        with patch.object(stage40.sim, 'run_side', side_effect=AssertionError):
            self.assertEqual(asyncio.run(offline(self.root)), result)

    def test_source_single_label_or_base_cannot_change_admission(self):
        for fault, reason in [('source', 'source_or_plan_changed'), ('base', 'base_mismatch'),
                              ('budget', 'limit:experiment.manual_minutes')]:
            spec = read_object(self.path)
            side = spec['pairs'][0]['experiment']
            if fault == 'source':
                spec['source'] = 'measured'
            elif fault == 'base':
                side['base_ref'] = '0' * 40
            else:
                side['manual_minutes'] = 9999
            with self.subTest(fault=fault), changed(self.path, json.dumps(spec).encode()):
                self.rejected(reason)

    def test_missing_turn_and_conflicting_shared_review(self):
        pair = read_object(self.path)['pairs'][0]
        thread = pair['direct']['turns'][0]['thread_id']
        path = self.root / 'sessions' / f'rollout-test-{thread}.jsonl'
        with changed(path):
            self.rejected('missing_turn')
        receipt = next(self.pilot.glob('jobs-graphs/*/review-usage/*.json'))
        data = read_object(receipt)
        data['output_tokens'] += 3
        with changed(receipt, json.dumps(data).encode()):
            self.rejected('conflicting_review')

    def test_patch_substitution_transfer_and_operator_flag(self):
        direct = self.pilot / 'direct/order01.patch'
        experiment = self.pilot / 'experiment/order01.patch'
        with changed(experiment, b'partial'):
            self.rejected('patch_missing_or_changed')
        with changed(experiment, direct.read_bytes()):
            self.rejected('possible_solution_transfer')
        path = self.root / 'state.json'
        with changed(path, path.read_bytes()):
            stage40.flag(self.root, stage40.identity(read_object(path)['attempts'][0]))
            self.rejected('operator_isolation_violation')
            trial = stage39.experiment(self.root)
            self.assertFalse(trial['evidence_valid'])
            self.assertFalse(trial['confirmed'])
            self.assertIsNone(trial['ten'])

    def test_legacy_replay_keeps_totals_without_new_evidence(self):
        with changed(self.root / 'state.json'):
            report = self.replay()
            self.assertEqual(report['issues'], ['missing_stage40_evidence'])
            self.assertEqual(report['ten'], self.report['ten'])
            self.assertFalse(report['confirmed'])

    def test_mechanism_and_attempt_corruption(self):
        exchange = self.root / 'mechanisms/exchange.json'
        data = read_object(exchange)
        data['page']['details'] = []
        with changed(exchange, json.dumps(data).encode()):
            self.rejected('mcp_mismatch')
        result = self.pilot / 'direct-1/result.json'
        with changed(result, result.read_bytes() + b' '):
            self.rejected('orders-3-1/direct-1/artifact_changed')


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / 'w'
        stage40.prepare(self.root)

    def test_second_writer_cannot_start_or_retry_live_attempt(self):
        with stage40.locked_config(self.root / 'state.json', blocking=False):
            with self.assertRaises(BlockingIOError):
                asyncio.run(offline(self.root))
            for operation in (stage40.collect, stage40.retry, stage40.flag):
                with self.assertRaises(BlockingIOError):
                    operation(self.root, {})
        self.assertEqual(read_object(self.root / 'state.json')['attempts'], [])

    def test_prepared_scope_and_no_answers_or_hidden_tests(self):
        plan = read_object(self.root / 'plan.json')
        self.assertNotEqual(plan['plan']['tasks_sha256'], plan['holdout']['tasks_sha256'])
        paths = []
        for item in plan['order']:
            path = self.root / item['pair'] / item['attempt'] / item['route']
            paths.append(path)
            self.assertEqual(inventory(path / 'repo'), plan['base'])
            self.assertEqual({p.name for p in (path / 'repo').rglob('*.py')},
                             {'amounts.py', 'duplicates.py', 'report.py'})
            self.assertNotIn('ROUND_HALF_UP', (path / 'README.txt').read_text())
        self.assertEqual(len(set(paths)), 8)
        for file in ('README.txt', 'repo/order01/amounts.py'):
            with changed(paths[0] / file, b'changed'):
                self.assertFalse(stage40.check(self.root)['ready'])
                with self.assertRaises(ValueError):
                    asyncio.run(offline(self.root))
        path = self.root / 'plan.json'
        with changed(path, path.read_bytes() + b' '), self.assertRaises(ValueError):
            stage40.check(self.root)
        with self.assertRaises(FileExistsError):
            stage40.prepare(self.root)

    def test_explicit_collection_and_retry_preserve_first_side(self):
        first = stage40.identity(asyncio.run(offline(self.root, one=True)))
        with self.assertRaises(ValueError):
            stage40.collect(self.root, dict(first, attempt='../invalid'))
        with self.assertRaises(ValueError):
            asyncio.run(offline(self.root))
        stage40.collect(self.root, first)
        path = self.root / first['pair'] / first['attempt'] / 'result.json'
        original = digest_file(path)
        with patch.object(stage40.sim, 'run_side', side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                asyncio.run(offline(self.root))
        state = stage40.check(self.root)
        self.assertEqual(state['next']['status'], 'started')
        self.assertIn('direct-1/collected', state['last'])
        with self.assertRaises(ValueError):
            asyncio.run(offline(self.root))
        stage40.retry(self.root, stage40.identity(state['next']))
        second = asyncio.run(offline(self.root, one=True))
        self.assertEqual(second['attempt'], 'experiment-2')
        # A committed protocol may be one write ahead of the attempt journal.
        original_write = stage40.write_json

        def interrupted(path, data):
            if path.name == 'state.json':
                raise InterruptedError()
            return original_write(path, data)

        with patch.object(stage40, 'write_json', side_effect=interrupted):
            with self.assertRaises(InterruptedError):
                stage40.collect(self.root, stage40.identity(second))
        stage40.collect(self.root, stage40.identity(second))
        self.assertEqual(original, digest_file(path))
        entries = read_object(self.root / 'state.json')['attempts']
        self.assertEqual([e['status'] for e in entries], ['collected', 'interrupted', 'collected'])
        self.assertEqual(audit(self.root)['interrupted'], 1)
        self.assertIn('interrupted_attempt_cost_unknown', audit(self.root)['reasons'])
        self.assertEqual(len(read_object(self.root / 'protocol.json')['pairs']), 1)
        self.assertEqual(stage40.check(self.root)['next']['pair'], 'orders-10-1')
        with self.assertRaises(ValueError):
            stage40.retry(self.root, first)
