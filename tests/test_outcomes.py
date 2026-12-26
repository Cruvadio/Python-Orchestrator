import json
import unittest
from copy import deepcopy
from unittest.mock import Mock, patch

from benchmarks.stage50 import snap
from orchestrator_outcomes import legacy, replay, view
from orchestrator_usage_gui import UsagePanel


def fixture():
    tasks = {}
    receipts = []
    for i, name in enumerate(['first', 'retry', 'hint', 'rewrite', 'rejected', 'unknown']):
        history = [{'type': 'edit', 'author': 'flash'}]
        first = snap({'x': name}, 'flash', name not in ('rewrite', 'rejected'))
        final = first
        if name == 'rewrite':
            final = snap({'x': 'rewrite'}, 'codex', True)
            history.append({'type': 'rewrite', 'author': 'codex', 'turn': 'after'})
        if name == 'hint':
            history.append({'type': 'algorithm', 'author': 'codex', 'turn': 'after'})
        ops = [name + '-op']
        if name == 'retry':
            ops.append('second')
            history.append({'type': 'resume', 'author': 'host'})
        tasks[name] = {
            'kind': 'transform' if i % 2 else 'feature',
            'first': first,
            'final': final,
            'history': history,
            'operations': ops,
            'start': i,
            'end': i + 2,
            'waiting': [[i, i + 1]],
            'required': False,
            'review': None,
        }
        for op in ops:
            receipts.append(
                {
                    'id': op,
                    'tasks': [name],
                    'phase': 'implementation',
                    'kind': 'flash',
                    'rub': '0.1',
                }
            )
    usage = {'input_tokens': 100, 'cached_input_tokens': 0, 'output_tokens': 20}
    for key in ['stop', 'after']:
        receipts.append(
            {
                'kind': 'chat',
                'usage': usage,
                'id': key,
                'tasks': list(tasks),
                'thread': key,
                'phase': key,
            }
        )
    for k in ['first', 'retry']:
        tasks[k].update(required=True, review='cli')
    receipt = {
        'kind': 'cli',
        'id': 'cli',
        'tasks': ['first', 'retry'],
        'usage': usage,
        'phase': 'review',
        'patches': {k: tasks[k]['final']['sha'] for k in ['first', 'retry']},
        'decisions': {'first': 'pass', 'retry': 'pass'},
    }
    receipts.extend([receipt, deepcopy(receipt)])
    return {
        'tasks': tasks,
        'side': 'E',
        'pair': 'demo',
        'version': 1,
        'source': 'simulation',
        'receipts': receipts,
        'expected': sorted({r['id'] for r in receipts}),
        'assigned': list(tasks),
        'inventory_complete': True,
        'threads': ['stop', 'after'],
        'start': 0,
        'end': 8,
    }


class Outcomes(unittest.TestCase):
    def test_return_without_an_edit_still_ends_autonomy(self):
        data = fixture()
        data['tasks']['first']['history'].append(
            {'type': 'handoff', 'author': 'codex', 'turn': 'after'}
        )
        task = replay(data)['tasks']['first']
        self.assertFalse(task['autonomous'])
        self.assertTrue(task['flash'])
        self.assertFalse(task['codex'])
        data['tasks']['first']['first']['sha'] = 'stale'
        self.assertFalse(replay(data)['tasks']['first']['flash'])

    def test_denominators_interventions_costs_and_intervals(self):
        data = fixture()
        r = replay(data)
        self.assertEqual(r, replay(json.loads(json.dumps(data))))
        self.assertTrue(r['complete'])
        row = r['totals']
        self.assertEqual(
            [row[k] for k in ['assigned', 'accepted', 'flash', 'autonomous', 'codex', 'rewrite']],
            [6, 5, 4, 3, 1, 1],
        )
        self.assertEqual(
            [row[k] for k in ['known_rub', 'cli', 'chat', 'work_seconds', 'waiting_seconds']],
            ['0.7', 0.01, 0.02, 6, 6],
        )
        self.assertEqual(row['per_accepted']['credits'], 0.006)
        self.assertEqual(r['shared']['known_credits'], 0.03)
        self.assertIsNone(r['classes']['feature']['per_accepted'])
        self.assertTrue(r['tasks']['retry']['autonomous'])
        self.assertFalse(r['tasks']['hint']['autonomous'])
        self.assertTrue(r['tasks']['hint']['flash'])

    def test_missing_and_conflicting_data(self):
        for key in [
            'missing_usage',
            'missing_chat',
            'conflicting_receipt',
            'missing_approval',
            'unplanned_author',
            'missing_operation',
        ]:
            data = fixture()
            if key == 'missing_usage':
                data['receipts'][6]['rub'] = None
            if key == 'missing_chat':
                data['threads'].pop()
            if key == 'conflicting_receipt':
                data['receipts'][-1]['usage']['input_tokens'] = 9
            if key == 'missing_approval':
                data['tasks']['first']['final']['sha'] = 'stale'
            if key == 'unplanned_author':
                data['tasks']['hint']['history'].append({'type': 'edit', 'author': 'human'})
            if key == 'missing_operation':
                data['tasks']['retry']['operations'].append('missing')
            result = replay(data)
            self.assertIn(key, result['issues'])
            self.assertFalse(result['complete'])
            self.assertIsNone(result['totals']['per_accepted'])
            if key == 'missing_usage':
                self.assertEqual(result['totals']['known_rub'], '0.6')

    def test_gui_shows_same_report(self):
        data = fixture()
        with (
            patch('orchestrator_usage_gui.filedialog.askopenfilename', return_value='local.json'),
            patch('pathlib.Path.read_text', return_value=json.dumps(data)),
            patch('orchestrator_usage_gui.tk.Toplevel'),
            patch('orchestrator_usage_gui.tk.Text'),
            patch('orchestrator_usage_gui.scrollable'),
            patch('orchestrator_usage_gui.display') as display,
        ):
            UsagePanel.missions(Mock())
        self.assertEqual(display.call_args.args[1], view(replay(data)))

    def test_old_sums_without_false_claim(self):
        rows = legacy()
        self.assertEqual(
            [r['rub'] for r in rows], ['1.6487632', '1.4919964', '0.182798', '0.2826316']
        )
        self.assertEqual([r['E'] for r in rows], [1.562585, 0.76925, 1.2663, 0.99485])
        self.assertTrue(all(r['autonomous'] is r['flash'] is r['handoff'] is None for r in rows))
