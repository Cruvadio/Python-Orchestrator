import ast
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from benchmarks.run import codex, save
from benchmarks.stage95 import delta
from orchestrator_assertions import fix_row_types, review_request, row_issues
from orchestrator_review import added_tests


START = """def test_value():
    rows = list(parser.typed_rows(path))
"""


class AssertionTest(unittest.TestCase):
    def test_scoped_review_separates_hints_from_failures(self):
        source = """
def test_good():
    plan = parser.analyze(path)
    assert plan['rows'] == 2
    assert 'unrelated' in plan

def test_bad():
    plan = parser.analyze(path)
    assert type(plan['rows']) is float
"""
        scope = dict(function='analyze', field_types={'rows': 'int'})
        req = review_request(source, ['test_good', 'test_bad'], 'goal', [],
                             scope=scope)
        self.assertEqual(req['schema'], {'test_bad': 'string'})
        self.assertNotIn('unrelated', req['prompt'])
        self.assertIn('test_good', req['recommendations'])
        self.assertIn('expected int', req['issues']['test_bad'][0])

    def test_focus_includes_only_diagnosed_tests(self):
        source = "def test_a(): assert True\ndef test_b(): assert False"
        req = review_request(source, ['test_a', 'test_b'], 'goal', [],
                             [{'test': 'test_b'}], scope={})
        self.assertEqual(req['schema'], {'test_b': 'string'})
        self.assertNotIn('test_a', req['prompt'])
        with self.assertRaises(ValueError):
            review_request(source, ['test_a', 'test_b'], 'goal', [],
                           [{'test': 'test_other'}], scope={})

    def test_inline_row_equality_needs_exact_type_check(self):
        source = """def test_a():
    assert list(parser.typed_rows(path)) == [{'x': 2}]
"""
        req = review_request(source, ['test_a'], 'goal', [], scope={})
        self.assertIn('test_a', req['issues'])

    def issues(self, body):
        return row_issues(ast.parse(START + body).body[0])

    def test_require_complete_rows(self):
        self.assertTrue(self.issues("    assert rows[0]['a'] == 2"))
        self.assertTrue(self.issues("    assert rows == [{'a': '2'}]"))
        with self.assertRaisesRegex(ValueError, 'full ordered'):
            added_tests('', START + "    assert rows[0]['a'] == 2",
                        ['test_value'], {'list', 'parser.typed_rows'})

    def test_local_type_repairs_only_missing_checks(self):
        source = START + """    assert rows == [
        {'a': '2', 'b': -1}, {'a': 'x', 'b': True}
    ]  # keep
    assert type(rows[0]['b']) is int
"""
        fixed, counts = fix_row_types(source, ['test_value'])
        self.assertEqual(counts, {'test_value': 3})
        self.assertIn(']  # keep\n', fixed)
        self.assertEqual(fixed.count(' is str'), 2)
        self.assertIn("assert type(rows[1]['b']) is bool", fixed)
        self.assertEqual(fixed.count(' is int'), 1)
        self.assertFalse(row_issues(ast.parse(fixed).body[0]))
        self.assertEqual(fix_row_types(fixed, ['test_value']), (fixed, {}))
        self.assertEqual(fix_row_types(source, ['test_other']), (source, {}))

    def test_local_type_repair_skips_ambiguous_assertions(self):
        rows = "    assert rows == [{'a': 'x'}]\n"
        for body in (rows + "    assert type(rows[0]['a']) is int\n",
                     rows + "    rows = other\n",
                     rows.replace("'x'", 'dynamic()'),
                     rows.replace("'x'", "'x', 'a': 'y'"),
                     "    str = int\n" + rows,
                     rows + "    assert all(type(r['a']) is str "
                     "for r in rows)\n"):
            source = START + body
            with self.subTest(body=body):
                self.assertEqual(fix_row_types(source, ['test_value']),
                                 (source, {}))

    def test_shadowed_builtins_and_no_final_newline(self):
        source = START + "    assert rows == [{'c': 'x'}]"
        self.assertIn("assert type(rows[0]['c']) is str",
                      fix_row_types(source, ['test_value'])[0])
        for prefix in ('from custom import str\n', 'type = other\n'):
            self.assertEqual(fix_row_types(prefix + source, ['test_value']),
                             (prefix + source, {}))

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
