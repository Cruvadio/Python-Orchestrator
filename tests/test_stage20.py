import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from orchestrator import RunControl, execute
from orchestrator_cases import extract, feedback, previous, shared, unittest_failures
from orchestrator_graph import review_digest

SOURCE = """from report import total

def test_total():
    assert total([dict(currency='JPY')]) == {}
    with pytest.raises(ValueError):
        total(-1)
    assert total(dynamic()) == 3
    for value, expected in [(1, 2), (3, 6)]:
        assert total(value) == expected
"""
LOG = """FAIL: test_total (tests.Example.test_total)
  File "/repo/test_report.py", line 4, in test_total
  File "/repo/report.py", line 7, in total
AssertionError: {'JPY': 'secret-content', 'private': 6} != {}
"""


class TestCases(TestCase):
    def setUp(self):
        self.rows = extract(SOURCE, 'test_report.py', 'report.py')
        self.key = self.rows[0]['id']
        self.entry = {'graph_shared_cases': [self.key]}
        self.allowed = shared(self.rows, self.entry)

    def test_examples_are_pinned_to_values_and_target(self):
        self.assertEqual(len(self.rows), 4)
        self.assertEqual(self.rows[1]['case']['raises'], 'ValueError')
        self.assertEqual(self.rows[3]['case']['expected'], 6)
        self.assertFalse(extract(SOURCE, 'test_report.py', 'other.py'))
        changed = extract(SOURCE.replace('JPY', 'USD'), 'test_report.py', 'report.py')
        self.assertEqual(shared(changed, self.entry), {})
        self.assertNotEqual(review_digest(self.entry), review_digest({}))
        with self.assertRaises(ValueError):
            review_digest({'graph_shared_cases': [self.key[:16]]})

    def test_diagnostics_are_redacted_and_rechecked(self):
        errors = unittest_failures(LOG, self.rows, self.allowed)
        output = json.loads(feedback(errors, self.allowed))
        self.assertEqual(
            output,
            [
                {
                    'case_ids': [self.key],
                    'line': 4,
                    'worker_line': 7,
                    'error': 'AssertionError',
                    'unexpected_keys': ['JPY'],
                }
            ],
        )
        self.assertEqual(
            json.loads(feedback(errors, {})), [{'error': 'AssertionError'}]
        )
        self.assertFalse(
            unittest_failures(LOG.replace('line 4', 'line 1'), self.rows, self.allowed)
        )
        self.assertFalse(feedback([{'error': 'SensitiveError'}], self.allowed))

    def test_same_tree_and_scope_only(self):
        rid = 'orchestrator-0123456789ab'
        report = {
            'graph_id': 'g',
            'repo': 'r',
            'repository_path': 'repo',
            'worker_files': ['report.py'],
            'base_commit': 'a',
            'base_tree': 'tree',
            'check_digest': 'x',
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / rid).mkdir()
            (root / rid / 'report.json').write_text(
                json.dumps(
                    dict(
                        report,
                        id=rid,
                        attempts=[
                            {'worker': 'passed', 'failures': [{'signature': 'one'}]}
                        ],
                    )
                )
            )
            report['base_commit'] = 'b'
            self.assertEqual(previous(root, [rid], report), [[{'signature': 'one'}]])
            for key in ('base_tree', 'graph_id', 'check_digest', 'worker_files'):
                with self.assertRaises(ValueError):
                    previous(root, [rid], dict(report, **{key: 'changed'}))
            with self.assertRaises(ValueError):
                previous(root, ['../bad'], report)

    def simulate(self, logs, history=(), flash_only=False):
        calls = []

        class Worker:
            def run_worker(
                self, tree, files, prompt, model, key, policy, folder, events, *args
            ):
                calls.append((model, prompt))
                events.write_text('{"type":"text","text":"edit"}\n')
                return 'passed', 0

        with TemporaryDirectory() as tmp:
            tree = Path(tmp)
            (tree / 'report.py').write_text('pass')

            def checks(*args):
                (tree / 'test.log').write_text(logs[len(calls) - 1])
                return [
                    {
                        'name': 'test',
                        'status': 'failed',
                        'log': 'test.log',
                        'exit_code': 1,
                    }
                ]

            route = {
                'max_attempts': len(logs),
                'retry_model': 'pro',
                'routing': {'flash_only': flash_only},
            }
            report = {
                'route': route,
                'graph_id': 'g',
                'worker_files': ['report.py'],
                'attempts': [],
                'reserved_rub': '10',
                'allow_pro_on_repeat': True,
            }
            with patch('orchestrator.run_checks', side_effect=checks):
                execute(
                    tree,
                    tree,
                    [],
                    'flash',
                    {},
                    (1, 1),
                    'goal',
                    report,
                    {},
                    {},
                    {},
                    RunControl(),
                    Worker(),
                    case_rows=self.rows,
                    approved_cases=self.allowed,
                    failure_history=history,
                )
        return calls

    def test_pro_requires_two_matching_failures_and_permission(self):
        calls = self.simulate([LOG] * 3)
        self.assertEqual([m for m, _ in calls], ['flash', 'flash', 'pro'])
        self.assertIn('JPY', calls[1][1])
        self.assertNotIn('secret-content', str(calls))
        changed = LOG.replace('AssertionError', 'KeyError')
        different = LOG.replace('JPY', 'EUR')
        self.assertEqual(self.simulate([LOG, different, LOG])[-1][0], 'flash')
        for logs, only in (([LOG, changed, LOG], False), ([LOG] * 3, True)):
            self.assertEqual(
                [m for m, _ in self.simulate(logs, flash_only=only)], ['flash'] * 3
            )

    def test_history_can_trigger_pro_on_explicit_retry(self):
        failures = unittest_failures(LOG, self.rows, self.allowed)
        calls = self.simulate([LOG], [failures, failures])
        self.assertEqual(calls[0][0], 'pro')
        self.assertIn('Previous failed attempts', calls[0][1])
