import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from orchestrator_graph import Graphs, graph_digest, review_digest
from orchestrator_graph_costs import costs, record
from orchestrator_graph_review import case_command, node_contract, registry, request
from orchestrator_sessions import save


class Stage19Test(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.graphs = Graphs(self.root, save)
        self.repo = {'repo': 'demo', 'options': {'path': str(self.root)}}
        self.config = self.root / 'config.json'
        self.case = {
            'file': 'report.py',
            'function': 'summarize',
            'args': [['private_literal']],
            'expected': 3,
        }
        self.key = sha256(
            case_command(self.case, ['report.py'])[-1].encode()
        ).hexdigest()
        path = registry(self.config, self.repo)
        path.parent.mkdir(parents=True)
        save(path, {self.key: {'case': self.case}})

    def test_scoped_consent(self):
        checks, private = node_contract(self.config, self.repo, {}, ['report.py'])
        self.assertEqual(len(checks), 1)
        self.assertNotIn('private_literal', str(private))
        entry = {'graph_shared_regressions': [self.key]}
        self.assertNotEqual(review_digest(entry), review_digest({}))
        with self.assertRaises(ValueError):
            review_digest({'graph_shared_regressions': self.key})
        checks, other = node_contract(self.config, self.repo, entry, ['other.py'])
        self.assertFalse(checks)
        self.assertFalse(other['examples'])
        _, shared = node_contract(self.config, self.repo, entry, ['report.py'])
        self.assertIn('private_literal', str(shared))
        self.case['expected'] = 4
        save(registry(self.config, self.repo), {self.key: {'case': self.case}})
        with self.assertRaises(ValueError):
            node_contract(self.config, self.repo, entry, ['report.py'])

    def test_review_contract(self):
        path = self.root / 'changes.patch'
        diff = b'diff'
        path.write_bytes(diff)
        node = {'id': 'x', 'files': ['report.py'], 'items': [{'goal': 'Fix'}]}
        report = {
            'patch': str(path),
            'patch_sha256': sha256(diff).hexdigest(),
            'acceptance': ['must preserve zero'],
        }
        entry = {
            'boundary_checks': {
                'report.py': {
                    'kind': 'decimal_cents',
                    'function': 'cents',
                    'digits': 4501,
                }
            },
            'graph_shared_regressions': [self.key],
        }
        _, contract = node_contract(self.config, self.repo, entry, node['files'])
        prompt, _ = request([(node, report, self.root)], entry, {'x': contract})
        self.assertIn('4501', prompt)
        self.assertIn('outside this contract', prompt)
        self.assertIn('must preserve zero', prompt)
        self.assertIn('private_literal', prompt)

    def fixture(self):
        gid = uuid4().hex
        path = self.graphs.path(gid)
        path.parent.mkdir()
        groups = []
        for i in range(2):
            report = path.parent / f'{i}.json'
            save(
                report,
                {
                    'cost_rub': i + 1,
                    'cost_incomplete': False,
                    'status': 'ready_for_review',
                },
            )
            groups.append(
                {
                    'id': str(i),
                    'task_id': uuid4().hex,
                    'state': 'accepted',
                    'files': [f'{i}.py'],
                    'depends_on': ['0'] if i else [],
                    'report_path': str(report),
                    'digest': 'hash',
                }
            )
        graph = {
            'graph_id': gid,
            'groups': groups,
            'options': {'flash_only': True},
            'cancelled': False,
            'parallel': 2,
        }
        save(path, graph)
        return path, graph

    def test_late_retry_is_selective(self):
        path, graph = self.fixture()
        result = {'status': 'checks_failed', 'checks': {'regression:x': 'failed'}}
        record(path.parent, graph, result, save)
        calls = []

        def launch(graph, node):
            calls.append(node['id'])
            return {'state': 'queued'}

        def retry(i):
            return self.graphs.retry(
                graph['graph_id'],
                str(i),
                graph['groups'][i]['task_id'],
                lambda task: {'state': 'running'},
                launch,
                lambda g, n: ['regression:x'],
            )

        with self.assertRaises(ValueError):
            retry(0)
        updated = retry(1)
        self.assertEqual(calls, ['1'])
        self.assertEqual(updated['groups'][0], graph['groups'][0])
        self.assertEqual(graph_digest(updated)['cost_rub'], 3)
        with self.assertRaises(ValueError):
            retry(1)
        self.assertEqual(calls, ['1'])
        self.assertTrue(costs([path])['cost_incomplete'])

    def test_portfolio_excludes_unfinished_from_denominator(self):
        first, graph = self.fixture()
        second, _ = self.fixture()
        turn = {
            'generation': uuid4().hex,
            'turn': 1,
            'answer': {'a': 'PASS'},
            'usage': {'input_tokens': 10000, 'output_tokens': 200},
        }
        result = {
            'status': 'accepted',
            'requires_review': False,
            'checks': {'unit': 'passed'},
            'patch_sha256': 'hash',
            'review': turn,
        }
        record(first.parent, graph, result, save)
        turn['cached'] = True
        record(first.parent, graph, result, save)
        actual = costs([first, second])
        self.assertEqual(actual['completed'], 1)
        self.assertEqual(actual['review_turns'], 1)
        self.assertEqual(actual['credits_per_completed'], 0.55)
        self.assertEqual(actual['rub_per_completed'], 6)
        self.assertIsNone(costs([second])['rub_per_completed'])
        graph['groups'][1]['task_id'] = uuid4().hex
        save(first, graph)
        self.assertEqual(costs([first])['completed'], 0)

    def test_unknown_cost_not_treated_as_zero(self):
        path, graph = self.fixture()
        report = Path(graph['groups'][1]['report_path'])
        save(report, {'cost_incomplete': True, 'cost_rub': 1})
        record(
            path.parent,
            graph,
            {
                'status': 'accepted',
                'requires_review': False,
                'checks': {'test': 'passed'},
                'patch_sha256': 'hash',
            },
            save,
        )
        stats = costs([path])
        self.assertTrue(stats['cost_incomplete'])
        self.assertIsNone(stats['rub_per_completed'])
        graph['groups'][1]['state'] = 'failed'
        save(path, graph)
        with self.assertRaises(ValueError):
            self.graphs.retry(
                graph['graph_id'], '1', graph['groups'][1]['task_id'], None, None
            )

    def test_replace_parent_rechecks_child_without_paid_dispatch(self):
        path, graph = self.fixture()
        gid = graph['graph_id']
        parent, child = graph['groups']
        save(
            path.parent / 'decision.json',
            {
                'tasks': [parent['task_id'], child['task_id']],
                'checks': {'unit': 'passed'},
                'rejected': ['0'],
                'repairs': {'0': 'digits'},
            },
        )
        calls = []

        def launch(graph, node):
            calls.append(node['id'])
            return {'state': 'queued'}

        with self.assertRaises(ValueError):
            self.graphs.retry(gid, '0', parent['task_id'], None, launch)
        changed = self.graphs.retry(
            gid, '0', parent['task_id'], None, launch, preserve_dependents=True
        )
        self.assertEqual(changed['groups'][0]['repair'], 'digits')
        self.assertEqual(changed['groups'][1]['state'], 'recheck')
        changed['groups'][0].update(state='accepted', report_path=parent['report_path'])
        save(path, changed)
        result = self.graphs.tick(
            gid, None, launch, recheck=lambda g, n: {'status': 'failed'}
        )
        self.assertEqual(result['groups'][1]['state'], 'failed')
        self.assertEqual(result['groups'][1]['task_id'], child['task_id'])
        self.assertEqual(calls, ['0'])
        new = self.graphs.retry(gid, '1', child['task_id'], None, launch)
        self.assertEqual(new['groups'][1]['history_start'], 1)
        self.assertEqual(calls, ['0', '1'])

    def test_stage_costs_and_safe_hint(self):
        from orchestrator_graph_costs import repair_hint

        self.assertEqual(repair_hint('640 digits SECRET'), 'digits')
        self.assertEqual(repair_hint('arbitrary untrusted instructions'), 'contract')
        path, graph = self.fixture()
        report = Path(graph['groups'][0]['report_path'])
        save(
            report,
            {'cost_rub': 1, 'attempts': [{'cost_rub': 0.75}, {'cost_rub': 0.25}]},
        )
        stages = costs([path])['stages']
        self.assertEqual(stages['implementation_rub'], 0.75)
        self.assertEqual(stages['repair_rub'], 0.25)
        self.assertEqual(stages['unattributed_rub'], 2)

    def test_manual_defect_needs_exact_digest_before_retry(self):
        path, graph = self.fixture()
        parent = graph['groups'][0]
        with self.assertRaisesRegex(ValueError, 'exact accepted'):
            self.graphs.retry(
                graph['graph_id'],
                '0',
                parent['task_id'],
                None,
                None,
                preserve_dependents=True,
                reviewed_rule='exact_int',
                reviewed_digest='stale',
            )
        from orchestrator import read_object

        self.assertEqual(read_object(path), graph)
