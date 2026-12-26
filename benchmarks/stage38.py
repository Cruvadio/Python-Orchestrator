"""Compare direct reads and checks with a local MCP client on synthetic files."""

import argparse
import ast
import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from fastmcp import Client

from benchmarks import stage33
from benchmarks.stage36_cases import (
    COMMAND,
    DECOY,
    GETBI,
    IMPORT,
    MARKER,
    TESTS,
    command,
    require,
)
from orchestrator import run_checks, run_environment
from orchestrator_mcp import create_server, write_json
from orchestrator_series import directory, launch, operation
from orchestrator_summary import SUMMARY_LIMIT, payload_size
from orchestrator_usage_links import exchange_delta

from unittest.mock import patch


def fixture(root):
    repo = root / 'source'
    repo.mkdir()
    command(repo, 'init', '-q')
    for name, body in {**GETBI, DECOY: MARKER + ' = True\n'}.items():
        (repo / name).write_bytes(body.encode())
    command(repo, 'add', '.')
    command(repo, '-c', 'user.name=Local', '-c', 'user.email=test@example.invalid',
            'commit', '-qm', 'fixture', '--no-gpg-sign')
    checks = {
        name: [*COMMAND, IMPORT + code + '; print("1 passed in 0.1s")']
        for name, code in TESTS.items()
    }
    # The diagnostic logs are sealed fixtures, never commands from logs.
    logs = {name: [*COMMAND, 'raise AssertionError()']
            for name, *_ in stage33.CORPUS}
    entry = {
        'path': str(repo), 'worker_files': ['workbook.py'],
        'index_files': list(GETBI), 'checks': {**checks, **logs},
        'workflows': {'suite': list(checks), 'corpus': list(logs)},
    }
    config = root / 'settings.json'
    write_json(config, {'allow_cloud': False, 'repositories': {'demo': entry}})
    return repo, config, root / 'jobs', checks


def direct(pages, start):
    """Count UTF-8 argument and response bytes, without transport envelopes."""
    inputs = sum(payload_size(args) for args, _ in pages)
    outputs = sum(len(raw) for _, raw in pages)
    return {
        'calls': len(pages), 'input_bytes': inputs, 'text_bytes': outputs,
        'context_bytes': inputs + outputs, 'detail_reads': 0,
        'rereads': len(pages) - len({json.dumps(a, sort_keys=True) for a, _ in pages}),
        'elapsed_ms': round(1000 * (perf_counter() - start), 2),
    }


class Probe:
    """One isolated client. Meter snapshots and local assertions are out of band."""

    def __init__(self, client):
        self.client = client
        self.rows = []

    async def begin(self):
        self.before = (await self.client.call_tool('get_context_usage')).data
        self.start = perf_counter()
        self.requests = []

    async def call(self, tool, **args):
        self.requests.append((tool, json.dumps(args, sort_keys=True)))
        return (await self.client.call_tool(tool, args)).data

    async def finish(self, case, control=None):
        elapsed = round(1000 * (perf_counter() - self.start), 2)
        after = (await self.client.call_tool('get_context_usage')).data
        counts = exchange_delta(self.before, after)
        require(not counts['gap'] and not counts['errors']
                and counts['calls'] == len(self.requests), 'meter_mismatch')
        counts.update(elapsed_ms=elapsed,
                      rereads=len(self.requests) - len(set(self.requests)))
        row = {'case': case, 'direct': control, 'mcp': counts}
        if control:
            row['bytes_saved'] = control['context_bytes'] - counts['context_bytes']
        self.rows.append(row)


async def corpus(probe, jobs, base):
    """Inject the exact stage 33 corpus into an isolated local receipt."""
    with patch('orchestrator_series.launch'):
        queued = await probe.client.call_tool('run_workflow', {
            'repo': 'demo', 'name': 'corpus', 'request_id': 'corpus',
            'base_ref': base, 'wait_seconds': 0,
        })
    key = queued.data['workflow_id']
    folder = directory(jobs, key)
    checks = stage33.fixture(folder)
    state = operation(jobs, key)
    state.update(status='failed', checks=checks)
    write_json(folder / 'status.json', state)
    start = perf_counter()
    pages = [({'log': c['log']}, (folder / c['log']).read_bytes()) for c in checks]
    control = direct(pages, start)
    await probe.begin()
    report = await probe.call('get_check_diagnostics', workflow_id=key)
    await probe.finish('diagnostics', control)
    quality = stage33.coverage(report)
    require(quality['correct'] and 'local fixture progress' not in str(report),
            'diagnostics_mismatch')
    return quality


async def exercise(root):
    repo, config, jobs, checks = fixture(root)
    head = command(repo, 'rev-parse', 'HEAD').decode().strip()
    tree = command(repo, 'write-tree')
    async with Client(create_server(config, jobs)) as client:
        probe = Probe(client)
        await probe.begin()
        settings = await probe.call('get_settings', repo='demo')
        await probe.finish('preflight')
        local = settings['repositories']['demo']['local']
        require(local['current_checks'] == 'run_workflow'
                and local['base_ref'] == head and not local['dirty']
                and local['workflows']['suite'] == list(checks)
                and set(local['index_files']) == set(GETBI), 'scope_changed')

        start = perf_counter()
        pages = [({'file': f}, (repo / f).read_bytes()) for f in GETBI]
        control = direct(pages, start)
        await probe.begin()
        context = await probe.call('inspect_task_context', repo='demo',
                                   base_ref=head, goal='sheet', files=list(GETBI))
        await probe.finish('related', control)
        require(not context['partial'] and context['base_ref'] == head
                and MARKER not in str(context), 'incomplete_index')
        files = {f['file']: f for f in context['files']}
        require(set(files) == set(GETBI), 'unexpected_file')
        for args, raw in pages:
            nodes = ast.parse(raw).body
            item = files[args['file']]
            require({d['name'] for d in item['definitions']}
                    == {n.name for n in nodes if isinstance(n, ast.FunctionDef)}
                    and set(item['imports']) == {
                        n.module + '.py' for n in nodes if isinstance(n, ast.ImportFrom)
                    }, 'index_mismatch')
        require('test_workbook.py' in files['workbook.py']['tests'], 'missing_test')

        start = perf_counter()
        results = run_checks(checks, repo, root, 'direct', 15, run_environment())
        control = direct([({'check': c['name']}, (root / c['log']).read_bytes())
                          for c in results], start)
        await probe.begin()
        summary = await probe.call('run_workflow', request_id='normal', repo='demo',
                                   base_ref=head, name='suite', wait_seconds=30)
        await probe.finish('checks', control)
        key = summary['workflow_id']
        receipt = operation(jobs, key)
        fields = ('name', 'status', 'exit_code', 'log_sha256', 'log_bytes')
        expected = [[c[f] for f in fields] for c in results]
        require(summary['status'] == 'completed' and summary['base_ref'] == head
                and summary['scope'] == 'revision_only'
                and not summary['over_limit'] and payload_size(summary) <= SUMMARY_LIMIT
                and len(results) == len(checks)
                and expected == [[c[f] for f in fields] for c in receipt['checks']]
                and all(c['exit_code'] == 0 for c in results)
                and [c['exit_code'] for c in summary['results']] == [0] * len(checks),
                'check_mismatch')

        note = {'goal': 'Check headers', 'acceptance': ['Suite passed'],
                'next_step': 'Review sheet', 'decisions': ['Keep zero']}
        start = perf_counter()
        pages = [
            ({'read': 'note'}, json.dumps(note).encode()),
            ({'workflow_id': key}, (directory(jobs, key) / 'status.json').read_bytes()),
            ({'file': 'workbook.py'}, (repo / 'workbook.py').read_bytes()),
        ]
        control = direct(pages, start)
        await probe.begin()
        suggestion = await probe.call('recommend_checkpoint', repo='demo',
                                      task_class='general', pause_seconds=3600,
                                      model='fixture', long_history=True)
        require(suggestion['choice'] == 'user', 'unexpected_handoff')
        # Explicit test of a handoff, even without measured history.
        saved = await probe.call(
            'save_checkpoint', repo='demo', task_id='demo', workflow_id=key,
            files=list(GETBI), checks=list(checks),
            summary=note)
        ref = {'repo': 'demo', 'checkpoint_id': saved['checkpoint_id']}
        resume = await probe.call('resume_checkpoint', **ref)
        view = await probe.call('get_project_context', **ref, symbols=['sheet'])
        await probe.finish('handoff', control)
        require(resume['status'] == 'current' and not resume['authorized']
                and not resume['missing_checks'] and resume['operation']['id'] == key
                and resume['summary']['decisions'] == json.loads(pages[0][1])['decisions']
                and resume['operation']['status'] == json.loads(pages[1][1])['status']
                and [d['name'] for d in view['items']] == [
                    n.name for n in ast.parse(pages[2][1]).body
                    if isinstance(n, ast.FunctionDef) and n.name == 'sheet'
                ] == ['sheet'], 'handoff_changed')
        quality = await corpus(probe, jobs, head)

    require(command(repo, 'write-tree') == tree
            and command(repo, 'rev-parse', 'HEAD').decode().strip() == head
            and not command(repo, 'status', '--porcelain', '--untracked-files=all'),
            'source_changed')
    return {'simulation': True, 'confirmed': False, 'cases': probe.rows,
            'quality': quality, 'checks': len(results), 'summary_bytes': payload_size(summary)}


@asynccontextmanager
async def local_coordinators():
    """The terminal receipt can precede release of coordinator.log on Windows."""
    children = []

    def track(*args):
        process = launch(*args)
        children.append(process)
        return process

    with patch('orchestrator_series.launch', side_effect=track) as started:
        try:
            yield started
        finally:
            for child in children:
                code = await asyncio.to_thread(child.wait, timeout=30)
                require(code == 0, 'coordinator_failed')


async def simulate():
    with (TemporaryDirectory() as tmp,
          patch('orchestrator_mcp.start_worker', side_effect=AssertionError),
          patch('orchestrator_sessions.Reviewer.run', side_effect=AssertionError),
          patch('orchestrator_diagnostics.generate', side_effect=AssertionError),
          patch('http.client.HTTPConnection.request', side_effect=AssertionError)):
        async with local_coordinators() as started:
            report = await exercise(Path(tmp).resolve())
            require(started.call_count == 1, 'unexpected_launch')
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.output and args.output.exists():
        parser.error('Choose an unused output file')
    report = asyncio.run(simulate())
    if args.output:
        args.output.parent.mkdir(exist_ok=True, parents=True)
        with args.output.open('x', encoding='utf-8') as stream:
            json.dump(report, stream, indent=2)
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
