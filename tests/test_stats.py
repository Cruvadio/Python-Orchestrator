import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
import unittest

from orchestrator_stats import statistics


class StatisticsTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / 'settings.json'
        self.config.write_text('{}')
        self.history = []

    def add_run(self, name, **extra):
        folder = self.root / name
        folder.mkdir()
        path = folder / 'report.json'
        report = {
            'base_commit': 'abc', 'model': 'proxyapi/flash',
            'attempts': [{}], **extra,
        }
        path.write_text(json.dumps(report))
        self.history.append({
            'repo': 'demo', 'state': 'finished', 'outcome': 'ready_for_review',
            'created_at': time(), 'report_path': str(path),
            'automatic': bool(report.get('route')),
        })
        return folder

    def test_partial_cost_and_attempts(self):
        folder = self.add_run('one', attempts=[{}, {'model': 'proxyapi/pro'}])
        (folder / 'worker-1-proxyapi.jsonl').write_text(
            'READY\n{"usage":{"cost_rub":0.75}}\n',
        )
        self.add_run('two')
        folder = self.add_run('three', cost_rub=1.5, route={
            'routing': {'task_type': 'unit_test'},
        })
        (folder / 'worker-1-proxyapi.jsonl').write_text(
            '{"usage":{"cost_rub":1.5}}\n',
        )
        stats = statistics(self.history, self.config)
        self.assertEqual(stats['cost_rub'], 2.25)
        self.assertEqual(stats['priced'], 2)
        self.assertEqual(stats['partial'], 1)
        self.assertEqual(stats['switches'], 1)
        auto = statistics(self.history, self.config, automatic_only=True)
        self.assertEqual(auto['started'], 1)
        self.assertEqual(auto['cost_rub'], 1.5)
        self.assertEqual(auto['task_types'], {'unit_test': 1})

    def test_unpriced_request_is_not_free(self):
        folder = self.add_run('one', cost_rub=0, cost_incomplete=True)
        (folder / 'worker-1-proxyapi.jsonl').write_text('REQUEST_STARTED\n')
        (folder / 'review.json').write_text('{')
        stats = statistics(self.history, self.config)
        self.assertIsNone(stats['cost_rub'])
        self.assertEqual(stats['priced'], 0)
        self.assertEqual(stats['ready'], 1)
        self.assertEqual(stats['accepted'], 0)

    def test_pair_requires_matching_commit_and_time_filter(self):
        folder = self.add_run('run')
        case = self.root / 'benchmark-example' / 'case'
        for arm, tokens in (('codex', 200), ('delegated', 100)):
            (case / arm).mkdir(parents=True)
            row = {
                'case': 'case', 'base': 'abc', 'arm': arm, 'accepted': True,
                'codex_model': 'gpt-6.2-sol', 'elapsed_seconds': 10,
                'review_seconds': 1,
                'codex_usage': {'input_tokens': tokens, 'output_tokens': 0},
            }
            path = case / arm / 'measurement.json'
            path.write_text(json.dumps(row))
        (case / 'delegated/delegated-run.json').write_text(json.dumps({
            'report': str(folder / 'report.json'),
        }))
        stats = statistics(self.history, self.config)
        self.assertEqual(stats['codex_savings_percent'], 50)
        self.assertEqual(stats['paired_samples'], 1)
        self.history[0]['created_at'] -= 2 * 86400
        filtered = statistics(self.history, self.config, days=1)
        self.assertIsNone(filtered['codex_savings_percent'])
        self.assertIsNone(filtered['success_percent'])
        path.write_text(json.dumps(dict(row, base='different')))
        incomplete = statistics(self.history, self.config)
        self.assertEqual(incomplete['excluded_pairs'], 1)
        self.assertIsNone(incomplete['codex_savings_percent'])
