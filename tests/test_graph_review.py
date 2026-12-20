import json
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from orchestrator_graph_review import (
    assess,
    case_command,
    extra_checks,
    register,
    registry,
)
from orchestrator_sessions import Reviewer, save


class ReviewTest(unittest.TestCase):
    def test_status_read_during_replace(self):
        from orchestrator_mcp import read_job_status

        with (
            patch('orchestrator_mcp.sleep'),
            patch('orchestrator_mcp.read_object') as read,
        ):
            read.side_effect = [PermissionError(), {'state': 'finished'}]
            self.assertEqual(read_job_status(self.root)['state'], 'finished')
            read.reset_mock()
            read.side_effect = PermissionError()
            with self.assertRaises(PermissionError):
                read_job_status(self.root)
            self.assertEqual(read.call_count, 5)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = self.root / 'config.json'
        self.rows = []
        self.checks = {'unit': 'passed'}
        names = ['one.py', 'two.py']
        self.entry = {
            'graph_auto_files': names,
            'container_checks': {'unit': ['pytest']},
            'graph_review_checks': {n: ['python', 'check.py'] for n in names},
        }
        self.graph = {
            'graph_id': 'abc',
            'repo': 'demo',
            'options': {
                'path': str(self.root),
                'risk': 'low',
                'flash_only': True,
                'checks': ['unit'],
            },
            'groups': [],
        }
        for name in names:
            folder = self.root / name
            folder.mkdir()
            path = folder / 'changes.patch'
            path.write_bytes(('diff ' + name).encode())
            node = {
                'id': name,
                'files': [name],
                'items': [{'goal': 'Fix ' + name}],
                'automatic': True,
                'task_type': 'small_fix',
            }
            self.graph['groups'].append(node)
            row = {
                'quality': {'level': 'local', 'issues': []},
                'attempts': [{}],
                'patch': str(path),
                'patch_sha256': sha256(path.read_bytes()).hexdigest(),
            }
            self.rows.append((node, row, folder))
            self.checks['extended:' + name] = 'passed'
        self.case = {'file': 'one.py', 'function': 'test', 'args': [1], 'expected': 2}

    def evaluate(self, manager=None):
        return assess(self.rows, self.entry, self.graph, self.checks, 'hash', manager)

    def test_auto_requires_extended_checks(self):
        manager = Mock()
        self.assertEqual(self.evaluate(manager)['status'], 'accepted')
        manager.run.assert_not_called()
        del self.checks['extended:one.py']
        self.assertEqual(self.evaluate()['disputed'], ['one.py'])
        self.checks['extended:one.py'] = 'failed'
        with self.assertRaises(ValueError):
            self.evaluate(manager)
        manager.run.assert_not_called()

    def test_adaptive_checks_actual_model(self):
        self.graph['options'].update(flash_only=False, allow_pro_on_repeat=True)
        self.rows[0][1]['attempts'][0]['model'] = (
            'proxyapi/deepseek/deepseek-v4.1-flash-1214'
        )
        self.rows[1][1]['attempts'][0]['model'] = (
            'proxyapi/deepseek/deepseek-v4-pro-0813'
        )
        self.assertEqual(self.evaluate()['local'], ['one.py'])
        self.rows[0][1]['escalation'] = {'attempt': 1}
        self.assertEqual(self.evaluate()['local'], [])

    def test_partial_review_filters_and_checks_answers(self):
        self.rows[1][1]['quality'].update(level='codex')
        self.assertEqual(self.evaluate()['local'], ['one.py'])
        manager = Mock()
        manager.run.return_value = {'answer': {'two.py': 'bad value'}}
        self.assertEqual(self.evaluate(manager)['status'], 'rework')
        _, prompt, schema = manager.run.call_args.args
        self.assertNotIn('one.py', prompt)
        self.assertIn('diff two.py', prompt)
        self.assertEqual(schema, {'two.py': 'string'})
        manager.run.return_value = {'answer': {}}
        with self.assertRaises(ValueError):
            self.evaluate(manager)
        manager.run.return_value = {'answer': {'two.py': 'PASS'}}
        self.assertEqual(self.evaluate(manager)['status'], 'accepted')
        self.graph['options']['risk'] = 'high'
        self.assertFalse(self.evaluate()['local'])

    def test_prompt_limits(self):
        node, _row, folder = self.rows[0]
        node['automatic'] = False
        manager = Mock()
        for goal in ['x' * 25000, 'password=abcdefghi']:
            node['items'][0]['goal'] = goal
            with self.assertRaises(ValueError):
                self.evaluate(manager)
        node['items'][0]['goal'] = 'ok'
        (folder / 'changes.patch').write_bytes(b'changed')
        with self.assertRaises(ValueError):
            self.evaluate(manager)
        manager.run.assert_not_called()

    def test_local_dependency_contract_without_its_patch(self):
        self.rows[1][0]['depends_on'] = ['one.py']
        self.rows[1][1]['quality']['level'] = 'codex'
        manager = Mock()
        manager.run.return_value = {'answer': {'two.py': 'PASS'}}
        self.evaluate(manager)
        prompt = manager.run.call_args.args[1]
        self.assertIn('Fix one.py', prompt)
        self.assertNotIn('diff one.py', prompt)
        self.assertIn('diff two.py', prompt)

    def test_registry(self):
        def probe(config, graph, folder, *, probe):
            (folder / 'check.log').write_bytes(b'REGRESSION_MISMATCH\n')
            return [{'status': 'failed', 'exit_code': 42, 'log': 'check.log'}]

        def add():
            return register(self.config, self.graph, self.root, 'hash', self.case)

        with (
            patch(
                'orchestrator_graph_review.final_checks',
                return_value=[{'status': 'passed'}],
            ),
            self.assertRaises(ValueError),
        ):
            add()
        with patch('orchestrator_graph_review.final_checks', side_effect=probe):
            self.assertTrue(add()['saved'])
            self.assertFalse(add()['saved'])
        checks = extra_checks(self.config, self.graph, self.entry)
        self.assertEqual(len(checks), 3)
        self.graph['options']['path'] += '-other'
        self.assertEqual(len(extra_checks(self.config, self.graph, self.entry)), 2)
        self.assertFalse(registry(self.config, self.graph).exists())
        for changes in (
            {'file': '../x.py'},
            {'function': '__import__'},
            {'args': 'code'},
        ):
            with self.assertRaises(ValueError):
                case_command(dict(self.case, **changes), ['one.py'])

    def test_scoped_persistent_cli(self):
        def run(command, **kwargs):
            calls.append(command)
            out = Path(command[command.index('--output-last-message') + 1])
            save(out, {'two.py': 'PASS'})
            for event in [
                {'type': 'thread.started', 'thread_id': thread},
                {
                    'type': 'turn.completed',
                    'usage': {
                        'input_tokens': 20000 * len(calls),
                        'output_tokens': 5 * len(calls),
                    },
                },
            ]:
                kwargs['stdout'].write((json.dumps(event) + '\n').encode())

        calls = []
        thread = str(uuid4())

        def session(files):
            return Reviewer(self.root, 'demo', self.root, graph_scope=files)

        self.rows[1][1]['quality']['level'] = 'codex'
        with patch('orchestrator_sessions.subprocess.run', side_effect=run):
            self.evaluate(session(['two.py']))
            self.assertTrue(self.evaluate(session(['two.py']))['review']['cached'])
            self.graph['graph_id'] = 'another'
            result = self.evaluate(session(['two.py']))
        self.assertTrue(result['review']['resumed'])
        self.assertEqual(result['review']['reused_contracts'], ['two.py'])
        self.assertEqual(result['review']['usage']['input_tokens'], 20000)
        self.assertEqual(len(calls), 2)
        self.assertIn('skip_host_skill_discovery', calls[0])
        self.assertIn('plugins', calls[0])
        self.assertIn(thread, calls[1])
        self.assertFalse(session(['one.py']).status()['active'])
        self.assertFalse(Reviewer(self.root, 'demo', self.root).status()['active'])
