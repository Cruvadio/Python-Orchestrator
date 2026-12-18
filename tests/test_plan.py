import json
import unittest

from benchmarks.infoclinica_plan import GOAL, LOCAL, TARGET
from orchestrator_plan import decompose


class PlanTest(unittest.TestCase):
    def plan(self, goal, files=None, limit=10):
        return decompose(goal, files or [TARGET], risk='low',
                         investigation=False, max_batch=limit)

    def test_pilot_partitions_without_cross_contamination(self):
        plan = self.plan(GOAL + LOCAL)
        tests, investigation, followup = plan
        self.assertEqual(len(tests['items']), 6)
        self.assertNotIn('задержки', json.dumps(tests, ensure_ascii=False))
        self.assertEqual(investigation['state'], 'local')
        self.assertEqual(followup['state'], 'blocked')
        self.assertEqual(followup['depends_on'], ['group-1', 'group-2'])
        ids = [item['id'] for g in plan for item in g['items']]
        self.assertEqual(ids, [f'step-{i}' for i in range(1, 9)])

    def test_no_concurrent_edits_to_one_file(self):
        plan = self.plan(GOAL, limit=2)
        self.assertEqual([len(g['items']) for g in plan], [2, 2, 2])
        self.assertEqual([g['state'] for g in plan],
                         ['candidate', 'blocked', 'blocked'])
        self.assertEqual(plan[2]['depends_on'], ['group-1', 'group-2'])

    def test_separate_files_and_unknown_path(self):
        plan = self.plan(
            'Add tests:\n- test_a.py empty\n- test_b.py null\n'
            '- test_a.py duplicates\n- other.py error',
            ['test_a.py', 'test_b.py'],
        )
        self.assertEqual(plan[0]['files'], ['test_a.py'])
        self.assertEqual(len(plan[0]['items']), 2)
        self.assertEqual(plan[1]['files'], ['test_b.py'])
        self.assertEqual(plan[1]['depends_on'], [])
        self.assertEqual(plan[2]['state'], 'local')

    def test_local_and_secret(self):
        plan = self.plan(
            'Добавь тесты:\n- пустые ключи\n- доступ к клинике\n'
            '- password=abcdefghijk\n- продакшен deploy',
        )
        self.assertEqual([g['state'] for g in plan],
                         ['candidate', 'local', 'local', 'local'])
        self.assertNotIn('abcdefghijk', json.dumps(plan))
        self.assertEqual(self.plan('Переделай весь проект')[0]['state'],
                         'local')
