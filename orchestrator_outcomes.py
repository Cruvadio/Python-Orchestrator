"""Replay autonomous work from sanitized operation, chat and external acceptance evidence."""

import argparse
import json
import math
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

from benchmarks.stage28 import tokens
from benchmarks.summarize import codex_credits
from orchestrator import read_object
from orchestrator_flash_budget import digest, money, read_ledger
from orchestrator_usage import totals


def session_receipt(turn, ids, phase):
    samples, _ = turn.reconcile()
    return {
        'id': turn.thread + '/' + turn.key,
        'kind': 'chat',
        'phase': phase,
        'thread': turn.thread,
        'tasks': ids,
        'usage': totals(s.usage for s in samples) if samples and not turn.issues else None,
    }


def evidence(config, folder, series):
    """Join Flash and unique CLI receipts from the series, never infer cost from attempts."""
    rows = []
    for op, r in read_ledger(config).items():
        if r.get('series') != series or r['state'] == 'released':
            continue
        rows.append(
            {
                'id': op,
                'kind': 'flash',
                'phase': r['phase'],
                'tasks': [r['graph']],
                'node': r['node'],
                'attempt': r['attempt'],
                'job': r['task'],
                'model': r['model'],
                'effort': r['effort'],
                'tokens': r.get('tokens'),
                'status': r['state'],
                'reserved': r['events'][0]['rub'],
                'rub': None if r['reserved'] else r['rub'],
                'history': r['events'],
            }
        )
    path = folder / 'mission-reviews.json'
    for key, r in (read_object(path) if path.exists() else {}).items():
        rows.append(
            {
                'id': key,
                'kind': 'cli',
                'phase': 'review',
                'tasks': sorted(r['patches']),
                'patches': r['patches'],
                'decisions': r.get('decisions'),
                'usage': r.get('usage'),
            }
        )
    return rows


def mission_record(m, history, first, final):
    """Retain the Flash cutoff even after a later handoff, without storing code in the report."""
    s = m.s
    versions = [{k: v for k, v in row.items() if k != 'files'} for row in s['snapshots']]
    if first and (not versions or first['sha'] != versions[-1]['sha']):
        raise ValueError('Wrong Flash snapshot')
    events = s['events']
    return {
        'kind': m.c.kind,
        'series': m.plan['id'],
        'base': m.c.base,
        'contract': digest(m.c.model_dump()),
        'plans': [digest(p) for p in s['versions']],
        'versions': versions,
        'history': history,
        'first': first,
        'final': final,
        'review': s.get('review_turn'),
        'required': s.get('level') == 'independent',
        'status': s['status'],
        'reason': s.get('reason'),
        'operations': s['calls'],
        'repairs': s['repairs'],
        'start': events[0]['at'],
        'end': events[-1]['at'],
    }


def interval_union(intervals):
    total = 0
    end = None
    for start, stop in sorted(intervals):
        if not math.isfinite(start) or not math.isfinite(stop) or stop < start:
            raise ValueError('Invalid interval')
        total += max(0, stop - max(start, end if end is not None else start))
        end = max(stop, end if end is not None else stop)
    return round(total, 6)


def verified(snapshot):
    return bool(
        snapshot
        and snapshot.get('sha')
        and snapshot.get('accepted') is True
        and all(snapshot.get(k) is True for k in ('scope', 'tests', 'regressions', 'review'))
    )


def replay(data):
    if (
        data['version'] != 1
        or data['side'] not in ('D', 'E')
        or data['source'] not in ('simulation', 'measured')
    ):
        raise ValueError('Invalid protocol')
    tasks = data['tasks']
    if not tasks or set(tasks) != set(data['assigned']) or len(tasks) != len(data['assigned']):
        raise ValueError('Missing or duplicated assignment')
    issues = set(data.get('issues', []))
    unique = {}
    for row in data['receipts']:
        key = row['id']
        if not key or not row['tasks'] or set(row['tasks']) - tasks.keys():
            raise ValueError('Unknown receipt scope')
        if key in unique and unique[key] != row:
            issues.add('conflicting_receipt')
        else:
            unique[key] = row
    if set(unique) != set(data['expected']):
        issues.add('unmatched_receipt')
    if set(data['threads']) != {v.get('thread') for v in unique.values() if v['kind'] == 'chat'}:
        issues.add('missing_chat')
    if data.get('inventory_complete') is not True:
        issues.add('unverified_inventory')
    rows = {}
    for key, t in tasks.items():
        history = t['history']
        actors = {e['author'] for e in history if e['type'] in ('edit', 'rewrite')}
        manual = bool(actors - {'flash', 'codex'})
        help_events = [
            e for e in history if e['type'] in ('algorithm', 'manual_resume', 'hint', 'handoff')
        ]
        unknown_author = any(
            e['author'] not in ('flash', 'codex', 'human', 'host') for e in history
        )
        if manual or unknown_author:
            issues.add('unplanned_author')
        if any(
            e['type']
            not in (
                'edit',
                'rewrite',
                'algorithm',
                'manual_resume',
                'hint',
                'resume',
                'review',
                'handoff',
                'submit',
                'stop',
                'diagnosis',
            )
            for e in history
        ):
            issues.add('unknown_event')
        for e in history:
            if e.get('turn') and (e['turn'] not in unique or key not in unique[e['turn']]['tasks']):
                issues.add('missing_turn')
        ops = {r['id'] for r in unique.values() if r['kind'] == 'flash' and key in r['tasks']}
        if ops != set(t.get('operations', [])):
            issues.add('missing_operation')
        first, final = t['first'], t['final']
        flash = (
            verified(first) and first.get('author') == 'flash' and 'flash' in actors and bool(ops)
        )
        accepted = verified(final)
        if first and (first.get('author') != 'flash' or not ops):
            issues.add('invalid_cutoff')
        if final and final.get('author') not in actors:
            issues.add('missing_author')
        if data['side'] == 'E' and final and final.get('author') == 'flash' and first != final:
            issues.add('changed_cutoff')
        if t.get('required'):
            turn = unique.get(t.get('review'), {})
            if flash:
                # The cutoff and a later replacement can have different approvals.
                flash = any(
                    r['kind'] == 'cli'
                    and key in r['tasks']
                    and (r.get('patches') or {}).get(key) == first['sha']
                    and (r.get('decisions') or {}).get(key) == 'pass'
                    for r in unique.values()
                )
            if (
                not final
                or turn.get('kind') != 'cli'
                or key not in turn['tasks']
                or (turn.get('patches') or {}).get(key) != final['sha']
                or (turn.get('decisions') or {}).get(key) != 'pass'
            ):
                accepted = False
                issues.add('missing_approval')
        handoff = data['side'] == 'E' and 'codex' in actors
        rows[key] = {
            'kind': t['kind'],
            'started': t.get('start') is not None,
            'finished': t.get('end') is not None,
            'accepted': accepted,
            'flash': flash,
            'autonomous': bool(
                flash
                and accepted
                and not help_events
                and not unknown_author
                and actors == {'flash'}
                and first == final
            ),
            'codex': handoff,
            'rewrite': handoff
            and any(e['type'] == 'rewrite' and e['author'] == 'codex' for e in history),
            'manual': manual,
            'interventions': len(help_events)
            + sum(
                data['side'] == 'E' and e['author'] != 'flash' and e['type'] in ('edit', 'rewrite')
                for e in history
            ),
            'independent': bool(t.get('review') and t['review'] in unique),
            'reason': t.get('reason'),
        }

    def aggregate(ids, receipts):
        counts = {
            k: sum(int(rows[i][k]) for i in ids)
            for k in (
                'started',
                'finished',
                'accepted',
                'flash',
                'autonomous',
                'codex',
                'manual',
                'rewrite',
                'independent',
                'interventions',
            )
        }
        credits = Counter()
        chats = Counter()
        repair_credits = 0
        phases = defaultdict(Decimal)
        missing = []
        for r in receipts:
            try:
                if r['kind'] == 'flash':
                    price = money(r['rub'])
                    phases[r['phase']] += price
                elif r['kind'] in ('cli', 'chat'):
                    usage = tokens(r['usage'])
                    if usage['input_tokens'] <= 0:
                        raise ValueError('Missing input')
                    amount = codex_credits(usage)
                    credits[r['kind']] += amount
                    if r['kind'] == 'chat':
                        chats[r['thread']] += amount
                    if r['phase'] in ('handoff', 'rewrite', 'codex_repair'):
                        repair_credits += amount
                else:
                    raise ValueError('Unknown source')
            except (TypeError, KeyError, ValueError):
                missing.append(r['id'])
        if missing:
            issues.add('missing_usage')
        rub = sum(phases.values(), Decimal(0))
        total = round(sum(credits.values()), 8)
        accepted = counts['accepted']
        spans = []
        for i in ids:
            if not rows[i]['finished'] or not rows[i]['started']:
                continue
            start, end = tasks[i]['start'], tasks[i]['end']
            cursor = start
            for a, b in sorted(tasks[i].get('waiting', [])):
                if not start <= a <= b <= end:
                    raise ValueError('Wait outside task')
                if a > cursor:
                    spans.append((cursor, a))
                cursor = max(cursor, b)
            spans.append((cursor, end))
        waits = [w for i in ids for w in tasks[i].get('waiting', [])]
        return dict(
            assigned=len(ids),
            **counts,
            known_rub=str(rub),
            known_credits=total,
            rub_by_phase={k: str(v) for k, v in phases.items()},
            chat=round(credits['chat'], 8),
            by_chat={k: round(v, 8) for k, v in chats.items()},
            codex_repair_credits=round(repair_credits, 8),
            cli=round(credits['cli'], 8),
            missing=missing,
            work_seconds=interval_union(spans),
            waiting_seconds=interval_union(waits),
            per_accepted=None
            if missing or not accepted
            else {'rub': str(rub / accepted), 'credits': round(total / accepted, 8)},
        )

    groups = defaultdict(list)
    for k, v in rows.items():
        groups[v['kind']].append(k)
    shared = [r for r in unique.values() if len({rows[i]['kind'] for i in r['tasks']}) > 1]
    classes = {
        name: aggregate(ids, [r for r in unique.values() if set(r['tasks']) <= set(ids)])
        for name, ids in groups.items()
    }
    for k, group in classes.items():
        if any(set(groups[k]) & set(r['tasks']) for r in shared):
            group['per_accepted'] = None
            group['shared'] = True
    summary = aggregate(list(tasks), unique.values())
    summary['elapsed_seconds'] = interval_union([(data['start'], data['end'])])
    if issues:
        summary['per_accepted'] = None
        for row in classes.values():
            row['per_accepted'] = None
    return {
        'source': data['source'],
        'side': data['side'],
        'pair': data['pair'],
        'tasks': rows,
        'totals': summary,
        'classes': classes,
        'shared': aggregate([], shared),
        'issues': sorted(issues),
        'complete': not issues and summary['finished'] == len(tasks),
        'outside': data.get('outside', {}),
    }


def legacy():
    from benchmarks import stage41_report

    result = []
    for i, tag in enumerate(['', '-v2', '-v3', '-v4'], 1):
        path = Path(stage41_report.__file__).with_name('stage41-pilot' + tag + '.json')
        known = stage41_report.replay(read_object(path))
        result.append(
            dict(
                version=i,
                **{k: known[k] for k in ('D', 'E', 'M', 'L', 'rub', 'accepted')},
                autonomous=None,
                flash=None,
                handoff=None,
                saving=None,
            )
        )
    return result


def view(report):
    lines = [f'{report["pair"]} / {report["side"]} · {report["source"]}']
    for name, row in [('Все', report['totals']), *report['classes'].items()]:
        lines.append(
            f'{name} · назначено {row["assigned"]}, начато {row["started"]}, завершено {row["finished"]}, принято {row["accepted"]}'
        )
        if report['side'] == 'E':
            lines.append(
                ' · '.join(
                    f'{label} {row[k]}/{row["assigned"]}'
                    for k, label in [
                        ('autonomous', 'Автономно'),
                        ('flash', 'Прошли до передачи'),
                        ('codex', 'Передано Codex'),
                        ('rewrite', 'Переписано'),
                    ]
                )
            )
        lines.append(
            f'Чаты {row["chat"]} · CLI {row["cli"]} · известно {row["known_rub"]} ₽ · работа {row["work_seconds"]} с · ожидание {row["waiting_seconds"]} с · вмешательств {row["interventions"]}'
        )
        cost = row['per_accepted']
        lines.append(
            'На принятое поручение '
            + (f'{cost["rub"]} ₽ и {cost["credits"]} кр.' if cost else 'нет полной оценки')
        )
        lines.append('По фазам, ₽  ' + json.dumps(row['rub_by_phase'], ensure_ascii=False))
    lines.append(
        f'Общие для классов расходы {report["shared"]["known_credits"]} кр. и {report["shared"]["known_rub"]} ₽'
    )
    lines.append(
        'Неполные данные — ' + ', '.join(report['issues'])
        if report['issues']
        else 'Квитанции сверены'
    )
    return '\n'.join(lines)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('file', type=Path, nargs='?')
    args = parser.parse_args()
    print(
        json.dumps(
            replay(read_object(args.file)) if args.file else legacy(), indent=2, ensure_ascii=False
        )
    )
