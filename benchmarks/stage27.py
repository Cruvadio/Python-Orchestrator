"""One bounded replacement after confirmed joint review. No fresh control."""

import argparse
import asyncio
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

from fastmcp import Client

from benchmarks import stage17 as b
from benchmarks import stage26
from orchestrator import read_object
from orchestrator_cases import digest
from orchestrator_graph import Graphs, review_digest
from orchestrator_graph_costs import costs
from orchestrator_mcp import create_server
from orchestrator_sessions import save

from unittest.mock import patch


CANCELLED = {
    'file': 'report.py', 'function': 'summarize',
    'args': [[{'id': 'x', 'rev': 0, 'cancelled': True}]], 'expected': {},
}


async def replay(root, *, success, integrated=False):
    source = b.ROOT / 'joint26-10' / 'sessions24'
    config = root / 'config.json'
    settings = read_object(source / 'config.json')
    settings['runs_dir'] = str(source / 'runs')
    entry = settings['repositories']['orders']
    if integrated:
        entry['graph_verified_cases'] = [digest(CANCELLED)]
        entry['graph_review_probes'] = [CANCELLED]
    save(config, settings)
    graph_ids = {}
    registry = Path('.orchestrator/regressions')
    shutil.copytree(source / registry, root / registry)
    for i in [1, 6]:
        row = read_object(source / str(i) / 'focused.json')
        key = row['graph_id']
        graph_ids[key] = row['patch_sha256']
        directory = Path('jobs-graphs') / key
        (root / directory).mkdir(parents=True)
        for name in ('graph.json', 'summary.json', 'review.json', 'decision.json'):
            shutil.copy(source / directory / name, root / directory)
        graph = read_object(root / directory / 'graph.json')
        if integrated:
            graph['options']['review_digest'] = review_digest(entry)
            save(root / directory / 'graph.json', graph)
        for node in graph['groups']:
            job = Path('jobs') / node['task_id']
            (root / job).mkdir(parents=True)
            for name in ('status.json', 'task.json'):
                shutil.copy(source / job / name, root / job)
    calls = []
    original = Graphs.retry

    def retry(graphs, key, group, task, status, launch, **opts):
        def fake(graph, node):
            calls.append((graph['graph_id'], node['id'], node['repair']))
            if success:
                # Substitute a verified archived report in the isolated job store.
                other = read_object(source / '7' / 'summary.json')['nodes'][2]
                job = root / 'jobs' / node['task_id']
                job.mkdir()
                for name in ('task.json', 'status.json'):
                    shutil.copy(source / 'jobs' / other['task_id'] / name, job)
                return {'state': 'running'}
            return {'state': 'failed'}

        return original(graphs, key, group, task, status, fake, **opts)

    async with Client(create_server(config, root / 'jobs')) as client:
        async def submit(allowed=False):
            return (await client.call_tool('repair_task_graphs', {
                'patches': graph_ids, 'authorized': allowed,
            })).data

        assert not (await submit())['eligible']
        if not integrated:
            await client.call_tool('confirm_graph_counterexample', {
                'graph_id': key, 'patch_sha256': graph_ids[key], 'node_id': 'group-3',
                'case_id': row['counterexamples']['group-3']['id'], 'reviewed': True,
            })
            plan = await submit()
            assert list(plan['eligible']) == [key] and not calls

        def transport(folder, stage, prompt, schema, model, **kwargs):
            save(folder / 'review-thread.json',
                 {'id': kwargs['session'] or str(uuid4()), 'model': model})
            assert any(k.endswith('group-3') for k in schema)
            n = int(stage.split('-')[1])
            return dict.fromkeys(schema, 'PASS'), {'input_tokens': 10*n, 'output_tokens': n}, 0

        with patch.object(Graphs, 'retry', retry), patch('orchestrator_sessions.codex', transport):
            if integrated:
                first = (await client.call_tool('review_task_graphs', {
                    'patches': graph_ids, 'authorized': True, 'auto_repair': True,
                })).data
                assert first['results'][key]['status'] == 'rework'
                result = first['repairs']
            else:
                result = await submit(True)
        assert calls == [(key, 'group-3', 'cancelled')]
        if success:
            verdict = result['review']['results'][key]
            assert verdict['status'] == 'accepted'
            assert verdict['patch_sha256'] != graph_ids[key]
            label = 'regression:' + result['eligible'][key]['case_id'][:16]
            assert verdict['checks'][label] == 'passed'
            assert result['review']['usage']['cli_calls'] == 1
            print('Archive: replacement passed Docker regression and mocked re-review')
            return
        assert result['results'][key]['status'] == 'incomplete'
        print('Archive: unconfirmed blocked, only confirmed report selected, '
              'simulated failure retained, no provider calls')


async def measure(action):
    root = b.SERIES
    config, control = b.prepare(focused=True, joint=True)
    if action == 'review':
        await stage26.review(10, 'review')
        shutil.copy(root / 'comparison.json', root / 'initial.json')
    batch = read_object(root / 'batch.json')
    patches = {key: result['patch_sha256'] for key, result in batch['results'].items()}
    if action in ('review', 'repair'):
        async with Client(create_server(config, root / 'jobs')) as client:
            (root / 'repair-submitted').touch(exist_ok=False)
            start = monotonic()
            result = (await client.call_tool(
                'repair_task_graphs', {'patches': patches, 'authorized': True}
            )).data
            result['elapsed'] = monotonic() - start
            save(root / 'repairs.json', result)
            print('Eligible', result['eligible'])
    repairs = read_object(root / 'repairs.json')
    paths = []
    verified = 0
    for i in range(1, 11):
        folder = root / str(i)
        summary = read_object(folder / 'summary.json')
        key = summary['graph_id']
        directory = root / 'jobs-graphs' / key
        paths.append(directory / 'graph.json')
        decision = read_object(directory / 'decision.json')
        if key in repairs['eligible']:
            summary = read_object(directory / 'summary.json')
            if decision['status'] != 'accepted':
                print('Stopped', key, repairs['results'][key]['status'])
                continue
            folder = folder / 'replacement'
            folder.mkdir(exist_ok=True)
            if action != 'compare':
                async with Client(create_server(config, root / 'jobs')) as client:
                    offset, data = 0, ''
                    while offset is not None:
                        page = (await client.call_tool('get_task_graph_diff', {
                            'graph_id': key, 'offset': offset,
                        })).data
                        data += page['diff']
                        offset = page.get('next_offset')
                if b.sha256(data.encode()).hexdigest() != decision['patch_sha256']:
                    raise ValueError('Replacement changed')
                (folder / 'changes.patch').write_bytes(data.encode())
                b.audit(folder, data.encode())
        if decision['status'] != 'accepted':
            continue
        digest = b.sha256((folder / 'changes.patch').read_bytes()).hexdigest()
        audit = json.loads((folder / 'audit.json').read_bytes())
        probe = read_object(folder / 'independent' / digest / 'result.json')
        if (digest != decision['patch_sha256'] or digest != summary['patch_sha256']
                or {r['name']: r['status'] for r in audit} != {'full': 'passed', 'extra': 'passed'}
                or probe != {'digits': 'passed', 'exact-int': 'passed'}):
            raise ValueError('Invalid final audit')
        verified += 1
    totals = costs(paths)
    if totals['cost_incomplete'] or verified != totals['completed']:
        raise ValueError('Check billing and audits')
    totals.update(control=control, verified=verified, replacements=len(repairs['eligible']),
                  repair_seconds=repairs['elapsed'], initial_review_seconds=batch['elapsed'])
    totals['saving_pct'] = (100 * (1 - totals['cli_credits'] / (verified * control['credits']))
                            if verified else None)
    save(root / 'comparison.json', totals)
    print(totals)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=[
        'replay', 'flash', 'release', 'review', 'repair', 'compare',
    ])
    parser.add_argument('decisions', nargs='*')
    args = parser.parse_args()
    b.SERIES = b.ROOT / 'repair27' / 'sessions24'
    if args.action == 'replay':
        for success, integrated in [(True, True), (True, False), (False, False)]:
            with TemporaryDirectory() as tmp:
                asyncio.run(replay(Path(tmp).resolve(), success=success, integrated=integrated))
    elif args.action in ('flash', 'release'):
        asyncio.run(stage26.generate(10, args.action, args.decisions))
    else:
        asyncio.run(measure(args.action))
