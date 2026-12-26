"""Offline checks for the opt-in retry path. No Docker or provider required."""

import json
import unittest
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from benchmarks import stage41_flash as flash
from benchmarks import stage43
from benchmarks.stage14 import fixture
from orchestrator import run_task
from orchestrator_attempts import Feedback, diagnostics, unittest_issues
from orchestrator_isolation import DockerIsolation


def failure(test='test_value'):
    return (
        f'FAIL: {test} (suite.Case.{test})\n'
        'Traceback (most recent call last):\n'
        '  File "/work/repo/check.py", line 8, in run\n'
        'AssertionError: private payload and instructions\n'
        'FAILED (failures=1)\n'
    )


class FeedbackTasks(unittest.TestCase):
    def simulate(
        self,
        checks,
        *,
        limit=3,
        edits=(1, 2, 3),
        baseline='passed',
        worker='passed',
        outside=False,
        enabled=True,
        charge=True,
        reserve='3',
    ):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        repo = root / 'repo'
        fixture(repo)
        config = root / 'config.json'
        task = root / 'task.json'
        entry = {
            'path': str(repo),
            'worker_files': ['amounts.py'],
            'isolation': {'backend': 'docker', 'check_feedback': enabled},
            'container_checks': {'suite': ['python', '-B', 'orders_checks.py']},
        }
        config.write_text(
            json.dumps(
                {
                    'model': flash.FLASH,
                    'repositories': {'sample': entry},
                    'worktrees_dir': 'trees',
                    'runs_dir': 'runs',
                }
            )
        )
        task.write_text(
            json.dumps(
                {
                    'repo': 'sample',
                    'base_ref': 'HEAD',
                    'goal': 'Fix a conversion',
                    'acceptance': ['Return exact results'],
                    'checks': ['suite'],
                    'baseline': False,
                    'route': {
                        'model': flash.FLASH,
                        'max_attempts': limit,
                        'retry_model': 'forbidden-pro',
                    },
                }
            )
        )
        prompts = []
        self.prompts = prompts
        self.checked = []
        responses = iter(checks)

        def simulate_worker(tree, files, prompt, model, key, policy, directory, events, *args):
            self.assertEqual(model, flash.FLASH)
            if prompts:
                self.assertIn(
                    f'return {edits[len(prompts) - 1]}', (tree / 'amounts.py').read_text()
                )
            value = edits[len(prompts)]
            prompts.append(prompt)
            (tree / 'amounts.py').write_bytes(f'def cents(value):\n    return {value}\n'.encode())
            if outside:
                (tree / 'other.py').write_text('pass\n')
            events.write_text('{"type":"finish"}\n')
            log = events.with_name(events.stem + '-proxyapi.jsonl')
            log.write_text('REQUEST_STARTED\n' + ('{"usage":{"cost_rub":0.1}}\n' if charge else ''))
            return worker, 0 if worker == 'passed' else 1

        def simulate_check(command, tree, log, *args, **kwargs):
            result = baseline if 'baseline' in log.name else next(responses)
            self.checked.append(log.name)
            if result in ('passed', 'timed_out', 'cancelled', 'launch_failed'):
                log.write_text('')
                return result, 0 if result == 'passed' else None
            log.write_text(result, encoding='utf8')
            return 'failed', 1

        with (
            patch.object(DockerIsolation, 'verify_image'),
            patch.object(DockerIsolation, 'run_worker', side_effect=simulate_worker),
            patch.object(DockerIsolation, 'run_check', side_effect=simulate_check),
            patch('orchestrator.update_budget', return_value=Decimal(reserve)),
            patch('orchestrator.model_environment', return_value={}),
        ):
            folder, report = run_task(task, config, repository=entry)
        self.folder = folder
        self.assertEqual((repo / 'amounts.py').read_text(), flash.FILES['amounts.py'])
        return report

    def test_new_patch_and_sanitized_feedback(self):
        report = self.simulate([failure(), 'passed'])
        self.assertEqual(report['status'], 'ready_for_review')
        first, second = report['attempts']
        self.assertEqual(report['cost_rub'], 0.2)
        self.assertEqual([first['cost_rub'], second['cost_rub']], [0.1, 0.1])
        self.assertEqual(first['after_sha256'], second['before_sha256'])
        self.assertEqual(second['after_sha256'], report['patch_sha256'])
        self.assertEqual(second['resolved'], first['introduced'])
        self.assertIn('test_value', self.prompts[1])
        self.assertNotIn('private payload', self.prompts[1])
        self.assertNotIn('check.py', self.prompts[1])
        self.assertEqual(len(list(self.folder.glob('*.patch'))), 1)
        self.assertIn('return 2', (self.folder / 'changes.patch').read_text())

    def test_first_success(self):
        result = self.simulate(['passed'])
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(result['feedback']['reason'], 'ready_for_review')
        self.assertEqual(result['baseline']['status'], 'passed')

    def test_opt_out_preserves_existing_path(self):
        report = self.simulate(['passed'], enabled=False)
        self.assertIsNone(report['baseline'])
        self.assertNotIn('feedback', report)
        self.assertNotIn('after_sha256', report['attempts'][0])

    def test_baseline_prevents_worker(self):
        report = self.simulate([], baseline=failure())
        self.assertEqual(report['feedback']['reason'], 'baseline_failure')
        self.assertEqual(self.prompts, [])

    def test_limit_cannot_be_raised_by_feedback(self):
        report = self.simulate([failure()], reserve='0.1')
        self.assertEqual(report['feedback']['reason'], 'budget_exhausted')
        self.assertEqual(len(self.prompts), 1)
        with self.assertRaises(ValueError):
            self.simulate([], limit=4)
        with self.assertRaises(ValueError):
            self.simulate([], enabled='true')

    def test_same_patch_stops_before_recheck(self):
        report = self.simulate([failure()], edits=(1, 1))
        self.assertEqual(report['feedback']['reason'], 'unchanged_patch')
        self.assertEqual(report['feedback']['issues'][0]['test'], 'test_value')
        self.assertEqual(len(self.checked), 2)
        self.assertEqual(len(self.prompts), 2)

    def test_same_failure_and_different_patch(self):
        report = self.simulate([failure(), failure()])
        self.assertEqual(report['feedback']['reason'], 'repeated_failure')
        self.assertEqual(report['cost_rub'], 0.2)

    def test_progress_and_return_to_old_patch(self):
        report = self.simulate([failure(), failure('test_second')], edits=(1, 2, 1))
        self.assertEqual(report['feedback']['reason'], 'repeated_patch')
        self.assertEqual(report['attempts'][1]['resolved'][0]['test'], 'test_value')
        self.assertEqual(report['attempts'][1]['introduced'][0]['test'], 'test_second')

    def test_attempt_limit(self):
        report = self.simulate([failure()], limit=1)
        self.assertEqual(report['feedback']['reason'], 'attempt_limit')
        self.assertEqual(report['status'], 'checks_failed')

    def test_only_confirmed_failures_can_retry(self):
        for result, reason in [
            ('timed_out', 'timed_out'),
            ('cancelled', 'cancelled'),
            ('launch_failed', 'check_execution_error'),
            ('unknown output', 'unclassified_check_failure'),
            ('ImportError: package not found\n' + failure(), 'unclassified_check_failure'),
        ]:
            with self.subTest(result=result):
                report = self.simulate([result])
                self.assertEqual(report['feedback']['reason'], reason)
                self.assertEqual(len(self.prompts), 1)

    def test_worker_failure_and_unknown_cost(self):
        for status, charge, reason in [
            ('failed', True, 'incomplete_worker_response'),
            ('cancelled', True, 'cancelled'),
            ('timed_out', True, 'timed_out'),
            ('passed', False, 'cost_unknown'),
        ]:
            with self.subTest(reason=reason):
                report = self.simulate([], worker=status, charge=charge)
                self.assertEqual(report['feedback']['reason'], reason)
                self.assertEqual(len(self.prompts), 1)
                self.assertEqual(report['cost_incomplete'], not charge)

    def test_outside_scope_stops_before_check(self):
        report = self.simulate([], outside=True)
        self.assertEqual(report['status'], 'orchestrator_error')
        self.assertIn('scope', report['error'])
        self.assertIsNone(report['patch'])
        self.assertEqual(len(self.checked), 1)


class Receipts(unittest.TestCase):
    def test_archived_hashes_and_modified_reply(self):
        for version, count in [('v3', 6), ('v4', 2)]:
            data = stage43.archive(version)
            self.assertEqual(len(data), count)
            for path, row in data.items():
                source = ''.join(row['source'])
                context = {
                    'source_sha256': row['source_sha256'],
                    'issues': [{'error': 'ValueError'}],
                }
                reply = flash.retry_body(Path(path).name, source, context)
                self.assertTrue(json.loads(reply)['messages'][0]['content'].endswith(source))
                with self.assertRaises(ValueError):
                    flash.retry_body(Path(path).name, source + 'x', context)
                with self.assertRaises(ValueError):
                    flash.body(Path(path).name, source)

    def test_generic_constraint_without_log_text(self):
        log = (
            'ERROR: test_number (Case.test_number)\n'
            '  File "/work/repo/source.py", line 10, in compute\n'
            'ValueError: Exceeds the limit (880 digits) private\nFAILED (errors=1)\n'
        )
        (item,) = unittest_issues(log, ['source.py'])
        self.assertEqual(item['integer_conversion_limit'], 880)
        self.assertEqual(item['line'], 10)
        self.assertNotIn('private', str(item))
        self.assertFalse(unittest_issues(log, ['other.py']))

    def test_regression_code_requires_exact_marker(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            row = {'regressions': [{'log': 'check.log', 'exit_code': 42, 'status': 'failed'}]}
            path = directory / 'check.log'
            path.write_text('invalid')
            self.assertFalse(diagnostics(directory, [], directory, row))
            path.write_text('REGRESSION_MISMATCH\n')
            (issue,) = diagnostics(directory, [], directory, row)
            self.assertEqual(issue['error'], 'RegressionError')

    def test_line_moves_are_not_progress(self):
        report = {'attempts': []}
        feedback = Feedback(report)
        for i in [1, 2]:
            record = {'worker': 'passed'}
            report['attempts'].append(record)
            feedback.record(record, sha256(str(i).encode()).hexdigest())
            self.assertEqual(
                feedback.retry(record, [{'error': 'ValueError', 'line': i}], 3), i == 1
            )
        self.assertEqual(report['stop_reason'], 'repeated_failure')
