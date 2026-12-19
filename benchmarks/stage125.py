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


async def main(arm, typed=False):
    out = ROOT / 'benchmark-getbi-excel-typed' if typed else OUT
    prior_dir = OUT if typed else ROOT / 'benchmark-getbi-excel-stage115'
    profile = dict(PROFILE)
    if typed:
        profile.update(parameters=['path', 'sheet', 'requested_types'],
                       types=True)
    bench.OUT = out
    bench.previous.OUT = out
    repo, _ = bench.previous.environment()
    if arm == 'prepare':
        await bench.main(arm)
    if arm in ('prepare', 'flash', 'compare'):
        packets = []
        for i, cases in enumerate(bench.previous.PACKETS, 1):
            root = out / str(i)
            keys = KEYS[i - 1]
            draft = read_object(root / 'codex/draft.json')
            baseline = OUT / str(i) / 'codex/draft.json'
            if typed and draft != read_object(baseline):
                raise ValueError('Different task')
            hint, meta = contract(repo, BASE, [TARGET], profile, keys,
                                  out / 'preflight', signature=typed,
                                  typed=typed)
            if arm == 'prepare':
                print(i, hint, meta['blob'], flush=True)
                continue
            if arm == 'flash':
                await flash_batch(
                    root, cases, review_root=out / 'sessions',
                    profiles={REPO: {'excel': profile}},
                    contract_args=dict(contract_name='excel',
                                       contract_signature=typed,
                                       contract_types=typed,
                                       contract_keys=keys),
                )
            result = read_object(root / 'delegated/execute.json')
            state = read_object(root / 'delegated/run.json')
            report = read_object(Path(state['report_path']))
            evidence = dict(result['contract'])
            evidence.pop('cached')
            meta.pop('cached')
            if (evidence != meta or report['worker_files'] != [TARGET]
                    or report['goal'] != draft['goal'] + '\n\n' + hint):
                raise ValueError('Unexpected contract')
            if arm == 'compare':
                packets.append(dict(
                    packet=i, attempts=len(report['attempts']),
                    flash_rub=result['cost_rub'],
                    cache_hit=result['contract']['cached'],
                    reviewer_turns=[t['turn']
                                    for t in result['candidate']['turns']],
                    initial_review_issue=result.get('reason'),
                ))
            print(i, result.get('candidate', {}).get('status'), flush=True)
        if arm == 'compare':
            bench.compare()
            result = read_object(out / 'summary.json')
            old = read_object(prior_dir / 'summary.json')
            if any(old[k] != result[k] for k in ('base', 'image', 'model')):
                raise ValueError('Different baseline')
            result['contracts'] = KEYS
            result['typed_signature'] = typed
            result['packets'] = packets
            result['cumulative_order'] = 'packet number, not reviewer time'
            result['previous_grouped_percent'] = old['savings_percent'][
                'grouped']
            current = result['savings_percent']['grouped']
            prior = result['previous_grouped_percent']
            if current is not None and prior is not None:
                result['delta_pp'] = current - prior
            if typed:
                result['previous'] = {
                    k: old[k] for k in ('totals', 'accepted', 'flash_rub',
                                        'savings_percent', 'packets')
                }
                result['delta_rub'] = result['flash_rub'] - old['flash_rub']
                result['delta_attempts'] = (
                    sum(p['attempts'] for p in packets)
                    - sum(p['attempts'] for p in old['packets'])
                )
            save(out / 'summary.json', result)
        return
    await bench.main(arm)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('arm')
    parser.add_argument('--typed', action='store_true')
    args = parser.parse_args()
    asyncio.run(main(args.arm, args.typed))
