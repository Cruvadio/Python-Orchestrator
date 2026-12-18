import ast
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from benchmarks.run import codex, save
from benchmarks.stage95 import delta
from orchestrator_assertions import review_request, row_issues
from orchestrator_review import added_tests


START = """def test_value():
    rows = list(parser.typed_rows(path))
"""


class AssertionTest(unittest.TestCase):
    def issues(self, body):
        return row_issues(ast.parse(START + body).body[0])

    def test_require_complete_rows(self):
        self.assertTrue(self.issues("    assert rows[0]['a'] == 2"))
        self.assertFalse(self.issues("    assert rows == [{'a': '2'}]"))
        with self.assertRaisesRegex(ValueError, 'full ordered'):
            added_tests('', START + "    assert rows[0]['a'] == 2",
                        ['test_value'], {'list', 'parser.typed_rows'})

    def test_require_each_numeric_type(self):
        rows = "    assert rows == [{'x': 1}, {'x': 2}]\n"
        self.assertEqual(len(self.issues(rows)), 2)
        self.assertEqual(len(self.issues(
            rows + "    assert type(rows[0]['x']) is int")), 1)
        self.assertFalse(self.issues(
            rows + "    assert all(type(r['x']) is int for r in rows)"))
        self.assertTrue(self.issues(
            rows + "    assert all(type(r['x']) is int for r in other)"))
        self.assertTrue(self.issues(
            rows + "    assert all(type(r['x']) is int for r in rows if r)"))
        self.assertTrue(self.issues(
            rows + "    assert all(type(r['x']) is bool for r in rows)"))

    def test_unrelated_functions_excluded(self):
        code = 'def unrelated(): pass\n' + START + "    assert rows == [{}]"
        req = review_request(code, ['test_value'], 'goal', ['criterion'])
        self.assertNotIn('unrelated', req['prompt'])
        self.assertEqual(req['schema'], {'test_value': 'string'})
        self.assertIn('test_value', req['issues'])
        with self.assertRaises(ValueError):
            review_request(code, ['missing'], 'goal', [])
        with self.assertRaises(ValueError):
            review_request(code + '\n' + code, ['test_value'], 'goal', [])


class UsageTest(unittest.TestCase):
    def test_session_delta(self):
        prev = dict(input_tokens=19594, cached_input_tokens=0,
                    output_tokens=79)
        second = dict(input_tokens=40759, cached_input_tokens=19591,
                      output_tokens=1206)
        self.assertEqual(delta(second, prev), dict(
            input_tokens=21165, cached_input_tokens=19591, output_tokens=1127,
        ))
        with self.assertRaises(ValueError):
            delta(prev, second)

    def test_no_resume_of_another_session(self):
        with TemporaryDirectory() as temp, patch('subprocess.run') as runner:
            path = Path(temp)
            save(path / 'review-thread.json', dict(id='own', model='m'))
            with self.assertRaises(ValueError):
                codex(path, 'test', 'goal', {}, 'm', persist=True,
                      session='other')
            runner.assert_not_called()
