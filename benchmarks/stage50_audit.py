"""Read-only stage 50 stop audit. No models or shell commands, no permission to resume."""

import argparse
import json
from pathlib import Path

from benchmarks.stage41_live import usage
from benchmarks.stage49 import verify
from benchmarks.stage49_cases import catalogue
from benchmarks.stage50 import assess_side, snap
from benchmarks.stage50_live import LIMITS, ROOT
from orchestrator import read_object
from orchestrator_flash_budget import digest, read_ledger
from orchestrator_mission import diff


def collect(root):
    lock = read_object(root / 'manifest.json')
    stamp = verify(lock)
    approval = read_object(root / 'approval.json')
    if approval['limits'] != LIMITS or approval['pin'] != digest(
        {'lock': stamp, 'limits': LIMITS, 'tools': approval['tools']}
    ):
        raise ValueError('Unbound run')
    pair = lock['pairs'][0]
    folder = root / 'pilot' / 'D'
    progress = read_object(folder / 'progress.json')
    finished = read_object(folder / 'completed.json')
    post = read_object(root / 'post-stop.json')
    ids = pair['ids']
    cases = {c.key: c for c in catalogue()}
    actions = progress['events']
    if (
        actions[-1]['phase'] != 'stop'
        or (root / 'pilot' / 'E').exists()
        or any((root / p['id']).exists() for p in lock['pairs'][1:])
        or [(a['key'], a['phase']) for a in actions[:-1]]
        != [(key, phase) for key in ids for phase in ('direct', 'final')]
        or len(progress['charges']) != len(actions) - 1
    ):
        raise ValueError('Unexpected submission or incomplete usage')
    tasks = {}
    receipts = []
    for i, key in enumerate(ids):
        d = folder / key
        c = cases[key]
        plan = read_object(d / 'plan.json')
        if read_ledger(d / 'config.json') or list(d.rglob('mission-reviews.json')):
            raise ValueError('Unexpected Flash or CLI work')
        candidate = {p.name: p.read_bytes().decode() for p in (d / 'target').iterdir()}
        patch = diff(c.files, candidate)
        if not c.scope(candidate) or (d / 'candidate.patch').read_bytes() != patch.encode():
            raise ValueError('Control patch changed')
        if post[key]['sha'] != digest(candidate) or post[key]['diff'] != digest(patch):
            raise ValueError('Wrong diagnostic snapshot')
        start = actions[i * 2]['at']
        history = []
        for j, phase in enumerate(['direct', 'final']):
            rec = read_object(d / (phase + '.json'))
            counts = usage(rec['events'])
            if (
                rec['status'] != 'completed'
                or rec['model'] != LIMITS['model']
                or rec['effort'] != LIMITS['effort']
                or progress['charges'][i * 2 + j] != {'key': key, 'phase': phase, 'usage': counts}
            ):
                raise ValueError('Unverified control turn')
            thread = digest(rec['thread'])
            turn = digest([thread, rec['turn']])
            receipts.append(
                {
                    'id': turn,
                    'tasks': [key],
                    'thread': thread,
                    'kind': 'chat',
                    'phase': phase,
                    'usage': counts,
                }
            )
            history.append(
                {'type': 'edit' if phase == 'direct' else 'review', 'author': 'codex', 'turn': turn}
            )
            if phase == 'direct' and json.loads(rec['answer']) != {
                k: candidate[k] for k in c.write
            }:
                raise ValueError('Unattributed patch')
        verdict = json.loads(rec['answer'])['verdict']
        passed = verdict == 'PASS'
        if passed:
            if finished['tasks'][key]['final'] != snap(candidate, 'codex', True):
                raise ValueError('Missing acceptance')
        elif verdict != 'REJECT' or key in finished['tasks']:
            raise ValueError('Invalid review')
        final = snap(candidate, 'codex', passed)
        final.update(review=passed, tests=passed or None, regressions=passed or None)
        tasks[key] = {
            'kind': c.kind,
            'session': thread,
            'base': plan['base_ref'],
            'stamp': digest(lock['tasks'][key]),
            'patch': digest(patch),
            'scope': digest(c.files),
            'first': None,
            'final': final,
            'required': False,
            'review': None,
            'history': history,
            'operations': [],
            'start': start - progress['start'],
            'end': actions[i * 2 + 2]['at'] - progress['start'],
            'reason': None if passed else 'final_review_rejected',
        }
    return {
        'version': 1,
        'source': 'measured',
        'side': 'D',
        'pair': 'pilot',
        'manifest': stamp,
        'profile': digest(lock['profile']),
        'authorization': digest(LIMITS),
        'build': approval['pin'],
        'tasks': tasks,
        'receipts': receipts,
        'expected': [r['id'] for r in receipts],
        'threads': [r['thread'] for r in receipts],
        'inventory_complete': True,
        'assigned': ids,
        'start': 0,
        'end': actions[-1]['at'] - progress['start'],
        'cache': 'fresh',
        'models': {'codex': LIMITS['model'], 'flash': LIMITS['profile']['model']},
        'effort': LIMITS['effort'],
        'mechanisms': True,
        'outside': {'post_stop': post, 'analysis': 'excluded', 'development': 'excluded'},
    }


def replay(row):
    lock = read_object(Path(__file__).with_name('stage49-manifest.json'))
    verify(lock)
    report = assess_side(row, lock['pairs'][0], 'D', lock)
    total = report['totals']
    if (
        row['manifest'] != digest(lock)
        or len(row['expected']) != 6
        or len(row['threads']) != 6
        or row['models'] != {'codex': LIMITS['model'], 'flash': LIMITS['profile']['model']}
        or row['effort'] != LIMITS['effort']
        or row['cache'] != 'fresh'
    ):
        raise ValueError('Changed measurement')
    for key, task in row['tasks'].items():
        check = row['outside']['post_stop'][key]
        phases = [r['phase'] for r in row['receipts'] if key in r['tasks']]
        if (
            check['sha'] != task['final']['sha']
            or check['diff'] != task['patch']
            or phases != ['direct', 'final']
            or not check['post_stop']
        ):
            raise ValueError('Unbound acceptance evidence')
    if (
        len(row['threads']) != len(set(row['threads']))
        or len(row['receipts']) != 6
        or row['source'] != 'measured'
        or row['authorization'] != digest(LIMITS)
        or report['failures'] != ['acceptance']
        or total['accepted'] != 2
        or row['tasks']['pilot-roman']['final']['review'] is not False
        or any(r['kind'] != 'chat' for r in row['receipts'])
    ):
        raise ValueError('Invalid stopped pilot')
    return {
        'control': total,
        'experiment': None,
        'saving': None,
        'stop': 'final_review_rejected',
        'advance': False,
        'remaining_threshold': round(LIMITS['credits'] - total['known_credits'], 8),
        'remaining_rub': LIMITS['rub'],
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--export', type=Path)
    args = parser.parse_args()
    row = (
        collect(ROOT)
        if args.export
        else read_object(Path(__file__).with_name('stage50-pilot.json'))
    )
    report = replay(row)
    if args.export:
        with args.export.open('x', encoding='utf8') as stream:
            json.dump(row, stream, indent=2, allow_nan=False)
            stream.write('\n')
    print(json.dumps(report, indent=2))
