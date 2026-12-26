"""Read-only projections of series and workflow receipts for MCP."""

from collections import Counter
from hashlib import sha256
import json
from time import time


SUMMARY_LIMIT = 4096
ACTIONS = {
    'ready_for_review': 'review_patch',
    'needs_review': 'review_nodes',
    'rework': 'correct_and_recheck',
    'blocked': 'resolve_dependency',
    'budget_exhausted': 'review_budget',
    'cost_unknown': 'reconcile_charges',
    'uncertain': 'reconcile_before_retry',
    'configuration_changed': 'revalidate_plan',
    'predecessor_changed': 'revalidate_plan',
    'cancelled': 'inspect_partial_results',
    'timed_out': 'inspect_partial_results',
    'repair_timeout': 'inspect_partial_results',
}


def payload_size(data):
    return len(json.dumps(data, ensure_ascii=False, default=str,
                          separators=(',', ':')).encode())


def graph_findings(result):
    """Keep actionable failures, never the worker output or full prompt."""
    findings = {}
    rejected = {key: answer for key, answer in
                (result.get('review') or {}).get('answer', {}).items()
                if answer != 'PASS'}
    if rejected:
        findings['review'] = rejected
    for key in ('probe_failures', 'counterexamples', 'blockers', 'reason'):
        if result.get(key):
            findings[key] = result[key]
    nodes = []
    for node in result.get('nodes', []):
        if node['state'] == 'accepted':
            continue
        row = {k: node[k] for k in ('id', 'state', 'outcome', 'task_id',
                                    'reason', 'recheck', 'quality', 'issues', 'feedback')
               if k in node}
        for key in ('checks', 'regressions'):
            bad = {name: status for name, status in node.get(key, {}).items()
                   if status != 'passed'}
            if bad:
                row[key] = bad
        nodes.append(row)
    if nodes:
        findings['nodes'] = nodes
    return findings


def _blockers(state):
    status = state['status']
    rows = []
    if status not in ('queued', 'running', 'completed'):
        rows.append(dict(reason=state.get('reason') or status,
                         action=ACTIONS.get(status, 'inspect_failures')))
    if state.get('costs', {}).get('cost_incomplete'):
        rows.append(dict(reason='cost_incomplete', action='reconcile_charges'))
    for name, graph in state['graphs'].items():
        stage = graph['status']
        failures = {k: v for k, v in graph.get('checks', {}).items()
                    if v != 'passed'}
        if (stage in ('waiting', 'running', 'accepted')
                and not failures and not graph.get('findings')):
            continue
        reason = graph.get('reason') or stage
        action = ACTIONS.get(reason, ACTIONS.get(stage, 'inspect_graph'))
        row = dict(name=name, graph_id=graph.get('graph_id'), status=stage,
                   reason=reason, action=action)
        if failures:
            row['checks'] = failures
        if graph.get('findings'):
            row['findings'] = graph['findings']
        if graph.get('depends_on') and stage == 'blocked':
            row['depends_on'] = graph['depends_on']
        rows.append(row)
    for check in state.get('checks', []):
        if check['status'] != 'passed':
            row = dict(check=check['name'], reason=check['status'],
                       exit_code=check.get('exit_code'), action='inspect_check_log')
            if check.get('issues'):
                row['issues'] = check['issues']
            rows.append(row)
    return rows


def _revision(state):
    data = json.dumps(state, sort_keys=True, separators=(',', ':')).encode()
    return sha256(data).hexdigest()


def _details(state):
    for name, graph in state['graphs'].items():
        yield dict(graph=name, result=graph)
    for check in state.get('checks', []):
        yield dict(check=check)
    for event in state['events']:
        yield dict(event=event)


def _page(state, cursor):
    version, _, index = cursor.partition(':')
    if (version != _revision(state) or not index.isascii()
            or not index.isdigit() or len(index) > 10):
        raise ValueError('Stale or invalid cursor. Read the current summary.')
    offset = int(index)
    rows = list(_details(state))
    if offset >= len(rows):
        raise ValueError('Cursor outside receipt')
    result = {state['kind'] + '_id': state['id'], 'details': [],
              'next_cursor': None}
    for pos in range(offset, len(rows)):
        result['details'].append(rows[pos])
        nxt = f'{version}:{pos + 1}' if pos + 1 < len(rows) else None
        result['next_cursor'] = nxt
        if payload_size(result) > SUMMARY_LIMIT:
            if pos == offset:
                # A single record is indivisible. Explicit details may be large.
                result['oversized_record'] = True
            else:
                result['details'].pop()
                result['next_cursor'] = f'{version}:{pos}'
            break
    return result


def response(state, compact=True, cursor=None):
    """Bound only the default summary. Full receipts stay unchanged."""
    if cursor is not None:
        if not compact:
            raise ValueError('Choose cursor or compact=false')
        return _page(state, cursor)
    if not compact:
        return state
    graphs = state['graphs']
    checks = state.get('checks', [])
    kind = state['kind']
    events = state['events']
    costs = state['costs']
    statuses = Counter(v for row in graphs.values()
                       for v in row.get('checks', {}).values())
    statuses.update(row['status'] for row in checks)
    hidden = dict(graphs=len(graphs), checks=len(checks), events=len(events))
    result = {
        kind + '_id': state['id'], 'repo': state['repo'],
        'base_ref': state['base_ref'], 'status': state['status'],
        'elapsed_seconds': state.get('elapsed_seconds', 0),
        'checks': dict(statuses),
        'costs': {k: costs[k] for k in (
            'proxy_rub', 'cli_credits', 'worker_runs', 'worker_attempts', 'review_turns',
            'cost_incomplete', 'flash_calls', 'flash_reserved_rub',
        ) if k in costs},
        'blockers': _blockers(state),
        'hidden': hidden,
        'details': {'tool': f'get_{kind}_result', kind + '_id': state['id'],
                    'compact': False},
        'over_limit': False,
    }
    if state['status'] in ('queued', 'running'):
        result['elapsed_seconds'] = round(max(0, time() - state['created']), 3)
    if state.get('cancel_requested'):
        result['cancel_requested'] = True
    if sum(hidden.values()):
        result['cursor'] = _revision(state) + ':0'
    if kind == 'series':
        result.update(
            total=state.get('total', len(graphs)),
            accepted=sum(g['status'] == 'accepted' for g in graphs.values()),
            graphs={}, diff_tool='get_task_graph_diff',
            task_logs='get_task_result',
        )
    else:
        result.update(results=[], costs=dict(proxy_rub=0, cli_credits=0),
                      scope='revision_only')
        missing = max(0, state.get('total', len(checks)) - len(checks))
        if state['status'] in ('queued', 'running'):
            result['pending'] = missing
        else:
            result['skipped'] = missing
    if payload_size(result) > SUMMARY_LIMIT and len(state['repo']) > 128:
        del result['repo']
        hidden['repo'] = 1
    if payload_size(result) > SUMMARY_LIMIT:
        result['over_limit'] = True
        return result

    # Include complete references in order. Never split a name or digest.
    for name, graph in graphs.items():
        result['graphs'][name] = {k: graph[k] for k in (
            'graph_id', 'status', 'patch_sha256',
        ) if k in graph}
        hidden['graphs'] -= 1
        if payload_size(result) > SUMMARY_LIMIT:
            del result['graphs'][name]
            hidden['graphs'] += 1
            break
    for check in checks:
        result['results'].append({k: check[k] for k in (
            'name', 'status', 'exit_code', 'log',
        ) if k in check})
        hidden['checks'] -= 1
        if payload_size(result) > SUMMARY_LIMIT:
            result['results'].pop()
            hidden['checks'] += 1
            break
    return result
