from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from orchestrator_sessions import Reviewer, save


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
