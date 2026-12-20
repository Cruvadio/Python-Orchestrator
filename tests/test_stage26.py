import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from orchestrator_graph_review import joint_reviews
from orchestrator_quality import decimal_proof
from orchestrator_sessions import Reviewer, graph_effort, review_usage, save

import unittest
from unittest.mock import Mock, patch


class JointReviewTest(unittest.TestCase):
    def setUp(self):
        self.manager = Mock()
        self.manager.batch_key.return_value = 'same'
        self.manager.run.side_effect = self.transport

    def transport(self, request, prompt, schema, **options):
        packets = json.loads(prompt.split('\n', 1)[1])
        self.assertEqual(set(schema), set(packets))
        return {
            'generation': 'test', 'turn': self.manager.run.call_count,
            'usage': {'input_tokens': 100, 'cached_input_tokens': 80},
            'resumed': False,
            'answer': {k: 'PASS' if v['diff'] != 'bad' else 'error'
                       for k, v in packets.items()},
        }

    def item(self, key, diff):
        return (self.manager, {'graph_id': key, 'patch_sha256': key * 64},
                {'a': {'diff': diff, 'requirements': ['one']}}, {})

    def test_split_verdict_and_usage(self):
        rows = list(joint_reviews([self.item('1', 'good'), self.item('2', 'bad')]))
        self.assertEqual([r['status'] for r in rows], ['accepted', 'rework'])
        self.assertEqual(rows[1]['review']['answer'], {'a': 'error'})
        self.assertEqual(review_usage(dict(enumerate(rows)))['input_tokens'], 100)
        self.manager.run.assert_called_once()

    def test_split_only_between_graphs(self):
        list(joint_reviews([self.item('1', 'x' * 14000), self.item('2', 'y' * 14000)]))
        self.assertEqual(self.manager.run.call_count, 2)
        with self.assertRaises(ValueError):
            list(joint_reviews([self.item('1', 'x' * 25000)]))

    def test_receipt_replay_and_sha_binding(self):
        with TemporaryDirectory() as tmp, patch('orchestrator_sessions.codex') as cli:
            def answer(folder, stage, prompt, schema, model, **kwargs):
                save(folder / 'review-thread.json',
                     {'id': kwargs['session'] or str(uuid4()), 'model': model})
                n = cli.call_count
                return dict.fromkeys(schema, 'PASS'), {
                    'input_tokens': n * 18000, 'output_tokens': n * 10,
                }, 1

            cli.side_effect = answer
            self.manager = Reviewer(Path(tmp), 'orders', tmp, graph_scope=['a'])

            def invoke(sha):
                queue = [self.item('1', 'x'), self.item('2', 'y')]
                queue[1][1]['patch_sha256'] = sha
                return review_usage(dict(enumerate(joint_reviews(queue))))

            self.assertEqual(invoke('a' * 64)['cli_calls'], 1)
            self.assertEqual(invoke('a' * 64)['cli_calls'], 0)
            self.assertEqual(invoke('b' * 64)['cli_calls'], 1)
            self.assertEqual(cli.call_count, 2)

    def test_fail_closed(self):
        row = self.item('1', 'x')
        with self.assertRaises(ValueError):
            list(joint_reviews([row, (Mock(), *row[1:])]))
        self.manager.run.assert_not_called()
        self.manager.run.side_effect = None
        self.manager.run.return_value = {'answer': {}}
        with self.assertRaises(ValueError):
            list(joint_reviews([row]))

    def test_effort(self):
        graph = {'options': {'risk': 'low'}}
        node = {'task_type': 'small_fix'}
        rows = [(node, {'attempts': [{}], 'quality': {'level': 'local'}}, None)]
        self.assertEqual(graph_effort(graph, rows, 'auto'), 'low')
        node['depends_on'] = ['parent']
        self.assertEqual(graph_effort(graph, rows, 'auto'), 'medium')
        graph['options']['risk'] = 'medium'
        self.assertEqual(graph_effort(graph, rows, 'auto'), 'high')

    def test_strict_verdict(self):
        self.manager.run.side_effect = None
        self.manager.run.return_value = {'answer': {'g0_a': 'file.py — PASS'}}
        result, = joint_reviews([self.item('1', 'x')])
        self.assertEqual(result['status'], 'rework')

    def test_decimal_profile(self):
        profile = {'kind': 'decimal_cents', 'function': 'cents'}
        cmd = decimal_proof('amounts.py', profile)
        self.assertIn('int_max_str_digits=640', cmd)
        compile(cmd[-1], '<proof>', 'exec')
        with self.assertRaises(ValueError):
            decimal_proof('../other.py', profile)

    @patch('orchestrator_sessions.time')
    @patch('orchestrator_sessions.codex')
    def test_adaptive_observation(self, cli, clock):
        def answer(folder, stage, prompt, schema, model, **kwargs):
            save(folder / 'review-thread.json',
                 {'id': kwargs['session'] or str(uuid4()), 'model': model})
            n = cli.call_count
            return {'a': 'PASS'}, {
                'input_tokens': 1000 * n, 'output_tokens': n,
                'cached_input_tokens': 900 if n > 1 else 0,
            }, 1

        cli.side_effect = answer
        with TemporaryDirectory() as tmp:
            manager = Reviewer(Path(tmp), 'orders', tmp, graph_scope=['a'],
                               adaptive_cache=True, effort='low', cache_window_seconds=60)
            clock.return_value = 10
            manager.run(1, 'one', {'a': 'string'})
            clock.return_value = 90
            turn = manager.run(2, 'two', {'a': 'string'})
            self.assertTrue(turn['resumed'])
            self.assertFalse(turn['expected_warm'])
            self.assertEqual(manager.status()['cache']['window_seconds'], 81)
            self.assertEqual(cli.call_args.kwargs['effort'], 'low')
            clock.return_value = 110
            manager.run(3, 'three', {'a': 'string'})
            self.assertEqual(manager.status()['cache']['window_seconds'], 15)
            clock.return_value = 120
            manager.run(4, 'four', {'a': 'string'})
            clock.return_value = 150
            self.assertEqual(manager.run(5, 'five', {'a': 'string'})['rotation'],
                             'cache_expired')
