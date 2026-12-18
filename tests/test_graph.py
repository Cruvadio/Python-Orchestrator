from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from orchestrator_graph import Graphs
from orchestrator_mcp import write_json


class GraphTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.graphs = Graphs(self.root, write_json)
        self.statuses = {}
        self.launches = []

    def launch(self, graph, node):
        task_id = node['task_id']
        self.launches.append(node['id'])
        self.statuses[task_id] = {'state': 'running'}
        return {'state': 'queued'}

    def create(self, parallel=2):
        groups = [dict(id=node, depends_on=deps, state='ready')
                  for node, deps in [('a', []), ('b', []), ('c', ['a', 'b'])]]
        return self.graphs.create({'groups': groups}, {}, parallel)

    def tick(self, graph_id, action=None):
        graph = self.graphs.tick(
            graph_id, self.statuses.__getitem__, self.launch, action,
        )
        return graph['groups']

    def finished(self, group):
        self.statuses[group['task_id']] = dict(
            state='finished', outcome='ready_for_review', report_path='report',
        )

    def test_graph_join_waits_for_both_reviews(self):
        graph_id = self.create()
        a, b, c = self.tick(graph_id)
        self.assertEqual(self.launches, ['a', 'b'])
        self.assertEqual(c['state'], 'waiting')
        self.finished(a)
        self.finished(b)
        self.graphs = Graphs(self.root, write_json)
        self.tick(graph_id, lambda graph:
                  graph['groups'][0].update(state='accepted'))
        self.assertEqual(self.launches, ['a', 'b'])
        self.tick(graph_id, lambda graph:
                  graph['groups'][1].update(state='accepted'))
        self.tick(graph_id)
        self.assertEqual(self.launches, ['a', 'b', 'c'])

    def test_rejection_blocks_only_dependents(self):
        graph_id = self.create(parallel=1)
        a, b, _ = self.tick(graph_id)
        self.assertEqual(b['state'], 'waiting')
        self.finished(a)
        _, b, c = self.tick(graph_id, lambda graph:
                            graph['groups'][0].update(state='rejected'))
        self.assertEqual(b['state'], 'queued')
        self.assertEqual(c['state'], 'blocked')
        self.assertEqual(self.launches, ['a', 'b'])

    def test_cancel_stops_dispatch(self):
        graph_id = self.create(parallel=1)
        a, _, _ = self.tick(graph_id)
        self.finished(a)
        self.tick(graph_id, lambda graph: graph.update(cancelled=True))
        self.tick(graph_id)
        self.assertEqual(self.launches, ['a'])

    def test_cancel_while_child_active_survives_reload(self):
        graph_id = self.create(parallel=1)
        a, b, c = self.tick(graph_id)
        self.assertEqual(self.launches, ['a'])
        self.assertEqual(
            [(group['id'], group['state']) for group in (a, b, c)],
            [('a', 'queued'), ('b', 'waiting'), ('c', 'waiting')],
        )

        def cancel_active(graph):
            graph['cancelled'] = True
            graph['groups'][0]['state'] = 'cancelled'

        self.tick(graph_id, cancel_active)
        self.graphs = Graphs(self.root, write_json)
        graph = self.graphs.tick(
            graph_id, self.statuses.__getitem__, self.launch, None,
        )
        self.assertIs(graph['cancelled'], True)
        self.assertEqual(len(graph['groups']), 3)
        self.assertEqual(
            [group['id'] for group in graph['groups']],
            ['a', 'b', 'c'],
        )
        self.assertEqual(graph['groups'][0]['state'], 'cancelled')
        self.assertEqual(self.launches, ['a'])
        self.assertNotIn(
            'queued', [group['state'] for group in graph['groups']],
        )

    def test_transitive_rejection_blocks_descendants(self):
        groups = [dict(id=node, depends_on=deps, state='ready')
                  for node, deps in [
                      ('a', []), ('b', ['a']), ('c', ['b']), ('d', []),
                  ]]
        graph_id = self.graphs.create({'groups': groups}, {}, 1)
        a, b, c, d = self.tick(graph_id)
        self.assertEqual(
            [(group['id'], group['state']) for group in (a, b, c, d)],
            [('a', 'queued'), ('b', 'waiting'), ('c', 'waiting'),
             ('d', 'waiting')],
        )
        self.assertEqual(self.launches, ['a'])
        self.finished(a)
        a, b, c, d = self.tick(
            graph_id,
            lambda graph: graph['groups'][0].update(state='rejected'),
        )
        self.assertEqual(
            [(group['id'], group['state']) for group in (a, b, c, d)],
            [('a', 'rejected'), ('b', 'blocked'), ('c', 'blocked'),
             ('d', 'queued')],
        )
        self.assertEqual(self.launches, ['a', 'd'])
        a, b, c, d = self.tick(graph_id)
        self.assertEqual(
            [(group['id'], group['state']) for group in (a, b, c)],
            [('a', 'rejected'), ('b', 'blocked'), ('c', 'blocked')],
        )
        self.assertEqual(self.launches, ['a', 'd'])
