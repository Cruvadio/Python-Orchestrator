from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from fastmcp import Client

from benchmarks.stage27 import CANCELLED
from orchestrator import read_object
from orchestrator_cases import digest
from orchestrator_graph import Graphs, review_digest
from orchestrator_graph_costs import record
from orchestrator_mcp import create_server
from orchestrator_graph_review import (
    check_review_probes, confirmed_repair, registry,
)
from orchestrator_sessions import save

import unittest
from unittest.mock import patch


class AuthorizationTest(unittest.IsolatedAsyncioTestCase):
    async def test_auto_repair_requires_authorization(self):
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / 'config.json'
            save(config, {'repositories': {'test': {'path': tmp}}})
            async with Client(create_server(config, Path(tmp) / 'jobs')) as client:
                result = await client.call_tool(
                    'review_task_graphs', {'patches': {}, 'auto_repair': True},
                    raise_on_error=False,
                )
                self.assertTrue(result.is_error)
                self.assertIn('authorization', result.content[0].text)


class ConfirmedRepairTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / 'config.json'
        self.entry = {
            'graph_auto_files': ['report.py'],
            'graph_verified_cases': [digest(CANCELLED)],
            'graph_review_probes': [CANCELLED],
        }
        self.graphs = Graphs(self.root / 'graphs', save)
        self.key = self.graphs.create({
            'repo': 'orders',
            'groups': [{'id': 'report', 'task_type': 'small_fix',
                        'state': 'ready', 'files': ['report.py'], 'depends_on': []}],
        }, {'risk': 'low', 'path': str(self.root), 'flash_only': True}, 1)
        self.path = self.graphs.path(self.key)
        self.folder = self.path.parent
        self.graph = read_object(self.path)
        self.node = self.graph['groups'][0]
        self.node.update(state='accepted', task_id='old',
                         report_path=str(self.folder / 'report.json'))
        save(self.folder / 'report.json', {'cost_rub': 1})
        save(self.path, self.graph)
        self.sha = 'a' * 64
        self.result = {
            'graph_id': self.key, 'patch_sha256': self.sha, 'status': 'accepted',
            'checks': {'unit': 'passed'}, 'requires_review': False,
        }
        self.probe = patch('orchestrator_graph_review.reproduce', return_value='mismatch')
        self.reproduce = self.probe.start()
        self.addCleanup(self.probe.stop)

    def verify(self):
        def simulate(config, graph, folder, probe):
            (folder / 'out').write_bytes(b'REGRESSION_MISMATCH')
            return [{'status': 'failed', 'exit_code': 42, 'log': 'out'}]

        with patch('orchestrator_graph_review.final_checks', simulate):
            check_review_probes(self.config, self.graph, self.folder, self.entry, self.result)
        record(self.folder, self.graph, self.result, save)
        save(self.folder / 'review.json', self.result)

    def plan(self):
        return confirmed_repair(self.config, self.graph, self.folder, self.sha,
                                self.entry, self.result)

    def test_only_confirmed_reproduced_and_allowed(self):
        self.verify()
        self.assertEqual(self.plan()['rule'], 'cancelled')
        self.assertTrue(registry(self.config, self.graph).exists())
        self.reproduce.return_value = 'match'
        self.assertIsNone(self.plan())
        self.reproduce.return_value = 'mismatch'
        self.node['task_id'] = 'another'
        self.assertIsNone(self.plan())
        self.node['task_id'] = 'old'
        self.entry['graph_auto_files'] = []
        self.assertIsNone(self.plan())
        self.result['patch_sha256'] = 'b' * 64
        with self.assertRaises(ValueError):
            self.plan()

    def test_untrusted_or_ambiguous_never_retried(self):
        self.verify()
        item = self.result['counterexamples']['report']
        self.result['counterexamples']['other'] = deepcopy(item)
        self.assertIsNone(self.plan())
        del self.result['counterexamples']['other']
        item['status'] = 'needs_confirmation'
        self.assertIsNone(self.plan())
        item['status'] = 'confirmed'
        self.entry['graph_verified_cases'] = []
        self.assertIsNone(self.plan())
        with self.assertRaises(ValueError):
            review_digest(self.entry)

    def test_probe_unavailable_does_not_accept(self):
        self.reproduce.return_value = 'unverified'
        self.verify()
        self.assertEqual(self.result['status'], 'needs_review')
        self.assertIsNone(self.plan())

    def test_repair_reservation_survives_restart(self):
        self.verify()
        plan = self.plan()
        calls = []

        def launch(graph, node):
            calls.append(node['id'])
            return {'state': 'queued'}

        def submit():
            return self.graphs.retry(self.key, 'report', 'old', None, launch,
                                     confirmed=plan, preserve_dependents=True)

        updated = submit()['groups'][0]
        self.assertEqual(updated['previous'][0]['task_id'], 'old')
        marker = read_object(self.folder / 'automatic-repair.json')
        self.assertEqual(marker['review'], self.result)
        self.graphs = Graphs(self.root / 'graphs', save)
        save(self.path, self.graph)
        with self.assertRaises(ValueError):
            submit()
        self.assertEqual(calls, ['report'])
