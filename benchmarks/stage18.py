"""Isolated stage 17 replay. Only --paid-paired requests a Codex review."""

import asyncio
import shutil
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from fastmcp import Client

from benchmarks.stage14 import ROOT
from benchmarks.summarize import codex_credits
from orchestrator import read_object
from orchestrator_graph import review_digest
from orchestrator_graph_review import case_command, registry, request
from orchestrator_mcp import create_server
from orchestrator_sessions import save

SERIES = ROOT / 'learning17'


def extended(entry):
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


def install_policy(config, entry, *, seeds=None):
    extended(entry)
    source = read_object(SERIES / 'stage18.json')
    case = source['case']
    key = sha256(case_command(case, entry['worker_files'])[-1].encode()).hexdigest()
    if key != source['receipt']['id'] or not source['receipt']['saved']:
        raise ValueError('Changed regression')
    graph = {'repo': 'orders', 'options': {'path': entry['path']}}
    path = registry(config, graph)
    path.parent.mkdir(parents=True, exist_ok=True)
    failed = read_object(SERIES / '2/summary.json')
    if failed['patch_sha256'] != source['results'][1]['patch_sha256']:
        raise ValueError('Different source graph')
    data = {
        key: {
            'case': case,
            'graph_id': failed['graph_id'],
            'patch_sha256': failed['patch_sha256'],
        }
    }
    if seeds:
        data.update(seeds)
    if not path.exists():
        save(path, data)
    current = read_object(path)
    if any(current.get(key) != value for key, value in data.items()) or (
        not seeds and current != data
    ):
        raise ValueError('Unexpected regression registry')


async def focused_review(call, folder, result, rows):
    from time import monotonic

    start = monotonic()
    answer = await call(
        'review_task_graph',
        graph_id=result['graph_id'],
        patch_sha256=result['patch_sha256'],
        authorized=True,
    )
    elapsed = monotonic() - start
    save(folder / 'focused.json', answer)
    turn = answer.get('review', {})
    if not turn and answer['status'] not in ('checks_failed', 'accepted'):
        raise ValueError('Missing review')
    usage = turn.get('usage', {})
    verdict = {}
    for node, row, _ in rows:
        key = node['id']
        verdict[row['worker_files'][0].split('.')[0]] = (
            key in answer.get('local', [])
            or key in answer.get('reused', [])
            or turn.get('answer', {}).get(key) == 'PASS'
        )
    metrics = {
        'usage': usage,
        'seconds': elapsed,
        'credits': codex_credits(usage) if usage else 0,
        'patch_sha256': result['patch_sha256'],
        'verdict': verdict,
        'status': answer['status'],
        'cli_seconds': turn.get('seconds', 0),
    }
    save(folder / 'review.json', metrics)
    print(answer, metrics)


async def replay(root, *, paid=False):
    settings = read_object(SERIES / 'config.json')
    settings['runs_dir'] = str(SERIES / 'runs')
    entry = settings['repositories']['orders']
    extended(entry)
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
        if paid:
            (root / 'submitted').touch(exist_ok=False)
            answer = (
                await client.call_tool(
                    'review_task_graph', dict(graphs[0], authorized=True)
                )
            ).data
            save(root / 'paired.json', answer)
            print(answer, codex_credits(answer['review']['usage']))
            return
        save(
            SERIES / 'stage18.json',
            {
                'case': case,
                'receipt': receipt,
                'results': results,
                'prompt_bytes': sizes,
            },
        )


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument('--paid-paired', action='store_true')
    if parser.parse_args().paid_paired:
        root = ROOT / 'focused18' / 'paired'
        root.mkdir()
        asyncio.run(replay(root, paid=True))
    else:
        with TemporaryDirectory() as temp:
            asyncio.run(replay(Path(temp).resolve()))
