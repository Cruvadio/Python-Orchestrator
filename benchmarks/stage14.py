"""One immutable Codex control and reusable synthetic orders fixture."""

import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
from time import monotonic

from benchmarks.summarize import codex_credits
from orchestrator import read_object, run_environment, run_process
from orchestrator_isolation import DockerIsolation
from orchestrator_sessions import save


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent / '.orchestrator' / 'orders14'
MODEL = 'gpt-6.2-sol'
FILES = {
    'amounts.py': 'def cents(value):\n    return 0\n',
    'duplicates.py': 'def latest(rows):\n    return []\n',
    'report.py': ('from amounts import cents\nfrom duplicates import latest'
                  '\n\n\ndef summarize(rows):\n    return {}\n'),
}
GOAL = (
    '- Fix amounts.py cents(value) returning integer cents for '
    'stripped strings matching [+-]?[0-9]+([.,][0-9]+)? only (literal '
    'decimal point or comma). Round half away from zero without '
    'floats. Raise ValueError otherwise.\n'
    '- Fix duplicates.py latest(rows) consuming an iterable of '
    'dictionaries. Require nonblank str id and nonnegative exact int '
    'rev (no bool), otherwise raise ValueError. Match by stripped '
    'case-sensitive id. Return a list of winning original records in '
    'first key order, highest rev wins, last wins ties. Never mutate '
    'input.\n'
    '- Then fix report.py summarize(rows). Call imported latest(rows) '
    'once to deduplicate. Ignore winners with cancelled=True. Sum '
    "imported cents(row['amount']) per stripped uppercase currency "
    '(require exactly three ASCII letters before uppercasing). Return '
    'dict including zero totals. Raise ValueError for missing or '
    'invalid required fields.'
)
CHECK = ['python', 'orders_checks.py']


def fixture(repo):
    repo.mkdir()
    (repo / 'original').mkdir()
    for name, source in FILES.items():
        for parent in (repo, repo / 'original'):
            (parent / name).write_bytes(source.encode())
    shutil.copy(HERE / 'orders_checks.py', repo)
    for args in (['init', '-q'], ['add', '.'],
                 ['-c', 'user.name=Benchmark', '-c',
                  'user.email=fixture@localhost', 'commit', '-qm', 'Orders']):
        subprocess.run(['git', '-c', 'core.autocrlf=false', *args],
                       cwd=repo, check=True, env=run_environment())


def fingerprint(image):
    data = [GOAL, FILES, MODEL, image, CHECK,
            (HERE / 'orders_checks.py').read_text('utf8')]
    return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def control():
    docker = DockerIsolation({'backend': 'docker'}, run_process)
    docker.verify_image()
    key = fingerprint(docker.image)
    result = read_object(HERE / 'orders-control.json')
    if (result['key'] != key or result['image'] != docker.image
            or result['model'] != MODEL or result['status'] != 'passed'
            or codex_credits(result['usage']) != result['credits']):
        raise ValueError('Missing matching successful control')
    return result


def verify_fixture(repo):
    expected = dict(FILES)
    expected.update({'original/' + k: v for k, v in FILES.items()})
    expected['orders_checks.py'] = (HERE / 'orders_checks.py').read_text('utf8')
    for name, value in expected.items():
        path = repo / name
        if path.resolve() != path or path.read_text('utf8') != value:
            raise ValueError('Synthetic input changed')
    if subprocess.check_output(
        ['git', 'status', '--porcelain'], cwd=repo, env=run_environment(),
    ):
        raise ValueError('Expected a clean synthetic checkout')


async def graph(name, paid):
    from fastmcp import Client
    from orchestrator_mcp import create_server
    from benchmarks.run import MODEL as flash

    receipt = control()
    if not name.isalnum():
        raise ValueError('Invalid series name')
    folder = ROOT / ('graph-' + name)
    folder.mkdir(parents=True, exist_ok=True)
    repo = folder / 'repo'
    if not repo.exists():
        fixture(repo)
    verify_fixture(repo)
    config = folder / 'config.json'
    settings = dict(
        model=flash, provider_env_vars=['PROXYAPI_API_KEY'],
        worktrees_dir='trees', runs_dir='runs', worker_timeout_seconds=180,
        automation=dict(simple='flash', attempts=2, escalate=False),
        repositories=dict(orders=dict(
            path=str(repo), worker_files=list(FILES),
            graph_auto_files=list(FILES), isolation=dict(backend='docker'),
            container_checks=dict(orders=CHECK),
        )),
    )
    if not config.exists():
        save(config, settings)
    if read_object(config) != settings:
        raise ValueError('Benchmark configuration changed')
    args = dict(repo='orders', goal=GOAL, files=list(FILES),
                checks=['orders'], risk='low', requires_investigation=False)
    async with Client(create_server(config, folder / 'jobs')) as client:
        async def call(tool, **kw):
            return (await client.call_tool(tool, kw)).data

        plan = await call('decompose_task', **args)
        groups = plan['groups']
        print([(g['files'], g['state']) for g in groups], flush=True)
        if ([g['files'] for g in groups] != [[f] for f in FILES]
                or [g['state'] for g in groups] != ['ready'] * 2 + ['blocked']
                or groups[2]['depends_on'] != ['group-1', 'group-2']):
            raise ValueError('Unexpected plan')
        if not paid:
            return
        before = await call('get_context_usage')
        start = monotonic()
        (folder / 'submitted').touch(exist_ok=False)
        summary = await call('execute_task_graph', **args, authorized=True,
                             auto_accept=True, wait_seconds=1200)
        save(folder / 'summary.json', summary)
        print(summary, flush=True)
        elapsed = monotonic() - start
        usage = await call('get_context_usage')
        graph_id = summary['graph_id']
        await call('get_task_graph', graph_id=graph_id)
        for node in summary['nodes']:
            if node.get('task_id'):
                await call('get_task_result', task_id=node['task_id'])
        full = await call('get_context_usage')
        if summary['status'] == 'ready_for_review':
            offset, patch = 0, ''
            while offset is not None:
                page = await call('get_task_graph_diff', graph_id=graph_id,
                                  offset=offset)
                patch += page['diff']
                offset = page.get('next_offset')
            if sha256(patch.encode()).hexdigest() != summary['patch_sha256']:
                raise ValueError('Combined diff changed')
            (folder / 'changes.patch').write_bytes(patch.encode())
        end = await call('get_context_usage')
        save(folder / 'measurement.json', dict(
            key=receipt['key'], seconds=elapsed,
            compact=usage['context_bytes'] - before['context_bytes'],
            full_reads=full['context_bytes'] - usage['context_bytes'],
            review=end['context_bytes'] - full['context_bytes'],
            totals=end,
        ))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('arm', choices=['control', 'preview', 'flash'])
    parser.add_argument('--series', default='first')
    options = parser.parse_args()
    if options.arm == 'control':
        print(control())
    else:
        asyncio.run(graph(options.series, options.arm == 'flash'))
