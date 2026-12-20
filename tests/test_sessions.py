import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from orchestrator_sessions import Reviewer, graph_session_binding, review_batches, save


class ReviewerTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.calls = []
        transport = patch('orchestrator_sessions.codex', self.transport)
        transport.start()
        self.addCleanup(transport.stop)

    def transport(self, folder, stage, prompt, schema, model, *,
                  session, persist, reviewer):
        self.assertTrue(persist and reviewer)
        self.calls.append(session)
        thread = session or str(uuid4())
        save(folder / 'review-thread.json', dict(id=thread, model=model))
        turns = int(stage.split('-')[1])
        return ({'test_a': ''}, dict(input_tokens=21000 * turns,
                                     cached_input_tokens=19000 * (turns - 1),
                                     output_tokens=100 * turns), 1)

    def manager(self, alias='app', path='repo', **kwargs):
        return Reviewer(self.root, alias, self.root / path, **kwargs)

    def ask(self, manager, key):
        return manager.run(key, 'Review', {'test_a': 'string'})

    @patch('orchestrator_sessions.time')
    def test_idle_rotation_preserves_receipts_and_restores_prompt(self, clock):
        manager = self.manager(graph_scope=['a.py'], cache_window_seconds=60)
        prompt = 'Review\n' + json.dumps({'test_a': {'requirements': ['x' * 200]}})

        def request(key):
            return manager.run(key, prompt, {'test_a': 'string'},
                               contracts={'test_a': 'same'})

        clock.return_value = 100
        request('first')
        clock.return_value = 159
        self.assertTrue(request('second')['expected_warm'])
        self.assertEqual(manager.status()['cache']['last_cached_tokens'], 19000)
        clock.return_value = 219
        self.assertTrue(request('first')['cached'])
        self.assertFalse(manager.status()['cache']['warm'])
        rotated = request('third')
        self.assertEqual(rotated['rotation'], 'cache_expired')
        self.assertEqual(rotated['reused_contracts'], [])
        self.assertEqual(rotated['idle_seconds'], 60)
        self.assertIsNone(self.calls[2])

    @patch('orchestrator_sessions.time')
    def test_batch_groups_and_orders_without_mixing_guards(self, clock):
        a = self.manager(graph_scope=['a'], graph_guard='head')
        b = self.manager(graph_scope=['b'])
        changed = self.manager(graph_scope=['a'], graph_guard='other')
        clock.return_value = 1
        self.ask(a, 'first')
        clock.return_value = 5
        self.ask(b, 'second')
        plan = review_batches(enumerate([changed, b, a, b, a, a, None]), 2)
        self.assertEqual([p['graph_ids'] for p in plan],
                         [[2, 4], [5], [1, 3], [0], [6]])
        self.assertFalse(plan[3]['cache']['warm'])
        with self.assertRaises(ValueError):
            review_batches([], 0)

    @patch('orchestrator_sessions.time')
    def test_disable_idle_rotation(self, clock):
        manager = self.manager(graph_scope=['a'], cache_window_seconds=0)
        clock.return_value = 10
        self.ask(manager, 'first')
        clock.return_value = 50000
        self.assertTrue(self.ask(manager, 'second')['resumed'])
        with self.assertRaises(ValueError):
            self.manager(cache_window_seconds=-1)

    def test_restart_and_receipt(self):
        first = self.ask(self.manager(), 'task1')
        second = self.ask(self.manager(), 'task2')
        self.assertTrue(second['resumed'])
        self.assertEqual(second['usage']['input_tokens'], 21000)
        self.assertEqual(second['usage']['cached_input_tokens'], 19000)
        self.assertEqual(first['generation'], second['generation'])
        self.assertEqual(self.manager().status()['context'], 21100)
        self.assertTrue(self.ask(self.manager(), 'task1')['cached'])
        self.assertEqual(len(self.calls), 2)

    def test_repository_path_alias_and_model_isolation(self):
        self.ask(self.manager(), 'id')
        self.ask(self.manager(alias='other'), 'id')
        self.ask(self.manager(path='other'), 'id')
        new = self.ask(self.manager(model='new'), 'id')
        self.assertEqual(new['rotation'], 'model_changed')
        self.assertEqual(self.calls, [None] * 4)

    def test_rotate_and_reset_without_deleting_history(self):
        manager = self.manager(max_turns=1)
        first = self.ask(manager, 'one')
        self.assertEqual(self.ask(manager, 'two')['rotation'], 'max_turns')
        self.assertFalse(manager.reset()['active'])
        self.assertTrue((manager.folder / first['generation']).is_dir())
        self.assertTrue(self.ask(manager, 'one')['cached'])
        self.assertFalse(self.ask(manager, 'three')['resumed'])

    def test_context_limit_and_oversized_request(self):
        manager = self.manager(context_limit=25000)
        self.ask(manager, 'one')
        second = self.ask(manager, 'two')
        self.assertEqual(second['rotation'], 'context_limit')
        with self.assertRaisesRegex(ValueError, 'budget'):
            manager.run('large', 'x' * 10000, {'test_a': 'string'})
        self.assertEqual(self.calls, [None, None])

    def test_unknown_charge_prevents_double_submission(self):
        with patch('orchestrator_sessions.codex', side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                self.ask(self.manager(), 'one')
        self.assertTrue(self.manager().status()['pending'])
        with self.assertRaisesRegex(ValueError, 'uncertain'):
            self.ask(self.manager(), 'one')
        self.assertFalse(self.calls)
        self.manager().reset()
        self.assertFalse(self.ask(self.manager(), 'one')['resumed'])

    def test_graph_scope_survives_dispute_changes_but_not_policy_changes(self):
        groups = [
            dict(id='a', files=['a.py'], depends_on=[]),
            dict(id='b', files=['b.py'], depends_on=['a']),
        ]
        graph = dict(groups=groups, base_ref='head1', options={'digest':'checks1'})

        def scoped(nodes, mode='graph'):
            disputed = [(node, {}, None) for node in nodes]
            files, guard = graph_session_binding(graph, disputed, mode)
            return self.manager(graph_scope=files, graph_guard=guard)

        first = self.ask(scoped(groups[:1]), 'first')
        second = self.ask(scoped(groups), 'second')
        third = self.ask(scoped(groups[:1]), 'third')
        self.assertEqual([first['generation'],second['generation']], [third['generation']]*2)
        self.assertFalse(scoped(groups[:1], 'disputed').status()['active'])
        graph['options']['digest']='checks2'
        self.assertEqual(self.ask(scoped(groups),'fourth')['rotation'],'graph_changed')
        graph['base_ref']='head2'
        self.assertFalse(self.ask(scoped(groups),'fifth')['resumed'])
        groups[1]['files']=['c.py']
        self.assertFalse(self.ask(scoped(groups),'sixth')['resumed'])
        with self.assertRaises(ValueError):
            scoped(groups,'repository')

    def test_compact_before_rotation_and_restore_on_new_session(self):
        def request(key, signature, **options):
            manager=self.manager(graph_scope=['a.py'],context_limit=26500,**options)
            prompt='Review\n'+json.dumps({'test_a':{'requirements':['x'*1800],'diff':'a'}})
            return manager.run(key,prompt,{'test_a':'string'},contracts={'test_a':signature})

        first=request('1','a')
        second=request('2','a')
        self.assertTrue(second['resumed'])
        self.assertGreater(second['saved_prompt_bytes'],1600)
        self.assertEqual(second['full_prompt_bytes'],first['prompt_bytes'])
        changed=request('3','b')
        self.assertEqual(changed['rotation'],'context_limit')
        self.assertEqual(changed['reused_contracts'],[])
        self.assertEqual(changed['prompt_bytes'],first['prompt_bytes'])
        fresh=request('4','b',max_turns=1)
        self.assertEqual(fresh['rotation'],'max_turns')
        self.assertEqual(fresh['saved_prompt_bytes'],0)
