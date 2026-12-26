"""Compare two local Codex periods. No provider, agent or job execution."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
import ntpath
from pathlib import Path

from orchestrator_usage import Aliases, KINDS, Reader, export, totals, window
from orchestrator_usage_links import Ledger


PERIODS = {'custom': 'Интервал', 'day': 'День', 'week': 'Неделя', 'month': 'Месяц'}
ROOT = Path(__file__).resolve().parents[1]
SIGNALS = {
    'waiting': ('Ожидание', 'Увеличить время ожидания', 'Сравнить число опросов и задержку'),
    'consecutive_reads': ('Чтения подряд', 'Сохранить выборку контекста',
                          'Сравнить новый вход и полноту проверки'),
    'large': ('Новый вход ≥ 50 000', 'Ограничить выборку файлов',
              'Сравнить токены и результаты тех же тестов'),
    'full': ('Полный ответ', 'Начать с краткого ответа',
             'Сравнить байты с учётом дочитываний'),
    'diagnostics': ('Диагностика', 'Запрашивать первый сбой',
                    'Сверить диагноз и число повторных проверок'),
    'resume': ('Восстановление', 'Обновить контрольную точку',
               'Сравнить новый вход при одинаковом состоянии репозитория'),
    'repeated': ('Повторные опросы', 'Проверить длинное ожидание',
                 'Повторить на том же сценарии и сравнить кредиты и время'),
}


def local(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('Specify an ISO timestamp with UTC offset')
    return value.astimezone(timezone(value.utcoffset()))


def intervals(period, start, end=None):
    """Return adjacent half-open intervals in one explicit fixed offset."""
    start = local(start)
    if period == 'custom':
        end = local(end)
        window(start, end)
        if start.utcoffset() != end.utcoffset():
            raise ValueError('Use one offset')
    else:
        start = start.replace(hour=0, minute=0, second=0, microsecond=0)
        if period == 'month':
            start = start.replace(day=1)
            return ((start - timedelta(days=1)).replace(day=1), start,
                    (start + timedelta(days=31)).replace(day=1))
        if period == 'week':
            start -= timedelta(days=start.weekday())
        elif period != 'day':
            raise ValueError('Invalid period')
        end = start + timedelta(days=7 if period == 'week' else 1)
    return start - (end - start), start, end


def inside(project, root):
    base = ntpath.normcase(ntpath.normpath(root))
    path = ntpath.normcase(ntpath.normpath(project))
    return path == base or path.startswith(base + '\\')


def divide(amount, count):
    return amount / count if count and amount is not None else None


def change(a, b):
    delta = round(b - a, 12) if None not in (a, b) else None
    return dict(delta=delta, percent=delta / a * 100 if a and a > 0 and b is not None else None)


def breakdown(usage):
    cached = usage['cached_input_tokens']
    return dict(new=totals([dict(input_tokens=usage['new_input_tokens'])])['credits'],
                cached=totals([dict(input_tokens=cached, cached_input_tokens=cached)])['credits'],
                output=totals([dict(output_tokens=usage['output_tokens'])])['credits'])


def ranks(rows, field):
    groups = defaultdict(list)
    for row in rows:
        groups[row[field]].append(row)
    result = []
    for key, group in groups.items():
        usage = totals({k: r[k] for k in ('input_tokens', 'cached_input_tokens',
                                           'output_tokens', 'reasoning_output_tokens')}
                       for r in group)
        result.append(dict(name=key, turns=len(group), responses=sum(r['responses'] for r in group),
                           **usage))
    return sorted(result, key=lambda r: -r['credits'])


def signals(reader, rows, start, end, model):
    buckets = defaultdict(list)
    for row in rows:
        counts = Counter()
        turn = reader.turns[row['thread'], row['turn']]
        for sample in turn.records:
            if not start <= sample.at < end or (model and model != sample.model):
                continue
            tags = set(sample.flags).intersection(SIGNALS)
            if sample.wait:
                tags.add('waiting')
            if sample.repeated:
                tags.add('repeated')
            if sample.usage['input_tokens'] - sample.usage['cached_input_tokens'] >= 50_000:
                tags.add('large')
            if tags:
                counts.update(sorted(tags))
                for tag in tags | {'unique'}:
                    buckets[tag].append(sample.usage)
        row['signals'] = dict(counts)
    return {k: dict(responses=len(buckets[k]), credits=totals(buckets[k])['credits'])
            for k in (*SIGNALS, 'unique')}


def exchange(calls, rows):
    items = list(calls.values())
    sizes = [c['input_bytes'] for c in items if c['input_bytes'] is not None]
    details = [c['detail'] for c in items if c['detail'] is not None]
    return dict(calls=len(items), linked=sum(c['linked'] for c in items),
                turns_with_calls=sum(bool(r['calls']) for r in rows),
                unbound=sum(not c['linked'] for c in items),
                failed=sum(c['failed'] for c in items),
                polls=sum(c['phase'] == 'waiting' for c in items),
                by_tool=dict(Counter(c['tool'] for c in items)),
                text_bytes=sum(c['text_bytes'] for c in items),
                input_bytes=sum(sizes) if sizes else None, input_known=len(sizes),
                details=sum(details) if details else None, detail_known=len(details))


def differences(a, b):
    """Keep unknown quantities distinct from measured zeros in the local export."""
    result = {}
    for group in ('costs', 'cohort', 'mcp'):
        left, right = a[group], b[group]
        result[group] = {k: change(left[k], right[k]) for k in left
                         if k not in ('series', 'by_tool')}
    result['by_tool'] = {k: change(a['mcp']['by_tool'].get(k, 0), b['mcp']['by_tool'].get(k, 0))
                         for k in sorted(a['mcp']['by_tool'].keys() | b['mcp']['by_tool'].keys())}
    result['responses'] = change(a['responses'], b['responses'])
    result['turns'] = change(len(a['report']['turns']), len(b['report']['turns']))
    return result


def in_scope(row, filters):
    return (row['thread'] not in filters['exclude']
            and all(not filters[k] or filters[k] == row[k] for k in ('thread', 'project', 'kind'))
            and (not filters['model'] or filters['model'] in row['models']))


def link_issues(operations, owners, bindings):
    """Keep defects local to the series that actually share a receipt or binding."""
    invalid = defaultdict(set)
    calls = operations['calls']
    for binding in bindings:
        sid = binding['series_id']
        key = binding['thread_id'], binding['turn_id']
        if owners.get(key) != sid:
            invalid[sid].add('missing_bound_turn')
        for cid in binding.get('call_ids', []):
            if cid not in calls:
                invalid[sid].add('missing_mcp_receipt')
            elif calls[cid]['series'] != sid:
                invalid[sid].add('mcp_binding_conflict')
                invalid[calls[cid]['series']].add('mcp_binding_conflict')
    seen = {}
    for op in operations['series']:
        sid = op['id']
        for field, reason in [('tasks', 'shared_worker_task'), ('graphs', 'shared_graph'),
                              ('reviews', 'shared_review')]:
            for key in op[field]:
                other = seen.setdefault((field, key), sid)
                if other != sid:
                    invalid[sid].add(reason)
                    invalid[other].add(reason)
    return invalid


def cohort(full, filters, bindings, start, end):
    """Assign whole turns and whole operations once, independently of response dates."""
    selected, groups = [], defaultdict(list)
    review = {(b['thread_id'], b['turn_id']): b.get('review_id') for b in bindings}
    for row in full['turns']:
        if row['series']:
            groups[row['series']].append(row)
        if (row['duration_seconds'] is not None and start <= local(row['end']) < end
                and in_scope(row, filters)):
            selected.append(row)

    def usable(row):
        return not row['issues'] and (not filters['model'] or row['models'] == [filters['model']])

    finished = [r for r in selected if usable(r)]
    credits = round(sum(r['credits'] for r in finished), 8)
    owners = {(r['thread'], r['turn']): r['series'] for r in full['turns']}
    invalid = link_issues(full['operations'], owners, bindings)
    unlinked = {c['series'] for c in full['operations']['calls'].values()
                if not c['linked'] or owners.get((c['thread'], c['turn'])) != c['series']}
    ops = []
    for op in full['operations']['series']:
        if (op['kind'] != 'series' or op['finished_at'] is None
                or not start.timestamp() <= op['finished_at'] < end.timestamp()):
            continue
        rows = groups[op['id']]
        matching = [r for r in rows if in_scope(r, filters)]
        if any(filters.values()) and not matching:
            continue
        reviews = [review.get((r['thread'], r['turn'])) for r in rows if r['kind'] == 'cli']
        problems = invalid[op['id']]
        reasons = sorted(problems)
        if op['id'] in unlinked or not any(r['kind'] == 'chat' for r in rows):
            reasons.append('missing_link')
        if op['incomplete'] or op['accepted'] is None:
            reasons.append('unverified_cost_or_acceptance')
        if len(matching) != len(rows) or not all(usable(r) for r in rows):
            reasons.append('partial_or_invalid_turns')
        if len(reviews) != len(op['reviews']) or set(reviews) != op['reviews'].keys():
            reasons.append('unverified_cli')
        identifiable = len(matching) == len(rows) and not problems & {'shared_worker_task', 'shared_graph'}
        ops.append(dict(id=op['id'], verified=not reasons, issues=reasons, accepted=op['accepted'],
                        credits=op['chat_credits'], rub=op['proxy_rub'] if identifiable else None,
                        attempts=op['attempts'], wait=op['measured_wait_seconds'],
                        reviews=op['review_turns'], review_credits=op['review_credits']))
    known = [op['rub'] for op in ops if op['rub'] is not None]
    verified = [op for op in ops if op['verified']]
    accepted = sum(op['accepted'] for op in verified)
    amount = round(sum(op['credits'] for op in verified), 8)
    return dict(finished=len(finished), endings=len(selected), turn_credits=credits,
                per_turn=divide(credits, len(finished)), series=ops, verified=len(verified),
                accepted=accepted if verified else None, task_credits=amount if verified else None,
                per_task=divide(amount, accepted), rub=round(sum(known), 6) if known else None,
                rub_known=len(known), rub_per_task=divide(sum(op['rub'] for op in verified), accepted))


def side(reader, full, jobs, bindings, filters, start, end):
    report = reader.report(start, end, jobs=jobs, bindings=bindings, **filters)
    rows = report['turns']
    ops = report.pop('operations')
    mcp = exchange(ops['calls'], rows)
    # Stage 31 includes every related series, even those ending outside this window.
    # Only the completion cohort below carries whole-series costs.
    return dict(start=start.isoformat(), end=end.isoformat(), seconds=(end-start).total_seconds(),
                report=report, responses=sum(r['responses'] for r in rows),
                deltas=sum(r['samples'] for r in rows if r['method'] == 'deltas'),
                projects=ranks(rows, 'project'), chats=ranks(rows, 'thread'),
                costs=breakdown(report['totals']), mcp=mcp,
                signals=signals(reader, rows, start, end, filters['model']),
                cohort=cohort(full, filters, bindings, start, end))


def experiment(protocol):
    if not protocol:
        return dict(status='absent', confirmed=False)
    from benchmarks.stage34 import evaluate

    root = Path(protocol).resolve()
    if (root / 'state.json').exists() or (root / 'plan.json').exists():
        from benchmarks.stage40_audit import audit

        validation = audit(root)
        valid = validation.get('complete') and not validation['issues'] and not validation['interrupted']
        return dict(status='simulation', confirmed=False, protocol=str(root / 'protocol.json'),
                    scope='orders', model='synthetic-codex', ten=validation.get('ten') if valid else None,
                    evidence_valid=bool(valid))
    result = evaluate(protocol)
    verdict = result['decision']
    return dict(status=verdict['status'], confirmed=verdict['confirmed'],
                protocol=str(Path(protocol).resolve() / 'protocol.json'),
                scope='orders', model=result['plan']['model'], ten=verdict['ten'])


def compare(reader, start, end=None, *, period='custom', jobs=None, bindings=(),
            exclude=(), exclude_orchestrator=False, project=None, thread=None,
            kind=None, model=None, protocol=None):
    low, middle, high = intervals(period, start, end)
    blocked = set(exclude) - {''}
    if exclude_orchestrator:
        blocked.update(t.thread for t in reader.turns.values() if inside(t.project, ROOT))
    filters = dict(project=project or None, thread=thread or None, model=model or None,
                   kind=kind or None, exclude=sorted(blocked))
    if kind and kind not in KINDS:
        raise ValueError('Unknown kind')
    ledger = Ledger(jobs) if jobs else None
    full = reader.report(datetime.min.replace(tzinfo=timezone.utc),
                         datetime.max.replace(tzinfo=timezone.utc), jobs=ledger, bindings=bindings)
    a, b = [side(reader, full, ledger, bindings, filters, s, e)
            for s, e in ((low, middle), (middle, high))]
    projects_a, projects_b = ({r['name'] for r in part['projects']} for part in (a, b))
    hints = [dict(signal=k, **values, action=SIGNALS[k][1], check=SIGNALS[k][2])
             for k, values in b['signals'].items() if k in SIGNALS and values['responses']]
    hints.sort(key=lambda item: -item['credits'])
    repeated = b['signals']['repeated']
    return dict(version=39, period=period, offset=str(middle.tzinfo), filters=filters,
                exclude_orchestrator=exclude_orchestrator, receipts=bool(ledger),
                A=a, B=b, added=sorted(projects_b - projects_a), removed=sorted(projects_a - projects_b),
                observed=change(a['report']['totals']['credits'], b['report']['totals']['credits']),
                changes=differences(a, b),
                hints=hints, scenario=dict(signal='repeated', fraction=0.5,
                                          responses=repeated['responses'],
                                          credits=repeated['credits'] / 2),
                experiment=experiment(protocol))


def anonymous(result):
    alias = Aliases()
    out = dict(result)
    for key in ('A', 'B'):
        part = result[key]
        report = export(part['report'], alias)
        series = [dict(op, id=alias('series', op['id'])) for op in part['cohort']['series']]
        out[key] = dict(part, report=report, cohort=dict(part['cohort'], series=series),
                        projects=ranks(report['turns'], 'project'), chats=ranks(report['turns'], 'thread'))
    for field in ('added', 'removed'):
        out[field] = [alias('project', p) for p in result[field]]
    filters = result['filters']
    out['filters'] = {k: alias(k, filters[k]) for k in ('project', 'thread', 'model')}
    out['filters'].update(kind=filters['kind'], exclude=[alias('thread', t) for t in filters['exclude']])
    trial = result['experiment']
    if 'protocol' in trial:
        out['experiment'] = dict(trial, protocol='protocol-1', model=alias('model', trial['model']))
    return out


def write_report(result, path):
    Path(path).write_text(json.dumps(anonymous(result), indent=2, ensure_ascii=False,
                                     allow_nan=False) + '\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sessions', type=Path, required=True)
    for key in ('jobs', 'bindings', 'protocol', 'output'):
        parser.add_argument('--' + key, type=Path)
    parser.add_argument('--period', choices=PERIODS, default='custom')
    parser.add_argument('--start', required=True)
    parser.add_argument('--end')
    parser.add_argument('--exclude', action='append', default=[])
    parser.add_argument('--exclude-orchestrator', action='store_true')
    for key in ('project', 'thread', 'model'):
        parser.add_argument('--' + key)
    parser.add_argument('--kind', choices=KINDS)
    args = vars(parser.parse_args())
    output = args.pop('output')
    sessions = args.pop('sessions')
    bindings = args.pop('bindings')
    try:
        links = json.loads(bindings.read_bytes()) if bindings else []
        report = compare(Reader.load(sessions), bindings=links, **args)
        if output:
            write_report(report, output)
        else:
            print(json.dumps(anonymous(report), indent=2, allow_nan=False))
    except (ValueError, KeyError, TypeError, AttributeError, OSError, OverflowError):
        parser.error('Check directories, protocol, filters and ISO timestamps with a common offset')


if __name__ == '__main__':
    main()
