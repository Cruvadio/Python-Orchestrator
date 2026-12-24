"""Synthetic-only project pilots with real worktrees and local regressions."""

import asyncio
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from benchmarks import stage36
from benchmarks.stage36_cases import (
    CASES, DECOY, MARKER, Halt, OfflineSeries, Workspace, command, packet_plan,
)


class PilotTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Windows creates its local socketpair while starting the event loop.
        cls.report = asyncio.run(cls.offline())
        cls.groups = {item['task_class']: item for item in cls.report['classes']}

    @staticmethod
    async def offline():
        with patch('socket.socket.connect', side_effect=AssertionError), \
                patch('orchestrator_series.launch', side_effect=AssertionError), \
                patch('orchestrator_series.integrate', side_effect=AssertionError):
            return await stage36.simulate(1)

    def row(self, case):
        return self.groups[case]['rows'][0]

    def test_isolated_no_admission_or_raw_content(self):
        self.assertEqual(self.report['status'], 'completed')
        self.assertEqual(self.report['paid_calls'], 0)
        self.assertEqual(len(self.groups), sum(map(len, CASES.values())))
        self.assertEqual(len({g['class_id'] for g in self.groups.values()}), len(self.groups))
        self.assertFalse(self.report['auto_select'])
        data = json.dumps(self.report)
        for text in [DECOY, MARKER, 'test_cache.py', 'fixture progress',
                     'workbook.py', 'pilot36-', 'fixture rejection']:
            self.assertNotIn(text, data)
        for case, group in self.groups.items():
            row = self.row(case)
            self.assertIn(case, CASES[group['project']])
            self.assertFalse(group['confirmed'])
            self.assertFalse(group['auto_select'])
            self.assertTrue(row['scope_verified'] and row['clean_diff'])
            self.assertTrue(row['regressions_passed'])
            self.assertEqual(row['direct']['cli_calls'], 0)
            self.assertAlmostEqual(row['E'], row['M'] + row['L'])
            self.assertAlmostEqual(sum(row['experiment']['phases'].values()), row['E'])

    def test_getbi_index_checks_and_handoff(self):
        related = self.row('related')
        self.assertEqual(related['outcome'], {'links': 2, 'definitions': 4})
        self.assertEqual(related['experiment']['responses'], 1)
        self.assertEqual(self.row('local_tests')['outcome']['passed'], 2)
        short, long = self.row('resume_short'), self.row('resume_hour')
        self.assertLess(short['saving_pct'], 0)
        self.assertGreater(long['saving_pct'], 0)
        self.assertEqual(short['direct']['cached_tokens'], stage36.HISTORY)
        self.assertEqual(long['direct']['cached_tokens'], 0)
        for row in (short, long):
            self.assertEqual(row['experiment']['responses'], 4)
            self.assertGreater(row['experiment']['phases']['startup'], 0)
            self.assertGreater(row['experiment']['phases']['reload'], 0)

    def test_infoclinica_packets_and_rejection(self):
        self.assertEqual(self.row('logs')['outcome'], {'groups': 2, 'errors': 7})
        free = self.row('independent')
        chain = self.row('dependent')
        self.assertEqual(free['outcome']['accepted'], 4)
        self.assertEqual(chain['outcome'], free['outcome'])
        self.assertEqual(free['experiment']['cli_calls'], 1)
        self.assertEqual(chain['experiment']['cli_calls'], 3)
        self.assertGreater(chain['L'], free['L'])
        self.assertEqual(self.groups['short']['next_test'], 'direct')
        row = self.row('blocked')
        self.assertEqual(row['outcome'], dict(total=4, accepted=1, blocked=2, failed=1))
        self.assertEqual(row['experiment']['workers'], 2)
        self.assertEqual(row['experiment']['api_rub'], 2)
        self.assertIsNone(row['saving_pct'])
        self.assertIsNone(self.groups['blocked']['saving_pct'])
        self.assertGreater(row['E'], 0)

    def test_reject_cross_class_order_and_failed_checks(self):
        row = deepcopy(self.row('logs'))
        for project, case in [('infoclinica', 'short'), ('getbi', 'related')]:
            with self.assertRaisesRegex(Halt, 'project_mismatch'):
                stage36.aggregate(project, case, [row])
        with self.assertRaisesRegex(Halt, 'wrong_order'):
            stage36.aggregate('infoclinica', 'logs', [row, row])
        row['regressions_passed'] = False
        with self.assertRaisesRegex(Halt, 'quality_regression'):
            stage36.aggregate('infoclinica', 'logs', [row])

    def test_totals_cannot_hide_cli_or_rejected_work(self):
        row = deepcopy(self.row('dependent'))
        row['L'] = 0
        with self.assertRaisesRegex(Halt, 'inconsistent_costs'):
            stage36.aggregate('infoclinica', 'dependent', [row])
        row = deepcopy(self.row('blocked'))
        row['outcome']['accepted'] = 4
        with self.assertRaisesRegex(Halt, 'unequal_acceptance'):
            stage36.aggregate('infoclinica', 'blocked', [row])

    def test_aggregate_uses_cost_totals_and_separate_median(self):
        rows = [deepcopy(self.row('logs')) for _ in range(3)]
        for i, (row, d, e) in enumerate(zip(rows, [10, 1, 1], [1, 1, 1])):
            row.update(number=i+1, first=stage36.ROUTES[i % 2],
                       D=d, M=e, E=e, L=0, saving_pct=100*(1-e/d))
        result = stage36.aggregate('infoclinica', 'logs', rows)
        self.assertEqual(result['saving_pct'], 75)
        self.assertEqual(result['median_pct'], 0)
        self.assertFalse(result['confirmed'])

    def test_halts_at_first_violation_and_revokes_advice(self):
        first = self.row('related')
        with patch.object(stage36, 'pair', side_effect=[first, Halt('scope_violation')]) as run:
            report = asyncio.run(stage36.simulate(1))
        self.assertEqual(run.await_count, 2)
        self.assertEqual(report['status'], 'stopped')
        self.assertEqual(report['failure']['reason'], 'scope_violation')
        self.assertEqual(report['classes'][0]['next_test'], 'manual_review')

    def test_tool_error_does_not_disclose_path_or_logs(self):
        with patch.object(stage36, 'pair', side_effect=ValueError(MARKER)):
            report = asyncio.run(stage36.simulate(1))
        self.assertEqual(report['status'], 'stopped')
        self.assertNotIn(MARKER, json.dumps(report))


class BoundaryTest(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        base = Path(root.name).resolve()
        command(base, 'init', '--bare', '-q')
        self.ws = Workspace(base, 'infoclinica', 'fixture')

    def test_unauthorized_paths_and_untracked_files(self):
        for name in (DECOY, '../source.py'):
            with self.assertRaisesRegex(Halt, 'scope_violation'):
                self.ws.read(name)
        (self.ws.path / 'extra.py').write_bytes(b'')
        with self.assertRaisesRegex(Halt, 'unexpected_file'):
            self.ws.verify()

    def test_modified_index_and_unstaged_diff(self):
        (self.ws.path / 'cache.py').write_bytes(b'pass\n')
        with self.assertRaisesRegex(Halt, 'unexpected_diff'):
            self.ws.verify()
        command(self.ws.path, 'add', '--', 'cache.py')
        with self.assertRaises(Halt):
            self.ws.verify()

    def test_wrong_wave_never_runs_checks(self):
        scheduler = OfflineSeries(self.ws, packet_plan('dependent'), False)
        scheduler.state['graphs'] = {
            'source': dict(status='failed'),
            'cache': dict(status='waiting', depends_on=['source']),
        }
        with patch.object(self.ws, 'checks', side_effect=AssertionError) as checks:
            with self.assertRaisesRegex(Halt, 'unexpected_dispatch'):
                asyncio.run(scheduler.wave(['cache']))
            checks.assert_not_called()
