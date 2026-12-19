"""Repeat stage 11 with explicitly scoped AST hints on the Flash arm."""

import argparse
import asyncio
from pathlib import Path

from benchmarks import stage115 as bench
from benchmarks.run import REPO, TARGET, save
from benchmarks.stage61 import BASE, ROOT
from benchmarks.stage78 import flash_batch
from orchestrator import read_object
from orchestrator_contracts import contract


OUT = ROOT / 'benchmark-getbi-excel-stage125'
PROFILE = dict(source='superset/mcp_service/excel/parser.py',
               function='analyze', target=TARGET,
               keys=['labels', 'rows', 'sheet', 'types'])
KEYS = [PROFILE['keys'], ['rows', 'sheet', 'types'], PROFILE['keys']]


async def main(arm):
    bench.OUT = OUT
    bench.previous.OUT = OUT
    repo, _ = bench.previous.environment()
    if arm == 'prepare':
        await bench.main(arm)
    if arm in ('prepare', 'flash', 'compare'):
        packets = []
        for i, cases in enumerate(bench.previous.PACKETS, 1):
            root = OUT / str(i)
            keys = KEYS[i - 1]
            hint, meta = contract(repo, BASE, [TARGET], PROFILE, keys,
                                  OUT / 'preflight')
            if arm == 'prepare':
                print(i, hint, meta['blob'], flush=True)
                continue
            if arm == 'flash':
                await flash_batch(
                    root, cases, review_root=OUT / 'sessions',
                    profiles={REPO: {'excel': PROFILE}},
                    contract_args=dict(contract_name='excel',
                                       contract_keys=keys),
                )
            result = read_object(root / 'delegated/execute.json')
            state = read_object(root / 'delegated/run.json')
            report = read_object(Path(state['report_path']))
            draft = read_object(root / 'codex/draft.json')
            evidence = dict(result['contract'])
            evidence.pop('cached')
            meta.pop('cached')
            if (evidence != meta or report['worker_files'] != [TARGET]
                    or report['goal'] != draft['goal'] + '\n\n' + hint):
                raise ValueError('Unexpected contract')
            if arm == 'compare':
                packets.append(dict(
                    packet=i, attempts=len(report['attempts']),
                    cache_hit=result['contract']['cached'],
                    reviewer_turns=[t['turn']
                                    for t in result['candidate']['turns']],
                    initial_review_issue=result.get('reason'),
                ))
            print(i, result.get('candidate', {}).get('status'), flush=True)
        if arm == 'compare':
            bench.compare()
            result = read_object(OUT / 'summary.json')
            old = read_object(ROOT / 'benchmark-getbi-excel-stage115'
                              / 'summary.json')
            if any(old[k] != result[k] for k in ('base', 'image', 'model')):
                raise ValueError('Different baseline')
            result['contracts'] = KEYS
            result['packets'] = packets
            result['cumulative_order'] = 'packet number, not reviewer time'
            result['previous_grouped_percent'] = old['savings_percent'][
                'grouped']
            current = result['savings_percent']['grouped']
            if current is not None:
                prior = old['savings_percent']['grouped']
                result['delta_pp'] = current - prior
            save(OUT / 'summary.json', result)
        return
    await bench.main(arm)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('arm')
    asyncio.run(main(parser.parse_args().arm))
