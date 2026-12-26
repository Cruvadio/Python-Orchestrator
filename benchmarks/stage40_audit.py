"""Read-only reconciliation of synthetic stage 40 evidence. Never execute a job."""

from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from benchmarks import stage28, stage32, stage34, stage35
from orchestrator import read_object
from orchestrator_forecast import predict
from orchestrator_series import fingerprint
from orchestrator_summary import payload_size
from orchestrator_usage import Reader


def schedule():
    rows = []
    for index, count in enumerate((3, 10, 10, 10)):
        number = index or 1
        routes = stage34.ROUTES if index % 2 == 0 else stage34.ROUTES[::-1]
        for route in routes:
            rows.append(dict(pair=f'orders-{count}-{number}', count=count,
                             phase='pilot' if not index else 'main', index=number,
                             route=route, attempt=f'{route}-1'))
    return rows


def digest_file(path):
    return sha256(path.read_bytes()).hexdigest()


def inventory(path):
    """Fingerprint inputs, outputs and the Git reference, ignoring volatile Git caches."""
    if not path.is_dir() or path.resolve() != path:
        raise ValueError('missing_or_redirected_directory')
    files = {}
    for file in sorted(path.rglob('*')):
        key = file.relative_to(path)
        if file.is_symlink():
            raise ValueError('redirected_artifact')
        if '.git' in key.parts and file.name not in ('HEAD', 'config') and 'refs' not in key.parts:
            continue
        if file.is_file():
            files[key.as_posix()] = digest_file(file)
    return files


def manifest(path):
    files = {}
    for sub in ('direct', 'experiment', 'jobs-graphs'):
        files.update({sub + '/' + k: v for k, v in inventory(path / sub).items()})
    for name in ('comparison.json', 'stage28.json', 'config.json'):
        files[name] = digest_file(path / name)
    return files


def mechanisms(root, spec, state, issues):
    folder = root / 'mechanisms'
    values = read_object(folder / 'measurements.json')
    if inventory(folder) != state['mechanisms'] or any(
            spec['mechanisms'].get(k) != v for k, v in values.items()):
        issues.add('mechanism_evidence_changed')
    wait = values['waiting']
    a, b = wait['direct'], wait['coordinated']
    if (a['exit_code'] or b['exit_code'] or a['artifact'] != b['artifact']
            or a['reads'] <= b['reads'] or b['repeated_polls']):
        issues.add('waiting_mismatch')
    exchange = read_object(folder / 'exchange.json')
    compact = exchange['compact']
    page = exchange['page']
    detail = {r['graph']: r['result'] for r in page['details'] if 'graph' in r}
    mcp = values['mcp']
    if (detail != exchange['state']['graphs'] or mcp['compact_bytes'] != payload_size(compact)
            or mcp['full_bytes'] != payload_size(exchange['full'])
            or mcp['with_details_bytes'] != payload_size(compact) + payload_size(page)
            or mcp['detail_reads'] != 1):
        issues.add('mcp_mismatch')
    pairs = read_object(folder / 'handoff/pairs.json')['pairs']
    saved = stage32.compare(Reader.load(folder / 'handoff/sessions'), pairs)
    if saved['groups'] != values['resume']['groups'] or any(p['issues'] for p in saved['pairs']):
        issues.add('resume_mismatch')
    quality = values['logs']['quality']
    if (not quality['correct'] or quality['test_ids'] != quality['expected_ids']
            or quality['blockers'] != quality['expected_blockers']):
        issues.add('diagnostics_mismatch')
    if any(v['ok'] is not True for v in values.values()):
        issues.add('mechanism_failed')
    return values


def reconcile_side(folder, entry, seen, issues):
    """Compare counter deltas to response records before considering a pair complete."""
    route = entry['route']
    raw = read_object(folder / 'result.json')
    side = raw['side']
    if (raw['source'] != 'simulation' or side['api_source'] != 'simulation'
            or any(raw[k] != entry[k] for k in ('attempt', 'pair', 'route'))
            or side['workspace'] != str(folder / route / 'repo')
            or not all(raw['sources'].get(k) for k in ('manual_minutes', 'interventions', 'isolation'))):
        issues.add('source_or_identity_mismatch')
    reader = Reader.load(folder / 'sessions')
    refs = {(r['thread_id'], r['turn_id']) for r in side['turns']}
    if reader.turns.keys() != refs or len(refs) != len(side['turns']):
        issues.add('missing_or_extra_turn')
    report = reader.report(datetime.min.replace(tzinfo=timezone.utc),
                           datetime.max.replace(tzinfo=timezone.utc))
    if not report['complete']:
        issues.add('incomplete_stage31')
    chats = [r for r in report['turns'] if r['kind'] == 'chat']
    threads = {t['thread'] for t in chats}
    if len(threads) != 1:
        raise ValueError('missing_chat')
    thread, = threads
    log, = (folder / 'sessions').rglob(f'rollout-test-{thread}.jsonl')
    counted = stage28.measure(stage28.read_turns(log), [t['turn'] for t in chats])
    usage = report['by_kind']['chat']
    if (counted != raw['counters'] or counted['tokens'] != stage28.tokens(usage)
            or counted['credits'] != usage['credits']):
        issues.add('stage28_31_mismatch')
    links = raw['calls']
    ids = {c['call_id'] for c in links}
    if (ids & seen or len(ids) != len(links)
            or ids != {p.stem for p in (folder / 'jobs-usage').glob('*.json')}
            or any((c['thread_id'], c['turn_id']) not in refs for c in links)):
        issues.add('call_binding_mismatch')
    seen.update(ids)
    if route == 'experiment':
        sid = side['series_id']
        if not stage34.ID.fullmatch(sid) or sid in seen:
            raise ValueError('reused_series')
        seen.add(sid)
        operation = read_object(folder / 'jobs-series' / sid / 'status.json')
        if (operation['id'] != sid or operation['status'] != 'completed'
                or operation['base_ref'] != side['base_ref']
                or operation['costs'] != raw['costs']
                or {t: v['graph_id'] for t, v in operation['graphs'].items()}
                != {t: v['graph_id'] for t, v in side['results'].items()}):
            issues.add('series_receipt_mismatch')
        receipts = [read_object(folder / 'jobs-usage' / (cid + '.json')) for cid in sorted(ids)]
        meter = side['mcp']
        if (len(receipts) != meter['calls'] or any(c['series'] != side['series_id'] for c in receipts)
                or any(sum(c[key] for c in receipts) != meter[key] for key in ('input_bytes', 'text_bytes'))
                or sum(c['detail'] for c in receipts) != meter['detail_reads']):
            issues.add('exchange_mismatch')
    return dict(side=side, counters=counted, main=usage['credits'],
                cli=report['by_kind'].get('cli', {}).get('credits', 0),
                system=report['by_kind'].get('review', {}).get('credits', 0), calls=len(ids))


def reconcile_pair(root, pair, evidence, issues):
    pid = pair['id']
    folder = root / pid
    sample = dict(id=pid, issues=pair['issues'], exceeded=pair['exceeded'],
                  saving_pct=pair['saving_pct'], accepted={})
    costs, control = stage28.series_costs(folder)
    compat = read_object(folder / 'stage28.json')
    experiment = evidence[pid, 'experiment']['counters']
    if (stage28.compare(costs, experiment, control['credits']/pair['count'],
                        'direct_chat') != compat
            or compat['combined_credits'] != pair['E'] or control['credits'] != pair['D']):
        issues.add('stage28_34_mismatch')
    for route, label in zip(stage34.ROUTES, ('direct', 'delegate'), strict=True):
        side = pair[route]
        raw = evidence[pid, route]
        if (any(side[k] != v for k, v in raw['side'].items() if k != 'turns')
                or raw['main'] != side['main']['credits'] or raw['cli'] != side['cli_credits']
                or raw['system'] != side['system']['credits']):
            issues.add('stage31_34_mismatch')
        initial = costs['worker_runs'] if route == 'experiment' else 0
        sample[label] = stage35.measure(side, initial)
        sample['accepted'][label] = len(side['passed'])
    return sample


def finish(issues, **values):
    return dict(version=40, source='simulation', confirmed=False, auto_select=False,
                issues=sorted(issues), **values)


def history(root):
    issues = {'missing_stage40_evidence'}
    try:
        report = stage34.evaluate(root)
        return dict(finish(issues, historical=True, pairs=[
            {k: r[k] for k in ('id', 'D', 'M', 'L', 'E', 'issues', 'exceeded')}
            for r in report['pairs']], ten=report['decision']['ten']), source='legacy_unverified')
    except stage34.INVALID:
        return finish(issues | {'invalid_protocol'}, historical=True)


def audit(root):
    if not (root / 'state.json').is_file():
        return history(root)
    issues = set()
    try:
        return replay(root, issues)
    except stage34.INVALID as error:
        if isinstance(error, FileNotFoundError):
            issues.add('missing_artifact:' + Path(error.filename).name)
        else:
            issues.add('invalid_or_incomplete_evidence')
        return finish(issues, complete=False)


def replay(root, issues):
    state = read_object(root / 'state.json')
    plan = read_object(root / 'plan.json')
    if (digest_file(root / 'plan.json') != state['plan_sha256'] or plan['order'] != schedule()
            or plan['source'] != 'simulation' or plan['plan']['model'] != 'synthetic-codex'):
        issues.add('plan_changed')
    if (inventory(root / 'base') != plan['base']
            or inventory(root / 'holdout/base') != plan['holdout']['base']
            or plan['holdout']['tasks_sha256'] == plan['plan']['tasks_sha256']):
        issues.add('base_or_holdout_changed')
    if not state['mechanisms']:
        return finish(issues, complete=False, last=state['last'], missing=['mechanisms', 'pairs'])
    spec = read_object(root / 'protocol.json')
    if state['protocol_sha256'] != digest_file(root / 'protocol.json'):
        issues.add('protocol_changed')
    if spec['source'] != 'simulation' or spec['plan'] != plan['plan']:
        issues.add('source_or_plan_changed')
    measured = mechanisms(root, spec, state, issues)
    evidence = {}
    seen = set()
    index = 0
    attempt = 1
    order = schedule()
    for entry in state['attempts']:
        expected = order[index]
        route, pid = expected['route'], expected['pair']
        name = f'{route}-{attempt}'
        if (entry['attempt'] != name or any(entry[k] != expected[k]
                for k in ('route', 'pair', 'phase', 'index', 'count'))
                or entry['plan_sha256'] != state['plan_sha256']):
            raise ValueError('invalid_attempt')
        folder = root / pid / name
        if entry.get('isolation_violation'):
            issues.add('operator_isolation_violation')
        if entry['status'] in ('started', 'ready') and entry is not state['attempts'][-1]:
            issues.add('invalid_attempt_order')
        if entry['status'] == 'started':
            break
        if inventory(folder) != entry['evidence']:
            issues.add(f'{pid}/{name}/artifact_changed')
        if entry['status'] == 'interrupted':
            attempt += 1
            continue
        if entry['status'] == 'ready':
            break
        if entry['status'] != 'collected':
            raise ValueError('unknown_attempt_status')
        evidence[pid, route] = reconcile_side(folder, entry, seen, issues)
        index += 1
        attempt = 1
        if index % 2 == 0 and manifest(root / pid) != entry['published']:
            issues.add(f'{pid}/published_artifact_changed')
    if len(spec['pairs']) != index // 2:
        issues.add('missing_pair')
    for i, pair in enumerate(spec['pairs']):
        expected = order[2*i]
        if (pair['id'] != expected['pair'] or pair['first'] != expected['route']
                or pair['count'] != expected['count']):
            issues.add('pair_order_changed')
        for side in stage34.ROUTES:
            if pair[side]['base_ref'] != plan['plan']['base_ref']:
                issues.add('base_mismatch')
        for task in stage34.names(pair['count']):
            files = [root / expected['pair'] / side / (task + '.patch') for side in stage34.ROUTES]
            if files[0].read_bytes() == files[1].read_bytes():
                issues.add('possible_solution_transfer')
    report = stage34.evaluate(root)
    result = report['decision']
    samples = []
    rows = []
    for pair in report['pairs']:
        issues.update(pair['issues'])
        issues.update('limit:' + key for key in pair['exceeded'])
        row = {k: pair[k] for k in ('id', 'first', 'count', 'D', 'M', 'L', 'E', 'saving_pct',
                                    'issues', 'exceeded')}
        rows.append(row)
        if pair['issues']:
            continue
        sample = reconcile_pair(root, pair, evidence, issues)
        runs = {a['task_id'] for a in pair['experiment']['worker_attempts']}
        if len(runs) > pair['count'] * plan['overall']['worker_runs_per_graph']:
            issues.add('worker_limit_exceeded')
        if len(pair['experiment']['reviews']) > pair['count'] * plan['overall']['cli_calls_per_graph']:
            issues.add('review_limit_exceeded')
        row['stage35'] = sample
        if pair['count'] == 10:
            samples.append(sample)
    if rows:
        measured['delegation'] = spec['mechanisms']['delegation']
        if not result['pilot_passed'] or measured['delegation']['pilot'] != rows[0]['id']:
            issues.add('pilot_failed')
    total = sum(v['side']['api_rub'] for v in evidence.values())
    if total > plan['overall']['api_rub']:
        issues.add('overall_budget_exceeded')
    complete = index == len(order)
    prediction = None
    interrupted = sum(a['status'] == 'interrupted' for a in state['attempts'])
    if interrupted:
        result['reasons'].append('interrupted_attempt_cost_unknown')
    if issues or interrupted:
        # Keep measured subtotals but do not present incomplete pairs as savings.
        result['ten'] = None
        for row in rows:
            row['saving_pct'] = None
            if 'stage35' in row:
                row['stage35']['saving_pct'] = None
    if complete and not issues and not interrupted:
        profile = dict(rows=samples, size=10, source='simulation', confirmed=False,
                       class_id=fingerprint(plan['plan']), comparable=True)
        prediction = predict(profile, plan['plan']['limits']['api_rub'], [])
    return finish(issues, complete=complete, last=state['last'], pairs=rows,
                  missing=[f"{r['pair']}/{r['route']}" for r in order[index:]],
                  mechanisms=measured, ten=result['ten'], reasons=result['reasons'],
                  criteria_met=not issues and not interrupted and complete and result['criteria_met'],
                  forecast=prediction, simulated_api_rub=total,
                  interrupted=interrupted)
