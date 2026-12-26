"""Read local operation receipts, without following job report paths or running jobs."""

from collections import Counter
import json
from math import isfinite
import os
from pathlib import Path
import re
from time import time
from uuid import uuid4

from benchmarks.stage28 import tokens
from benchmarks.summarize import codex_credits


PHASES = ('preparation', 'execution', 'waiting', 'review', 'repair', 'unknown')
EVENTS = {
    'started': 'preparation', 'graph_created': 'preparation',
    'workers_started': 'execution', 'workflow_started': 'execution',
    'review_started': 'review', 'repair_started': 'repair',
}
TOOLS = {
    'get_settings': 'preparation', 'list_repositories': 'preparation',
    'get_task_summary': 'review',
    'get_task_result': 'review', 'get_relevant_diff': 'review',
    'get_graph_costs': 'review', 'get_graph_usage': 'review',
    'save_checkpoint': 'preparation', 'resume_checkpoint': 'preparation',
    'get_project_context': 'preparation', 'recommend_checkpoint': 'preparation',
    'analyze_task': 'preparation', 'inspect_code': 'preparation',
    'inspect_task_context': 'preparation', 'get_check_diagnostics': 'review',
    'run_series': 'execution', 'run_workflow': 'execution',
    'execute_task': 'execution', 'start_task_graph': 'execution',
    'execute_task_graph': 'execution', 'resume_task_graph': 'execution',
    'get_task_status': 'waiting', 'get_series_result': 'waiting',
    'get_workflow_result': 'waiting', 'get_task_graph': 'waiting',
    'review_task': 'review', 'review_task_graphs': 'review',
    'review_task_graph': 'review', 'get_task_graph_diff': 'review',
    'get_task_diff': 'review', 'record_review': 'review',
    'repair_task_graphs': 'repair', 'retry_task': 'repair',
    'retry_graph_node': 'repair',
}
for phase, names in {
    'preparation': ('get_test_cases', 'index_repository', 'find_symbol', 'prepare_task_batches',
                    'route_task', 'get_task_lessons', 'get_review_session', 'reset_review_session'),
    'execution': ('submit_task', 'apply_task', 'commit_task', 'cleanup_task', 'cancel_task',
                  'cancel_task_graph', 'cancel_series', 'cancel_workflow'),
    'review': ('set_task_learning', 'run_test_review', 'pre_review_task', 'verify_test_review',
               'audit_test_batch', 'reject_task', 'get_statistics', 'list_tasks',
               'confirm_graph_counterexample', 'record_graph_regression', 'decide_graph_node'),
}.items():
    TOOLS.update(dict.fromkeys(names, phase))
ID = re.compile(r'[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
BAD = (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError)


def safe_id(value):
    return value if isinstance(value, str) and ID.fullmatch(value) else None


def sibling(jobs, suffix):
    return jobs.with_name(jobs.name + '-' + suffix)


def record_call(jobs, name, args, result, started, size, failed=False, *,
                meter_id=None, input_bytes=None, detail=False):
    """Write one small local receipt per call. Never persist free-form fields."""
    if jobs is None:
        return
    result = result if isinstance(result, dict) else {}

    def reference(key):
        return safe_id(result.get(key)) or safe_id(args.get(key))

    receipt = dict(
        id=uuid4().hex, started=started, ended=time(), text_bytes=size,
        meter_id=meter_id, input_bytes=input_bytes, detail=detail,
        tool=name if name in TOOLS else 'other', failed=failed,
        thread=safe_id(os.getenv('CODEX_THREAD_ID')),
        turn=safe_id(os.getenv('CODEX_TURN_ID')),
        series=reference('series_id') or reference('workflow_id'),
        graph=reference('graph_id'), task=reference('task_id'),
    )
    folder = sibling(jobs, 'usage')
    try:
        folder.mkdir(exist_ok=True)
        (folder / (receipt['id'] + '.json')).write_text(
            json.dumps(receipt), encoding='utf-8')
    except OSError:
        # Failure to save telemetry must never cause a retry of the original tool.
        return


def exchange_delta(before, after, receipts=()):
    """Compare isolated readings. Only pass receipts selected for this interval."""
    fields = ('calls', 'errors', 'detail_reads', 'input_bytes', 'text_bytes')
    if before.get('meter_id') and before['meter_id'] == after.get('meter_id'):
        values = {k: after['totals'][k] - before['totals'][k] for k in fields}
        if min(values.values()) >= 0:
            return {**values, 'gap': False, 'source': 'meter',
                    'context_bytes': values['input_bytes'] + values['text_bytes']}
    # Missing calls cannot be ruled out after a restart. Never report the
    # recovered subtotal as a complete delta or add it to the process totals.
    seen = {}
    for row in receipts:
        key = safe_id(row.get('id'))
        if not key or seen.setdefault(key, row) != row:
            raise ValueError('Invalid or conflicting call receipt')
    known = list(seen.values())
    subtotal = {'calls': len(known)}
    for key in ('text_bytes', 'input_bytes'):
        counts = [row.get(key) for row in known]
        if counts and all(type(n) is int and n >= 0 for n in counts):
            subtotal[key] = sum(counts)
    if known and all(type(row.get('detail')) is bool for row in known):
        subtotal['detail_reads'] = sum(row['detail'] for row in known)
    return {'gap': True, 'source': 'receipts', 'context_bytes': None,
            'recovered': subtotal}


def read(path):
    return json.loads(path.read_bytes())


class Ledger:
    """Keep the same receipt snapshot across all selections of one report."""

    def __init__(self, jobs):
        self.root = Path(jobs)
        self.files = {}
        self.data = {}

    def paths(self, folder, pattern):
        key = folder, pattern
        if key not in self.files:
            self.files[key] = sorted(folder.glob(pattern))
        return self.files[key]

    def read(self, path):
        if path not in self.data:
            try:
                self.data[path] = read(path)
            except BAD:
                self.data[path] = None
        if not isinstance(self.data[path], dict):
            raise ValueError('Invalid receipt')
        return self.data[path]


def number(value):
    if type(value) not in (int, float) or not isfinite(value) or value < 0:
        raise ValueError('Invalid measurement')
    return value


def operation(state, jobs):
    phases = Counter()
    wait = number(state.get('wait_seconds', 0))
    at = number(state['created'])
    phase = 'preparation'
    for event in state['events']:
        stamp = number(event['at'])
        phases[phase] += number(stamp - at)
        at = stamp
        phase = EVENTS.get(event['event'], phase)
        if event['event'] == 'wave_finished':
            wait += number(event['wait_seconds'])
    tasks, graphs, reviews = set(), [], {}
    for graph in state['graphs'].values():
        key = safe_id(graph.get('graph_id'))
        if not key:
            continue
        graphs.append(key)
        tasks.update(graph.get('tasks', []))
        folder = sibling(jobs.root, 'graphs') / key / 'review-usage'
        for path in jobs.paths(folder, '*.json'):
            receipt = jobs.read(path)
            usage = {k: v for k, v in tokens(receipt).items() if k in receipt}
            if reviews.setdefault(path.stem, usage) != usage:
                raise ValueError('Conflicting review')
    costs = state.get('costs', {})
    workflow = state['kind'] == 'workflow'
    rub = costs.get('proxy_rub', 0 if workflow else None)
    stages = costs.get('stages', {})
    attempts = costs.get('worker_attempts', len(tasks))
    if type(attempts) is not int or attempts < 0:
        raise ValueError('Invalid attempt count')
    review_credits = round(sum(codex_credits(v) for v in reviews.values()), 8)
    last = state['events'][-1] if state['events'] else {}
    accepted = costs.get('completed')
    proof = costs.get('graphs', [])
    if (type(accepted) is not int or not graphs or len(proof) != len(graphs)
            or len(set(graphs)) != len(graphs)
            or {g['graph_id'] for g in proof} != set(graphs)
            or any(type(g['accepted']) is not bool for g in proof)
            or sum(g['accepted'] for g in proof) != accepted
            or costs.get('cost_incomplete') is not False):
        accepted = None
    return dict(
        id=state['id'], kind='workflow' if workflow else 'series',
        finished_at=at if last.get('event') == 'finished' else None, accepted=accepted,
        graphs=graphs, tasks=sorted(tasks), reviews=reviews, attempts=attempts,
        review_turns=len(reviews), review_credits=review_credits,
        proxy_rub=number(rub) if rub is not None else None,
        repair_rub=number(stages.get('repair_rub', 0)) if stages else None,
        incomplete=bool(costs.get('cost_incomplete') or rub is None
                        or costs.get('review_turns', 0) != len(reviews)
                        or costs.get('cli_credits', review_credits) != review_credits
                        or costs.get('worker_runs', 0) != len(tasks)
                        or state.get('status') in ('running', 'queued')),
        measured_wait_seconds=round(wait, 3),
        inferred_seconds={k: round(v, 3) for k, v in phases.items()},
        calls=0, text_bytes=0, chat_credits=0, phases={},
    )


def link_operations(jobs, bindings, rows, start, end, issues, blocked, thread, filtered,
                    *, known_turns):
    """Bind by exact identifiers only. Receipts are a separate audit ledger."""
    selected = {(r['thread'], r['turn']): r for r in rows}
    explicit, call_map = {}, {}
    if not isinstance(bindings, (list, tuple)):
        raise ValueError('Expected a list of bindings')
    for item in bindings:
        key = (item['thread_id'], item['turn_id'])
        if (not all(isinstance(k, str) and k for k in key)
                or not safe_id(item.get('series_id'))
                or not isinstance(item.get('call_ids', []), list)
                or not all(safe_id(k) for k in item.get('call_ids', []))):
            raise ValueError('Invalid binding identifiers')
        if key in explicit or item.get('phase', 'unknown') not in PHASES:
            raise ValueError('Duplicate turn or invalid phase')
        explicit[key] = item
        for cid in item.get('call_ids', []):
            if cid in call_map:
                raise ValueError('Duplicate MCP call')
            call_map[cid] = key
    for row in rows:
        binding = explicit.get((row['thread'], row['turn']), {})
        phase = binding.get('phase', 'unknown')
        row.update(series=binding.get('series_id'), phase=phase, calls=0,
                   evidence='explicit' if phase != 'unknown' else 'unknown')
        if phase == 'unknown' and row['polling'] == row['samples'] and row['samples']:
            row.update(phase='waiting', evidence='inferred')

    def problem(reason):
        issues.append(dict(thread=None, start=start.isoformat(), end=end.isoformat(),
                           reason=reason))

    if not filtered and any(key not in known_turns and key[0] not in blocked for key in explicit):
        problem('missing_bound_turn')
    low, high = start.timestamp(), end.timestamp()
    states, references, calls, hints = {}, {}, {}, {}
    outside = set()
    if jobs:
        if not isinstance(jobs, Ledger):
            jobs = Ledger(jobs)
        for path in jobs.paths(sibling(jobs.root, 'series'), '*/status.json'):
            try:
                state = jobs.read(path)
                sid = state['id']
                if not safe_id(sid) or sid != path.parent.name:
                    raise ValueError()
                for graph in state['graphs'].values():
                    for ref in [graph.get('graph_id'), *graph.get('tasks', [])]:
                        if ref:
                            references[ref] = sid
                states[sid] = state
            except BAD:
                problem('invalid_series')
        for path in jobs.paths(sibling(jobs.root, 'usage'), '*.json'):
            try:
                data = jobs.read(path)
                cid = data['id']
                if not safe_id(cid) or cid != path.stem:
                    raise ValueError()
                if not low <= number(data['started']) < high:
                    outside.add(cid)
                    continue
                number(data['ended'] - data['started'])
                number(data['text_bytes'])
                recorded = (data.get('thread'), data.get('turn'))
                key = call_map.get(cid, recorded)
                if any(value and value != wanted
                       for value, wanted in zip(recorded, key, strict=True)):
                    problem('mcp_binding_conflict')
                    continue
                if key[0] in blocked or (thread and key[0] != thread):
                    continue
                row = selected.get(key)
                if filtered and not row:
                    continue
                sid = (data.get('series') or references.get(data.get('graph'))
                       or references.get(data.get('task')))
                if sid is not None and not safe_id(sid):
                    raise ValueError()
                tool = data.get('tool') if data.get('tool') in TOOLS else 'other'
                phase = TOOLS.get(tool, 'unknown')
                size = data.get('input_bytes')
                if size is not None and (type(size) is not int or size < 0):
                    raise ValueError()
                detail = data.get('detail')
                if detail is not None and type(detail) is not bool:
                    raise ValueError()
                if row:
                    row['calls'] += 1
                    hints.setdefault(key, set()).add(phase)
                    if sid:
                        if row['series'] and row['series'] != sid:
                            row['issues'].append('ambiguous_series')
                            row['series'] = None
                        elif 'ambiguous_series' not in row['issues']:
                            row['series'] = sid
                    sid = sid or row['series']
                calls[cid] = dict(series=sid, linked=bool(row), thread=key[0], turn=key[1],
                                  tool=tool, input_bytes=size, detail=detail,
                                  started=data['started'], ended=data['ended'],
                                  failed=bool(data.get('failed')),
                                  text_bytes=data['text_bytes'],
                                  phase=phase)
            except BAD:
                problem('invalid_mcp_receipt')

    if any(key in selected and cid not in calls and cid not in outside
           for cid, key in call_map.items()):
        problem('missing_mcp_receipt')
    linked = {r['series'] for r in rows if r['series']}
    linked.update(c['series'] for c in calls.values() if c['series'])
    series, reviews = {}, {}
    for sid, state in states.items():
        try:
            if sid not in linked and (filtered or blocked or not
                                      low <= number(state['created']) < high):
                continue
            entry = operation(state, jobs)
            for rid, usage in entry['reviews'].items():
                if reviews.setdefault(rid, usage) != usage:
                    problem('conflicting_review')
            if entry['incomplete']:
                problem('incomplete_series')
            series[sid] = entry
        except BAD:
            problem('invalid_series')
    if linked - series.keys():
        problem('missing_series')
    for data in calls.values():
        entry = series.get(data['series'])
        if entry:
            entry['calls'] += 1
            entry['text_bytes'] += data['text_bytes']
    checked = set()
    for key, row in selected.items():
        if row['phase'] == 'unknown' and len(hints.get(key, ())) == 1:
            hint, = hints[key]
            if hint != 'unknown':
                row.update(phase=hint, evidence='inferred')
        entry = series.get(row['series'])
        if not entry:
            continue
        entry['chat_credits'] = round(entry['chat_credits'] + row['credits'], 8)
        phase = row['phase']
        entry['phases'][phase] = round(entry['phases'].get(phase, 0) + row['credits'], 8)
        review = explicit.get(key, {}).get('review_id')
        if review and not row['partial_selection']:
            usage = entry['reviews'].get(review)
            if (row['kind'] != 'cli' or review in checked or not usage
                    or any(row[k] != v for k, v in usage.items())):
                row['issues'].append('review_mismatch')
            checked.add(review)
        elif review:
            row['issues'].append('partial_review')
    task_ids = [t for item in series.values() for t in item['tasks']]
    if len(set(task_ids)) != len(task_ids):
        problem('shared_worker_task')
    summary = dict(
        calls=len(calls), unbound_calls=sum(not c['linked'] for c in calls.values()),
        failed_calls=sum(c['failed'] for c in calls.values()),
        measured_call_seconds=round(sum(c['ended'] - c['started'] for c in calls.values()), 3),
        text_bytes=sum(c['text_bytes'] for c in calls.values()),
        calls_by_phase=dict(Counter(c['phase'] for c in calls.values())),
        unbound_credits=round(sum(r['credits'] for r in rows
                                  if r['series'] not in series), 8),
        review_turns=len(reviews),
        review_credits=round(sum(codex_credits(v) for v in reviews.values()), 8),
        attempts=sum(item['attempts'] for item in series.values()),
    )
    return dict(summary=summary, series=list(series.values()), calls=calls)
