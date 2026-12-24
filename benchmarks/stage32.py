"""Offline paired replay of history continuation vs a clean chat after a checkpoint."""

import argparse
from collections import defaultdict
import json
from math import isfinite
from pathlib import Path
import re
from statistics import median

from orchestrator_usage import Reader, totals


PHASES = ('save', 'verify', 'reread', 'work', 'review', 'repair')
GROUP = ('repo', 'task_class', 'model', 'long_history', 'pause')


def pause_group(seconds):
    if type(seconds) is not int or seconds < 0:
        return None
    if seconds < 300:
        return 'short'
    if seconds >= 3600:
        return 'hour_plus'
    return None


def side(reader, plan, resume, used):
    """Charge whole turns. System reviews are shown outside the experiment."""
    costs = defaultdict(list)
    main, children, service = [], [], []
    selected = set()
    threads = defaultdict(list)
    phases = []
    first = None
    gap = None
    models = set()
    errors = set()
    for ref in plan['turns']:
        key = ref['thread_id'], ref['turn_id']
        if key in used:
            raise ValueError('Repeated experimental turn')
        used.add(key)
        selected.add(key)
        turn = reader.turns.get(key)
        phase = ref['phase']
        if not turn or phase not in PHASES:
            errors.add('missing_turn_or_phase')
            continue
        samples, method = turn.reconcile()
        if turn.issues or method != 'responses':
            errors.add('incomplete_usage')
        if turn.kind == 'review':
            service.extend(s.usage for s in samples)
            continue
        if turn.kind == 'cli':
            if not resume:
                errors.add('control_has_children')
            children.extend(s.usage for s in samples)
        elif turn.kind == 'chat':
            threads[turn.thread].append(turn)
            phases.append(phase)
            if phase != 'save' and samples and first is None:
                first = totals([samples[0].usage])
            models.update(s.model for s in samples)
            main.extend(s.usage for s in samples)
        else:
            errors.add('unknown_source')
        costs[phase].extend(s.usage for s in samples)
    if resume:
        if (len(threads) != 2 or not {'save', 'verify', 'reread', 'work'} <= set(phases)
                or phases[0] != 'save' or phases.index('verify') > phases.index('reread')
                or phases.index('reread') > phases.index('work')):
            errors.add('missing_handoff_cost')
        elif any((ref['phase'] == 'save') != (ref['thread_id'] == next(iter(threads)))
                 for ref in plan['turns'] if ref['thread_id'] in threads):
            errors.add('wrong_handoff_thread')
        else:
            fresh = list(threads)[1]
            start = threads[fresh][0].start
            old = next(iter(threads))
            if threads[old][-1].end:
                gap = int((start - threads[old][-1].end).total_seconds())
            if (phases[phases.count('save')] != 'verify'
                    or threads[old][-1].end is None or threads[old][-1].end > start
                    or fresh in reader.parents or any(
                    t.thread == fresh and t.start < start for t in reader.turns.values())):
                errors.add('not_a_clean_chat')
            if any(t.thread == old and threads[old][-1].start < t.start <= start
                   for t in reader.turns.values()):
                errors.add('incomplete_turn_range')
    elif len(threads) != 1 or 'work' not in phases or 'save' in phases:
        errors.add('invalid_control')
    for thread, turns in threads.items():
        starts = [t.start for t in turns]
        if starts != sorted(starts) or any(
                t.thread == thread and starts[0] <= t.start <= starts[-1]
                and (thread, t.key) not in selected for t in reader.turns.values()):
            errors.add('incomplete_turn_range')
    if threads:
        old = next(iter(threads))
        start = threads[old][0].start
        prior = max((t.end for t in reader.turns.values()
                     if t.thread == old and t.end and t.end <= start
                     and t.key != threads[old][0].key), default=None)
        if not prior:
            errors.add('missing_prior_history')
        elif not resume:
            gap = int((start - prior).total_seconds())
    if any(owner is None or owner in threads for owner, _, _ in reader.errors):
        errors.add('unverified_session')
    if len(models) != 1 or 'unknown' in models:
        errors.add('model_changed_or_unknown')
    if not first or not main:
        errors.add('missing_first_response')
    return dict(
        credits=totals(main + children)['credits'], main_credits=totals(main)['credits'],
        cli_credits=totals(children)['credits'], system_credits=totals(service)['credits'],
        phases={k: totals(v)['credits'] for k, v in costs.items()},
        first_response=first, pause_seconds=gap, issues=sorted(errors),
        model=next(iter(sorted(models)), None),
    )


def compare(reader, pairs, *, measured=False):
    results = []
    groups = defaultdict(list)
    used = set()
    for pair in pairs:
        direct, transfer = pair['continue'], pair['resume']
        left = side(reader, direct, False, used)
        right = side(reader, transfer, True, used)
        issues = set(left['issues'] + right['issues'])
        pause = pause_group(pair['pause_seconds'])
        if not pause:
            issues.add('unsupported_pause')
        if any(pause_group(s['pause_seconds']) != pause for s in (left, right)):
            issues.add('different_pause_groups')
        if left['model'] != right['model']:
            issues.add('different_models')
        for field in ('state_sha256', 'decisions_sha256', 'result_sha256'):
            if (not re.fullmatch(r'[0-9a-f]{64}', direct[field])
                    or direct[field] != transfer[field]):
                issues.add('mismatch_' + field)
        if direct['accepted'] is not True or transfer['accepted'] is not True:
            issues.add('acceptance_failed')
        if not left['credits']:
            issues.add('empty_control')
        if type(pair['long_history']) is not bool:
            raise ValueError('Specify history class')
        if any(not isinstance(pair[k], str) or not pair[k] for k in ('repo', 'task_class')):
            raise ValueError('Expected repository and task class')
        row = dict(repo=pair['repo'], task_class=pair['task_class'], pause=pause,
                   long_history=pair['long_history'], model=left['model'],
                   control=left, transfer=right, issues=sorted(issues),
                   first_new_within_target=(right['first_response']['new_input_tokens'] <= 50000
                                            if right['first_response'] and pair['long_history']
                                            else None),
                   saving_pct=None if issues else round(
                       100 * (1 - right['credits'] / left['credits']), 6))
        results.append(row)
        groups[tuple(row[k] for k in GROUP)].append(row)
    summaries = []
    for group, rows in groups.items():
        data = dict(zip(GROUP, group), pairs=len(rows))
        if any(r['issues'] for r in rows):
            data.update(choice='user', reason='incomplete_or_unequal_pairs')
        else:
            direct = sum(r['control']['credits'] for r in rows)
            transfer = sum(r['transfer']['credits'] for r in rows)
            savings = [r['saving_pct'] for r in rows]
            data.update(control_credits=round(direct / len(rows), 8),
                        transfer_credits=round(transfer / len(rows), 8),
                        saving_pct=round(100 * (1 - transfer / direct), 6),
                        median_pct=median(savings), range_pct=[min(savings), max(savings)])
            if data['saving_pct'] > 0 and data['median_pct'] > 0:
                data.update(choice='resume', reason='lower_total_with_handoff')
            elif data['saving_pct'] < 0 and data['median_pct'] < 0:
                data.update(choice='continue', reason='history_costs_less')
            else:
                data.update(choice='user', reason='tie_or_mixed_results')
        summaries.append(data)
    synthetic = any(g['model'].startswith('synthetic-') for g in summaries)
    return dict(version=32, measured=measured and not synthetic, pairs=results,
                groups=summaries)


def forecast(path, repo, task_class, pause_seconds, model, long_history, stale):
    """Only explicit measured observations can affect a real suggestion."""
    if stale:
        return dict(choice='user', reason='stale_checkpoint')
    group = (repo, task_class, model, long_history, pause_group(pause_seconds))
    if None not in group and not model.startswith('synthetic-'):
        try:
            report = json.loads(path.read_bytes())
            if report['version'] == 32 and report['measured'] is True:
                matches = [r for r in report['groups'] if tuple(r[k] for k in GROUP) == group]
                if len(matches) == 1:
                    row, = matches
                    if row['choice'] == 'user':
                        return dict(choice='user', reason='inconclusive_pairs')
                    direct, transfer = row['control_credits'], row['transfer_credits']
                    if (type(row['pairs']) is int and row['pairs'] > 0
                            and type(row['median_pct']) in (int, float)
                            and isfinite(row['median_pct'])
                            and all(type(v) in (float, int) and isfinite(v) and v > 0
                                    for v in (direct, transfer))
                            and direct != transfer):
                        move = direct > transfer
                        if (row['choice'] == ('resume' if move else 'continue')
                                and row['median_pct'] * (1 if move else -1) > 0):
                            return dict(choice=row['choice'], pairs=row['pairs'],
                                        control_credits=direct, transfer_credits=transfer,
                                        saving_pct=round(100 * (1 - transfer / direct), 4),
                                        reason='lower_total_with_handoff' if move
                                        else 'history_costs_less')
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            pass
    return dict(choice='user', reason='no_comparable_observations')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sessions', type=Path, required=True)
    parser.add_argument('--pairs', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--measured', action='store_true',
                        help='Only for independently verified real pairs, never simulations')
    args = parser.parse_args()
    pairs = json.loads(args.pairs.read_bytes())
    result = compare(Reader.load(args.sessions), pairs, measured=args.measured)
    text = json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False)
    if args.output:
        args.output.write_text(text + '\n', encoding='utf-8')
    else:
        print(text)


if __name__ == '__main__':
    main()
