"""GetBI rerun with a compact result and full patch review."""

import asyncio
from collections import Counter
import json
from pathlib import Path
from time import monotonic

from fastmcp import Client

from benchmarks.run import (
    CHECK, HERE, MODEL, REPO, TARGET, codex, codex_usage, delegated_output,
    elapsed_between, read_added_test, save,
)
from orchestrator import (
    config_path, git, read_object, run_environment, run_task,
)
from orchestrator_mcp import create_server


BASE = 'f875a595d384263b0cff71a7e699e2b06d4e9979'
CODEX = 'gpt-6.2-sol'
ROOT = HERE.parent / '.orchestrator'
OUTPUT = ROOT / 'benchmark-getbi-excel-stage56'
CONFIG = ROOT / 'deepseek-live/orchestrator.json'


async def measure(case, call, source, entry):
    path = OUTPUT / case['id'] / 'delegated'
    path.mkdir(parents=True, exist_ok=True)
    done = path / 'measurement.json'
    if done.exists():
        return
    print(case['id'], 'started', flush=True)
    started = monotonic()
    scope = dict(repo=REPO, files=[TARGET], checks=['excel-parser'])
    route = await call(
        'route_task', **scope, task_type='unit_test', complexity='small',
        risk='low', requires_investigation=False, has_tests=True,
    )
    if route.get('model') != MODEL or route['max_attempts'] != 2:
        raise ValueError('Route incompatible with benchmark')
    if not (path / 'planning-result.json').exists():
        prompt = (
            f'Task: {case["goal"]}\n'
            'Write one concise execution plan for a coding '
            f'agent. The only approved file is {TARGET}. Name the new test '
            f'{case["test"]}. Preserve the task criteria. No code in the plan.'
        )
        codex(path, 'planning', prompt, {'instructions': 'string'}, CODEX)
    plan = read_object(path / 'planning-result.json')
    usage = codex_usage(path, 'planning')
    seconds = elapsed_between(path, 'planning-schema.json', 'planning.jsonl')
    link = path / 'delegated-run.json'
    if not link.exists():
        draft = await call(
            'prepare_task', **scope, base_ref=BASE, routing=route['routing'],
            goal=case['goal'], acceptance=[
                f'Add exactly one test named {case["test"]} in {TARGET}.',
                'Preserve every existing test and all production code.',
                'Implementation plan: ' + plan['instructions'],
            ],
        )
        task = draft['submission']
        if (task['model'] != MODEL or task['files'] != [TARGET]
                or task['base_ref'] != BASE or not task['baseline']):
            raise ValueError('Unexpected scope')
        # Fixed-model experiment. Keep budget accounting, never send to Pro.
        task['route'] = dict(route, retry_model=None)
        save(path / 'task.json', task)
        (path / 'submitted').touch(exist_ok=False)
        folder, report = run_task(path / 'task.json', CONFIG, repository=entry)
        save(folder / 'report.json', report)
        save(link, {'report': str(folder / 'report.json')})
    report = read_object(Path(read_object(link)['report']))
    candidate, status, _, _ = delegated_output(path, report, usage, seconds)
    args = dict(task_id=report['id'])
    brief = await call('get_task_result', **args, compact=True)
    preflight = await call('review_task', **args)
    save(path / 'compact.json', brief)
    save(path / 'preflight.json', preflight)
    diff = ''
    offset = 0
    while offset is not None:
        page = await call('get_task_diff', **args, offset=offset)
        diff += page['diff']
        offset = page['next_offset']
    if diff != (path / 'changes.patch').read_bytes().decode():
        raise ValueError('Diff mismatch')
    try:
        read_added_test(source, candidate, case['test'])
    except (ValueError, SyntaxError) as error:
        verdict = {'accepted': False, 'reason': str(error)}
        review_usage, duration = {}, None
    else:
        prompt = (
            f'Review only the added function below for this regression-test '
            f'task: {case["goal"]}\nLocal check result: {status}. '
            'Accept only if the function verifies every stated behavior with '
            'appropriate assertions. Return accepted=true or false and a '
            'short reason. Do not write code.\n\n'
            + json.dumps(brief['report'], separators=(',', ':'))
            + '\nPreflight eligible: ' + str(preflight['eligible'])
            + '\n' + diff
        )
        verdict, review_usage, duration = codex(
            path, 'review', prompt,
            {'accepted': 'boolean', 'reason': 'string'}, CODEX,
        )
    total = Counter(usage)
    total.update(review_usage)
    accepted = bool(verdict['accepted'] and preflight['eligible']
                    and status == 'ready_for_review')
    save(done, {
        'case': case['id'], 'arm': 'delegated', 'base': BASE,
        'accepted': accepted, 'check_result': status,
        'review_reason': verdict['reason'], 'codex_model': CODEX,
        'codex_usage': dict(total), 'review_usage': review_usage,
        'review_seconds': duration, 'preflight': preflight['eligible'],
        'implementation_or_planning_seconds': seconds,
        'elapsed_seconds': round(monotonic() - started, 2),
    })
    print(case['id'], status, 'accepted', accepted, flush=True)


async def main():
    entry = read_object(CONFIG)['repositories'][REPO]
    if (entry['isolation']['backend'] != 'docker'
            or entry['container_checks']['excel-parser'] != CHECK
            or TARGET not in entry['worker_files']):
        raise ValueError('Benchmark configuration changed')
    entry = dict(entry, worker_files=[TARGET])
    repo = config_path(entry['path'], CONFIG.parent, REPO)
    source = git(repo, 'show', f'{BASE}:{TARGET}',
                 env=run_environment()).decode()
    server = create_server(CONFIG, CONFIG.parent / '.orchestrator/mcp-jobs')
    async with Client(server) as client:
        async def call(name, **kwargs):
            return (await client.call_tool(name, kwargs)).data

        for case in json.loads((HERE / 'getbi-excel.json').read_text('utf-8')):
            await measure(case, call, source, entry)


if __name__ == '__main__':
    asyncio.run(main())
