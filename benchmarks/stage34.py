"""Read-only accounting for complete, paired order-import experiments."""

import argparse
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re
from statistics import median

from benchmarks.stage28 import series_costs, tokens
from orchestrator import read_object
from orchestrator_usage import Reader, totals


ROUTES = ('direct', 'experiment')
LIMITS = ('seconds', 'manual_minutes', 'interventions', 'api_rub', 'local_seconds')
VERSIONS = ('tasks_sha256', 'tests_sha256', 'tools_sha256', 'config_sha256',
            'permissions_sha256')
QUALITY = ('independent_tests', 'no_regressions', 'full_diff', 'file_scope',
           'review_passed')
ID = re.compile('[a-f0-9]{32}')
SHA = re.compile('[a-f0-9]{64}')
INVALID = (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError)


def amount(value):
    return type(value) in (int, float) and isfinite(value) and value >= 0


def names(count):
    return [f'order{i:02}' for i in range(1, count + 1)]


def chat(reader, side, route, seen, issues):
    """Include all dedicated turns, including unsuccessful attempts and manual work."""
    main, cli, system, entries = [], [], [], []
    threads = set()
    reviews = {}
    seen_threads = set()
    for ref in side['turns']:
        key = ref['thread_id'], ref['turn_id']
        if key in seen['turns']:
            issues.add('reused_turn')
            continue
        seen['turns'].add(key)
        seen_threads.add(key[0])
        turn = reader.turns.get(key)
        if not turn:
            issues.add('missing_turn')
            continue
        samples, method = turn.reconcile()
        if turn.issues or method != 'responses' or not samples:
            issues.add('unverified_usage')
        usage = totals(s.usage for s in samples)
        entries.append(dict(**ref, kind=turn.kind, usage=usage, start=turn.start.isoformat(),
                            efforts=sorted(turn.efforts),
                            end=turn.end.isoformat() if turn.end else None,
                            issues=sorted(turn.issues),
                            responses=[dict(id=s.response, model=s.model, usage=s.usage)
                                       for s in samples]))
        if turn.kind == 'chat':
            threads.add(turn.thread)
            if turn.project != side.get('workspace'):
                issues.add('wrong_workspace')
            if turn.efforts != {side.get('reasoning')}:
                issues.add('reasoning_changed')
            if turn.thread in reader.parents:
                issues.add('inherited_history')
            if any(s.model != side.get('model') for s in samples):
                issues.add('model_changed')
            main.extend(s.usage for s in samples)
        elif turn.kind == 'review':
            system.extend(s.usage for s in samples)
        elif turn.kind == 'cli':
            if route == 'direct':
                issues.add('control_has_children')
            if route == 'experiment' and ref.get('review_id'):
                rid = ref['review_id']
                if rid in reviews:
                    issues.add('repeated_review_binding')
                reviews[rid] = tokens(usage)
            else:
                cli.extend(s.usage for s in samples)
        else:
            issues.add('unclassified_response')
    if not threads or not main:
        issues.add('missing_main_chat')
    if seen_threads & seen['threads']:
        issues.add('shared_thread')
    seen['threads'].update(seen_threads)
    if any((t, k) not in seen['turns'] for t, k in reader.turns if t in seen_threads):
        issues.add('omitted_turn')
    if any(owner is None or owner in seen_threads for owner, _, _ in reader.errors):
        issues.add('session_error')
    if side.get('complete_history') is not True or side.get('children_accounted') is not True:
        issues.add('incomplete_history')
    primary = [r for r in entries if r['kind'] == 'chat']
    if (not primary or primary[-1].get('phase') != 'final'
            or any(not r.get('phase') for r in entries)
            or any(not a['end'] or a['end'] > b['start']
                   for a, b in zip(primary, primary[1:]))):
        issues.add('missing_or_unordered_phases')
    if primary and primary[-1]['end'] and any(
            r['kind'] == 'cli' and (
                not r['end'] or r['start'] < primary[0]['start']
                or r['end'] > primary[-1]['end']) for r in entries):
        issues.add('child_outside_run')
    return dict(main=totals(main), extra_cli=totals(cli), system=totals(system),
                turns=entries, review_bindings=reviews)


def graph_receipts(folder, side, seen, issues):
    """Validate shared review receipts and all worker attempts before the stage 28 replay."""
    reviews, attempts, accepted = {}, [], set()
    try:
        for name, result in side['results'].items():
            key = result['graph_id']
            if not ID.fullmatch(key) or key in seen['graphs']:
                raise ValueError('Invalid or reused graph')
            seen['graphs'].add(key)
            root = folder / 'jobs-graphs' / key
            graph = read_object(root / 'graph.json')
            decision = read_object(root / 'decision.json')
            if (graph['graph_id'] != key or graph['base_ref'] != side['base_ref']
                    or decision['patch_sha256'] != result['patch_sha256']):
                issues.add('graph_evidence_changed')
            for node in graph['groups']:
                for run in [*node.get('previous', []), node]:
                    task = run['task_id']
                    if not ID.fullmatch(task) or task in seen['tasks']:
                        raise ValueError('Invalid or reused task')
                    seen['tasks'].add(task)
                    path = Path(run['report_path']).resolve()
                    if not path.is_relative_to(folder.resolve()) or path in seen['reports']:
                        raise ValueError('Unexpected worker report')
                    seen['reports'].add(path)
                    receipt = read_object(path)
                    for index, attempt in enumerate(receipt['attempts'], 1):
                        attempts.append(dict(task_id=task, attempt=index, graph_id=key,
                                             outcome=attempt.get('worker'),
                                             cost_rub=attempt.get('cost_rub')))
                    if (not receipt['attempts'] or not amount(receipt.get('cost_rub'))
                            or receipt.get('cost_incomplete') is not False
                            or any(not amount(a.get('cost_rub')) for a in receipt['attempts'])
                            or round(sum(a['cost_rub'] for a in receipt['attempts']), 6)
                            != round(receipt['cost_rub'], 6)):
                        issues.add('unknown_worker_cost')
            for path in sorted((root / 'review-usage').glob('*.json')):
                usage = tokens(read_object(path))
                if reviews.setdefault(path.stem, usage) != usage:
                    issues.add('conflicting_review')
        if reviews.keys() & seen['reviews']:
            issues.add('reused_review')
        seen['reviews'].update(reviews)
        receipt = read_object(folder / 'comparison.json')
        ids = {g['graph_id'] for g in receipt.get('acceptance', receipt)['graphs']}
        if ids != {g['graph_id'] for g in side['results'].values()}:
            raise ValueError('Graph set changed')
        costs, control = series_costs(folder)
        accepted = {g['graph_id'] for g in costs['graphs'] if g['accepted']}
        if costs['cost_incomplete'] or costs['proxy_rub'] != side.get('api_rub'):
            issues.add('api_cost_mismatch')
        if (costs['review_turns'] != len(reviews)
                or costs['cli_credits'] != totals(reviews.values())['credits']):
            issues.add('review_cost_mismatch')
    except INVALID:
        control = None
        issues.add('incomplete_graph_receipts')
    return reviews, attempts, accepted, control


def acceptance(folder, route, side, count, verified, issues):
    passed = []
    if set(side['results']) != set(names(count)):
        issues.add('different_graphs')
    for name in names(count):
        result = side['results'].get(name, {})
        try:
            patch = (folder / route / (name + '.patch')).read_bytes()
            if not patch or sha256(patch).hexdigest() != result['patch_sha256']:
                raise ValueError('Patch changed')
        except INVALID:
            issues.add('patch_missing_or_changed')
            continue
        codes = result.get('exit_codes', [])
        if (all(result.get(k) is True for k in QUALITY)
                and len(codes) >= 2 and all(type(c) is int and c == 0 for c in codes)
                and result.get('blockers') == [] and result.get('accepted') is True
                and (route == 'direct' or result.get('graph_id') in verified)):
            passed.append(name)
        else:
            issues.add('failed_acceptance')
    return passed


def evaluate_pair(root, reader, pair, plan, seen):
    size = pair['count']
    pid = pair['id']
    if size not in (3, 10) or not re.fullmatch('[a-z0-9_-]{1,64}', pid):
        raise ValueError('Invalid series size or pair ID')
    folder = root / pid
    issues, exceeded = set(), []
    results = {}
    for route in ROUTES:
        side = pair[route]
        if (any(side.get(k) != plan.get(k) or not SHA.fullmatch(str(side.get(k)))
                for k in VERSIONS)
                or not re.fullmatch('[0-9a-f]{40}(?:[0-9a-f]{24})?', str(side.get('base_ref')))
                or side.get('base_ref') != plan.get('base_ref')
                or any(not side.get(k) or side[k] != plan.get(k)
                       for k in ('model', 'reasoning', 'output_format'))):
            issues.add('different_conditions')
        if not side.get('workspace') or side['workspace'] in seen['workspaces']:
            issues.add('workspace_reused')
        seen['workspaces'].add(side.get('workspace'))
        if (side.get('clean_start') is not True or not side.get('features')
                or side.get('independent') is not True):
            issues.add('unverified_start')
        features = side.get('features')
        if (not isinstance(features, list)
                or not all(isinstance(f, str) and f for f in features)
                or (route == 'direct' and features != ['direct'])
                or (route == 'experiment' and 'series' not in features)):
            issues.add('wrong_route')
        for field in (*LIMITS, 'polls', 'summary_bytes'):
            value = side.get(field)
            if not amount(value):
                issues.add('unknown_' + field)
            elif field in LIMITS:
                limit = plan.get('limits', {}).get(field)
                if not amount(limit):
                    issues.add('unknown_limit_' + field)
                elif value > limit:
                    exceeded.append(route + '.' + field)
        if side.get('api_source') not in ('provider', 'estimate', 'none', 'simulation'):
            issues.add('unknown_api_source')
        if side.get('api_source') == 'none' and side.get('api_rub') != 0:
            issues.add('unknown_api_source')
        data = chat(reader, side, route, seen, issues)
        verified = set()
        if route == 'experiment':
            reviews, attempts, verified, control = graph_receipts(folder, side, seen, issues)
            if reviews != data['review_bindings']:
                issues.add('cli_review_mismatch')
            if (not control or tokens(control['usage']) != tokens(results['direct']['main'])
                    or control.get('model') != plan.get('model')
                    or control.get('key') != plan.get('tasks_sha256')):
                issues.add('stage28_control_mismatch')
            data.update(worker_attempts=attempts, reviews=reviews)
        accepted = acceptance(folder, route, side, size, verified, issues)
        # Count each CLI response once, even when several graphs share a receipt.
        cli = round(data['extra_cli']['credits'] + totals(data['review_bindings'].values())['credits'], 8)
        cost = round(data['main']['credits'] + cli, 8)
        results[route] = dict(side, **data, passed=accepted, cli_credits=cli, credits=cost,
                              per_accepted=cost / len(accepted) if accepted else None)
    direct, experiment = results['direct'], results['experiment']
    if pair['first'] not in ROUTES:
        issues.add('invalid_order')
    else:
        first = [r for r in results[pair['first']]['turns'] if r['kind'] == 'chat']
        other = 'experiment' if pair['first'] == 'direct' else 'direct'
        second = [r for r in results[other]['turns'] if r['kind'] == 'chat']
        if not first or not second or not first[-1]['end'] or first[-1]['end'] > second[0]['start']:
            issues.add('overlapping_or_reversed_runs')
    d = direct['main']['credits']
    main = experiment['main']['credits']
    cli, combined = experiment['cli_credits'], experiment['credits']
    if not d:
        issues.add('zero_control')
    if not main:
        issues.add('zero_experiment')
    if len(direct['passed']) != size or direct['passed'] != experiment['passed']:
        issues.add('unequal_or_incomplete_acceptance')
    units = round(d * 10**8)
    return dict(id=pid, count=size, first=pair['first'], **results,
                D=d, M=main, L=cli, E=combined,
                issues=sorted(issues), exceeded=exceeded,
                saving_pct=None if issues else 100 * (units-round(combined*10**8)) / units,
                break_even_main=None if issues else round(d-cli, 8),
                target_main=None if issues else round(.6*d-cli, 8))


def decision(rows, simulated, mechanisms_ok):
    pilot = rows[0] if rows else None
    advance = bool(pilot and pilot['count'] == 3 and not pilot['issues']
                   and not pilot['exceeded'] and pilot['saving_pct'] > 0 and mechanisms_ok)
    ten = rows[1:]
    reasons = []
    if not advance:
        reasons.append('pilot_or_mechanisms_failed')
    if len(ten) < 3:
        reasons.append('insufficient_pairs')
    if any(r['count'] != 10 or r['issues'] for r in ten):
        reasons.append('incomplete_series')
    if any(r['exceeded'] for r in ten):
        reasons.append('limits_exceeded')
    if any(r['first'] not in ROUTES or (i and ten[i-1]['first'] == r['first'])
           for i, r in enumerate(ten)):
        reasons.append('order_not_alternating')
    stats = None
    if ten and not any(r['issues'] or r['count'] != 10 for r in ten):
        # Integer units keep exact threshold comparisons at 40 percent.
        d = sum(round(r['D'] * 10**8) for r in ten)
        e = sum(round(r['E'] * 10**8) for r in ten)
        values = [r['saving_pct'] for r in ten]
        stats = dict(pairs=len(ten), D=d/10**8, E=e/10**8,
                     saving_pct=100*(d-e)/d, median_pct=median(values),
                     range_pct=[min(values), max(values)])
        if e * 5 > d * 3 or stats['median_pct'] < 40:
            reasons.append('below_40_percent')
    eligible = not reasons
    return dict(pilot_passed=advance, ten=stats, reasons=reasons,
                criteria_met=eligible, confirmed=eligible and not simulated,
                status='simulation' if simulated else 'confirmed' if eligible else 'preliminary')


def evaluate(root):
    root = Path(root).resolve()
    spec = read_object(root / 'protocol.json')
    if spec['version'] != 34 or spec['source'] not in ('simulation', 'measured'):
        raise ValueError('Unknown protocol')
    reader = Reader.load(root / 'sessions')
    seen = {k: set() for k in ('threads', 'turns', 'graphs', 'reviews',
                               'tasks', 'reports', 'workspaces')}
    rows = []
    previous_end = None
    for pair in spec['pairs']:
        if any(other['id'] == pair['id'] for other in rows):
            raise ValueError('Repeated pair ID')
        row = evaluate_pair(root, reader, pair, spec['plan'], seen)
        main = [t for route in ROUTES for t in row[route]['turns']
                if t['kind'] == 'chat' and t['end']]
        if main:
            if previous_end and min(t['start'] for t in main) < previous_end:
                row['issues'].append('overlapping_or_reversed_pairs')
                row.update(saving_pct=None, break_even_main=None, target_main=None)
            previous_end = max(t['end'] for t in main)
        rows.append(row)
    simulated = (spec['source'] != 'measured' or spec['plan']['model'].startswith('synthetic-')
                 or any(p[r].get('api_source') == 'simulation' for p in rows for r in ROUTES))
    mechanisms = spec['mechanisms']
    verified = all(mechanisms.get(k, {}).get('ok') is True for k in (
        'waiting', 'mcp', 'resume', 'logs', 'delegation'))
    if reader.turns.keys() - seen['turns']:
        for row in rows:
            row['issues'].append('unassigned_session_turns')
            row.update(saving_pct=None, break_even_main=None, target_main=None)
    uncertain = {'missing_turn', 'omitted_turn', 'reused_turn', 'unverified_usage',
                 'unassigned_session_turns', 'session_error', 'unclassified_response',
                 'missing_main_chat', 'incomplete_history', 'cli_review_mismatch',
                 'repeated_review_binding', 'incomplete_graph_receipts'}
    for row in rows:
        row['usage_complete'] = not uncertain.intersection(row['issues'])
        if not row['usage_complete']:
            # Retain known subtotals in each side without reporting missing usage as zero.
            for key in 'DMLE':
                row[key] = None
            for route in ROUTES:
                row[route]['per_accepted'] = None
    return dict(version=34, plan=spec['plan'], mechanisms=mechanisms, pairs=rows,
                decision=decision(rows, simulated, verified))


def table(result):
    lines = ['| Pair | Accepted D/E | D | M | L | E | Saving | Minutes D/E | API RUB D/E | Interventions D/E | Verdict |',
             '|---|---|---:|---:|---:|---:|---:|---|---|---|---|']
    for row in result['pairs']:
        sides = [row[k] for k in ROUTES]
        accepted = '/'.join(str(len(s['passed'])) for s in sides)
        costs = ' | '.join(f'{row[k]:.6f}' if amount(row[k]) else '?' for k in 'DMLE')
        saving = '—' if row['saving_pct'] is None else f"{row['saving_pct']:.2f}%"
        times = '/'.join(f"{s['seconds']/60:.2f}" if amount(s.get('seconds')) else '?'
                         for s in sides)
        rub = '/'.join(str(s.get('api_rub')) for s in sides)
        actions = '/'.join(str(s.get('interventions')) for s in sides)
        verdict = ', '.join(row['issues'] + row['exceeded']) or result['decision']['status']
        lines.append(f"| {row['id']} | {accepted} | {costs} | {saving} | {times} | "
                     f"{rub} | {actions} | {verdict} |")
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--simulate', type=Path, help='Create a new, offline fixture directory')
    mode.add_argument('--replay', type=Path, help='Only read the protocol and receipts')
    parser.add_argument('--pilot-only', action='store_true')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.simulate:
        import asyncio
        from benchmarks.stage34_sim import simulate

        asyncio.run(simulate(args.simulate, pilot_only=args.pilot_only))
    result = evaluate(args.simulate or args.replay)
    if args.output:
        with args.output.open('x', encoding='utf-8') as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
    print(table(result))
    print(json.dumps(result['decision'], indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
