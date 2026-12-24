import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastmcp import Client

from benchmarks.stage28 import compare, main, measure, read_turns
from orchestrator_mcp import create_server


def sample(n, reset=30):
    def usage(count):
        return dict(input_tokens=count * 100, cached_input_tokens=count * 80,
                    output_tokens=count * 10, reasoning_output_tokens=count * 5)

    return dict(info=dict(total_token_usage=usage(n), last_token_usage=usage(1)),
                rate_limits=dict(primary=dict(window_minutes=300, resets_at=reset,
                                              used_percent=n)))


class UsageTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        thread = str(uuid4())
        env = patch.dict(os.environ, CODEX_HOME=temp.name, CODEX_THREAD_ID=thread)
        env.start()
        self.addCleanup(env.stop)
        self.path = self.root / 'sessions/2026/12/20' / f'rollout-test-{thread}.jsonl'
        self.path.parent.mkdir(parents=True)
        self.index = 0
        self.graphs = dict(completed=1, graphs=[dict(graph_id=uuid4().hex)],
                           cli_credits=1, proxy_rub=15, cost_incomplete=False)
        self.event('token_count', **sample(1))
        self.event('task_started', turn_id='a')
        self.event('turn_context', model='test')
        self.event('token_count', **sample(1))
        self.event('token_count', **sample(2))
        self.event('token_count', **sample(2))
        self.event('task_complete', turn_id='a')
        self.event('task_started', turn_id='b')

    def event(self, kind, **data):
        self.index += 1
        row = dict(timestamp=f'2026-12-20T10:00:{self.index:02d}Z',
                   type='turn_context' if kind == 'turn_context' else 'event_msg',
                   payload=dict(type=kind, private='secret', **data))
        with self.path.open('a') as stream:
            stream.write(json.dumps(row) + '\n')

    def finish(self, n=3):
        self.event('token_count', **sample(n, 60))
        self.event('task_complete', turn_id='b')

    def test_duplicates_cache_reasoning_and_partial_tail(self):
        with self.path.open('a') as stream:
            stream.write('{"type":"event_msg",')
        result = measure(read_turns(self.path), ['a'])
        self.assertEqual(result['calls'], 1)
        self.assertEqual(result['credits'], .0037)
        self.assertEqual(result['account_window_observations']['primary']['delta_pp'], 1)
        self.assertNotIn('secret', json.dumps(result))

    def test_multiple_turns_and_window_reset(self):
        self.finish()
        result = measure(read_turns(self.path), ['b', 'a'],
                         ['2026-12-20T13:00:05.1234567+03:00'])
        self.assertEqual([p['calls'] for p in result['phases']], [1, 1])
        self.assertFalse(result['account_window_observations'])
        self.assertEqual(result['credits'], .0074)

    def test_reject_incomplete_duplicate_and_gap(self):
        for ids in (['b'], ['a', 'a'], ['c']):
            with self.assertRaises(ValueError):
                measure(read_turns(self.path), ids)
        self.finish(4)
        with self.assertRaisesRegex(ValueError, 'Missing events'):
            measure(read_turns(self.path), ['b'])

    def test_failed_series_and_negative_saving(self):
        chat = dict(credits=2)
        result = compare(self.graphs, chat, 2, 'provided')
        self.assertEqual(result['combined_saving_pct'], -50)
        self.assertEqual(result['cli_saving_pct'], 50)
        self.graphs['completed'] = 0
        result = compare(self.graphs, chat, 2, 'provided')
        self.assertIsNone(result['combined_saving_pct'])
        self.assertEqual(result['combined_credits'], 3)

    def test_direct_control(self):
        self.finish()
        args = ['stage28', '--series', '.', '--turn', 'a', '--direct-count', '1',
                '--direct-turn', 'b']
        with patch('benchmarks.stage28.series_costs', return_value=(
            self.graphs, dict(credits=1, key='key'),
        )), patch('sys.argv', args), patch('sys.stdout', new_callable=io.StringIO) as out:
            main()
            self.assertEqual(json.loads(out.getvalue())['control_per_graph'], .0037)
            args[-1] = 'a'
            with patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit):
                main()

    async def test_bound_mcp(self):
        config = self.root / 'config.json'
        config.write_text(json.dumps({'repositories': {'test': {'path': str(self.root)}}}))
        with patch('orchestrator_mcp.costs', return_value=self.graphs):
            async with Client(create_server(config, self.root / 'jobs')) as client:
                result = await client.call_tool('get_graph_usage', dict(
                    graph_ids=[uuid4().hex], turn_ids=['a'], control_per_graph=2,
                ))
                self.assertEqual(result.data['combined_credits'], 1.0037)
