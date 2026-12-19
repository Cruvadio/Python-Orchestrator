"""Repeat stage 11 with explicitly scoped AST hints on the Flash arm."""

import argparse
import asyncio
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from benchmarks import stage115 as bench
from benchmarks.run import REPO, TARGET, save, test_worktree
from benchmarks.stage61 import BASE, CONFIG, ROOT
from benchmarks.stage78 import flash_batch
from orchestrator import git, read_object, run_environment
from orchestrator_assertions import fix_row_types, review_request
from orchestrator_contracts import contract
from orchestrator_review import test_review_input


OUT = ROOT / 'benchmark-getbi-excel-stage125'
PROFILE = dict(source='superset/mcp_service/excel/parser.py',
               function='analyze', target=TARGET,
               keys=['labels', 'rows', 'sheet', 'types'])
KEYS = [PROFILE['keys'], ['rows', 'sheet', 'types'], PROFILE['keys']]


def replay(repo, isolation, prior, out, profile, local_types=False):
    """Run the selector on archived Flash inputs without any model calls."""
    audit = read_object(prior / 'audit.json')
    old = read_object(prior / 'summary.json')
    patch = prior / 'changes.patch'
    if (old['base'] != BASE or old['image'] != isolation.image
            or sha256(patch.read_bytes()).hexdigest() != audit['digest']):
        raise ValueError('Archived baseline changed')
    out.mkdir(parents=True, exist_ok=True)
    packets = []
    fixes = {}
    for i, cases in enumerate(bench.previous.PACKETS, 1):
        state = read_object(prior / str(i) / 'delegated/run.json')
        path = Path(state['report_path'])
        report = read_object(path)
        if (report['base_commit'] != BASE or report['worker_files'] != [TARGET]
                or report['isolation_image'] != isolation.image):
            raise ValueError('Different archived task')
        _, scope = contract(repo, BASE, [TARGET], profile, KEYS[i - 1],
                            out / 'cache', signature=True, typed=True)
        request = test_review_input(
            CONFIG, path.parent, report, [c['test'] for c in cases],
            relocate=True, scope=scope,
        )
        packets.append(dict(packet=i, selected=list(request['schema']),
                            issues=request['issues'],
                            recommendations=request['recommendations']))
    env = run_environment()
    with TemporaryDirectory(dir=Path.home() / '.codex/worktrees') as temp:
        tree = Path(temp) / repo.name
        git(repo, 'worktree', 'add', '--detach', str(tree), BASE, env=env)
        try:
            baseline = test_worktree(isolation, tree, out, 'baseline.log')
            original = (tree / TARGET).read_text('utf8')
            git(tree, 'apply', str(patch), env=env)
            if local_types:
                target = tree / TARGET
                names = [c['test'] for group in bench.previous.PACKETS
                         for c in group]
                fixed, fixes = fix_row_types(target.read_text('utf8'), names)
                if (not fixed.startswith(original)
                        or fix_row_types(fixed, names) != (fixed, {})):
                    raise ValueError('Unsafe or non-idempotent type repair')
                remaining = review_request(fixed[len(original):], names,
                                           '', [], scope={})
                if remaining['schema']:
                    raise ValueError(remaining['issues'])
                target.write_text(fixed, encoding='utf8')
                (out / 'changes.patch').write_bytes(
                    git(tree, 'diff', '--full-index', '--', TARGET, env=env))
            status = test_worktree(isolation, tree, out, 'combined.log')
        finally:
            git(repo, 'worktree', 'remove', '--force', str(tree), env=env)
    save(out / 'replay.json', dict(
        source=prior.name, base=BASE, image=isolation.image, packets=packets,
        archived_patch=audit['digest'], baseline=baseline, combined=status,
        model_calls=0, local_fixes=fixes,
    ))
    if baseline != 'passed' or status != 'passed':
        raise ValueError('Archived checks failed')


async def main(arm, typed=False, focused=False, local_types=False):
    focused = focused or local_types
    typed = typed or focused
    out = ROOT / 'benchmark-getbi-excel-typed' if typed else OUT
    prior_dir = OUT if typed else ROOT / 'benchmark-getbi-excel-stage115'
    if focused:
        prior_dir = out
        out = ROOT / 'benchmark-getbi-excel-focused'
    if local_types:
        prior_dir = out
        out = ROOT / 'benchmark-getbi-excel-local-types'
    profile = dict(PROFILE)
    if typed:
        profile.update(parameters=['path', 'sheet', 'requested_types'],
                       types=True)
    bench.OUT = out
    bench.previous.OUT = out
    repo, isolation = bench.previous.environment()
    if focused and arm == 'replay':
        return replay(repo, isolation, prior_dir, out / 'replay', profile,
                      local_types)
    if arm == 'prepare':
        await bench.main(arm)
    if arm in ('prepare', 'flash', 'compare'):
        packets = []
        for i, cases in enumerate(bench.previous.PACKETS, 1):
            root = out / str(i)
            keys = KEYS[i - 1]
            draft = read_object(root / 'codex/draft.json')
            baseline = prior_dir / str(i) / 'codex/draft.json'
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
                                       focused_review=focused,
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
            if not focused and evidence.get('version') in (1, 2):
                hint = hint.replace('Selected return keys of ',
                                    'Verified return keys of ', 1)
                hint = hint.replace(' (not exhaustive):', ':', 1)
                meta.pop('field_types', None)
                if meta['version'] == 3:
                    meta['version'] = 2
            if focused and not report.get('review_scope'):
                raise ValueError('Missing focused review')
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
                    reviewed_tests=[t.get('tests', [])
                                    for t in result['candidate']['turns']],
                    local_fixes=result['candidate'].get('local_fixes', {}),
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
            result['focused_review'] = focused
            result['local_types'] = local_types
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
    parser.add_argument('--focused', action='store_true')
    parser.add_argument('--local-types', action='store_true')
    args = parser.parse_args()
    asyncio.run(main(args.arm, args.typed, args.focused, args.local_types))
