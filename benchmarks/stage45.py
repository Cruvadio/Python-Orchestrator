"""Two synthetic repositories. Git, Docker and budget locks are real. No network provider."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from uuid import uuid4

from benchmarks.stage41 import IMAGE
from benchmarks.stage44 import profile
from orchestrator import git, run_environment
from orchestrator_cases import digest as case_id
from orchestrator_flash_budget import digest, read_ledger
from orchestrator_inspection import DockerChecks, final_review, independent
from orchestrator_mission import Mission
from orchestrator_sessions import atomic


def prepare(folder, files, contracts, commands, *, options=None, limits=None, policy=None):
    repo = folder / 'repo'
    repo.mkdir(parents=True)
    for name, value in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value.encode())
    env = run_environment()
    git(repo, 'init', '-q', env=env)
    git(repo, '-c', 'core.autocrlf=false', 'add', '.', env=env)
    git(
        repo,
        '-c',
        'user.name=Local',
        '-c',
        'user.email=fixture@example.invalid',
        '-c',
        'commit.gpgsign=false',
        'commit',
        '-qm',
        'Initial fixture',
        env=dict(
            env,
            GIT_AUTHOR_DATE='2025-01-01T00:00:00Z',
            GIT_COMMITTER_DATE='2025-01-01T00:00:00Z',
        ),
    )
    head = git(repo, 'rev-parse', 'HEAD', env=env).decode().strip()
    budget = {**profile(), 'max_input': 32000, **(policy or {})}
    entry = dict(
        path=str(repo),
        isolation={
            'backend': 'docker',
            'image': IMAGE,
            'check_feedback': True,
            'flash_budget': budget,
        },
        worker_files=list(files),
        container_checks=commands,
        **(options or {}),
    )
    settings = {
        'repositories': {'sample': entry},
        'automation': {'task_usd': 0.1, 'monthly_usd': 10, 'rub_per_usd': 100},
    }
    config = folder / 'config.json'
    atomic(config, settings)
    missions = {}
    for key, overrides in contracts.items():
        base = {
            'version': 1,
            'id': key,
            'kind': 'small_fix',
            'risk': 'low',
            'investigation': False,
            'data': 'synthetic',
            'base': head,
            'read': list(files),
            'protected': [],
            'checks': list(commands),
            'model': budget['model'],
            'review': 'independent',
            'planning': False,
            'self_review': False,
            'repair': False,
        }
        missions[key] = {**base, **overrides}
    plan = {
        'id': uuid4().hex,
        'repo': 'sample',
        'path': str(repo),
        'base_ref': head,
        'created': time(),
        'limits': {'budget_rub': 30, 'max_worker_runs': 12, 'max_cli_calls': 2, **(limits or {})},
        'flash_budget': budget,
        'attempts_per_worker': 3,
        'missions': missions,
        'config_hash': digest(settings),
    }
    return config, folder / 'jobs', plan, entry


def simulator(handler):
    def transport(body):
        payload = json.loads(json.loads(body)['messages'][1]['content'])
        return handler(payload), {
            'cost_rub': 0.01,
            'prompt_tokens': 100,
            'completion_tokens': 50,
            'reasoning_tokens': 0,
        }

    return transport


def node(name, file, depends=None, checks=None, context=None):
    return {
        'id': name,
        'goal': 'Implement the specified contract',
        'files': [file],
        'depends': depends or [],
        'checks': checks or ['visible'],
        'context': context or [],
    }


CASE = {'file': 'label.py', 'function': 'label', 'args': [' x '], 'expected': '[x]'}
BASE = {
    'size.py': 'def size(text):\n    return 0\n',
    'label.py': "def label(text):\n    return ''\n",
}
FIX = {
    'size.py': 'def size(text):\n    return len(text.strip())\n',
    'label.py': "from size import size\ndef label(text):\n    return '[' + text.strip()[:size(text)] + ']'\n",
}
BAD = "from size import size\ndef label(text):\n    return '[' + text[:size(text)] + ']'\n"
FINDING = {
    'file': 'label.py',
    'line': 3,
    'reason': 'Trim before slicing',
    'observed': 'space instead of x',
    'case': CASE,
}


def exercise(root, linked, self_review):
    files = BASE if linked else {'half.py': 'def half(n):\n    return n/2\n'}
    commands = {'visible': ['python', '-c', 'from half import half; assert half(3)==1']}
    if linked:
        commands = {
            'size': ['python', '-c', 'from size import size; assert size(" ab ")==2'],
            'label': ['python', '-c', 'from label import label; assert label("ab")=="[ab]"'],
        }
    contract = {
        'write': list(files),
        'result': 'Trim surrounding spaces before measuring and wrapping in brackets.'
        if linked
        else 'Use floor division by two.',
        'planning': linked,
        'self_review': self_review,
        'repair': True,
        'kind': 'integration' if linked else 'small_fix',
    }
    config, jobs, plan, entry = prepare(
        root,
        files,
        {'demo': contract},
        commands,
        options={
            'graph_verified_cases': [case_id(CASE)],
            'mission_checks': {'size.py': ['size'], 'label.py': ['label']},
        },
    )
    actions = []

    def handler(request):
        phase = request['action']
        actions.append(phase)
        if phase == 'plan':
            return {
                'reason': 'initial',
                'nodes': [
                    node(
                        'label',
                        'label.py',
                        ['size'],
                        list(commands),
                        [{'path': 'size.py', 'start': 1, 'end': 2}],
                    ),
                    node('size', 'size.py', checks=list(commands)),
                ],
            }
        if phase == 'self_review':
            return {
                'sha': request['sha'],
                'findings': [FINDING] if actions.count(phase) == 1 else [],
            }
        if phase == 'repair':
            return {'files': {'label.py': FIX['label.py']}}
        if not linked:
            return {'files': {'half.py': 'def half(n):\n    return n//2\n'}}
        if 'label.py' in request['files']:
            assert 'strip' in request['context'][0]['text']
            return {'files': {'label.py': BAD}}
        return {'files': {'size.py': FIX['size.py']}}

    def build():
        return Mission(config, jobs, plan, 'demo', simulator(handler), DockerChecks(entry))

    build().run(steps=2)
    m = build()
    state = m.run()
    assert state['status'] == 'ready_for_review'
    expected = not linked or self_review
    actual = not linked or m.verify(state['files'], case=CASE)['probe'] == 'passed'
    assert expected == actual

    def reviewer(prompt, schema):
        return {'demo': 'PASS' if actual else 'Needs revision'}, {
            'input_tokens': 120,
            'cached_input_tokens': 0,
            'output_tokens': 10,
        }

    independent([m], reviewer, authorized=True)
    if actual:
        assert (
            final_review(m, state['sha'], True, target=state['files'], reviewed_diff=state['diff'])
            == 'accepted'
        )
    calls = len(actions)
    assert build().run()['status'] == ('accepted' if actual else 'needs_review') and calls == len(
        actions
    )
    assert not any(row['reserved'] for row in read_ledger(config).values())
    return {
        'accepted': actual,
        'actions': actions,
        'repairs': len(state['repairs']),
        'simulated_rub': round(0.01 * calls, 2),
    }


if __name__ == '__main__':
    with TemporaryDirectory() as tmp:
        for i, options in enumerate([(False, False), (True, False), (True, True)]):
            print(exercise(Path(tmp) / str(i), *options))
