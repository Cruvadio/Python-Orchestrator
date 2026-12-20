"""Paid synthetic queues. Generation and joint CLI review are separate actions."""

import argparse
import asyncio
from contextlib import redirect_stdout
import json
from time import monotonic

from fastmcp import Client

from benchmarks import stage17 as b
from benchmarks.summarize import codex_credits
from orchestrator import provider_environment, read_object
from orchestrator_mcp import create_server
from orchestrator_sessions import save


async def generate(count, action, decisions):
    if not provider_environment(['PROXYAPI_API_KEY']):
        raise ValueError('Missing worker credential')
    for number in range(1, count + 1):
        folder = b.SERIES / str(number)
        if (folder / 'audit-passed').exists():
            continue
        folder.mkdir(exist_ok=True, parents=True)

        async def run(step, args):
            with (folder / (step + '.log')).open('a', encoding='utf8') as log:
                with redirect_stdout(log):
                    await b.run(step, number, args, focused=True, joint=True)

        print(number, action, flush=True)
        await run(action, decisions)
        result = read_object(folder / 'summary.json')
        print(result['status'], result.get('cost_rub'), flush=True)
        if result['status'] != 'ready_for_review':
            for node, report, data in b.reports(result):
                if node['state'] == 'ready_for_review':
                    print(report['patch_sha256'], data.decode())
            return
        await run('audit', [])
        probe = folder / 'independent' / result['patch_sha256'] / 'result.json'
        if set(read_object(probe).values()) != {'passed'}:
            raise ValueError('Independent probe failed')
        (folder / 'audit-passed').touch(exist_ok=False)
        print('audited', number, flush=True)
        action, decisions = 'flash', []


async def review(count, action):
    config, control = b.prepare(focused=True, joint=True)
    root = b.SERIES
    patches = {}
    paths = []
    seconds = 0
    for number in range(1, count + 1):
        folder = root / str(number)
        summary = read_object(folder / 'summary.json')
        key = summary['graph_id']
        digest = summary['patch_sha256']
        clock = read_object(folder / 'clock.json')
        seconds += clock['seconds']
        checks = json.loads((folder / 'audit.json').read_bytes())
        probe = read_object(folder / 'independent' / digest / 'result.json')
        if (not (folder / 'audit-passed').exists()
                or clock['key'] != control['key'] or clock['graph_id'] != key
                or summary['status'] != 'ready_for_review'
                or {r['name']: r['status'] for r in checks}
                != {'full': 'passed', 'extra': 'passed'}
                or probe != {'exact-int': 'passed', 'digits': 'passed'}
                or b.sha256((folder / 'changes.patch').read_bytes()).hexdigest() != digest):
            raise ValueError('Unaudited graph')
        patches[key] = digest
        paths.append(root / 'jobs-graphs' / key / 'graph.json')
    if len(patches) != count:
        raise ValueError('Duplicate graph')
    if action == 'review':
        async with Client(create_server(config, root / 'jobs')) as client:
            async def submit(authorized):
                return (await client.call_tool(
                    'review_task_graphs', {'patches': patches, 'authorized': authorized}
                )).data

            preview = await submit(False)
            save(root / 'plan.json', preview)
            print(preview, flush=True)
            (root / 'review-submitted').touch(exist_ok=False)
            start = monotonic()
            batch = await submit(True)
            batch['elapsed'] = monotonic() - start
            save(root / 'batch.json', batch)
    from orchestrator_graph_costs import costs

    batch = read_object(root / 'batch.json')
    turns = {}
    for number, (key, digest) in enumerate(patches.items(), 1):
        result = batch['results'][key]
        if result['patch_sha256'] != digest:
            raise ValueError('Wrong verdict')
        decision = read_object(paths[number - 1].parent / 'decision.json')
        if decision['patch_sha256'] != digest or decision['status'] != result['status']:
            raise ValueError('Decision changed')
        turn = result.get('review')
        if turn:
            identity = (turn['generation'], turn['turn'])
            if turns.setdefault(identity, turn['usage']) != turn['usage']:
                raise ValueError('Inconsistent turn usage')
        save(root / str(number) / 'focused.json', result)
    totals = costs(paths)
    if totals['cost_incomplete']:
        raise ValueError('Incomplete provider charges')
    if abs(sum(map(codex_credits, turns.values())) - totals['cli_credits']) > 1e-7:
        raise ValueError('Inconsistent CLI charges')
    per = totals['credits_per_completed']
    totals['control'] = control
    totals['saving_pct'] = 100 * (1 - per / control['credits']) if per is not None else None
    totals['usage'] = batch['usage']
    totals['graph_seconds'] = seconds
    totals['sessions'] = len({key for key, _ in turns})
    totals['review_seconds'] = batch['elapsed']
    save(root / 'comparison.json', totals)
    print(totals)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('count', type=int, choices=[3, 10])
    parser.add_argument('action', choices=['flash', 'release', 'retry', 'review', 'compare'])
    parser.add_argument('decisions', nargs='*')
    opts = parser.parse_args()
    b.SERIES = b.ROOT / f'joint26-{opts.count}' / 'sessions24'
    if opts.action in ('review', 'compare'):
        asyncio.run(review(opts.count, opts.action))
    else:
        asyncio.run(generate(opts.count, opts.action, opts.decisions))
