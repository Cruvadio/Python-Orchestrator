"""Offline rehearsal and fail-closed replay for stage 50. No provider or Codex launch."""

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from statistics import median
from time import time
from uuid import uuid4

from benchmarks.stage45 import node, prepare, simulator
from benchmarks.stage49 import PROFILE, VISIBLE, accept, check, verify
from benchmarks.stage49_cases import catalogue
from benchmarks.stage49_direct import respond
from orchestrator import read_object, working_tree_changed
from orchestrator_flash_budget import digest, read_ledger
from orchestrator_inspection import DockerChecks, final_review, independent
from orchestrator_mission import Mission, diff
from orchestrator_outcomes import evidence, mission_record, replay
from orchestrator_sessions import atomic


def budget(n):
    return {
        'graph_rub': 10,
        'graph_calls': 15,
        'rub': 10 * n,
        'calls': 15 * n,
        'cli': n,
        'threshold': 30 if n == 3 else 60,
        'side_seconds': 1800 if n == 3 else 3600,
    }


def fixture(case):
    """Script the provider on the host. Peer outputs and closed test results are never inputs."""

    def answer(p):
        if p['action'] == 'plan':
            group = node('unit', case.write[0])
            group['files'] = case.write
            group['goal'] = case.result
            return {'reason': 'initial', 'nodes': [group]}
        if p['action'] == 'self_review':
            return {'sha': p['sha'], 'findings': []}
        if p['action'] == 'implementation' and set(p['files']) == set(case.write):
            return {'files': case.correct.copy()}
        raise ValueError('Unexpected fixture request')

    return simulator(answer)


def snap(files, author, ok):
    return {
        'author': author,
        'sha': digest(files),
        'scope': True,
        'regressions': ok,
        'review': True,
        'tests': ok,
        'accepted': ok,
    }


def execute(folder, case, side, stamp, *, driver=None):
    start = time()
    key = case.key
    session = uuid4().hex
    contract = {
        'write': case.write,
        'protected': sorted(set(case.files) - set(case.write)),
        'kind': case.kind,
        'result': case.result,
        'planning': len(case.write) > 1,
        'self_review': True,
        'repair': True,
    }
    config, jobs, plan, entry = prepare(
        folder,
        case.files,
        {key: contract},
        {'visible': VISIBLE},
        limits={
            'budget_rub': 10,
            'max_cli_calls': 1,
            'timeout_seconds': driver.seconds() if driver else 1800,
        },
        policy=driver.policy()
        if driver
        else {'series_calls': 15, 'experiment_rub': 10, 'key_rub': 10, 'balance_rub': 10},
    )
    repo = Path(plan['path'])
    initial = {k: (repo / k).read_bytes().decode() for k in case.files}
    if (
        initial != case.files
        or digest(initial) != stamp['base']
        or working_tree_changed(repo)
        or {p.name for p in repo.iterdir()} != set(case.files) | {'.git'}
    ):
        raise ValueError('Unclean or changed participant scope')
    receipts = []

    def chat(phase, inputs, outputs):
        turn = session + '/' + phase
        receipts.append(
            {
                'kind': 'chat',
                'thread': session,
                'id': turn,
                'tasks': [key],
                'phase': phase,
                'usage': {
                    'input_tokens': inputs,
                    'cached_input_tokens': 0,
                    'output_tokens': outputs,
                },
            }
        )
        return turn

    if driver:
        driver.bind(folder, case, config, plan, receipts)
    if side == 'D':
        if driver:
            answer, turn = driver.chat('direct', initial)
            session = receipts[-1]['thread']
        else:
            turn = chat('direct', 1000, 200)
            answer = respond(key, initial)
        history = [{'type': 'edit', 'author': 'codex', 'turn': turn}]
        candidate = {**initial, **answer}
        if not case.scope(candidate) or not check(candidate, case.visible):
            raise ValueError('Direct check failed: ' + key)
    else:
        history = (
            [{'type': 'submit', 'author': 'host'}]
            if driver
            else [{'type': 'submit', 'author': 'codex', 'turn': chat('prepare', 50, 10)}]
        )
        m = Mission(
            config, jobs, plan, key, driver.flash if driver else fixture(case), DockerChecks(entry)
        )
        s = m.run()
        candidate = s['files']
        if s['status'] != 'ready_for_review' or not case.scope(candidate):
            raise ValueError('Delegation incomplete: ' + key)
        history.extend(
            {'type': 'edit', 'author': 'flash', 'operation': r['operation']} for r in s['snapshots']
        )

        def cli(prompt, schema):
            if list(schema) != [key] or s['sha'] not in prompt:
                raise ValueError('Review binding')
            return {key: 'PASS'}, {
                'input_tokens': 200,
                'cached_input_tokens': 0,
                'output_tokens': 50,
            }

        independent([m], driver.review if driver else cli, authorized=True)
        receipts.extend(evidence(config, m.folder, plan['id']))
        if m.s['status'] != 'final_review':
            raise ValueError('Independent review rejected')
    # Inspect the complete target copy independently from the submitted worktree.
    target = folder / 'target'
    target.mkdir()
    for name, value in candidate.items():
        (target / name).write_bytes(value.encode())
    actual = {p.name: p.read_bytes().decode() for p in target.iterdir()}
    patch = diff(initial, actual)
    if not patch or not case.scope(actual) or working_tree_changed(repo):
        raise ValueError('No valid full patch')
    (folder / 'candidate.patch').write_bytes(patch.encode())
    if driver:
        answer, turn = driver.chat('final', initial, patch)
        if side == 'E':
            session = receipts[-1]['thread']
        if answer != {'verdict': 'PASS'}:
            raise ValueError('Final review rejected')
    else:
        turn = chat('final', 50, 10)
    history.append({'type': 'review', 'author': 'codex', 'turn': turn})
    if side == 'E':
        final_review(m, digest(actual), True, target=actual, reviewed_diff=patch)
    elif not check(actual, case.visible):
        raise ValueError('Target changed')
    locked = digest(actual)
    atomic(folder / 'cutoff.json', {'sha': locked, 'patch': digest(patch), 'time': time()})
    # No return channel to the completed participants after this point.
    result = accept(case, actual)
    if digest(actual) != locked:
        raise ValueError('Modified locked snapshot')
    if side == 'D':
        task = {
            'kind': case.kind,
            'first': None,
            'final': snap(actual, 'codex', result),
            'history': history,
            'operations': [],
            'required': False,
            'review': None,
        }
    else:
        first = snap(actual, 'flash', result)
        task = mission_record(m, history, first, first)
    task.update(
        start=start,
        end=time(),
        session=session,
        base=plan['base_ref'],
        stamp=digest(stamp),
        patch=digest(patch),
        scope=digest(initial),
        waiting=[],
    )
    if any(r['reserved'] for r in read_ledger(config).values()):
        raise ValueError('Unsettled test reservation')
    return task, receipts


def simulate_side(root, pair, side, lock):
    folder = root / pair['id'] / side
    folder.mkdir(parents=True, exist_ok=False)
    cases = {c.key: c for c in catalogue()}
    ids = pair['ids']
    start = time()

    def work(key):
        return execute(folder / key, cases[key], side, lock['tasks'][key])

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(work, ids))
    tasks = dict(zip(ids, [r[0] for r in results]))
    receipts = [row for _, rows in results for row in rows]
    data = {
        'version': 1,
        'source': 'simulation',
        'side': side,
        'pair': pair['id'],
        'manifest': digest(lock),
        'assigned': ids,
        'profile': digest(PROFILE),
        'tasks': tasks,
        'receipts': receipts,
        'expected': [r['id'] for r in receipts],
        'threads': [tasks[k]['session'] for k in ids],
        'inventory_complete': True,
        'start': start,
        'end': time(),
        'outside': {'development': 'excluded', 'analysis': 'excluded'},
        'models': {'codex': 'fixture', 'flash': PROFILE['model']},
        'cache': 'fresh',
        'mechanisms': True,
    }
    atomic(folder / 'side.json', data)
    return data


def assess_side(data, pair, side, lock):
    expected = pair['ids']
    if (
        data['manifest'] != digest(lock)
        or data['profile'] != digest(lock['profile'])
        or data['assigned'] != expected
        or data['pair'] != pair['id']
        or data['side'] != side
    ):
        raise ValueError('Changed assignment or protocol')
    report = replay(data)
    limits = budget(len(expected))
    totals = report['totals']
    failures = set(report['issues'])
    if not report['complete'] or totals['accepted'] != len(expected):
        failures.add('acceptance')
    if data['mechanisms'] is not True:
        failures.add('mechanisms')
    if totals['elapsed_seconds'] > limits['side_seconds']:
        failures.add('time')
    if (
        Decimal(totals['known_rub']) > limits['rub']
        or totals['known_credits'] > limits['threshold']
    ):
        failures.add('budget')
    unique = {r['id']: r for r in data['receipts']}
    if (
        sum(r['kind'] == 'cli' for r in unique.values()) > limits['cli']
        or sum(r['kind'] == 'flash' for r in unique.values()) > limits['calls']
    ):
        failures.add('call_limit')
    for key, task in data['tasks'].items():
        stamp = lock['tasks'][key]
        if task.get('start') is None or task.get('end') is None or not task.get('final'):
            failures.add('unfinished')
            continue
        if (
            task['kind'] != stamp['kind']
            or task['scope'] != stamp['base']
            or task['stamp'] != digest(stamp)
            or not task['patch']
            or not task['base']
            or not data['start'] <= task['start'] <= task['end'] <= data['end']
        ):
            failures.add('scope_or_timing')
        rows = [r for r in unique.values() if key in r['tasks']]
        calls = [r for r in rows if r['kind'] == 'flash']
        if not any(r['kind'] == 'chat' and r['thread'] == task['session'] for r in rows):
            failures.add('chat')
        if side == 'D':
            if calls or task['final']['author'] != 'codex' or any(r['kind'] == 'cli' for r in rows):
                failures.add('direct_route')
            continue
        if not task['required'] or not task.get('review') or not calls or not task['versions']:
            failures.add('missing_stage')
        if (
            sum(Decimal(r['rub']) for r in calls if r['rub'] is not None) > limits['graph_rub']
            or len(calls) > limits['graph_calls']
            or any(
                r['model'] != PROFILE['model'] or r['effort'] != PROFILE['effort'] for r in calls
            )
        ):
            failures.add('flash_limit')
        if any(s['operation'] not in task['operations'] for s in task['versions']):
            failures.add('missing_operation')
        phases = [r['phase'] for r in calls]
        if (
            not task['versions']
            or not task.get('first')
            or task['versions'][-1]['sha'] != task['first']['sha']
            or any(r.get('status') not in ('settled', 'reconciled') for r in calls)
            or not phases
            or phases[-1] != 'self_review'
            or 'implementation' not in phases
            or ('plan' in phases) != (len(stamp['write']) > 1)
            or len(task['repairs']) > PROFILE['repairs']
        ):
            failures.add('inconsistent_mission')
        if not any(r['phase'] == 'self_review' for r in calls):
            failures.add('self_review')
    if side == 'E' and not PROFILE['return_to_codex'] and totals['codex']:
        failures.add('unauthorized_handoff')
    report['failures'] = sorted(failures)
    return report


def compare(pair, sides, lock):
    report = {k: assess_side(sides[k], pair, k, lock) for k in 'DE'}
    d, e = (report[k]['totals'] for k in 'DE')
    failures = set(report['D']['failures'] + report['E']['failures'])
    first, second = pair['order']
    if sides[first]['end'] > sides[second]['start'] or sides['D']['source'] != sides['E']['source']:
        failures.add('order_or_source')
    if d['known_credits'] + e['known_credits'] > budget(len(pair['ids']))['threshold']:
        failures.add('pair_threshold')
    for key in pair['ids']:
        if sides['D']['tasks'][key].get('base') != sides['E']['tasks'][key].get('base'):
            failures.add('base')
    if d['known_credits'] <= 0:
        failures.add('control_cost')
    saving = None if failures else 100 * (1 - e['known_credits'] / d['known_credits'])
    if pair['id'] == 'pilot' and (e['autonomous'] != 3 or saving is None or saving <= 0):
        failures.add('pilot_gate')
    return {'pair': pair['id'], 'sides': report, 'saving': saving, 'failures': sorted(failures)}


def decision(results):
    main = results[1:]
    ready = len(results) == 4 and not any(r['failures'] for r in results)

    def total(k, side='E'):
        return sum(r['sides'][side]['totals'][k] for r in main)

    d, e = total('known_credits', 'D'), total('known_credits')
    weighted = 100 * (1 - e / d) if ready and d > 0 else None
    med = median(r['saving'] for r in main) if ready else None
    metrics = {
        k: total(k)
        for k in (
            'assigned',
            'started',
            'finished',
            'accepted',
            'autonomous',
            'flash',
            'codex',
            'rewrite',
        )
    }
    criteria = {
        'autonomy': ready and metrics['autonomous'] >= 24,
        'quality': ready and metrics['flash'] >= 27,
        'handoff': ready and metrics['codex'] <= 3,
        'acceptance': ready and metrics['accepted'] == total('accepted', 'D') == 30,
        'savings': ready and weighted is not None and weighted >= 40 and med >= 40,
    }
    return {
        'metrics': metrics,
        'D': d,
        'E': e,
        'weighted': weighted,
        'median': med,
        'criteria': criteria,
        'met': all(criteria.values()),
        'auto_select': False,
    }


def run(root, *, simulate=False):
    lock = read_object(root / 'manifest.json')
    if simulate and (root / 'approval.json').exists():
        raise ValueError('Never simulate in an approved live directory')
    stamp = verify(lock)
    cal = read_object(root / 'calibration.json')
    fields = {
        'reference',
        'base_rejected',
        'mutation_rejected',
        'empty_rejected',
        'tamper_rejected',
        'outside_rejected',
    }
    if (
        cal['manifest'] != stamp
        or cal['failures']
        or cal['checks'].keys() != lock['tasks'].keys()
        or any(
            set(row) != fields or not all(v is True for v in row.values())
            for row in cal['checks'].values()
        )
    ):
        raise ValueError('No complete calibration')
    pairs = []
    seen = set()
    last = 0
    source = None
    for p in lock['pairs']:
        sides = {}
        for side in p['order']:
            path = root / p['id'] / side / 'side.json'
            if simulate and not path.exists():
                simulate_side(root, p, side, lock)
            if not path.exists():
                if (root / 'post-stop.json').exists() and p['id'] == 'pilot' and side == 'D':
                    from benchmarks.stage50_audit import collect
                    from benchmarks.stage50_audit import replay as audit_stop

                    stopped = collect(root)
                    result = audit_stop(stopped)
                    return {
                        'source': 'measured',
                        'pairs': [],
                        'partial': result,
                        'decision': decision([]),
                        'confirmed': False,
                        'stop': result['stop'],
                    }
                return {
                    'source': source,
                    'pairs': pairs,
                    'decision': decision(pairs),
                    'stop': 'missing_side',
                }
            data = read_object(path)
            if data['source'] == 'measured':
                from benchmarks.stage50_live import LIMITS

                if (
                    data.get('authorization') != digest(LIMITS)
                    or data['models'] != {'codex': LIMITS['model'], 'flash': PROFILE['model']}
                    or data.get('effort') != LIMITS['effort']
                    or data['cache'] != 'fresh'
                ):
                    raise ValueError('Unverified measured evidence')
            if source is None:
                source = data['source']
            if data['source'] != source or simulate and source != 'simulation':
                raise ValueError('Mixed evidence')
            report = assess_side(data, p, side, lock)
            ids = set(data['threads']) | set(data['expected'])
            if (
                seen & ids
                or data['start'] < last
                or len(set(data['threads'])) != len(data['threads'])
            ):
                raise ValueError('Reused session, receipt or wrong order')
            seen.update(ids)
            last = data['end']
            sides[side] = data
            if report['failures'] and len(sides) < 2:
                return {
                    'source': source,
                    'pairs': pairs,
                    'partial': report,
                    'decision': decision(pairs),
                    'stop': report['failures'],
                }
        result = compare(p, sides, lock)
        pairs.append(result)
        if result['failures']:
            break
    return {
        'source': source,
        'pairs': pairs,
        'decision': decision(pairs),
        'stop': pairs[-1]['failures'],
        'confirmed': source == 'measured'
        and all(r['sides']['D']['source'] == 'measured' for r in pairs)
        and decision(pairs)['met'],
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--simulate', action='store_true')
    args = parser.parse_args()
    root = args.folder.resolve()
    data = run(root, simulate=args.simulate)
    if args.simulate:
        atomic(root / 'simulation.json', data)
    print(json.dumps({k: v for k, v in data.items() if k not in ('pairs', 'partial')}, indent=2))
    if args.simulate and not data['decision']['met']:
        raise SystemExit(1)
