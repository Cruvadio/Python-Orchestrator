"""Read-only replay of the four stopped orders pilots, including partial work."""

import argparse
import json
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from benchmarks import stage28
from benchmarks import stage41_live as live
from benchmarks.stage41_live import MODEL, PAIR, bench, counters, usage
from orchestrator import read_object, task_charges
from orchestrator_series import fingerprint, operation
from orchestrator_usage import totals

V4 = 'orders-41-v4'


def collect(v2=False, *, v3=False, v4=False):
    """Reconcile the private receipts before exporting anonymous counters."""
    if v4:
        root = live.ARCHIVE.with_name(V4)
        version, schedule = V4, [PAIR]
    elif v3:
        root = live.ARCHIVE.with_name(bench.V3_VERSION)
        version, schedule = bench.V3_VERSION, [live.v3_limits()]
    elif v2:
        root = live.ARCHIVE.with_name(bench.REPEAT_VERSION)
        version, schedule = bench.REPEAT_VERSION, [live.repeat_limits()]
    else:
        root, version, schedule = live.ARCHIVE, bench.PILOT_VERSION, list(bench.schedule())
    pilot = root / PAIR['id']
    plan = read_object(root / 'plan.json')
    if (
        plan['version'] != version
        or plan['schedule'] != schedule
        or fingerprint(read_object(pilot / 'config.json')) != plan['config']
        or fingerprint(read_object(pilot / 'request.json')) != plan['request']
        or any(
            sha256((root / 'tools' / name).read_bytes()).hexdigest() != digest
            for name, digest in plan['tools'].items()
        )
    ):
        raise ValueError('Plan changed')
    compact = read_object(pilot / 'compact.json')
    state = operation(pilot / 'jobs', compact['series_id'])
    settlement = read_object(pilot / 'settlement.json')
    ledger = read_object(pilot / 'config.budget.json')
    measured, control = stage28.series_costs(pilot)
    if (
        measured != settlement['costs']
        or measured != state['costs']
        or measured['cost_incomplete']
        or measured['review_turns'] != int(v4)
        or state['cli_reserved'] != int(v4)
        or state['status'] != 'incomplete'
        or state['base_ref'] != plan['base']
    ):
        raise ValueError('Unreconciled series')
    sides = {}
    seen = set()
    end = None
    for route, folder in [('direct', root / 'control'), ('experiment', pilot)]:
        if v4 and route == 'experiment':
            sides[route] = dispatch_receipt(pilot, plan, compact, state, settlement, end)
            continue
        chat = read_object(folder / 'chat.json')
        if v3 and route == 'experiment':
            stopped = chat
            chat = read_object(folder / 'controller-2.json')
            if (
                stopped['status'] != 'completed'
                or stopped['route'] != route
                or stopped['model'] != MODEL
                or stopped['effort'] != 'medium'
                or stopped['turn'] in seen
                or stopped['thread'] in seen
                or 'submit' in stopped
                or json.loads(stopped['answer']) != {'action': 'stop'}
                or end is None
                or not end <= stopped['start'] < stopped['end'] < chat['start']
                or chat['plan'] != fingerprint(plan)
                or len(stopped['events']) != 1
                or chat['prior_credits']
                != round(control['credits'] + usage(stopped['events'])['credits'], 8)
            ):
                raise ValueError('Unverified stopped turn')
            seen.update((stopped['thread'], stopped['turn']))
        if (
            chat['route'] != route
            or chat['model'] != MODEL
            or chat['effort'] != 'medium'
            or chat['status'] != 'completed'
            or chat['thread'] in seen
            or chat['turn'] in seen
            or ('submit' in chat if v2 or v3 or v4 else 'call' in chat) != (route == 'experiment')
            or (v2 or v3 or v4)
            and (len(chat['events']) != 1 or len(chat['event_times']) != 1)
        ):
            raise ValueError('Unexpected or reused turn')
        seen.update((chat['thread'], chat['turn']))
        samples = [counters(e['last']) for e in chat['events']]
        if usage(chat['events']) != totals(samples):
            raise ValueError('Duplicated response')
        if route == 'direct' and stage28.tokens(control['usage']) != stage28.tokens(
            totals(samples)
        ):
            raise ValueError('Different control')
        audit = read_object(folder / 'audit.json')
        results = {}
        for name in bench.names(3):
            result = audit['results'][name]
            patch = (pilot / route / (name + '.patch')).read_bytes()
            if (
                not result['file_scope']
                or sha256(patch).hexdigest() != result['patch_sha256']
                or result['accepted'] != (result['exit_codes'] == [0, 0])
                or result['accepted'] != (route == 'direct')
            ):
                raise ValueError('Changed acceptance')
            results[name] = {k: v for k, v in result.items() if k != 'graph_id'}
        seconds = (stage28.stamp(chat['end']) - stage28.stamp(chat['start'])).total_seconds()
        sides[route] = {
            'samples': samples,
            'seconds': seconds,
            'audit_seconds': audit['audit_seconds'],
            'results': results,
            'summary_bytes': chat.get('summary_bytes', 0),
        }
        if route == 'direct':
            end = chat['end']
            if v4 and (
                not audit['passed']
                or chat['start'] <= plan['frozen']
                or control['key'] != fingerprint([chat['thread'], chat['turn']])
            ):
                raise ValueError('Unverified v4 control')
        elif end > chat['start']:
            raise ValueError('Overlapping chats')
        else:
            if v2 or v3:
                if (
                    chat['model_summary_bytes'] != 0
                    or chat['controller_result']['series_id'] != compact['series_id']
                    or json.loads(chat['answer']) != {'action': 'run_series'}
                    or not chat['end'] <= chat['submit'] < chat['returned']
                ):
                    raise ValueError('Different controller dispatch')
                sides[route]['model_summary_bytes'] = 0
                sides[route]['elapsed_seconds'] = (
                    stage28.stamp(chat['returned']) - stage28.stamp(chat['start'])
                ).total_seconds()
                if v3:
                    sides[route]['samples'].insert(0, counters(stopped['events'][0]['last']))
                    sides[route]['stop_seconds'] = (
                        stage28.stamp(stopped['end']) - stage28.stamp(stopped['start'])
                    ).total_seconds()
                    sides[route]['wall_seconds'] = (
                        stage28.stamp(chat['returned']) - stage28.stamp(stopped['start'])
                    ).total_seconds()
                    sides[route]['dispatch_prompt_sha256'] = fingerprint(chat['input'])
            sides[route]['tool_seconds'] = (
                stage28.stamp(chat['returned']) - stage28.stamp(chat['submit'])
            ).total_seconds()
    workers = []
    runs = set()
    for name, row in state['graphs'].items():
        graph = read_object(pilot / 'jobs-graphs' / row['graph_id'] / 'graph.json')
        for node in graph['groups']:
            if not node.get('task_id'):
                continue
            path = Path(node['report_path']).resolve()
            if path.parent.parent != pilot / 'runs':
                raise ValueError('Unexpected report path')
            report = read_object(path)
            run = report['id']
            if (
                run in runs
                or ledger[run]['reserved']
                or ledger[run].get('unresolved')
                or len(report['attempts']) != 1
                or report['worker_files'] != node['files']
                or report['model'] != bench.FLASH
                or report['isolation_image'] != plan['image']
                or node.get('previous')
            ):
                raise ValueError('Inconsistent attempt')
            runs.add(run)
            charge, unknown, stopped = task_charges(path.parent)
            log = (path.parent / 'worker-1-proxyapi.jsonl').read_text('utf8').splitlines()
            if (
                unknown
                or stopped
                or len(log) != 2
                or log[0] != 'REQUEST_STARTED'
                or charge != Decimal(ledger[run]['rub'])
                or charge != Decimal(str(report['cost_rub']))
            ):
                raise ValueError('Unreconciled request')
            receipt = json.loads(log[1])
            raw = receipt['usage']
            extra = (
                {k: receipt[k] for k in ('finish_reason', 'reasoning_effort', 'max_tokens')}
                if v2 or v3 or v4
                else {}
            )
            if v3 or v4:
                extra['reasoning_status'] = receipt['reasoning_status']
                extra['cached_input'] = raw['prompt_tokens_details']['cached_tokens']
            workers.append(
                {
                    'file': node['files'][0],
                    'rub': str(charge),
                    **extra,
                    'status': report['status'],
                    'input': raw['prompt_tokens'],
                    'output': raw['completion_tokens'],
                    'reasoning': raw['completion_tokens_details']['reasoning_tokens'],
                    'rules': [x['rule'] for x in report.get('quality', {}).get('issues', [])],
                }
            )
    charged = sum(Decimal(w['rub']) for w in workers)
    if (
        runs != ledger.keys()
        or len(runs) != measured['worker_attempts']
        or round(float(charged), 6) != measured['proxy_rub']
        or Decimal(str(settlement['before'])) - Decimal(str(settlement['after'])) != charged
    ):
        raise ValueError('Different provider totals')
    return dict(
        version=version,
        source='measured',
        model=MODEL,
        effort='medium',
        base=plan['base'],
        image=plan['image'],
        tests=plan['tests'],
        plan=fingerprint(plan),
        flash=bench.FLASH,
        workers=sorted(workers, key=lambda x: x['file']),
        reviews=measured['review_turns'],
        **sides,
    )


def dispatch_receipt(pilot, plan, compact, state, settlement, end):
    record = read_object(pilot / 'dispatch.json')
    request = read_object(pilot / 'request.json')
    costs = state['costs']
    if (
        (pilot / 'chat.json').exists()
        or record['source'] != 'measured'
        or settlement['source'] != 'measured'
        or record['version'] != V4
        or record['approval_digest'] != plan['dispatch_digest']
        or record['request_id'] != request['request_id']
        or not record['series_id']
        == compact['series_id']
        == sha256(record['request_id'].encode()).hexdigest()[:32]
        or not record['status'] == compact['status'] == state['status']
        or not record['accepted'] == compact['accepted'] == costs['completed']
        or not state['total'] == compact['total'] == PAIR['count']
        or not stage28.stamp(end).timestamp() < record['submitted'] < record['returned']
        or record['costs'] != compact['costs']
        or any(costs[k] != v for k, v in record['costs'].items())
        or costs['stages']['repair_rub']
        or costs['worker_attempts'] != costs['worker_runs']
        or any(
            record[k] for k in ('controller_responses', 'controller_credits', 'model_summary_bytes')
        )
        or not all(
            plan['checks']['mechanisms'][k]['ok'] for k in ('waiting', 'mcp', 'resume', 'logs')
        )
    ):
        raise ValueError('Unreconciled dispatch')
    reviews = [
        stage28.tokens(read_object(path))
        for path in (pilot / 'jobs-graphs').glob('*/review-usage/*.json')
    ]
    if len(reviews) != costs['review_turns'] or totals(reviews)['credits'] != costs['cli_credits']:
        raise ValueError('Unverified review')
    audit = read_object(pilot / 'audit.json')
    validate_audit(pilot, audit, state)
    return {
        'samples': [],
        'review_samples': reviews,
        'model_summary_bytes': 0,
        'seconds': round(record['returned'] - record['submitted'], 6),
        'audit_seconds': audit['audit_seconds'],
        'approval': record['approval_digest'],
        'results': {
            name: dict(
                {k: v for k, v in row.items() if k != 'graph_id'},
                status=state['graphs'][name]['status'],
            )
            for name, row in audit['results'].items()
        },
    }


def validate_audit(pilot, audit, state):
    for name, row in audit['results'].items():
        graph = state['graphs'][name]
        digest = sha256((pilot / 'experiment' / (name + '.patch')).read_bytes()).hexdigest()
        if (
            row['graph_id'] != graph['graph_id']
            or row['patch_sha256'] != digest
            or row.get('partial', False) != (not graph.get('patch_sha256'))
            or graph.get('patch_sha256')
            and graph['patch_sha256'] != digest
        ):
            raise ValueError('Changed v4 audit')


def replay(data):
    v2 = data['version'] == bench.REPEAT_VERSION
    v3 = data['version'] == bench.V3_VERSION
    v4 = data['version'] == V4
    if (
        data['version'] not in (V4, bench.V3_VERSION, bench.REPEAT_VERSION, bench.PILOT_VERSION)
        or data['source'] != 'measured'
        or data['model'] != MODEL
        or data['effort'] != 'medium'
        or data['reviews'] != int(v4)
        or data['flash'] != bench.FLASH
    ):
        raise ValueError('Not the stopped pilot')
    accepted = []
    for side in ('direct', 'experiment'):
        results = data[side]['results']
        if (
            set(results) != set(bench.names(3))
            or bool(data[side]['samples']) == (v4 and side == 'experiment')
            or any(
                not r['file_scope']
                or r['independent_tests'] != (r['exit_codes'][0] == 0)
                or r['no_regressions'] != (r['exit_codes'][1] == 0)
                or r['accepted']
                != (
                    r['exit_codes'] == [0, 0]
                    and not r.get('partial')
                    and r.get('status', 'accepted') == 'accepted'
                )
                for r in results.values()
            )
        ):
            raise ValueError('Different acceptance')
        accepted.append(sum(r['accepted'] for r in results.values()))
    if accepted != [3, int(v4)]:
        raise ValueError('Different pilot result')
    d = totals(stage28.tokens(x) for x in data['direct']['samples'])
    events = [stage28.tokens(x) for x in data['experiment']['samples']]
    m = totals(events)
    workers = data['workers']
    rub = sum(Decimal(w['rub']) for w in workers)
    if (
        len({w['file'] for w in workers}) != len(workers)
        or len(workers) > PAIR['flash']
        or any(not 0 <= Decimal(w['rub']) <= 3 for w in workers)
    ):
        raise ValueError('Invalid worker receipts')
    prior, spent, review = Decimal(0), 0, 0
    if v2:
        # Replay against the measured policy even when the next fixture changes.
        limits = {'amounts.py': 3072, 'duplicates.py': 2048, 'report.py': 2048}
        first = read_object(Path(__file__).with_name('stage41-pilot.json'))
        if first['version'] != bench.PILOT_VERSION or any(
            first[k] != data[k] for k in ('tests', 'image', 'base')
        ):
            raise ValueError('Different fixtures')
        old = replay(first)
        prior, spent = Decimal(old['rub']), old['credits']
        if (
            len(events) != 1
            or len(data['direct']['samples']) != 1
            or len(workers) != 8
            or sum(w['finish_reason'] == 'length' for w in workers) != 3
            or data['experiment']['model_summary_bytes'] != 0
            or any(
                w['reasoning_effort'] != 'minimal'
                or w['max_tokens'] != limits[Path(w['file']).name]
                or not 0 <= w['reasoning'] <= w['output'] <= w['max_tokens']
                or (w['finish_reason'], w['status'])
                not in (('stop', 'ready_for_review'), ('length', 'worker_failed'))
                or w['finish_reason'] == 'length'
                and w['reasoning'] != w['max_tokens']
                for w in workers
            )
        ):
            raise ValueError('Changed v2 usage')
    if (v3 or v4) and any(
        w['reasoning_effort'] != 'none'
        or w['max_tokens'] != 8192
        or w['reasoning_status'] != 'zero'
        or w['reasoning'] != 0
        or w['finish_reason'] != 'stop'
        or not 0 < w['output'] <= 8192
        or not 0 <= w['cached_input'] <= w['input']
        or Decimal(w['rub']) * 1_000_000
        != (26 * w['input'] - Decimal('24.7') * w['cached_input'] + 100 * w['output'])
        for w in workers
    ):
        raise ValueError('Changed Flash usage')
    if v3:
        stopped = read_object(Path(__file__).with_name('stage41-pilot-v3-stop.json'))
        previous = read_object(Path(__file__).with_name('stage41-pilot-v2.json'))
        if (
            previous['version'] != bench.REPEAT_VERSION
            or any(data[k] != previous[k] for k in ('tests', 'image', 'base'))
            or stopped['plan'] != data['plan']
            or stopped['decision'] != 'stop'
            or dict(stopped['direct'], summary_bytes=0) != data['direct']
            or len(events) != 2
            or stopped['experiment']['samples'] != events[:1]
            or data['experiment']['model_summary_bytes'] != 0
            or {w['file'] for w in workers}
            != {
                f'{name}/{file}'
                for name in bench.names(3)
                for file in ('amounts.py', 'duplicates.py')
            }
        ):
            raise ValueError('Changed v3 usage')
        old = replay(previous)
        # Separately authorized single report.py probe, outside the pair.
        prior = Decimal(630) - Decimal(old['remaining_rub']) + Decimal('0.023876')
        spent = 390 - old['remaining_credits']
    if v4:
        previous = read_object(Path(__file__).with_name('stage41-pilot-v3.json'))
        experiment = data['experiment']
        results = experiment['results']
        samples = experiment['review_samples']
        expected = {f'{name}/{file}' for name in bench.names(3) for file in bench.FILES}
        expected.remove('order01/report.py')
        if (
            previous['version'] != bench.V3_VERSION
            or any(data[k] != previous[k] for k in ('tests', 'image'))
            or len(data['direct']['samples']) != 1
            or len(samples) != data['reviews']
            or experiment['model_summary_bytes']
            or [results[k]['status'] for k in bench.names(3)]
            != ['incomplete', 'accepted', 'needs_review']
            or results['order03']['exit_codes'] != [0, 0]
            or {w['file'] for w in workers} != expected
            or any(
                w['status']
                != ('checks_failed' if w['file'] == 'order01/amounts.py' else 'ready_for_review')
                or w['rules'] != (['broad_exception'] if w['file'] == 'order03/report.py' else [])
                for w in workers
            )
        ):
            raise ValueError('Changed v4 usage')
        review = totals(stage28.tokens(x) for x in samples)['credits']
        if review <= 0:
            raise ValueError('Missing review credits')
        old = replay(previous)
        prior = Decimal(630) - Decimal(old['remaining_rub'])
        spent = 390 - old['remaining_credits']
    credits = round(d['credits'] + m['credits'] + review, 8)
    target = round(0.6 * d['credits'], 8)
    return {
        'accepted': accepted,
        'D': d['credits'],
        'M': m['credits'],
        'L': review,
        'E': m['credits'] + review,
        'credits': credits,
        'rub': str(rub),
        'calls': len(workers),
        'flash_input': sum(w['input'] for w in workers),
        'flash_output': sum(w['output'] for w in workers),
        'flash_reasoning': sum(w['reasoning'] for w in workers),
        'failed_rub': str(
            sum(
                Decimal(w['rub'])
                for w in workers
                if w['status'] in ('worker_failed', 'checks_failed')
            )
        ),
        'saving_pct': None,
        'target_main': target,
        'main_over_target': round(m['credits'] - target, 8),
        'experiment_over_target': round(m['credits'] + review - target, 8),
        'initial': totals(events[:1])['credits'],
        'intermediate': totals(events[1:-1])['credits'],
        'final': totals(events[-1:])['credits'] if len(events) > 1 else 0,
        'remaining_rub': str(Decimal(630) - prior - rub),
        'remaining_credits': round(390 - spent - credits, 8),
        'advance': False,
        'auto_select': False,
        'stop': 'unequal_or_incomplete_acceptance',
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--private', action='store_true')
    source.add_argument('--export', type=Path)
    versions = parser.add_mutually_exclusive_group()
    versions.add_argument('--v2', action='store_true', help='Repeat pilot, cumulative budget')
    versions.add_argument('--v3', action='store_true', help='Include both controller turns')
    versions.add_argument('--v4', action='store_true', help='Direct dispatch and real CLI review')
    args = parser.parse_args()
    name = 'stage41-pilot-v2.json' if args.v2 else 'stage41-pilot.json'
    if args.v3:
        name = 'stage41-pilot-v3.json'
    if args.v4:
        name = 'stage41-pilot-v4.json'
    evidence = (
        collect(args.v2, v3=args.v3, v4=args.v4)
        if args.private or args.export
        else read_object(Path(__file__).with_name(name))
    )
    summary = replay(evidence)
    if args.export:
        with args.export.open('x', encoding='utf8') as out:
            json.dump(evidence, out, indent=2, allow_nan=False)
            out.write('\n')
    print(json.dumps(summary, indent=2))
