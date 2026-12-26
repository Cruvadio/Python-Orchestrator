"""Prepare, simulate, collect or replay the offline orders experiment."""

import argparse
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import mkdtemp
from unittest.mock import patch

from benchmarks import stage28, stage34, stage34_sim as sim, stage35, stage35_sim
from benchmarks.stage40_audit import audit, digest_file, inventory, manifest, schedule
from orchestrator import locked_config, read_object
from orchestrator_mcp import write_json
from orchestrator_series import fingerprint


OPERATOR = """Порядок работы в имитации
1. Выполните check. Сверьте номер пары, сторону, попытку, базу и отсутствие ошибок.
2. Для каждой стороны используйте только выданные ей README.txt и repo.
   Чистый чат и ответы имитирует simulate. Не переносите решения между сторонами.
3. После simulate --one проверьте ID и передайте их collect. При нарушении
   изоляции отметьте попытку через flag. При обрыве сначала проверьте check.
4. Для незавершённой попытки без результата явно запланируйте retry с её ID.
   Пересчёт replay читает только сохранённые материалы.
"""


def tools():
    here = Path(__file__).parent
    files = [here / f'stage{k}.py' for k in (14, 28, 32, 33, 34, 35, 39, 40)]
    files += [here / name for name in ('stage34_sim.py', 'stage35_sim.py', 'stage40_audit.py')]
    files.append(here.parent / 'orchestrator.py')
    files += [here.parent / f'orchestrator_{name}.py' for name in (
        'diagnostics', 'graph_review', 'sessions',
        'mcp', 'series', 'summary', 'usage', 'usage_links', 'graph_costs', 'forecast')]
    return {p.name: digest_file(p) for p in files}


def instructions(item, plan):
    route = item['route']
    scope = plan['scopes'][str(item['count'])]
    fixed = plan['plan']
    common = dict(goal=plan['goal'], files=scope, checks=plan['criteria'],
                  model=fixed['model'], reasoning=fixed['reasoning'],
                  base_ref=fixed['base_ref'], limits=fixed['limits'], output=fixed['output_format'])
    mode = ('Direct only. Do not use orchestration, workers or CLI review.'
            if route == 'direct' else
            'Use the simulated MCP series with compact responses and shared review.')
    return ('Isolated simulation only. Start with empty history. No network or paid calls.\n'
            + mode + '\n' + json.dumps(common, indent=2, ensure_ascii=False) + '\n').encode()


def workspace(root, item, plan):
    path = root / item['pair'] / item['attempt'] / item['route']
    path.mkdir(parents=True)
    shutil.copytree(root / 'base', path / 'repo')
    (path / 'README.txt').write_bytes(instructions(item, plan))


def prepare(root):
    root.mkdir(parents=True, exist_ok=False)
    plan = sim.seed(root, hidden=True)
    holdout = root / 'holdout'
    holdout.mkdir()
    with patch.object(sim, 'FILES', stage35_sim.HOLDOUT):
        fresh = sim.seed(holdout, hidden=True)
    sources = tools()
    plan.update(tools_sha256=fingerprint(sources))
    scopes = {str(n): [f'{t}/{f}' for t in stage34.names(n) for f in sim.FILES] for n in (3, 10)}
    criteria = [*stage34.QUALITY, 'zero_blockers', 'accepted', 'unchanged_api']
    order = schedule()
    extra = dict(version=40, source='simulation', plan=plan, order=order, scopes=scopes,
                 goal=sim.GOAL, criteria=criteria, tools=sources, python=sys.version,
                 worker=sim.FLASH, checks=[sha256(b).hexdigest() for b in (sim.CHECKS, sim.EXTRA)],
                 holdout=dict(base_ref=fresh['base_ref'], tasks_sha256=fresh['tasks_sha256'],
                              files=scopes['10'], purpose='forecast_only'),
                 overall=dict(api_rub=4 * plan['limits']['api_rub'],
                              worker_runs_per_graph=3, cli_calls_per_graph=1))
    for item in order:
        workspace(root, item, extra)
    extra['instructions'] = {f"{i['pair']}/{i['route']}": sha256(instructions(i, extra)).hexdigest()
                             for i in order}
    extra['base'] = inventory(root / 'base')
    extra['holdout']['base'] = inventory(holdout / 'base')
    stage35.save(root / 'plan.json', extra)
    (root / 'OPERATOR.txt').write_text(OPERATOR, encoding='utf-8')
    (root / 'sessions').mkdir()
    state = dict(version=40, plan_sha256=digest_file(root / 'plan.json'), attempts=[],
                 last='prepared', mechanisms=None, protocol_sha256=None)
    write_json(root / 'state.json', state)
    return check(root)


def load(root):
    state = read_object(root / 'state.json')
    plan = read_object(root / 'plan.json')
    if (state['plan_sha256'] != digest_file(root / 'plan.json') or plan['version'] != 40
            or plan['source'] != 'simulation' or plan['order'] != schedule()
            or plan['plan']['model'] != sim.MODEL or plan['worker'] != sim.FLASH
            or plan['tools'] != tools() or plan['python'] != sys.version
            or plan['checks'] != [sha256(b).hexdigest() for b in (sim.CHECKS, sim.EXTRA)]
            or inventory(root / 'base') != plan['base']
            or inventory(root / 'holdout/base') != plan['holdout']['base']
            or plan['holdout']['tasks_sha256'] == plan['plan']['tasks_sha256']):
        raise ValueError('plan_or_sources_changed')
    return state, plan


def current(state):
    index = 0
    number = 1
    order = schedule()
    for entry in state['attempts']:
        expected = order[index]
        if (any(entry[k] != expected[k] for k in ('pair', 'route', 'count', 'phase', 'index'))
                or entry['attempt'] != f"{expected['route']}-{number}"):
            raise ValueError('attempt_order_changed')
        if entry['status'] == 'interrupted':
            number += 1
        elif entry['status'] == 'collected':
            index += 1
            number = 1
        elif entry is state['attempts'][-1] and entry['status'] in ('started', 'ready'):
            return entry
        else:
            raise ValueError('invalid_attempt')
    if index < len(order):
        item = order[index]
        return dict(item, attempt=f"{item['route']}-{number}", status='pending')
    return None


def identity(item):
    return {key: item[key] for key in ('pair', 'route', 'attempt')}


def require(item, ids):
    if not item or identity(item) != ids:
        raise ValueError('wrong_attempt')


def check(root):
    state, plan = load(root)
    item = current(state)
    missing = []
    issues = []
    for expected in plan['order']:
        related = [e for e in state['attempts'] if e['pair'] == expected['pair']
                   and e['route'] == expected['route']]
        if related and related[-1]['status'] != 'interrupted':
            continue
        key = f"{expected['pair']}/{expected['route']}"
        attempt = f"{expected['route']}-{len(related)+1}"
        path = root / expected['pair'] / attempt / expected['route']
        if not (path / 'repo').is_dir() or inventory(path / 'repo') != plan['base']:
            issues.append(key + '/dirty_or_missing_workspace')
        elif (not (path / 'README.txt').is_file()
              or digest_file(path / 'README.txt') != plan['instructions'][key]):
            issues.append(key + '/changed_instructions')
        missing.append(key)
    if state['mechanisms'] is not None:
        issues.extend(audit(root)['issues'])
    if item and item['status'] in ('started', 'ready'):
        saved = root / item['pair'] / item['attempt'] / 'result.json'
        missing.insert(0, item['attempt'] + ('/collection' if saved.exists() else '/result'))
    return dict(ready=not issues and bool(item and item['status'] == 'pending'),
                last=state['last'], next=item and dict(identity(item), status=item['status']),
                missing=missing, issues=sorted(set(issues)), source='simulation')


def store_once(path, data):
    if path.exists():
        if path.read_bytes() != data:
            raise ValueError('existing_artifact_changed')
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + '.tmp')
        temp.write_bytes(data)
        temp.replace(path)


def store_json(path, value):
    store_once(path, (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode())


def begin(root, state, plan):
    # A separate, model-free mechanism rehearsal. No source sessions are read.
    path = root / 'mechanisms'
    if not path.exists():
        scratch = Path(mkdtemp(prefix='mechanisms-', dir=root))
        values = sim.mechanisms(scratch, keep_inputs=True)
        stage35.save(scratch / 'measurements.json', values)
        scratch.rename(path)
    values = read_object(path / 'measurements.json')
    state['mechanisms'] = inventory(path)
    spec = dict(version=34, source='simulation', plan=plan['plan'], pairs=[], mechanisms=values)
    write_json(root / 'protocol.json', spec)
    state.update(protocol_sha256=digest_file(root / 'protocol.json'), last='mechanisms')
    write_json(root / 'state.json', state)


def calls(folder, side):
    by_phase = {r['phase']: r for r in side['turns'] if 'review_id' not in r}
    result = []
    for file in sorted((folder / 'jobs-usage').glob('*.json')):
        call = read_object(file)
        phase = {'run_series': 'submit', 'get_series_result': 'review'}[call['tool']]
        if call['id'] != file.stem or call['series'] != side['series_id']:
            raise ValueError('wrong_call_reference')
        result.append(dict(call_id=file.stem, tool=call['tool'], **by_phase[phase]))
    return result


async def run_one(root, state, plan, item):
    folder = root / item['pair'] / item['attempt']
    number = item['index']
    order = schedule()
    position = next(i for i, row in enumerate(order)
                    if row['pair'] == item['pair'] and row['route'] == item['route'])
    item.update(status='started', plan_sha256=state['plan_sha256'])
    state['attempts'].append(item)
    write_json(root / 'state.json', state)
    # Do not inherit IDs of the chat driving the local rehearsal.
    with patch.dict(os.environ, CODEX_THREAD_ID='', CODEX_TURN_ID=''):
        side, counters, receipt = await sim.run_side(
            folder, folder, item['count'], item['route'], plan['plan'], number,
            300 * (position // 2) + 120 * (position % 2), prepared=True)
    record = dict(identity(item), source='simulation', side=side, counters=counters,
                  costs=receipt and receipt['costs'], calls=calls(folder, side),
                  sources=dict(manual_minutes='simulated_operator', interventions='simulated_operator',
                               seconds='local_clock', isolation='simulated_operator'))
    store_json(folder / 'result.json', record)
    item.update(status='ready', evidence=inventory(folder))
    state['last'] = item['attempt'] + '/result'
    write_json(root / 'state.json', state)


def publish(root, entries, plan, spec):
    first = entries[0]
    folder = root / first['pair']
    pair = dict(id=first['pair'], first=first['route'], count=first['count'])
    receipts = {}
    for entry in entries:
        source = folder / entry['attempt']
        route = entry['route']
        receipt = read_object(source / 'result.json')
        receipts[route] = receipt
        pair[route] = receipt['side']
        for patch_file in (source / route).glob('*.patch'):
            store_once(folder / route / patch_file.name, patch_file.read_bytes())
        for log in (source / 'sessions').rglob('*.jsonl'):
            store_once(root / 'sessions' / log.name, log.read_bytes())
        if route == 'experiment':
            for file in (source / 'jobs-graphs').rglob('*.json'):
                store_once(folder / file.relative_to(source), file.read_bytes())
            store_once(folder / 'config.json', (source / 'config.json').read_bytes())
    direct = receipts['direct']['counters']
    costs = receipts['experiment']['costs']
    control = dict(status='passed', usage=direct['tokens'], model=plan['model'],
                   credits=direct['credits'], key=plan['tasks_sha256'])
    store_json(folder / 'comparison.json', dict(control=control, acceptance=costs))
    compat = stage28.compare(costs, receipts['experiment']['counters'],
                             control['credits'] / first['count'], 'direct_chat')
    store_json(folder / 'stage28.json', compat)
    if first['count'] == 3:
        spec['mechanisms']['delegation'] = dict(ok=costs['completed'] == 3, pilot=first['pair'])
    if spec['pairs'] and spec['pairs'][-1]['id'] == pair['id']:
        if spec['pairs'][-1] != pair:
            raise ValueError('published_pair_changed')
    else:
        spec['pairs'].append(pair)
    write_json(root / 'protocol.json', spec)


def collect(root, ids):
    with locked_config(root / 'state.json', blocking=False):
        _collect(root, ids)


def _collect(root, ids):
    state, plan = load(root)
    item = current(state)
    require(item, ids)
    folder = root / item['pair'] / item['attempt']
    if item['status'] == 'started' and (folder / 'result.json').is_file():
        item.update(status='ready', evidence=inventory(folder))
    if item['status'] != 'ready' or inventory(folder) != item['evidence']:
        raise ValueError('missing_or_changed_attempt')
    receipt = read_object(folder / 'result.json')
    require(receipt, ids)
    if receipt['source'] != 'simulation' or receipt['calls'] != calls(folder, receipt['side']):
        raise ValueError('invalid_source_or_calls')
    completed = [a for a in state['attempts'] if a['status'] == 'collected']
    if item.get('isolation_violation'):
        raise ValueError('operator_isolation_violation')
    if len(completed) % 2:
        first = completed[-1]
        if inventory(root / first['pair'] / first['attempt']) != first['evidence']:
            raise ValueError('previous_side_changed')
        spec = read_object(root / 'protocol.json')
        if state['protocol_sha256'] != digest_file(root / 'protocol.json'):
            # A crash can leave a published pair ahead of the state pointer.
            previous = dict(spec, pairs=spec['pairs'][:-1])
            if first['count'] == 3:
                previous['mechanisms'] = read_object(root / 'mechanisms/measurements.json')
            raw = json.dumps(previous, ensure_ascii=False, indent=2) + '\n'
            if (not spec['pairs'] or spec['pairs'][-1]['id'] != item['pair']
                    or sha256(raw.replace('\n', os.linesep).encode()).hexdigest() != state['protocol_sha256']):
                raise ValueError('protocol_changed')
        publish(root, [first, item], plan['plan'], spec)
        state['protocol_sha256'] = digest_file(root / 'protocol.json')
        item['published'] = manifest(root / item['pair'])
    item['status'] = 'collected'
    state['last'] = f"{item['pair']}/{item['attempt']}/collected"
    write_json(root / 'state.json', state)


def retry(root, ids):
    with locked_config(root / 'state.json', blocking=False):
        _retry(root, ids)


def _retry(root, ids):
    state, plan = load(root)
    item = current(state)
    require(item, ids)
    folder = root / item['pair'] / item['attempt']
    if item['status'] != 'started' or (folder / 'result.json').exists():
        raise ValueError('only_interrupted_attempts_can_be_repeated')
    item.update(status='interrupted', evidence=inventory(folder))
    replacement = current(state)
    workspace(root, replacement, plan)
    state['last'] = f"{item['pair']}/{item['attempt']}/retry_planned"
    write_json(root / 'state.json', state)


def flag(root, ids):
    with locked_config(root / 'state.json', blocking=False):
        state, _ = load(root)
        item = next((e for e in state['attempts'] if identity(e) == ids), None)
        require(item, ids)
        item['isolation_violation'] = True
        write_json(root / 'state.json', state)


async def simulate(root, one=False):
    # Keep one writer for the full side, including the interval before the ID
    # is collected. Only an exited owner can leave an interrupted attempt.
    with locked_config(root / 'state.json', blocking=False):
        return await _simulate(root, one)


async def _simulate(root, one):
    while True:
        state, plan = load(root)
        item = current(state)
        if not item:
            return audit(root)
        if item['status'] != 'pending':
            raise ValueError('collect_or_explicitly_plan_retry')
        status = check(root)
        if not status['ready']:
            raise ValueError(', '.join(status['issues']))
        if not state['mechanisms']:
            begin(root, state, plan)
        await run_one(root, state, plan, item)
        if one:
            return dict(identity(item), status='ready')
        _collect(root, identity(item))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['prepare', 'check', 'simulate', 'collect', 'retry', 'flag', 'replay'])
    parser.add_argument('root', type=Path)
    parser.add_argument('--one', action='store_true', help='Stop before collection')
    for key in ('pair', 'route', 'attempt'):
        parser.add_argument('--' + key)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        if args.action == 'simulate':
            result = asyncio.run(simulate(root, args.one))
        elif args.action in ('collect', 'retry', 'flag'):
            ids = identity(vars(args))
            {'collect': collect, 'retry': retry, 'flag': flag}[args.action](root, ids)
            result = check(root)
        else:
            result = {'prepare': prepare, 'check': check, 'replay': audit}[args.action](root)
        if args.output:
            stage35.save(args.output, result)
        else:
            print(json.dumps(result, indent=2, allow_nan=False))
        if result.get('issues'):
            raise SystemExit(1)
    except stage34.INVALID as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
