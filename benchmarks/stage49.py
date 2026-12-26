"""Frozen synthetic sample. Only the local referee sees calibration and hidden evidence."""

import argparse
import ast
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from benchmarks.stage41 import IMAGE
from benchmarks.stage41_flash import FLASH
from benchmarks.stage49_cases import KINDS, catalogue
from orchestrator import read_object
from orchestrator_flash_budget import digest
from orchestrator_inspection import DockerChecks
from orchestrator_sessions import atomic

VISIBLE = ['python', '-B', 'visible.py']
PROFILE = {
    'version': 'mission-1',
    'model': FLASH,
    'max_input': 32000,
    'max_output': 8192,
    'effort': 'none',
    'attempts': 3,
    'repairs': 3,
    'graph_calls': 15,
    'graph_rub': 10,
    'review': 'independent',
    'self_review': True,
    'planning': 'linked',
    'return_to_codex': False,
    'review_repair': False,
}


def normalized(code):
    tree = ast.parse(code)
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and n.id not in (
            'sum',
            'range',
            'len',
            'max',
            'min',
            'sorted',
            'any',
            'all',
        ):
            n.id = 'var'
        if isinstance(n, ast.arg):
            n.arg = 'arg'
    return ast.dump(tree)


def manifest():
    cases = catalogue()
    if (
        len({c.key for c in cases}) != 35
        or len({c.result for c in cases}) != 35
        or len({digest([normalized(code) for code in c.correct.values()]) for c in cases}) != 35
        or Counter(c.kind for c in cases[5:]) != {kind: 5 for kind in KINDS}
    ):
        raise ValueError('Duplicate task or solution')
    groups = [[] for _ in range(3)]
    for i, c in enumerate(cases[5:]):
        groups[(i // 5 + i % 5) % 3].append(c)
    if any(len(g) != 10 or {c.kind for c in g} != set(KINDS) for g in groups):
        raise ValueError('Unbalanced sample')
    pairs = [
        {
            'id': 'pilot' if i == 0 else 'main-' + str(i),
            'order': 'ED' if i == 2 else 'DE',
            'ids': [c.key for c in group],
        }
        for i, group in enumerate([cases[2:5], *groups])
    ]
    return {
        'protocol': 'autonomy-50-v1',
        'image': IMAGE,
        'profile': PROFILE.copy(),
        'visible': VISIBLE,
        'development': [c.key for c in cases[:2]],
        'pairs': pairs,
        'tasks': {c.key: c.public() for c in cases},
    }


def verify(lock):
    if lock != manifest():
        raise ValueError('Changed base, profile, tests, solution or protocol')
    return digest(lock)


def check(files, script):
    """External checks have no shared mount with the participant. Return a status only."""
    run = DockerChecks(
        {
            'isolation': {'image': IMAGE},
            'container_checks': {'private': ['python', '-B', '-c', script]},
        }
    )
    value = run(files, ['private'], None)['private']
    if value == 'error':
        raise ValueError('Referee infrastructure error')
    return value == 'passed'


def accept(case, files, *, baseline=False):
    if not baseline and not case.scope(files):
        return False
    if case.rule and not case.structure(files['solution.py']):
        return False
    if case.mutant:
        # A weak test may pass on the correct code. Require an actual assertion failure on the mutant.
        tree = ast.parse(files['test_solution.py'])
        if not any(isinstance(n, ast.Assert) for n in tree.body):
            return False
        probe = "try:\n    import test_solution\nexcept AssertionError:\n    pass\nelse:\n    raise RuntimeError('mutant survived')"
        return check(files, case.hidden) and check({**files, 'solution.py': case.mutant}, probe)
    return check(files, case.hidden)


def calibrate(case):
    correct = {**case.files, **case.correct}
    wrong = {**case.files, **case.wrong}
    results = {
        'reference': accept(case, correct) and check(correct, case.visible),
        'base_rejected': not accept(case, case.files, baseline=True),
        'mutation_rejected': not accept(case, wrong),
        'empty_rejected': not accept(case, case.files),
        'tamper_rejected': not accept(case, {**correct, 'visible.py': 'pass\n'}),
        'outside_rejected': not accept(case, {**correct, 'foreign.py': 'pass\n'}),
    }
    return case.key, results


def calibration(root):
    lock = manifest()
    root.mkdir(exist_ok=True, parents=True)
    path = root / 'manifest.json'
    if not path.exists():
        atomic(path, lock)
    stamp = verify(read_object(path))
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = dict(pool.map(calibrate, catalogue()))
    result = {
        'manifest': stamp,
        'checks': rows,
        'failures': [k for k, v in rows.items() if not all(v.values())],
    }
    atomic(root / 'calibration.json', result)
    print(json.dumps({'manifest': stamp, 'count': len(rows), 'failures': result['failures']}))
    if result['failures']:
        raise ValueError('Calibration failed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    calibration(parser.parse_args().folder.resolve())
