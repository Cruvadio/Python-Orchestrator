"""Offline contract examples and two-file installation on disposable copies."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from fastmcp import Client
from jsonschema import Draft202012Validator, ValidationError

from benchmarks import stage37 as stage
from orchestrator_mcp import create_server

import unittest
from unittest.mock import patch

AGENTS, SKILL = stage.FILES
ROUTE = {
    'task_type': 'small_fix', 'risk': 'low', 'complexity': 'small',
    'has_tests': True, 'requires_investigation': False,
}
ITEMS = [
    {'id': key, 'goal': f'- Fix value in {key}.py', 'files': [key + '.py'],
     'checks': ['unit'], 'risk': 'low', 'requires_investigation': False}
    for key in ('a', 'b')
]
EXAMPLE = {
    **ROUTE, 'repo': 'demo', 'files': ['a.py'], 'base_ref': 'a' * 40,
    'goal': 'Fix value in a.py', 'acceptance': ['Value equals one'],
    'checks': ['unit'], 'model': 'fixture', 'name': 'unit',
    'baseline': True, 'routing': ROUTE, 'request_id': 'example',
    'items': ITEMS, 'authorized': True, 'review_authorized': False,
    'limits': {'budget_rub': 10, 'max_worker_runs': 2, 'max_cli_calls': 0,
               'timeout_seconds': 60, 'auto_repair': False},
    'workflow_id': 'a' * 32, 'task_id': 'b' * 32, 'series_id': 'c' * 32,
    'graph_id': 'd' * 32, 'checkpoint_id': 'e' * 32, 'attempt': 1,
    'patch_sha256': 'f' * 64, 'offset': 0, 'compact': True,
    'task_class': 'small_fix', 'pause_seconds': 3600, 'long_history': True,
    'summary': {'goal': 'Fix value', 'acceptance': ['Unit checks pass'],
                'next_step': 'Review the diff'},
}

# Expected actions for each example, including alternatives. Any extra tool
# in a row (e.g. launching an executor for a local check) fails the contract.
EXAMPLES = [
    ('Find all imports of a.py', 'Related code', ['inspect_task_context']),
    ('Check this commit', 'Local tests', ['run_workflow']),
    ('Explain a failed run', 'Failed checks', ['get_check_diagnostics'] * 2),
    ('Save a handoff', 'Pause', ['recommend_checkpoint', 'save_checkpoint']),
    ('Continue the task', 'Resume', ['resume_checkpoint', 'get_project_context']),
    ('Approved Flash fix', 'Single bounded fix', ['submit_task']),
    ('Two approved independent fixes', 'Compatible batch', ['run_series']),
    ('Measure reply size', 'Exchange measurement', ['get_context_usage']),
    ('Investigate a crash', 'Unknown cause, high risk or sensitive work', []),
    ('No paid runs even if cheaper', 'No paid runs or no cloud', []),
    ('Check my edits', 'Uncommitted changes affect the result', []),
]


class InstructionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name).resolve()
        cls.prefix = b'\xef\xbb\xbf# Rules\r\nKeep this.\r\n\r\n'
        cls.suffix = b'\r\n\r\n## Other\r\nKeep this too.\r\n'
        original = cls.prefix + stage.SECTION.encode() + b'\r\nOld' + cls.suffix
        cls.before = {AGENTS: original, SKILL: b'old skill\n'}
        cls.after = stage.candidate(cls.before)
        cls.skill = cls.after[SKILL].decode()
        cls.tools = asyncio.run(stage.schemas())
        cls.bundle = cls.root / 'saved'
        home = cls.root / 'source'
        stage.snapshot(home, cls.before)
        cls.key = stage.prepare(home, cls.bundle, cls.tools)
        cls.saved = json.loads((cls.bundle / 'manifest.json').read_bytes())

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        stage.snapshot(self.home, self.before)

    def test_examples_from_saved_schemas(self):
        schemas = self.saved['schemas']
        self.assertEqual(schemas, stage.validate(self.skill, self.tools))
        for name, keys in stage.signatures(self.skill):
            with self.subTest(tool=name, keys=keys):
                args = {k: EXAMPLE[k] for k in keys}
                Draft202012Validator(schemas[name]).validate(args)
                if name == 'get_check_diagnostics':
                    self.assertEqual(len({'workflow_id', 'task_id'} & args.keys()), 1)
                    self.assertNotIn('ollama_model', args)
        invalid = dict(EXAMPLE['items'][0], requires_investigation=True)
        with self.assertRaises(ValidationError):
            Draft202012Validator(schemas['run_series']).validate({
                'repo': 'demo', 'request_id': 'bad', 'items': [invalid],
                'limits': EXAMPLE['limits'],
            })

    def test_choices_and_authority(self):
        rows = [line.split('|') for line in self.skill.splitlines()
                if line.startswith('| ')][1:]
        actions = {r[1].strip(): stage.signatures(r[2]) for r in rows}
        self.assertEqual(len(rows), len(EXAMPLES))
        for request, situation, expected in EXAMPLES:
            with self.subTest(request=request):
                self.assertEqual([name for name, _ in actions[situation]], expected)
        for rule in ('Keep architecture,', 'Never transmit secrets,',
                     'Require provider authorization', 'A recommendation'):
            statement = next(s for s in self.skill.replace('\n', ' ').split('. ')
                             if s.strip().startswith(rule))
            self.assertIn(statement.strip(), self.after[AGENTS].decode())

    def test_missing_tool_or_schema_change(self):
        for text in ('`tool_gone()`', '`run_workflow(repo)`',
                     '`get_context_usage(unknown)`'):
            with self.assertRaises(ValueError):
                stage.validate(self.skill + text, self.tools)

    def test_install_repeat_restore(self):
        stage.apply_bundle(self.home, self.bundle, self.key)
        stage.change(self.home, self.before, self.after)
        current = stage.read_pair(self.home)
        self.assertEqual(current, self.after)
        self.assertTrue(current[AGENTS].startswith(self.prefix))
        self.assertTrue(current[AGENTS].endswith(self.suffix))
        self.assertEqual(stage.candidate(current), current)
        stage.apply_bundle(self.home, self.bundle, self.key, restore=True)
        self.assertEqual(stage.read_pair(self.home), self.before)

    def test_conflict_and_invalid_backup(self):
        for data in (b'# no heading', self.before[AGENTS] * 2):
            with self.assertRaises(ValueError):
                stage.replace_section(data, stage.SECTION)
        with self.assertRaises(ValueError):
            stage.apply_bundle(self.home, self.bundle, 'bad')
        (self.home / SKILL).write_bytes(b'changed')
        with self.assertRaises(ValueError):
            stage.change(self.home, self.before, self.after)
        self.assertEqual((self.home / AGENTS).read_bytes(), self.before[AGENTS])
        self.assertEqual((self.home / SKILL).read_bytes(), b'changed')

    def test_server_change_requires_new_rehearsal_but_allows_restore(self):
        (self.home / 'orchestrator_mcp.py').write_bytes(b'changed')
        with patch.object(stage, 'ROOT', self.home):
            with self.assertRaisesRegex(ValueError, 'Server changed'):
                stage.apply_bundle(self.home, self.bundle, self.key)
            self.assertEqual(stage.read_pair(self.home), self.before)
            stage.change(self.home, self.before, self.after)
            stage.apply_bundle(self.home, self.bundle, self.key, restore=True)
            self.assertEqual(stage.read_pair(self.home), self.before)

    def test_partial_install_rolls_back(self):
        replace = stage.replace_one

        def write(path, before, after):
            if path.name == 'SKILL.md':
                raise PermissionError()
            replace(path, before, after)

        with patch.object(stage, 'replace_one', write), self.assertRaises(PermissionError):
            stage.change(self.home, self.before, self.after)
        self.assertEqual(stage.read_pair(self.home), self.before)


class PermissionTest(unittest.IsolatedAsyncioTestCase):
    async def test_declined_route_and_unapproved_series(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / 'config.json'
            config.write_text(json.dumps({
                'allow_cloud': False,
                'repositories': {'demo': {'path': str(root), 'worker_files': ['a.py'],
                                           'checks': {'unit': ['unused']}}},
            }), encoding='utf-8')
            server = create_server(config, root / 'jobs')
            with (patch('orchestrator_series.launch') as launch,
                  patch('orchestrator_mcp.start_worker') as worker,
                  patch('orchestrator_sessions.Reviewer.run') as review,
                  patch('http.client.HTTPConnection.request') as network):
                async with Client(server) as client:
                    result = await client.call_tool('route_task', {
                        **ROUTE, 'repo': 'demo', 'files': ['a.py'], 'checks': ['unit'],
                    })
                    self.assertFalse(result.data['delegate'])
                    self.assertFalse(result.data['forecast']['auto_select'])
                    for worker_ok, calls in [(False, 0), (True, 1)]:
                        response = await client.call_tool('run_series', {
                            'repo': 'demo', 'request_id': 'blocked', 'items': ITEMS,
                            'authorized': worker_ok, 'review_authorized': False,
                            'limits': {**EXAMPLE['limits'], 'max_cli_calls': calls},
                        }, raise_on_error=False)
                        self.assertTrue(response.is_error)
                        self.assertIn('consent', response.content[0].text)
                for boundary in (launch, worker, review, network):
                    boundary.assert_not_called()
