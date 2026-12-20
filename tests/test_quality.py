import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from benchmarks.stage14 import fixture
from orchestrator import run_task
from orchestrator_audit import classify
from orchestrator_context import summary
from orchestrator_isolation import DockerIsolation
from orchestrator_quality import correction, introduced, probe
from orchestrator_review import automatic_check


PROFILE = dict(function='cents', kind='decimal_cents', repair=True)
SOURCE = (b'def cents(value):\n'
          b'    if value.isdigit():\n'
          b'        return int(value) * 100\n'
          b'    raise ValueError\n')


class QualityTest(unittest.TestCase):
    def test_findings_and_no_old_noise(self):
        old = b'def old(a=[]): pass\n'
        new = old + (
            b'def f(x={}):\n'
            b'    try: eval(x)\n'
            b'    except Exception: pass\n'
            b'    try: return x\n'
            b'    except Exception: return 0\n')
        rules = [k for k, _ in introduced(old, new)]
        self.assertCountEqual(rules, [
            'dynamic_code', 'mutable_default', 'broad_exception',
            'silent_exception',
        ])
        self.assertEqual(introduced(old, old), [])
        self.assertEqual(introduced(b'eval(a)', b'eval(b)'),
                         [('dynamic_code', 1)])
        self.assertEqual(introduced(old, b'def !'), [('syntax_error', 0)])

    def test_explicit_narrow_contract(self):
        self.assertIsNone(correction(SOURCE, dict(PROFILE, repair=False)))
        self.assertIsNone(correction(b'int = str\n' + SOURCE, PROFILE))
        self.assertIsNone(correction(b'@decorator\n' + SOURCE, PROFILE))
        extra = SOURCE.replace(b'* 100', b'* int(value)')
        self.assertIsNone(correction(extra, PROFILE))
        fixed = correction(SOURCE, PROFILE)
        self.assertIn(b'_bounded_decimal_integer(value) * 100', fixed)
        self.assertNotIn(b'set_int_max_str_digits', fixed)
        self.assertIsNone(correction(fixed, PROFILE))
        for bad in [dict(digits=9000), dict(function='f()'),
                    dict(kind='shell'), dict(repair=1)]:
            with self.assertRaises(ValueError):
                probe('path.py', dict(PROFILE, **bad))

    def test_auto_review_cannot_override_new_findings(self):
        report = dict(status='ready_for_review',
                      baseline=dict(status='passed'),
                      route=dict(routing=dict(task_type='unit_test',
                                              risk='low', complexity='small')))
        for level, expected in [('codex', 'manual'), ('blocked', 'manual'),
                                ('independent', 'batch')]:
            report['quality'] = dict(level=level)
            self.assertEqual(classify(report, trusted=True), expected)
            with self.assertRaisesRegex(ValueError, 'Additional review'):
                automatic_check(None, {}, None, report, [], {},
                                [], True, True)

    def simulate(self, *, repair=True, reject=False, missing=False,
                 unsafe=False, cancel=False, broken=False):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        repo = root / 'orders'
        fixture(repo)
        config = root / 'config.json'
        task = root / 'task.json'
        entry = dict(path=str(repo), worker_files=['amounts.py'],
                     isolation=dict(backend='docker'),
                     container_checks=dict(orders=['python',
                                                   'orders_checks.py']),
                     boundary_checks={'amounts.py': dict(PROFILE,
                                                         repair=repair)})
        if unsafe:
            entry.pop('boundary_checks')
        config.write_text(json.dumps(dict(
            model='proxyapi/deepseek/deepseek-v4.1-flash-1214',
            repositories={'orders': entry}, worktrees_dir='trees',
        )))
        task.write_text(json.dumps(dict(
            repo='orders', goal='Fix conversion', base_ref='HEAD',
            checks=['orders'], acceptance=['Correct values'], baseline=True,
        )))

        def worker(tree, *args):
            args[6].write_text('{"type":"step_finish"}\n')
            (tree / 'amounts.py').write_bytes(SOURCE)
            return 'passed', 0

        def check(command, tree, log, *args, **kwargs):
            if command[:5] == ['python', '-I', '-X', 'int_max_str_digits=640', '-c']:
                if missing:
                    return 'passed', 0
                if 'fixed' not in log.name:
                    log.write_text("BOUNDARY 17 4 ['digit_limit']")
                    return 'failed', 42
                if cancel:
                    return 'cancelled', None
                if broken:
                    log.write_text("BOUNDARY 17 1 ['wrong_result']")
                    return 'failed', 43
                log.write_text('BOUNDARY 17 0 []')
            if reject and log.name.startswith('check-fixed'):
                return 'failed', 1
            return 'passed', 0

        with (patch.object(DockerIsolation, 'verify_image'),
              patch.object(DockerIsolation, 'run_worker',
                           side_effect=worker) as launched,
              patch.object(DockerIsolation, 'run_check', side_effect=check),
              patch('orchestrator.model_environment', return_value={})):
            folder, report = run_task(task, config)
        launched.assert_called_once()
        self.assertNotEqual((repo / 'amounts.py').read_bytes(), SOURCE)
        self.assertIn('quality', report, report)
        return report, (folder / 'changes.patch').read_bytes()

    def test_successful_local_repair(self):
        report, data = self.simulate()
        self.assertEqual(report['status'], 'ready_for_review')
        self.assertIn(b'_bounded_decimal_integer', data)
        self.assertTrue(summary(report)['quality']['repaired'])
        self.assertEqual(report['quality']['level'], 'codex')
        self.assertEqual(report['quality']['checks'][0]['status'], 'passed')

    def test_rollback_and_fail_closed(self):
        for options in [dict(reject=True), dict(broken=True),
                        dict(repair=False), dict(missing=True)]:
            with self.subTest(**options):
                report, data = self.simulate(**options)
                self.assertEqual(report['status'], 'boundary_failed', report)
                self.assertEqual(report['quality']['level'], 'blocked')
                self.assertNotIn(b'_bounded_decimal_integer', data)
                self.assertIn(b'int(value) * 100', data)

    def test_no_contract_no_rewrite(self):
        report, data = self.simulate(unsafe=True)
        self.assertEqual(report['quality']['level'], 'codex')
        self.assertNotIn(b'_bounded_decimal_integer', data)
        self.assertNotIn('probes', report['quality'])

    def test_cancel_during_recheck(self):
        report, data = self.simulate(cancel=True)
        self.assertEqual(report['status'], 'cancelled')
        self.assertNotIn(b'_bounded_decimal_integer', data)
