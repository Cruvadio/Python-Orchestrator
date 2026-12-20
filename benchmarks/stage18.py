"""Replay stage 17 in an isolated MCP history with no model requests."""

import asyncio
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from fastmcp import Client

from benchmarks.stage17 import SERIES
from orchestrator import read_object
from orchestrator_graph import review_digest
from orchestrator_graph_review import request
from orchestrator_mcp import create_server
from orchestrator_sessions import save


async def replay(root):
    settings = read_object(SERIES / 'config.json')
    settings['runs_dir'] = str(SERIES / 'runs')
    # Bind a new local review policy to disposable graph copies only.
    # Keep original job reports, node states and patch digests unchanged.
    entry = settings['repositories']['orders']
    entry['graph_review_checks'] = {
        'duplicates.py': [
            'python',
            '-c',
            (
                'from duplicates import latest\n'
                'a = dict(id=" x",rev=1)\nb = dict(id="x ",rev=1)\n'
                'r = latest(iter([a,b]))\nassert len(r)==1 and r[0] is b'
            ),
        ],
    }
    config = root / 'config.json'
    save(config, settings)
    jobs = root / 'jobs'
    graphs = []
    for number in (1, 2, 3):
        summary = read_object(SERIES / str(number) / 'summary.json')
        args = {k: summary[k] for k in ('graph_id', 'patch_sha256')}
        graphs.append(args)
        graph_id = args['graph_id']
        folder = root / 'jobs-graphs' / graph_id
        folder.mkdir(parents=True)
        original = read_object(SERIES / 'jobs-graphs' / graph_id / 'graph.json')
        original['options']['review_digest'] = review_digest(entry)
        save(folder / 'graph.json', original)
        for node in summary['nodes']:
            task = node['task_id']
            (jobs / task).mkdir(parents=True)
            for name in ('task.json', 'status.json'):
                shutil.copy(SERIES / 'jobs' / task / name, jobs / task)
    case = {
        'file': 'report.py',
        'function': 'summarize',
        'args': [
            [{'id': 'x', 'rev': 1, 'amount': '1', 'currency': 'usd', 'cancelled': 'no'}]
        ],
        'expected': {'USD': 100},
    }
    async with Client(create_server(config, jobs)) as client:
        receipt = (
            await client.call_tool(
                'record_graph_regression', dict(graphs[1], **case, reviewed=True)
            )
        ).data
        results = []
        for graph in graphs:
            data = (await client.call_tool('review_task_graph', graph)).data
            results.append(data)
            print(data, flush=True)
        if [r['status'] for r in results] != [
            'needs_review',
            'checks_failed',
            'checks_failed',
        ]:
            raise ValueError('Unexpected regression outcomes')
        name = 'regression:' + receipt['id'][:16]
        if [r['checks'][name] for r in results] != ['passed', 'failed', 'failed']:
            raise ValueError('Unexpected test results')
        if results[0]['local'] != ['group-2'] or results[0]['disputed'] != [
            'group-1',
            'group-3',
        ]:
            raise ValueError('Incorrect review selection')
        graph = read_object(root / 'jobs-graphs' / graphs[0]['graph_id'] / 'graph.json')
        rows = []
        for node in graph['groups']:
            path = Path(node['report_path'])
            rows.append((node, read_object(path), path.parent))
        disputed = [r for r in rows if r[0]['id'] in results[0]['disputed']]
        sizes = {
            'all': len(request(rows)[0].encode()),
            'focused': len(request(disputed)[0].encode()),
        }
        print('Prompt bytes', sizes)
        save(
            SERIES / 'stage18.json',
            {'case': case, 'receipt': receipt, 'results': results, 'prompt_bytes': sizes},
        )


if __name__ == '__main__':
    with TemporaryDirectory() as temp:
        asyncio.run(replay(Path(temp).resolve()))
