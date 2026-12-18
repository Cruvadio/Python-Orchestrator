"""Persistent scheduling and isolated bases for reviewed task graphs."""

from pathlib import Path
from subprocess import SubprocessError
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from orchestrator import git, locked_config, read_object, run_environment
from orchestrator_review import archive


ACTIVE = {'queued', 'running'}
FAILED = {'failed', 'rejected', 'cancelled', 'local', 'blocked'}


def integrate(repo, original, nodes, directory):
    """Replay approved patches in order without changing a branch or index."""
    if not nodes:
        return original
    with TemporaryDirectory(dir=directory) as tmp:
        env = dict(run_environment(), GIT_INDEX_FILE=str(Path(tmp) / 'index'))
        env.update(GIT_AUTHOR_DATE='2000-01-01T00:00:00Z',
                   GIT_COMMITTER_DATE='2000-01-01T00:00:00Z')
        git(repo, 'read-tree', original, env=env)
        patch = Path(tmp) / 'approved.patch'
        for node in nodes:
            path = Path(node['report_path'])
            report = read_object(path)
            if report['patch_sha256'] != node['digest']:
                raise ValueError('Approved predecessor patch changed')
            patch.write_bytes(archive(path.parent, report))
            git(repo, 'apply', '--cached', '--whitespace=nowarn',
                str(patch), env=env)
        tree = git(repo, 'write-tree', env=env).decode().strip()
        return git(
            repo, '-c', 'user.name=Task Orchestrator',
            '-c', 'user.email=orchestrator@localhost', 'commit-tree',
            tree, '-p', original, '-m', 'Reviewed task graph inputs',
            env=env,
        ).decode().strip()


class Graphs:
    def __init__(self, directory, write):
        self.directory = directory
        self.write = write

    def path(self, graph_id):
        if UUID(graph_id).hex != graph_id:
            raise ValueError('Invalid graph ID')
        return self.directory / graph_id / 'graph.json'

    def create(self, plan, options, parallel):
        graph_id = uuid4().hex
        path = self.path(graph_id)
        path.parent.mkdir(parents=True)
        for group in plan['groups']:
            group.pop('submission', None)
            if group['state'] != 'local':
                group.update(state='waiting', reason=None)
        self.write(path, dict(plan, graph_id=graph_id, options=options,
                              parallel=parallel, cancelled=False))
        return graph_id

    @staticmethod
    def refresh(graph, status):
        for node in graph['groups']:
            if node['state'] not in ACTIVE:
                continue
            try:
                current = status(node['task_id'])
            except (ValueError, OSError):
                # Submission may have been interrupted. Keep its assigned
                # ID and never automatically issue another paid request.
                node.update(state='failed', reason='Submission interrupted')
                continue
            state = current['state']
            if state == 'finished':
                state = current['outcome']
                if state == 'ready_for_review':
                    node['report_path'] = current['report_path']
                elif state != 'cancelled':
                    node['reason'] = state
                    state = 'failed'
            node['state'] = state

    def tick(self, graph_id, status, launch, action=None):
        path = self.path(graph_id)
        if not path.is_file():
            raise ValueError('Unknown graph')
        with locked_config(path):
            graph = read_object(path)
            self.refresh(graph, status)
            if action:
                action(graph)
            self.write(path, graph)
            if graph['cancelled']:
                return graph
            nodes = {node['id']: node for node in graph['groups']}
            slots = graph['parallel'] - sum(
                node['state'] in ACTIVE for node in nodes.values()
            )
            for node in nodes.values():
                if node['state'] != 'waiting':
                    continue
                parents = [nodes.get(key) for key in node['depends_on']]
                if any(p is None or p['state'] in FAILED for p in parents):
                    node.update(state='blocked', reason='Prerequisite stopped')
                    continue
                if slots <= 0 or any(
                    p['state'] != 'accepted' for p in parents
                ):
                    continue
                node.update(state='queued', task_id=uuid4().hex)
                self.write(path, graph)
                try:
                    node['state'] = launch(graph, node)['state']
                except (ValueError, OSError, SubprocessError) as exc:
                    node.update(state='failed', reason=str(exc))
                if node['state'] in ACTIVE:
                    slots -= 1
                self.write(path, graph)
            self.write(path, graph)
            return graph
