"""Offline end-to-end orders comparison, evidence reconciliation and decision gates."""

import asyncio
from copy import deepcopy
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from benchmarks import stage28, stage34
from benchmarks.stage34_sim import simulate
from orchestrator import read_object
from orchestrator_graph_costs import costs
from orchestrator_mcp import write_json


class ReplayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name).resolve() / 'pilot'
        with patch('http.client.HTTPConnection.request', side_effect=AssertionError):
            asyncio.run(simulate(cls.root, pilot_only=True))
        cls.path = cls.root / 'protocol.json'
        cls.spec = read_object(cls.path)
        cls.folder = cls.root / cls.spec['pairs'][0]['id']

    def setUp(self):
        self.data = deepcopy(self.spec)
        self.pair = self.data['pairs'][0]
        self.addCleanup(write_json, self.path, self.spec)

    def report(self):
        write_json(self.path, self.data)
        with patch('subprocess.Popen', side_effect=AssertionError), \
                patch('socket.socket.connect', side_effect=AssertionError):
            return stage34.evaluate(self.root)

    def graph_costs(self):
        return costs(sorted((self.folder / 'jobs-graphs').glob('*/graph.json')))

    def test_pilot_replay_and_stage28_compatibility(self):
        result = self.report()
        self.assertEqual(self.report(), result)
        self.assertTrue(result['decision']['pilot_passed'])
        self.assertFalse(result['decision']['confirmed'])
        row = result['pairs'][0]
        self.assertEqual(row['issues'], [])
        self.assertEqual(len(row['experiment']['worker_attempts']), 10)
        charges = self.graph_costs()
        self.assertEqual(charges['worker_runs'], 9)
        self.assertEqual(charges['worker_attempts'], 10)
        self.assertEqual(charges['review_turns'], 1)
        self.assertFalse(charges['cost_incomplete'])
        self.assertEqual(row['experiment']['api_rub'], 10)
        self.assertEqual(len(row['experiment']['reviews']), 1)
        self.assertTrue(row['direct']['system']['credits'])
        self.assertAlmostEqual(row['D'], row['direct']['main']['credits'])
        self.assertAlmostEqual(row['E'], row['M'] + row['L'])
        self.assertAlmostEqual(row['target_main'], .6*row['D'] - row['L'])
        self.assertAlmostEqual(row['break_even_main'], row['D'] - row['L'])
        args = ['stage28', '--series', str(self.folder), '--direct-count', '3']
        for route, prefix in [('direct', '--direct-'), ('experiment', '--')]:
            turns = [r for r in row[route]['turns'] if r['kind'] == 'chat']
            args.extend([prefix+'thread', turns[0]['thread_id']])
            for turn in turns:
                args.extend([prefix+'turn', turn['turn_id']])
        with patch.dict('os.environ', CODEX_HOME=str(self.root)), \
                patch('sys.argv', args), patch('sys.stdout', new_callable=io.StringIO) as out:
            stage28.main()
        replay = json.loads(out.getvalue())
        self.assertAlmostEqual(replay['combined_saving_pct'], row['saving_pct'])
        self.assertEqual(replay['combined_credits'], row['E'])

    def test_incomplete_telemetry_and_failed_acceptance_preserve_costs(self):
        for field, value in [('api_rub', None), ('manual_minutes', None),
                             ('reasoning', 'different'), ('clean_start', False),
                             ('interventions', -1), ('local_seconds', None),
                             ('workspace', self.pair['direct']['workspace'])]:
            with self.subTest(field=field):
                self.data = deepcopy(self.spec)
                self.data['pairs'][0]['experiment'][field] = value
                result = self.report()
                self.assertFalse(result['decision']['pilot_passed'])
                row = result['pairs'][0]
                self.assertIsNone(row['saving_pct'])
                self.assertGreater(row['E'], 0)
        self.data = deepcopy(self.spec)
        for record in self.data['pairs'][0]['direct']['results'].values():
            record['blockers'] = ['audit failed']
        row = self.report()['pairs'][0]
        self.assertIsNone(row['direct']['per_accepted'])
        self.assertIsNone(row['saving_pct'])
        self.assertTrue(row['D'])

    def test_missing_turn_and_auxiliary_agent_in_control(self):
        self.pair['experiment']['turns'].pop(2)
        row = self.report()['pairs'][0]
        self.assertIn('omitted_turn', row['issues'])
        self.assertIsNone(row['saving_pct'])
        self.assertIsNone(row['E'])
        self.assertGreater(row['experiment']['credits'], 0)
        self.data = deepcopy(self.spec)
        pair = self.data['pairs'][0]
        pair['direct']['turns'].append(pair['experiment']['turns'].pop(-2))
        row = self.report()['pairs'][0]
        self.assertIn('control_has_children', row['issues'])
        self.assertIsNone(row['saving_pct'])

    def test_missing_review_link_and_inconsistent_worker_attempt(self):
        self.pair['experiment']['turns'][-2].pop('review_id')
        row = self.report()['pairs'][0]
        self.assertIn('cli_review_mismatch', row['issues'])
        self.assertFalse(row['usage_complete'])
        self.data = deepcopy(self.spec)
        graph = next((self.folder / 'jobs-graphs').glob('*/graph.json'))
        path = Path(read_object(graph)['groups'][0]['report_path'])
        self.addCleanup(path.write_bytes, path.read_bytes())
        report = read_object(path)
        report['attempts'][0]['cost_rub'] += 1
        write_json(path, report)
        row = self.report()['pairs'][0]
        self.assertIn('unknown_worker_cost', row['issues'])
        self.assertIsNone(row['saving_pct'])

    def test_tampering_and_shared_review_conflict(self):
        path = self.folder / 'experiment/order01.patch'
        original = path.read_bytes()
        self.addCleanup(path.write_bytes, original)
        path.write_bytes(original + b'changed')
        self.assertIn('patch_missing_or_changed', self.report()['pairs'][0]['issues'])
        path.write_bytes(original)
        receipts = sorted((self.folder / 'jobs-graphs').glob('*/review-usage/*.json'))
        self.assertEqual(len(receipts), 3)
        file = receipts[-1]
        self.addCleanup(file.write_bytes, file.read_bytes())
        write_json(file, dict(read_object(file), output_tokens=99))
        self.assertTrue(self.graph_costs()['cost_incomplete'])
        row = self.report()['pairs'][0]
        self.assertIn('conflicting_review', row['issues'])
        self.assertIsNone(row['saving_pct'])

    def test_cli_must_finish_before_final_answer(self):
        thread = self.pair['experiment']['turns'][-2]['thread_id']
        path, = (self.root / 'sessions').rglob(f'*-{thread}.jsonl')
        self.addCleanup(path.write_bytes, path.read_bytes())
        rows = [json.loads(line) for line in path.read_bytes().splitlines()]
        for event in rows:
            event['timestamp'] = event['timestamp'].replace('T00:', 'T01:')
        path.write_text(''.join(json.dumps(r)+'\n' for r in rows), encoding='utf-8')
        row = self.report()['pairs'][0]
        self.assertIn('child_outside_run', row['issues'])
        self.assertIsNone(row['saving_pct'])

    def test_duplicate_worker_receipt_invalidates_comparison(self):
        path = next((self.folder / 'jobs-graphs').glob('*/graph.json'))
        self.addCleanup(path.write_bytes, path.read_bytes())
        graph = read_object(path)
        first, second = graph['groups'][1:3]
        second['report_path'] = first['report_path']
        write_json(path, graph)
        charges = self.graph_costs()
        self.assertTrue(charges['cost_incomplete'])
        self.assertIsNone(charges['rub_per_completed'])
        self.assertEqual(charges['proxy_rub'], 9)
        row = self.report()['pairs'][0]
        self.assertIn('incomplete_graph_receipts', row['issues'])
        self.assertIsNone(row['saving_pct'])

    def test_inconsistent_attempt_history_keeps_known_charges(self):
        graph = next((self.folder / 'jobs-graphs').glob('*/graph.json'))
        path = Path(read_object(graph)['groups'][0]['report_path'])
        self.addCleanup(path.write_bytes, path.read_bytes())
        report = read_object(path)
        for attempts in ([], [None], None, {'cost_rub': 1}):
            with self.subTest(attempts=attempts):
                write_json(path, dict(report, attempts=attempts))
                charges = self.graph_costs()
                self.assertEqual(charges['proxy_rub'], 10)
                self.assertTrue(charges['cost_incomplete'])
                self.assertIsNone(charges['credits_per_completed'])

    def test_budget_and_order(self):
        self.data['plan']['limits']['api_rub'] = 1
        result = self.report()
        self.assertEqual(result['pairs'][0]['exceeded'], ['experiment.api_rub'])
        self.assertFalse(result['decision']['pilot_passed'])
        self.pair['first'] = 'experiment'
        self.assertIn('overlapping_or_reversed_runs', self.report()['pairs'][0]['issues'])

    def test_no_overwrite(self):
        with self.assertRaises(FileExistsError):
            asyncio.run(simulate(self.root))
        self.assertEqual(self.spec, read_object(self.path))


class DecisionTest(unittest.TestCase):
    def series(self, pairs):
        rows = [dict(count=3, issues=[], exceeded=[], saving_pct=1)]
        for index, (d, e) in enumerate(pairs):
            rows.append(dict(count=10, issues=[], exceeded=[], D=d, E=e,
                             saving_pct=100*(d-e)/d, first=stage34.ROUTES[index % 2]))
        return rows

    def test_exact_threshold_and_negative_pilot(self):
        rows = self.series([(100, 60)]*3)
        self.assertTrue(stage34.decision(rows, False, True)['confirmed'])
        self.assertFalse(stage34.decision(rows, True, True)['confirmed'])
        self.assertFalse(stage34.decision(rows, False, False)['confirmed'])
        self.assertFalse(stage34.decision(rows[:-1], False, True)['confirmed'])
        for value in (0, -1):
            rows[0]['saving_pct'] = value
            self.assertFalse(stage34.decision(rows, False, True)['pilot_passed'])

    def test_weighted_total_and_median_must_both_pass(self):
        for series in ([(100, 40), (1, 1), (1, 1)],
                       [(100, 100), (1, .4), (1, .4)]):
            result = stage34.decision(self.series(series), False, True)
            self.assertFalse(result['confirmed'])
            self.assertIn('below_40_percent', result['reasons'])
            d, e = map(sum, zip(*series))
            self.assertAlmostEqual(result['ten']['saving_pct'], 100*(1-e/d))

    def test_never_drop_bad_pair_or_allow_repeated_order(self):
        rows = self.series([(100, 40)]*4)
        rows[2]['first'] = 'direct'
        self.assertFalse(stage34.decision(rows, False, True)['confirmed'])
        rows[2]['first'] = 'experiment'
        rows[-1]['exceeded'].append('experiment.seconds')
        self.assertFalse(stage34.decision(rows, False, True)['confirmed'])
        rows[-1]['issues'].append('missing_turn')
        result = stage34.decision(rows, False, True)
        self.assertFalse(result['confirmed'])
        self.assertIsNone(result['ten'])
