"""Offline portability pilot for GetBI and Infoclinica. Synthetic inputs only."""

import argparse
import asyncio
import json
from math import ceil
from pathlib import Path
from statistics import median
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter

from benchmarks.stage35 import measure
from benchmarks import stage36_cases
from benchmarks.stage36_cases import (
    CASES, MODEL, PACKETS, TESTS, Halt, Workspace, command, exercise, require,
)
from orchestrator_forecast import diagnosis, digest
from orchestrator_usage import totals


ROUTES = ('direct', 'experiment')
PACKAGES = {'short', 'independent', 'dependent', 'blocked'}
HISTORY = 10000


def identity(project, case, tree):
    require(case in CASES[project], 'project_mismatch')
    checks = TESTS if project == 'getbi' else PACKETS
    fields = dict(project=project, task_class=case, model=MODEL,
                  checks_sha256=digest(checks), base_tree=tree)
    return dict(**fields, class_id=digest(fields))


def counters(pages, case, trial, outcome, elapsed):
    """Illustrative stage 33 weights. Charge all requests, handoff and CLI."""
    turns = []
    cached = 0
    history = HISTORY if case.startswith('resume_') else 0
    for phase, size in pages:
        cli = phase == 'cli'
        if phase == 'verify' and history:
            cached = 0  # first response in the clean chat
        old = 0 if cli else cached
        if not turns and history:
            if trial or case == 'resume_short':
                old += history
            else:
                size += 3 * history  # uncached history after a long pause
        usage = dict(input_tokens=old + ceil(size / 3) + 80,
                     cached_input_tokens=old, output_tokens=80)
        if not cli:
            cached = usage['input_tokens'] + usage['output_tokens']
        turns.append(dict(kind='cli' if cli else 'chat',
                          phase='review' if cli else phase,
                          usage=totals([usage]), responses=[dict(usage=usage)]))
    main, children = [totals(t['responses'][0]['usage'] for t in turns
                             if t['kind'] == kind) for kind in ('chat', 'cli')]
    credits = round(main['credits'] + children['credits'], 8)
    workers = (outcome['total'] - outcome['blocked']
               if trial and case in PACKAGES else 0)
    side = dict(main=main, credits=credits, cli_credits=children['credits'],
                turns=turns, seconds=elapsed, manual_minutes=0, interventions=0,
                local_seconds=0, polls=0, api_rub=workers, api_source='simulation',
                summary_bytes=sum(size for _, size in pages))
    result = measure(side)
    result.update(cli_calls=sum(phase == 'cli' for phase, _ in pages),
                  workers=workers, tokens=dict(main=main, cli=children),
                  per_accepted=(round(credits / outcome.get('accepted', 1), 8)
                                if case != 'blocked' else None))
    return result


async def pair(project, case, number):
    order = ROUTES if number % 2 else ROUTES[::-1]
    sides = {}
    evidence = {}
    with TemporaryDirectory(prefix='pilot36-') as tmp:
        base = Path(tmp).resolve()
        command(base, 'init', '--bare', '-q')
        copies = {route: Workspace(base, project, route) for route in order}
        require(copies['direct'].base == copies['experiment'].base, 'different_base')
        for route in order:
            ws = copies[route]
            ws.verify()
            started = perf_counter()
            outcome, pages = await exercise(ws, case, route == 'experiment')
            ws.regressions()
            elapsed = round(perf_counter() - started, 6)
            ws.verify()
            evidence[route] = outcome
            sides[route] = counters(pages, case, route == 'experiment', outcome, elapsed)
        require(evidence['direct'] == evidence['experiment'], 'unequal_acceptance')
        tree = copies['direct'].base
    outcome = evidence['direct']
    direct, experiment = sides['direct'], sides['experiment']
    d = direct['credits']
    m, cli, e = experiment['main'], experiment['cli'], experiment['credits']
    metrics = None if case == 'blocked' else diagnosis(direct, experiment)
    return dict(number=number, first=order[0], tree=tree, **sides, outcome=outcome,
                class_id=identity(project, case, tree)['class_id'],
                D=d, M=m, L=cli, E=e, diagnosis=metrics,
                saving_pct=metrics['saving_pct'] if metrics else None,
                scope_verified=True, clean_diff=True, regressions_passed=True)


def aggregate(project, case, rows):
    require(bool(rows) and len({row['tree'] for row in rows}) == 1, 'different_base')
    key = identity(project, case, rows[0]['tree'])
    require(all(row['class_id'] == key['class_id'] for row in rows), 'project_mismatch')
    require(all(row['number'] == i + 1 and row['first'] == ROUTES[i % 2]
                for i, row in enumerate(rows)),
            'wrong_order')
    require(all(row['scope_verified'] and row['clean_diff'] and row['regressions_passed']
                and row['outcome'] == rows[0]['outcome'] for row in rows),
            'quality_regression')
    if case in PACKAGES:
        expected = 1 if case == 'short' else len(PACKETS)
        outcome = (dict(total=expected, accepted=1, blocked=2, failed=1)
                   if case == 'blocked' else
                   dict(total=expected, accepted=expected, blocked=0, failed=0))
        require(rows[0]['outcome'] == outcome, 'unequal_acceptance')
    for row in rows:
        require(row['D'] > 0 and row['M'] > 0 and row['L'] >= 0
                and round(row['M'] + row['L'], 8) == row['E'],
                'inconsistent_costs')
        expected_saving = (None if case == 'blocked' else
                           round(100 * (1 - row['E'] / row['D']), 6))
        require(row['saving_pct'] == expected_saving, 'inconsistent_saving')
    totals_by_side = {k: round(sum(row[k] for row in rows), 8) for k in 'DMLE'}
    values = [row['saving_pct'] for row in rows]
    if case == 'blocked':
        saving = mid = bounds = None
        choice = 'block_dependents'
    else:
        saving = round(100 * (1 - totals_by_side['E'] / totals_by_side['D']), 6)
        mid, bounds = median(values), [min(values), max(values)]
        if min(values) <= 0:
            choice = 'direct'
        elif case in PACKAGES:
            choice = 'test_delegation'
        elif case.startswith('resume_'):
            choice = 'test_resume'
        else:
            choice = 'test_local'
    return dict(**key, pairs=len(rows),
                totals=totals_by_side, saving_pct=saving, median_pct=mid,
                range_pct=bounds, next_test=choice, confirmed=False,
                auto_select=False, reason='simulation_only', rows=rows)


async def simulate(pairs=3):
    if type(pairs) is not int or not 1 <= pairs <= 3:
        raise ValueError('Specify 1 to 3 pairs')
    report = dict(version=36, source='simulation', status='completed',
                  confirmed=False, auto_select=False, paid_calls=0,
                  provider=None, classes=[], model=MODEL,
                  methodology=digest([Path(f).read_text(encoding='utf-8')
                                      for f in (__file__, stage36_cases.__file__)]))
    for project, cases in CASES.items():
        for case in cases:
            rows = []
            try:
                for number in range(1, pairs + 1):
                    rows.append(await pair(project, case, number))
                report['classes'].append(aggregate(project, case, rows))
            except (Halt, OSError, ValueError, KeyError, TypeError,
                    subprocess.SubprocessError) as error:
                # The public report never includes exception text from tools.
                reason = str(error) if isinstance(error, Halt) else 'pilot_error'
                report.update(status='stopped', failure=dict(
                    project=project, task_class=case, reason=reason,
                    completed_pairs=len(rows), rows=rows))
                for previous in report['classes']:
                    previous.update(next_test='manual_review', reason='pilot_stopped')
                return report
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pairs', type=int, choices=(1, 2, 3), default=3)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.output and args.output.exists():
        parser.error('Choose an unused output file')
    report = asyncio.run(simulate(args.pairs))
    if args.output:
        args.output.parent.mkdir(exist_ok=True, parents=True)
        with args.output.open('x', encoding='utf-8') as stream:
            json.dump(report, stream, indent=2, allow_nan=False)
    for result in report['classes']:
        print(result['project'], result['task_class'], result['pairs'],
              result['totals'], result['saving_pct'], result['next_test'])
    print('simulation', report['status'], 'confirmed=false auto_select=false')
    if report['status'] != 'completed':
        print(report['failure']['reason'])
        raise SystemExit(1)


if __name__ == '__main__':
    main()
