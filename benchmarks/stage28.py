"""Local chat + graph accounting. No prompts, tool outputs or model calls."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
from math import isfinite
import os
from pathlib import Path
import re
from uuid import UUID

from benchmarks.summarize import codex_credits
from orchestrator import read_object
from orchestrator_graph_costs import costs


FIELDS = ('input_tokens', 'cached_input_tokens', 'output_tokens',
          'reasoning_output_tokens', 'cache_write_input_tokens')


def session_file(thread=None):
    thread = thread or os.environ.get('CODEX_THREAD_ID')
    if not thread or str(UUID(thread)) != thread:
        raise ValueError('Specify a local Codex thread UUID')
    home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    sessions = (home / 'sessions').resolve()
    files = list(sessions.glob(f'*/*/*/rollout-*-{thread}.jsonl'))
    if len(files) != 1 or files[0].resolve() != files[0]:
        raise ValueError('Expected exactly one local session log')
    return files[0]


def stamp(text):
    # Windows timestamps can have seven fractional digits, Python 3.10 needs six.
    text = re.sub(r'\.(\d+)(?=Z|[+-]|$)', lambda m: '.' + m[1][:6].ljust(6, '0'),
                  text, count=1)
    value = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('Specify a timezone for each boundary')
    return value.astimezone(timezone.utc)


def tokens(value):
    if not isinstance(value, dict) or not set(FIELDS[:3]) <= value.keys():
        raise ValueError('Missing token counters')
    result = {k: value.get(k, 0) for k in FIELDS}
    if (any(type(n) is not int or n < 0 for n in result.values())
            or result['cached_input_tokens'] > result['input_tokens']
            or result['reasoning_output_tokens'] > result['output_tokens']):
        raise ValueError('Inconsistent token counters')
    return result


def quota(snapshot):
    if not snapshot or snapshot.get('limit_id', 'codex') != 'codex':
        return {}
    return {key: (row['window_minutes'], row['resets_at'], row['used_percent'])
            for key in ('primary', 'secondary')
            if (row := snapshot.get(key))
            and all(isinstance(row.get(k), (int, float))
                    for k in ('window_minutes', 'resets_at', 'used_percent'))}


def read_turns(path):
    """Use cumulative deltas. Duplicate telemetry and reasoning are not extra usage."""
    turns = {}
    active = previous = None
    rates = {}
    with path.open('rb') as stream:
        for line in stream:
            if not any(k in line for k in (b'event_msg', b'turn_context', b'compacted')):
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                if not line.endswith(b'\n'):
                    break
                raise ValueError('Malformed session event') from None
            kind = event.get('type')
            if kind not in ('event_msg', 'turn_context', 'compacted'):
                continue
            data = event.get('payload') or {}
            if kind == 'event_msg':
                kind = data.get('type')
            if kind == 'task_started':
                key = data['turn_id']
                if key in turns:
                    raise ValueError('Repeated turn ID')
                active = turns[key] = {
                    'id': key, 'start': event['timestamp'], 'end': None,
                    'samples': [], 'models': [], 'before': rates,
                    'after': {}, 'compactions': 0, 'error': None,
                }
            elif kind in ('task_complete', 'turn_aborted'):
                if active and active['id'] == data.get('turn_id'):
                    if kind == 'task_complete':
                        active['end'] = event['timestamp']
                    active = None
            elif active and kind == 'turn_context':
                model = data.get('model')
                if model and model not in active['models']:
                    active['models'].append(model)
            elif active and kind == 'compacted':
                active['compactions'] += 1
            elif kind == 'token_count' and data.get('info'):
                info = data['info']
                current = info.get('total_token_usage')
                observed = quota(data.get('rate_limits'))
                if observed:
                    rates = observed
                    if active:
                        active['after'] = observed
                if active and current != previous:
                    try:
                        total = tokens(current)
                        last = tokens(info.get('last_token_usage'))
                        if info.get('last_usage_includes_reasoning') is False:
                            raise ValueError('Non-inclusive reasoning counters')
                        base = tokens(previous) if previous else dict.fromkeys(FIELDS, 0)
                        if any(total[k] - base[k] != last[k] for k in FIELDS):
                            raise ValueError('Missing events or reset of cumulative usage')
                        active['samples'].append((event['timestamp'], last))
                    except ValueError as exc:
                        active['error'] = str(exc)
                previous = current
    return turns


def counters(samples):
    usage = Counter(dict.fromkeys(FIELDS, 0))
    for _, sample in samples:
        usage.update(sample)
    return {'calls': len(samples), 'tokens': dict(usage),
            'credits': codex_credits(usage)}


def measure(turns, ids, boundaries=()):
    if not ids or len(ids) != len(set(ids)) or not set(ids) <= turns.keys():
        raise ValueError('Choose distinct, existing turns')
    rows = sorted((turns[k] for k in ids), key=lambda row: stamp(row['start']))
    for row in rows:
        if row['error'] or not row['end'] or not row['samples']:
            raise ValueError(row['error'] or 'Only complete turns with usage are measurable')
    samples = [sample for row in rows for sample in row['samples']]
    result = counters(samples)
    result['models'] = sorted({model for row in rows for model in row['models']})
    result['turns'] = [
        {**{k: row[k] for k in ('id', 'start', 'end', 'compactions')},
         **counters(row['samples'])} for row in rows
    ]
    limits = {}
    for key, (minutes, reset, start) in rows[0]['before'].items():
        end = rows[-1]['after'].get(key)
        if end and end[:2] == (minutes, reset) and end[2] >= start:
            limits[key] = {'minutes': minutes, 'before_pct': start,
                           'after_pct': end[2], 'delta_pp': end[2] - start}
    result['account_window_observations'] = limits
    if boundaries:
        cuts = [stamp(s) for s in boundaries]
        if (cuts != sorted(set(cuts)) or cuts[0] <= stamp(rows[0]['start'])
                or cuts[-1] >= stamp(rows[-1]['end'])):
            raise ValueError('Expected increasing boundaries within selected turns')
        buckets = [[] for _ in range(len(cuts) + 1)]
        for sample in samples:
            buckets[sum(stamp(sample[0]) >= cut for cut in cuts)].append(sample)
        result['boundaries'] = list(boundaries)
        result['phases'] = [counters(group) for group in buckets]
    return result


def compare(graphs, chat, reference, source):
    """Use common stage-25 weights. Never represent them as subscription billing."""
    if (not isinstance(reference, (int, float)) or isinstance(reference, bool)
            or not isfinite(reference) or reference <= 0):
        raise ValueError('Expected positive control credits per completed graph')
    accepted = graphs['completed']
    cli = graphs['cli_credits']
    full = round(cli + chat['credits'], 8)
    base = accepted * reference
    return {
        'metric': 'weighted_token_estimate', 'control_source': source,
        'control_per_graph': reference, 'control_total': base,
        'completed': accepted, 'submitted': len(graphs['graphs']),
        'proxy_rub': graphs['proxy_rub'], 'proxy_incomplete': graphs['cost_incomplete'],
        'cli_credits': cli, 'main_chat': chat, 'combined_credits': full,
        'combined_per_completed': full / accepted if accepted else None,
        'cli_saving_pct': 100 * (1 - cli / base) if base else None,
        'combined_saving_pct': 100 * (1 - full / base) if base else None,
        'break_even_chat_credits': base - cli if base else None,
    }


def series_costs(root):
    receipt = read_object(root / 'comparison.json')
    control = receipt['control']
    receipt = receipt.get('acceptance', receipt)
    if (control['status'] != 'passed'
            or codex_credits(tokens(control['usage'])) != control['credits']):
        raise ValueError('Unverified control')
    ids = [row['graph_id'] for row in receipt['graphs']]
    if not ids or len(ids) != len(set(ids)) or any(UUID(k).hex != k for k in ids):
        raise ValueError('Invalid graph IDs')
    totals = costs([root / 'jobs-graphs' / k / 'graph.json' for k in ids])
    if any(totals[k] != receipt[k] for k in (
        'graphs', 'cli_credits', 'completed', 'proxy_rub', 'cost_incomplete',
    )):
        raise ValueError('Graph costs or verdicts changed since measurement')
    return totals, control


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--thread', help='Defaults to CODEX_THREAD_ID')
    parser.add_argument('--recent', type=int)
    parser.add_argument('--series', type=Path)
    parser.add_argument('--turn', action='append')
    parser.add_argument('--boundary', action='append', default=[])
    parser.add_argument('--direct-thread')
    parser.add_argument('--direct-turn', action='append')
    parser.add_argument('--direct-count', type=int)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    path = session_file(args.thread)
    turns = read_turns(path)
    if args.recent is not None:
        if not 1 <= args.recent <= 100:
            parser.error('Expected 1–100 recent turns')
        for row in list(turns.values())[-args.recent:]:
            print(row['id'], row['start'], row['end'], len(row['samples']), row['models'])
        return
    if not args.series or not args.turn:
        parser.error('Specify --series and one or more --turn values')
    graphs, control = series_costs(args.series)
    chat = measure(turns, args.turn, args.boundary)
    reference = control['credits']
    direct = None
    if args.direct_turn or args.direct_thread or args.direct_count is not None:
        if not args.direct_turn or not args.direct_count or args.direct_count < 1:
            parser.error('Provide direct turns and their completed graph count')
        other = session_file(args.direct_thread) if args.direct_thread else path
        if set(args.turn) & set(args.direct_turn):
            parser.error('Control and measured turns overlap')
        direct = measure(turns if other == path else read_turns(other), args.direct_turn)
        reference = direct['credits'] / args.direct_count
    report = compare(graphs, chat, reference, 'direct_chat' if direct else 'saved_cli')
    if direct:
        report.update(direct_chat=direct, direct_completed=args.direct_count)
    else:
        report['control_model'] = control['model']
    report['same_model'] = chat['models'] == (
        direct['models'] if direct else [control['model']]
    ) and len(chat['models']) == 1
    report['control_key'] = control['key']
    report['graph_ids'] = [row['graph_id'] for row in graphs['graphs']]
    output = json.dumps(report, indent=2, allow_nan=False)
    if args.output:
        with args.output.open('x', encoding='utf8') as stream:
            stream.write(output + '\n')
    print(output)


if __name__ == '__main__':
    main()
