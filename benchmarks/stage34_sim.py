"""Synthetic stage 34. Only generated order code runs. Model boundaries are replaced."""

import ast
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from fastmcp import Client

from benchmarks import stage28, stage32, stage33
from benchmarks.stage14 import FILES, GOAL, HERE
from benchmarks.stage34 import ROUTES, evaluate, names
from orchestrator import git, read_object, run_environment
from orchestrator_graph_costs import record
from orchestrator_mcp import create_server, write_json
from orchestrator_series import fingerprint, operation
from orchestrator_summary import payload_size, response
from orchestrator_usage import Reader


MODEL = 'synthetic-codex'
FLASH = 'proxyapi/deepseek/deepseek-v4.1-flash-1214'
CHECKS = (HERE / 'orders_checks.py').read_bytes()
EXTRA = b"""from amounts import cents
from duplicates import latest
from report import summarize
class Rev(int):
    pass
try:
    latest([dict(id='x', rev=Rev(1))])
except ValueError:
    pass
else:
    raise AssertionError('int subclass')
assert cents('1'+'0'*4500)==10**4502
assert cents('-0.005')==-1
assert summarize([dict(id='x',rev=1,cancelled=True)])=={}
assert summarize([dict(id='x',rev=2,currency='usd',amount='1',cancelled='no')])=={'USD':100}
"""
# Two canned implementations, fixed before either side executes.
DIRECT = {
    'amounts.py': r'''import re

def cents(value):
    if not isinstance(value, str):
        raise ValueError()
    match = re.fullmatch(r'([+-]?)([0-9]+)(?:[.,]([0-9]+))?', value.strip())
    if not match:
        raise ValueError()
    sign, whole, part = match.groups()
    part = (part or '') + '000'
    n = 0
    for ch in whole + part[:2]:
        n = n * 10 + int(ch)
    n += part[2] >= '5'
    return -n if sign == '-' else n
''',
    'duplicates.py': '''def latest(rows):
    by_id = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError()
        key, rev = row.get('id'), row.get('rev')
        if not isinstance(key, str) or not key.strip() or type(rev) is not int or rev < 0:
            raise ValueError()
        key = key.strip()
        if key not in by_id or rev >= by_id[key]['rev']:
            by_id[key] = row
    return list(by_id.values())
''',
    'report.py': '''import re
from amounts import cents
from duplicates import latest

def summarize(rows):
    result = {}
    for row in latest(rows):
        if row.get('cancelled') is True:
            continue
        key = row.get('currency')
        if not isinstance(key, str) or not re.fullmatch('[a-zA-Z]{3}', key.strip()):
            raise ValueError()
        key = key.strip().upper()
        result[key] = result.get(key, 0) + cents(row.get('amount'))
    return result
''',
}
EXPERIMENT = {
    'amounts.py': r'''import re
from decimal import Decimal, localcontext, ROUND_HALF_UP

def cents(value):
    if not isinstance(value, str):
        raise ValueError()
    s = value.strip().replace(',', '.')
    if not re.fullmatch(r'[+-]?[0-9]+(?:\.[0-9]+)?', s):
        raise ValueError()
    with localcontext() as ctx:
        ctx.prec = len(s) + 4
        return int((Decimal(s)*100).to_integral_value(rounding=ROUND_HALF_UP))
''',
    'duplicates.py': '''def latest(rows):
    winners = {}
    for item in rows:
        if not isinstance(item, dict) or not isinstance(item.get('id'), str):
            raise ValueError()
        name = item['id'].strip()
        revision = item.get('rev')
        if not name or type(revision) != int or revision < 0:
            raise ValueError()
        if winners.setdefault(name, item)['rev'] <= revision:
            winners[name] = item
    return list(winners.values())
''',
    'report.py': '''from collections import defaultdict
from amounts import cents
from duplicates import latest

def summarize(rows):
    totals = defaultdict(int)
    for winner in latest(rows):
        if winner.get('cancelled') is True:
            continue
        raw = winner.get('currency')
        if not isinstance(raw, str):
            raise ValueError()
        code = raw.strip()
        if len(code) != 3 or not code.isascii() or not code.isalpha():
            raise ValueError()
        totals[code.upper()] += cents(winner.get('amount'))
    return dict(totals)
''',
}


def command(repo, *args):
    return git(repo, '-c', 'core.autocrlf=false', *args, env=run_environment())


def seed(root, *, hidden=False):
    repo = root / 'base'
    repo.mkdir()
    for name in names(10):
        sub = repo / name
        sub.mkdir()
        for file, text in FILES.items():
            (sub / file).write_bytes(text.encode())
        if not hidden:
            (sub / 'orders_checks.py').write_bytes(CHECKS)
            (sub / 'regression.py').write_bytes(EXTRA)
    command(repo, 'init', '-q')
    command(repo, 'add', '.')
    git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
        'commit', '--no-gpg-sign', '-qm', 'Orders', env=dict(
            run_environment(), GIT_AUTHOR_DATE='2000-01-01T00:00:00Z',
            GIT_COMMITTER_DATE='2000-01-01T00:00:00Z'))
    limits = dict(seconds=1800, manual_minutes=5, interventions=2,
                  api_rub=1500, local_seconds=120)
    tools = [Path(__file__), HERE / 'stage34.py', HERE / 'stage28.py',
             HERE.parent / 'orchestrator_usage.py', HERE.parent / 'orchestrator_series.py',
             HERE.parent / 'orchestrator_mcp.py']
    return dict(
        base_ref=command(repo, 'rev-parse', 'HEAD').decode().strip(),
        tasks_sha256=fingerprint([FILES, GOAL]), tests_sha256=sha256(CHECKS+EXTRA).hexdigest(),
        tools_sha256=sha256(b''.join(p.read_bytes() for p in tools)).hexdigest(),
        config_sha256=fingerprint([limits, MODEL, FLASH, sys.version]),
        permissions_sha256=fingerprint(list(FILES)), limits=limits,
        model=MODEL, reasoning='medium', output_format='git-diff-v1')


def audit(path, repo, name, solution):
    sub = repo / name
    for file, text in solution.items():
        (sub / file).write_bytes(text.encode())
    diff = command(repo, 'diff', '--binary', '--full-index', '--no-ext-diff',
                   '--no-textconv', 'HEAD', '--', name)
    (path / (name + '.patch')).write_bytes(diff)
    files = {f'{name}/{file}' for file in FILES}
    changed = set(command(repo, 'diff', '--name-only', 'HEAD', '--', name).decode().splitlines())
    scope = changed == files
    # Check the whole diff against the index, then inspect the public API independently.
    command(repo, 'diff', '--check', 'HEAD', '--', name)
    git(repo, 'apply', '--check', '--cached', '-', data=diff, env=run_environment())
    review = scope and diff.count(b'diff --git ') == len(FILES)
    for file, original in FILES.items():
        module = ast.parse((sub / file).read_bytes())
        expected = ast.parse(original).body[-1]
        definitions = [n for n in module.body if isinstance(n, ast.FunctionDef)]
        review &= (len(definitions) == 1 and definitions[0].name == expected.name
                   and ast.dump(definitions[0].args) == ast.dump(expected.args)
                   and not definitions[0].decorator_list)
        for node in ast.walk(module):
            if isinstance(node, ast.Import):
                review &= all(n.name == 're' for n in node.names)
            if isinstance(node, ast.ImportFrom):
                review &= node.module in ('decimal', 'collections', 'amounts', 'duplicates')
    codes = []
    # Check only the submitted modules, with independent tests outside both workspaces.
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        for file in FILES:
            shutil.copyfile(sub / file, work / file)
        (work / 'orders_checks.py').write_bytes(CHECKS)
        (work / 'regression.py').write_bytes(EXTRA)
        for args in (['orders_checks.py', '--all'], ['regression.py']):
            proc = subprocess.run([sys.executable, '-B', '-E', '-s', *args], cwd=work,
                                  env=run_environment(), capture_output=True, timeout=30)
            codes.append(proc.returncode)
            (path / f'{name}-{args[0]}.log').write_bytes(proc.stdout + proc.stderr)
    ok = review and codes == [0, 0]
    return dict(patch_sha256=sha256(diff).hexdigest(), exit_codes=codes, full_diff=bool(diff),
                file_scope=scope, review_passed=review, independent_tests=codes[0] == 0,
                no_regressions=codes[1] == 0, accepted=ok, blockers=[] if ok else ['audit'])


def usage(fresh, cached=0, output=100):
    return dict(input_tokens=fresh+cached, cached_input_tokens=cached, output_tokens=output)


def trace(root, steps, start=0, kind='vscode', cwd='orders'):
    thread = str(uuid4())
    rows, refs = [], []
    total = usage(0, 0, 0)

    def event(t, tag, **data):
        at = datetime(2026, 12, 24, tzinfo=timezone.utc) + timedelta(seconds=t)
        if tag in ('task_started', 'task_complete', 'token_count'):
            data['type'], tag = tag, 'event_msg'
        rows.append(dict(timestamp=at.isoformat(), type=tag, payload=data))

    event(start, 'session_meta', id=thread, source=kind, cwd=cwd)
    for i, (phase, counters) in enumerate(steps):
        turn = str(uuid4())
        at = start + i * 5
        event(at, 'task_started', turn_id=turn)
        event(at+1, 'turn_context', turn_id=turn, model=MODEL, effort='medium')
        event(at+2, 'token_usage_record', turn_id=turn, thread_id=thread,
              response_id=str(uuid4()), usage=counters)
        total = {k: v+counters[k] for k, v in total.items()}
        event(at+3, 'token_count', info=dict(total_token_usage=total, last_token_usage=counters))
        event(at+4, 'task_complete', turn_id=turn)
        if phase != 'prior':
            refs.append(dict(thread_id=thread, turn_id=turn, phase=phase))
    folder = root / 'sessions/2026/12/24'
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / f'rollout-test-{thread}.jsonl'
    file.write_text(''.join(json.dumps(r)+'\n' for r in rows), encoding='utf-8')
    return refs, file


async def through_mcp(folder, repo, tasks):
    """Use actual MCP submission and coordination, replace both paid boundaries."""
    jobs = folder / 'jobs'
    config = folder / 'config.json'
    files = [f'{t}/{f}' for t in tasks for f in FILES]
    entry = dict(path=str(repo), worker_files=files, graph_auto_files=files,
                 container_checks={'orders': ['python', 'orders_checks.py', '--all']},
                 isolation={'backend': 'docker'})
    write_json(config, dict(repositories={'orders': entry}, model=FLASH))
    request = dict(
        request_id=uuid4().hex, repo='orders', wait_seconds=0,
        items=[dict(id=t, files=[f'{t}/{f}' for f in FILES], checks=['orders'],
                    risk='low', requires_investigation=False, goal=GOAL) for t in tasks],
        limits=dict(budget_rub=1500, max_worker_runs=3*len(tasks), max_cli_calls=len(tasks),
                    max_parallel=5, timeout_seconds=1800),
        authorized=True, review_authorized=True)
    results = {}
    batch = []
    with (patch('orchestrator_series.launch'),
          patch('orchestrator_mcp.start_worker', side_effect=AssertionError),
          patch('orchestrator_sessions.Reviewer.run', side_effect=AssertionError),
          patch('orchestrator_sessions.codex', side_effect=AssertionError)):
        async with Client(create_server(config, jobs)) as client:
            receipt = await client.call_tool('run_series', request)
            sid = receipt.data['series_id']
            runner = create_server(config, jobs, series_id=sid)

            async def drive(gid, *_):
                path = runner.graphs.path(gid)
                graph = read_object(path)
                name = graph['groups'][0]['files'][0].split('/')[0]
                result = audit(folder / 'experiment', repo, name, EXPERIMENT)
                results[name] = dict(result, graph_id=gid)
                for i, node in enumerate(graph['groups']):
                    task = uuid4().hex
                    output = path.parent / (task + '.json')
                    attempts = [dict(worker='passed', cost_rub=1)]
                    if name == 'order01' and not i:
                        attempts.insert(0, dict(worker='failed', cost_rub=1))
                    write_json(output, dict(attempts=attempts, cost_rub=len(attempts),
                                            cost_incomplete=False))
                    node.update(task_id=task, state='accepted', report_path=str(output))
                write_json(path, graph)
                return dict(status='ready_for_review', patch_sha256=result['patch_sha256'],
                            checks={'orders': 'passed' if result['accepted'] else 'failed'})

            async def review(patches, authorized):
                if not authorized:
                    return dict(max_cli_calls=1)
                packet = dict(generation=uuid4().hex, turn=1, answer={},
                              usage=usage(1600*len(patches), 6000, 130*len(patches)))
                batch.append(packet)
                verdicts = {}
                for gid, digest in patches.items():
                    path = runner.graphs.path(gid)
                    graph = read_object(path)
                    row = next(r for r in results.values() if r['graph_id'] == gid)
                    ok = row['accepted'] and digest == row['patch_sha256']
                    item = dict(status='accepted' if ok else 'rework', requires_review=not ok,
                                patch_sha256=digest, review=packet,
                                checks={'orders': 'passed' if ok else 'failed'})
                    record(path.parent, graph, item, write_json)
                    verdicts[gid] = item
                return dict(results=verdicts)

            runner.drive = drive
            runner.review = review
            await runner.run()
            result = await client.call_tool('get_series_result', {'series_id': sid})
            meter = (await client.call_tool('get_context_usage', {})).data['totals']
            state = operation(jobs, sid)
            return results, state, batch, dict(summary_bytes=payload_size(result.data),
                                               mcp=meter, polls=0, series_id=sid)


async def run_side(root, folder, count, route, plan, index, offset, *, prepared=False):
    start = perf_counter()
    tasks = names(count)
    path = folder / route
    repo = path / 'repo'
    if not prepared:
        shutil.copytree(root / 'base', repo)
    base = command(repo, 'rev-parse', 'HEAD').decode().strip()
    if base != plan['base_ref'] or command(repo, 'status', '--porcelain'):
        raise ValueError('Fixture is not clean')
    is_control = route == 'direct'
    meta = dict(summary_bytes=0, polls=0)
    state = None
    if is_control:
        results = {t: audit(path, repo, t, DIRECT) for t in tasks}
        steps = [('plan', usage(8000))]
        steps += [('work', usage(7000 + index*300, 14000, 1150)) for t in tasks]
        api = 0
    else:
        results, state, batch, meta = await through_mcp(folder, repo, tasks)
        steps = [('plan', usage(8000)), ('submit', usage(1700, 8000, 300*count)),
                 ('review', usage(1100*count + meta['summary_bytes']//3, 12500, 300)),
                 ('repair', usage(600, 8000, 90))]
        api = state['costs']['proxy_rub']
    steps.append(('final', usage(450, 16000, 250)))
    turns, log = trace(root, steps, start=offset, cwd=str(repo))
    measured = stage28.measure(stage28.read_turns(log), [r['turn_id'] for r in turns])
    if not is_control:
        for packet in batch:
            ref, _ = trace(root, [('review', packet['usage'])], start=offset+10,
                           kind='exec', cwd=str(repo))
            turns.append(dict(ref[0], review_id=packet['generation'] + '-1'))
    service, _ = trace(root, [('system', usage(300))], start=offset+1,
                       kind={'subagent': {'other': 'guardian_review'}})
    data = dict({k: v for k, v in plan.items() if k != 'limits'}, **meta,
                turns=turns+service, workspace=str(repo), clean_start=True, independent=True,
                complete_history=True, children_accounted=True, results=results, api_rub=api,
                api_source='simulation', manual_minutes=0, interventions=0, local_seconds=0,
                seconds=round(perf_counter()-start, 4), features=['direct'] if is_control
                else ['series', 'compact', 'shared_review'])
    return data, measured, state


async def pair(root, spec, count, index):
    pid = f'orders-{count}-{index}'
    folder = root / pid
    folder.mkdir()
    order = ROUTES if index % 2 else ROUTES[::-1]
    result = dict(id=pid, count=count, first=order[0])
    logs = {}
    for position, route in enumerate(order):
        offset = 300*len(spec['pairs']) + 120*position
        side, measure, receipt = await run_side(root, folder, count, route, spec['plan'],
                                                index, offset)
        result[route] = side
        logs[route] = measure
        if receipt:
            state = receipt
    control = dict(status='passed', usage=logs['direct']['tokens'], model=MODEL,
                   credits=logs['direct']['credits'], key=spec['plan']['tasks_sha256'])
    write_json(folder / 'comparison.json', dict(control=control, acceptance=state['costs']))
    compatibility = stage28.compare(state['costs'], logs['experiment'],
                                    control['credits']/count, 'direct_chat')
    write_json(folder / 'stage28.json', compatibility)
    spec['pairs'].append(result)
    write_json(root / 'protocol.json', spec)
    return state


def mechanisms(root, *, keep_inputs=False):
    """Isolate one change per replay. Never add their percentages to a pair."""
    # The same sealed local command result can be read incrementally or once.
    data = b'order-1,123\n'
    script = 'import sys; sys.stdout.buffer.write(' + repr(data) + ')'
    def wait_result(coordinated):
        p = subprocess.run([sys.executable, '-I', '-c', script], capture_output=True,
                           timeout=10, env=run_environment())
        states = ['queued', 'running', 'running', 'running', 'completed']
        reads = states[-1:] if coordinated else states
        return dict(exit_code=p.returncode, artifact=sha256(p.stdout).hexdigest(),
                    reads=len(reads), repeated_polls=sum(
                        x == y for x, y in zip(reads[:-1], reads[1:], strict=True)))
    a, b = wait_result(False), wait_result(True)
    waiting = dict(ok=a['artifact'] == b['artifact'] == sha256(data).hexdigest()
                   and a['exit_code'] == b['exit_code'] == 0,
                   direct=a, coordinated=b)
    graphs = {t: dict(graph_id=uuid4().hex, status='accepted', checks={'orders': 'passed'},
                      patch_sha256=fingerprint(t)) for t in names(10)}
    graphs['order03'].update(status='needs_review', findings={'review': {'g': 'blocked'}})
    events = [dict(event='verdict', graph_id=v['graph_id'], status=v['status'],
                   patch_sha256=v['patch_sha256']) for v in graphs.values()]
    state = dict(kind='series', id=uuid4().hex, repo='orders', status='incomplete',
                 base_ref='a'*40, graphs=graphs, events=events, costs={})
    compact = response(state)
    full = response(state, compact=False)
    page = response(state, cursor=compact['cursor'])
    details = {r['graph']: r['result'] for r in page['details'] if 'graph' in r}
    mcp = dict(ok=(details == graphs and any(r.get('findings') == graphs['order03']['findings']
                       for r in compact['blockers'])
                   and all(compact['graphs'].get(k, {}).get('status') == v['status']
                           for k, v in graphs.items())), full_bytes=payload_size(full),
               compact_bytes=payload_size(compact), detail_reads=1,
               with_details_bytes=payload_size(compact)+payload_size(page))
    handoff = root / 'handoff'
    pairs = []
    for pause in (60, 3600):
        prior = ('prior', usage(100000))
        cached = 90000 if pause < 300 else 0
        # Each control needs a dedicated thread with an actual time gap.
        direct, file = trace(handoff, [prior, ('work', usage(100000-cached, cached, 1000))])
        events = [json.loads(line) for line in file.read_bytes().splitlines()]
        for row in events[-5:]:
            dt = datetime.fromisoformat(row['timestamp']) + timedelta(seconds=pause-1)
            row['timestamp'] = dt.isoformat()
        file.write_text(''.join(json.dumps(r)+'\n' for r in events), encoding='utf-8')
        save, _ = trace(handoff, [prior, ('save', usage(3000, output=1000))])
        fresh, _ = trace(handoff, [('verify', usage(24000, output=1000)),
                                   ('reread', usage(4000, output=1000)),
                                   ('work', usage(9000, output=1000))], start=9+pause)
        common = dict(accepted=True, state_sha256=fingerprint(FILES),
                      decisions_sha256=fingerprint(GOAL), result_sha256=sha256(data).hexdigest())
        pairs.append({'repo': 'orders', 'task_class': 'import', 'long_history': True,
                      'pause_seconds': pause, 'continue': dict(common, turns=direct),
                      'resume': dict(common, turns=save+fresh)})
    if keep_inputs:
        write_json(handoff / 'pairs.json', dict(pairs=pairs))
        write_json(root / 'exchange.json', dict(state=state, compact=compact, page=page, full=full))
    compared = stage32.compare(Reader.load(handoff / 'sessions'), pairs)
    resume = dict(ok=not any(p['issues'] for p in compared['pairs']), groups=compared['groups'])
    diagnostic = stage33.compare()
    return dict(waiting=waiting, mcp=mcp, resume=resume,
                logs=dict(ok=diagnostic['quality']['correct'], **diagnostic))


async def simulate(root, *, pilot_only=False):
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=False)
    plan = seed(root)
    spec = dict(version=34, source='simulation', plan=plan, pairs=[],
                mechanisms=mechanisms(root))
    write_json(root / 'protocol.json', spec)
    pilot = await pair(root, spec, 3, 1)
    spec['mechanisms']['delegation'] = dict(
        ok=pilot['status'] == 'completed' and pilot['costs']['completed'] == 3,
        pilot=spec['pairs'][0]['id'])
    write_json(root / 'protocol.json', spec)
    if not pilot_only and evaluate(root)['decision']['pilot_passed']:
        for index in range(1, 4):
            await pair(root, spec, 10, index)
