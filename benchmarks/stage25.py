"""Stage 25 offline MCP integration check using archived orders reviews."""

import asyncio
import json
import shutil
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastmcp import Client

from benchmarks.stage14 import ROOT
from orchestrator import read_object
from orchestrator_mcp import create_server
from orchestrator_sessions import save

from unittest.mock import patch


async def replay(root):
    series = ROOT / 'fast24' / 'sessions24'
    config = root / 'config.json'
    settings = read_object(series / 'config.json')
    settings['runs_dir'] = str(series / 'runs')
    save(config, settings)
    registry = Path('.orchestrator/regressions')
    shutil.copytree(series / registry, root / registry)
    jobs = root / 'jobs'
    patches = {}
    archived = []
    for number in range(1, 4):
        verdict = read_object(series / str(number) / 'focused.json')
        key = verdict['graph_id']
        patches[key] = verdict['patch_sha256']
        directory = Path('jobs-graphs') / key
        (root / directory).mkdir(parents=True)
        for name in ('graph.json', 'summary.json'):
            shutil.copy(series / directory / name, root / directory)
        graph = read_object(root / directory / 'graph.json')
        archived.append((graph, verdict))
        for node in graph['groups']:
            task = node['task_id']
            (jobs / task).mkdir(parents=True)
            for name in ('task.json', 'status.json'):
                shutil.copy(series / 'jobs' / task / name, jobs / task)

    usage = Counter()
    calls = []

    def transport(folder, stage, prompt, schema, model, *, session, **kwargs):
        graph, verdict = archived[len(calls)]
        packets = json.loads(prompt.split('\n', 1)[1])
        assert set(packets) == set(schema) == set(verdict['disputed'])
        for node in graph['groups']:
            if node['id'] in packets:
                path = Path(node['report_path']).with_name('changes.patch')
                assert packets[node['id']]['diff'] == path.read_bytes().decode()
        thread = session or str(uuid4())
        save(folder / 'review-thread.json', {'id': thread, 'model': model})
        calls.append(thread)
        usage.update(verdict['review']['usage'])
        return verdict['review']['answer'], dict(usage), 0

    with patch('orchestrator_sessions.codex', transport):
        await check_batch(config, jobs, patches, calls)


async def check_batch(config, jobs, patches, calls):
    async with Client(create_server(config, jobs)) as client:
        async def submit(**options):
            result = await client.call_tool(
                'review_task_graphs', {'patches': patches, **options}
            )
            return result.data

        preview = await submit()
        assert not calls and not preview['results']
        assert len(preview['batches']) == 1 and preview['max_cli_calls'] == 3
        bad = {**patches, next(reversed(patches)): '0' * 64}
        error = await client.call_tool(
            'review_task_graphs', {'patches': bad, 'authorized': True},
            raise_on_error=False,
        )
        assert error.is_error and not calls
        result = await submit(authorized=True)
        assert result['usage']['cli_calls'] == 3
        assert result['usage']['resumed'] == 2
        assert result['usage']['cached_input_tokens'] == 39917
        assert len(calls) == 3 and len(set(calls)) == 1
        assert list(result['results']) == list(patches)
        for key, row in result['results'].items():
            assert row['status'] == 'accepted' and row['patch_sha256'] == patches[key]
            assert set(row['checks'].values()) == {'passed'}
        again = await submit(authorized=True)
        assert again['usage']['cli_calls'] == 0
        assert len(calls) == 3
        assert all(r['status'] == 'accepted' for r in again['results'].values())
        print('3 verified graphs, 1 session, 0 extra turns on replay')


if __name__ == '__main__':
    with TemporaryDirectory() as tmp:
        asyncio.run(replay(Path(tmp).resolve()))
