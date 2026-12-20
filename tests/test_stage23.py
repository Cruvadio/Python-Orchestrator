import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from orchestrator import read_object
from orchestrator_cases import digest
from orchestrator_graph_costs import record
from orchestrator_graph_review import (
    case_command,
    parse_counterexample,
    registry,
    verify_counterexamples,
)
from orchestrator_sessions import save


class VerificationTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cfg = self.root / 'config.json'
        self.graph = {
            'repo': 'demo',
            'graph_id': 'g',
            'options': {'path': str(self.root)},
            'groups': [{'id': 'a', 'task_id': 'task', 'files': ['helper.py']}],
        }
        self.case = {
            'file': 'helper.py',
            'function': 'compute',
            'args': [1],
            'expected': 2,
        }

    def check(self, case, entry=None, match=False, missing=False):
        result = {
            'patch_sha256': 'p',
            'review': {'answer': {'a': 'defect ' + json.dumps(case)}},
        }

        def probe(config, graph, folder, *, probe):
            marker = 'REGRESSION_MATCH' if match else 'REGRESSION_MISMATCH'
            (folder / 'log').write_text('' if missing else marker)
            return [
                {
                    'status': 'passed' if match else 'failed',
                    'exit_code': 0 if match else 42,
                    'log': 'log',
                }
            ]

        with patch('orchestrator_graph_review.final_checks', side_effect=probe):
            verify_counterexamples(self.cfg, self.graph, self.root, entry or {}, result)
        return result['counterexamples']['a']

    def test_untrusted_or_changed_expectation_never_becomes_a_regression(self):
        allowed = {'graph_verified_cases': [digest(self.case)]}
        self.assertEqual(self.check(self.case)['status'], 'needs_confirmation')
        self.assertEqual(
            self.check(dict(self.case, expected=4), allowed)['status'],
            'needs_confirmation',
        )
        self.assertEqual(
            self.check(self.case, allowed, missing=True)['status'], 'unverified'
        )
        self.assertFalse(registry(self.cfg, self.graph).exists())
        self.assertTrue(self.check(self.case, allowed)['saved'])
        self.assertFalse(self.check(self.case, allowed)['saved'])

    def test_wrong_expected_value_and_wrong_scope(self):
        entry = {
            'boundary_checks': {
                'helper.py': {'kind': 'decimal_cents', 'function': 'compute'}
            }
        }
        self.assertEqual(
            self.check(dict(self.case, args=['1']), entry)['reason'],
            'contradicts_contract',
        )
        self.assertEqual(
            self.check(dict(self.case, file='else.py'))['status'], 'unverified'
        )
        for s in (
            'not JSON',
            '{"file":"a","file":"b"}',
            json.dumps(self.case) + ' print(1)',
        ):
            with self.assertRaises(ValueError):
                parse_counterexample(s, ['helper.py'])

    def test_refuted_does_not_authorize_replacement(self):
        evidence = self.check(self.case, match=True)
        self.assertEqual(evidence['status'], 'refuted')
        result = {
            'status': 'needs_review',
            'review': {
                'answer': {'a': 'invalid'},
                'generation': 'a' * 32,
                'turn': 1,
                'usage': {},
            },
            'counterexamples': {'a': evidence},
        }
        record(self.root, self.graph, result, save)
        decision = read_object(self.root / 'decision.json')
        self.assertEqual(decision['rejected'], [])
        self.assertEqual(decision['repairs'], {})
        self.assertTrue(decision['requires_review'])

    def test_reject_arbitrary_hooks(self):
        case = {
            'file': 'helper.py',
            'function': 'compute',
            'args': [{'n': 2}],
            'raises': 'ValueError',
            'int_subclass': [0, 'n'],
        }
        cmd = case_command(case, ['helper.py'])
        self.assertEqual(json.loads(cmd[-1]), case)
        for invalid in (
            {'raises': 'eval'},
            {'digit_limit': 0},
            {'int_subclass': [0, 'bad']},
            {'code': 'pass'},
            {'expected': 1},
        ):
            with self.assertRaises(ValueError):
                case_command({**case, **invalid}, ['helper.py'])
