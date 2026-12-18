from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from orchestrator import RunControl, execute
from orchestrator_feedback import diagnose, examples, fragments


SOURCE = """def test_bad():
    plan = parser.analyze(path)
    assert plan['headers'] == ['Name']

def test_ok():
    assert plan['rows'] == 1
"""
LOG = """private traceback and /private/file
E       KeyError: 'headers'

test_value.py:3: KeyError
FAILED test_value.py::test_bad - raw secret
1 failed, 1 passed in 1.23s
"""


class FeedbackTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tree = Path(temp.name).resolve()
        self.files = ['test_value.py']
        self.path = self.tree / self.files[0]
        self.path.write_text(SOURCE, encoding='utf8')

    def test_selected_only(self):
        self.path.write_text(
            SOURCE + "token.read('hidden')\nx = plan['password']\n",
            encoding='utf8',
        )
        (self.tree / 'other.py').write_text('service.unrelated()')
        self.assertEqual(set(examples(self.tree, self.files)), {
            "plan['headers']", "plan['rows']", 'parser.analyze(path)',
        })
        found = diagnose(self.tree, self.files, LOG)
        self.assertEqual(found, [dict(file='test_value.py', test='test_bad',
                                      line=3, error='KeyError',
                                      key='headers')])
        parts = fragments(self.tree, self.files, found)
        self.assertEqual(len(parts), 1)
        self.assertNotIn('test_ok', parts[0]['code'])
        self.assertNotIn('private', json.dumps(found))

    def test_ignore_untrusted_data(self):
        for text in (LOG.replace('test_value.py', 'other.py'),
                     LOG.replace('test_bad', 'test_ok'),
                     LOG.replace(':3:', ':999:'),
                     LOG.replace('KeyError', 'InjectedError')):
            self.assertFalse(diagnose(self.tree, self.files, text))
        found = diagnose(self.tree, self.files, LOG.replace('headers', 'abc'))
        self.assertNotIn('key', found[0])
        self.path.write_text(SOURCE.replace('headers', 'api_key'))
        found = diagnose(self.tree, self.files,
                         LOG.replace('headers', 'api_key'))
        self.assertNotIn('key', found[0])
        self.path.write_text('broken(')
        self.assertFalse(diagnose(self.tree, self.files, LOG))
        self.assertFalse(examples(self.tree, self.files))

    def run_attempts(self, logs):
        calls = []

        class Fake:
            remaining = Decimal(10)

            def run_worker(self, tree, files, prompt, model, key, policy,
                           folder, events, *args):
                calls.append(prompt)
                events.write_text('{"type":"text","text":"edit"}\n')
                return 'passed', 0

        def checks(*args):
            name = 'check.log'
            (self.tree / name).write_text(logs[len(calls) - 1])
            return [dict(name='unit', log=name, status='failed', exit_code=1)]

        report = dict(route={'max_attempts': 3}, worker_files=self.files,
                      attempts=[], reserved_rub='10')
        with patch('orchestrator.run_checks', side_effect=checks):
            status = execute(self.tree, self.tree, [], 'flash', {}, (1, 1),
                             'goal', report, {}, {}, {}, RunControl(), Fake())
        self.assertEqual(status, 'checks_failed')
        return calls, report

    def test_repeated_failure_stops_and_limits_feedback(self):
        calls, report = self.run_attempts([LOG, LOG])
        self.assertEqual(len(calls), 2)
        self.assertIn('parser.analyze(path)', calls[0])
        self.assertIn('"key": "headers"', calls[1])
        self.assertNotIn('raw secret', calls[1])
        self.assertNotIn('private', calls[1])
        self.assertEqual(report['stop_reason'], 'repeated_failure')
        self.assertNotIn('test_ok', str(report['repair_context']))

    def test_changed_or_unknown_errors_do_not_stop_early(self):
        for log in ('unknown', LOG.replace('KeyError', 'IndexError')):
            calls, report = self.run_attempts([LOG, log, LOG])
            self.assertEqual(len(calls), 3)
            self.assertNotIn('stop_reason', report)
            self.assertNotIn('KeyError', calls[2])

    def test_partial_diagnostics_never_stop_retry(self):
        incomplete = LOG + 'FAILED private.py::test_other\n'
        calls, report = self.run_attempts([incomplete] * 3)
        self.assertEqual(len(calls), 3)
        self.assertNotIn('stop_reason', report)
        self.assertNotIn('private.py', calls[1])

    def test_targeted_repair_preserves_unrelated_functions(self):
        from orchestrator_feedback import replace_failed

        parts = fragments(self.tree, self.files,
                          diagnose(self.tree, self.files, LOG))
        fixed = replace_failed(SOURCE, parts, {
            'test_bad': parts[0]['code'].replace('headers', 'labels'),
        })
        self.assertEqual(fixed, SOURCE.replace('headers', 'labels'))
        with self.assertRaises(ValueError):
            replace_failed(SOURCE, parts, {'test_ok': 'def test_ok(): pass'})
        with self.assertRaises(ValueError):
            replace_failed(SOURCE, parts, {
                'test_bad': 'def test_bad(): pass\nprint(0)',
            })
