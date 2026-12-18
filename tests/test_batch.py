import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from orchestrator_batch import batch, pro_review, template
from orchestrator_mcp import Assessment, assess_route, write_json
from orchestrator_stats import proxy_cost


FLASH = 'proxyapi/deepseek/deepseek-v4.1-flash-1214'
PRO = 'proxyapi/deepseek/deepseek-v4-pro-0813'


class BatchTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / 'config.json'
        self.settings = {
            'model': FLASH, 'additional_models': [PRO], 'runs_dir': 'runs',
            'repositories': {'demo': {
                'worker_files': ['test.py'],
                'isolation': {'backend': 'docker'},
                'container_checks': {'unit': ['pytest']},
            }},
        }
        write_json(self.config, self.settings)
        self.report = {
            'id': 'demo-1', 'repo': 'demo', 'model': FLASH,
            'route': {'routing': {'task_type': 'unit_test'}},
            'base_commit': 'abc', 'goal': 'Check output',
            'acceptance': ['Check rows'], 'cost_rub': 1.5,
            'reserved_rub': '5', 'patch_sha256': 'checked',
        }

    def test_batch_templates(self):
        items = [{'id': 'a', 'goal': 'First'}, {'id': 'b', 'goal': 'Next'}]
        self.assertIn('[b] Next', batch('unit_test', items))
        criteria = template('unit_test', ['test'])
        self.assertEqual(template('unit_test', criteria), criteria)
        self.assertIn('exact types', criteria[-1])
        for group in ([], items * 2, items * 6):
            with self.assertRaises(ValueError):
                batch('unit_test', group)
        with self.assertRaises(ValueError):
            batch('integration', items)

    def route(self, size=1, pro=False):
        assessment = Assessment(
            task_type='unit_test', complexity='small', risk='low',
            requires_investigation=False, has_tests=True,
            batch_size=size, pro_review=pro,
        )
        return assess_route(self.settings, 'demo', assessment, ['test.py'],
                            ['unit'], config_path=self.config)

    def test_cost_blocks_over_budget(self):
        for i in range(3):
            folder = self.root / 'runs' / f'orchestrator-{i}'
            folder.mkdir(parents=True)
            write_json(folder / 'report.json', self.report)
            write_json(folder / 'pro-review.json', {'cost_rub': 80})
        self.assertTrue(self.route()['delegate'])
        self.assertFalse(self.route(pro=True)['delegate'])
        self.assertIsNone(self.route(6)['estimate']['worker_rub'])

    def test_negative_savings_keep_single_tasks_local(self):
        for i in range(5):
            folder = self.root / 'runs' / f'orchestrator-{i}'
            folder.mkdir(parents=True)
            path = folder / 'report.json'
            write_json(path, self.report)
            case = self.root / 'benchmark-example' / str(i)
            for arm, tokens in [('codex', 100), ('delegated', 150)]:
                (case / arm).mkdir(parents=True)
                write_json(case / arm / 'measurement.json', {
                    'case': str(i), 'arm': arm, 'base': 'abc',
                    'codex_model': 'gpt-6.2-sol', 'accepted': True,
                    'codex_usage': dict(input_tokens=tokens, output_tokens=1),
                    'elapsed_seconds': 2, 'review_seconds': 1,
                })
            write_json(case / 'delegated/delegated-run.json',
                       {'report': str(path)})
        self.assertFalse(self.route()['delegate'])
        self.assertTrue(self.route(6)['delegate'])

    def advise(self, digest='checked'):
        return pro_review(self.config, self.root, self.report, PRO, digest,
                          write_json)

    @patch('orchestrator_batch.review')
    @patch('orchestrator_batch.archive', return_value=b'+assert True')
    @patch('orchestrator_batch.model_environment',
           return_value={'PROXYAPI_API_KEY': 'fake'})
    @patch('orchestrator_batch.request_review')
    def test_review_once(self, request, *_):
        request.return_value = {
            'usage': {'cost_rub': 0.25},
            'choices': [{'message': {
                'content': '{"accepted":false,"findings":"missing rows"}',
            }}],
        }
        with self.assertRaises(ValueError):
            self.advise('bad')
        response = self.advise()
        self.assertFalse(response['accepted'])
        self.assertEqual(response, self.advise())
        request.assert_called_once()
        self.assertEqual(proxy_cost(self.root, self.report), (1.75, False))
        ledger = json.loads((self.root / 'config.budget.json').read_text())
        self.assertEqual(ledger['demo-1-pro']['rub'], '0.25')

    @patch('orchestrator_batch.review')
    @patch('orchestrator_batch.archive', return_value=b'+assert True')
    @patch('orchestrator_batch.model_environment',
           return_value={'PROXYAPI_API_KEY': 'fake'})
    @patch('orchestrator_batch.request_review', side_effect=TimeoutError)
    def test_unknown_charge_retains_reservation(self, request, *_):
        self.assertEqual(self.advise()['status'], 'failed')
        self.advise()
        request.assert_called_once()
        self.assertEqual(proxy_cost(self.root, self.report), (1.5, True))
        ledger = json.loads((self.root / 'config.budget.json').read_text())
        self.assertEqual(ledger['demo-1-pro']['rub'], '3.5')
