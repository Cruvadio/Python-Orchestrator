"""Offline graph replay: real Docker, archived changes in place of paid workers."""

import asyncio
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from fastmcp import Client

from benchmarks.stage14 import FILES, GOAL, ROOT, fixture, verify_fixture
from benchmarks.stage18 import install_policy
from orchestrator import git, read_object, run_environment
from orchestrator_graph_review import request
from orchestrator_mcp import create_server, run_job
from orchestrator_sessions import save


def archived(series, number, name):
    folder = ROOT / series / str(number)
    data = (folder / 'changes.patch').read_bytes()
    if sha256(data).hexdigest() != read_object(folder / 'summary.json')['patch_sha256']:
        raise ValueError('Modified archived patch')
    prefix = f'a/{name} b/{name}\n'.encode()
    (part,) = [x for x in data.split(b'diff --git ') if x.startswith(prefix)]
    return b'diff --git ' + part


async def replay(root, exhaust):
    repo = root / 'repo'
    fixture(repo)
    config = root / 'config.json'
    settings = read_object(ROOT / 'focused18' / 'config.json')
    entry = settings['repositories']['orders']
    entry['path'] = str(repo)
    install_policy(config, entry)
    entry['graph_shared_regressions'] = [
        read_object(ROOT / 'learning17' / 'stage18.json')['receipt']['id']
    ]
    entry['graph_review_checks'].update(
        {
            'amounts.py': [
                'python',
                '-c',
                "from amounts import cents; assert cents('-1,005') == -101",
            ],
            'report.py': [
                'python',
                '-c',
                'from report import summarize; assert summarize([])=={}',
            ],
        }
    )
    save(config, settings)
    calls = []

    def launch(command, **kwargs):
        folder = Path(command[-1])
        run_job(folder, config)
        state = read_object(folder / 'status.json')
        if state['state'] != 'finished':
            raise ValueError(state)
        return Mock(returncode=0, poll=lambda: 0)

    def worker(self, tree, files, prompt, model, key, policy, folder, events, *args):
        (name,) = files
        calls.append(name)
        if ('"cancelled": "no"' in prompt) != (name == 'report.py'):
            raise ValueError('Unscoped regression or missing example')
        if name == 'amounts.py' and '4501' not in prompt:
            raise ValueError('Missing limit')
        retry = events.name == 'worker-2.jsonl'
        if retry and 'A regression returned' not in prompt:
            raise ValueError('Missing targeted feedback')
        if name == 'report.py' and calls.count(name) > (2 if exhaust else 1):
            data = archived('learning17', 1, name)
        else:
            data = archived('focused18', 3, name)
        (tree / name).write_bytes(FILES[name].encode())
        git(tree, 'apply', '-', data=data, env=run_environment())
        events.write_text('{"type":"text","text":"archive replay"}\n')
        return 'passed', 0

    jobs = root / 'jobs'
    with (
        patch('orchestrator_mcp.start_worker', launch),
        patch('orchestrator.model_environment', return_value={}),
        patch('orchestrator.DockerIsolation.run_worker', worker),
        patch(
            'orchestrator_sessions.codex', side_effect=AssertionError('No paid review')
        ),
    ):
        async with Client(create_server(config, jobs)) as client:

            async def call(tool, **kw):
                return (await client.call_tool(tool, kw)).data

            result = await call(
                'execute_task_graph',
                repo='orders',
                goal=GOAL,
                files=list(FILES),
                checks=['orders'],
                risk='low',
                requires_investigation=False,
                authorized=True,
                auto_accept=True,
                wait_seconds=60,
            )
            gid = result['graph_id']
            group = result['nodes'][-1]
            if group['attempts'] != 2:
                raise ValueError(result)
            if exhaust:
                if result['status'] != 'incomplete':
                    raise ValueError(result)
                before = await call('get_graph_costs', graph_ids=[gid])
                if before['completed'] or before['rub_per_completed'] is not None:
                    raise ValueError(before)
                await call(
                    'retry_graph_node',
                    graph_id=gid,
                    node_id=group['id'],
                    task_id=group['task_id'],
                    authorized=True,
                )
                result = await call(
                    'resume_task_graph', graph_id=gid, auto_accept=True, wait_seconds=60
                )
            expected = 'accepted' if exhaust else 'ready_for_review'
            if result['status'] != expected or set(result['checks'].values()) != {
                'passed'
            }:
                raise ValueError(result)
            if calls != list(FILES) + ['report.py'] * (2 if exhaust else 1):
                raise ValueError(calls)
            graph = read_object(root / 'jobs-graphs' / gid / 'graph.json')
            rows = []
            for n in graph['groups']:
                path = Path(n['report_path'])
                rows.append((n, read_object(path), path.parent))
            prompt, _ = request(rows, entry)
            if '4501' not in prompt:
                raise ValueError('Review lost limit')
            billing = await call('get_graph_costs', graph_ids=[gid])
            if billing['completed'] != int(exhaust) or billing[
                'worker_runs'
            ] != 3 + int(exhaust):
                raise ValueError(billing)
            verify_fixture(repo)
            return {
                'calls': calls,
                'status': expected,
                'checks': result['checks'],
                'billing': billing,
            }


async def main():
    results = []
    for exhaust in (False, True):
        with TemporaryDirectory() as temp:
            result = await replay(Path(temp).resolve(), exhaust)
            results.append(result)
            print(result, flush=True)
    save(ROOT / 'stage19.json', {'offline': True, 'scenarios': results})


if __name__ == '__main__':
    asyncio.run(main())
