"""Offline Flash retry rehearsal with actual Git, MCP and networkless Docker checks."""

import asyncio
import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastmcp import Client

from benchmarks import stage41 as bench
from benchmarks import stage41_flash as flash
from benchmarks import stage41_rehearsal as local
from orchestrator import read_object
from orchestrator_isolation import DockerIsolation
from orchestrator_mcp import create_server, write_json
from orchestrator_series import operation


def archive(version):
    if version not in ('v3', 'v4'):
        raise ValueError('Unknown archive')
    name = 'stage41-v3-failures.json' if version == 'v3' else 'stage43-v4-failures.json'
    rows = read_object(Path(__file__).with_name(name))
    for row in rows.values():
        content = ''.join(row['source'])
        if sha256(content.encode()).hexdigest() != row['source_sha256']:
            raise ValueError('Invalid archive')
    return rows


def worker(version):
    from orchestrator_mcp import main

    original = flash.run
    saved = archive(version) if version in ('v3', 'v4') else {}

    def serve(worktree, files, *args, **kwargs):
        retry = kwargs.get('retry')
        row = saved.get(files[0])
        source = ''.join(row['source']) if row else None

        class Reply(local.LocalFlash):
            def request(self, method, endpoint, data, headers):
                prompt = json.loads(data)['messages'][0]['content']
                if retry:
                    if (
                        not source
                        or not prompt.endswith(source)
                        or not retry['issues']
                        or json.dumps(retry['issues']) not in prompt
                    ):
                        raise AssertionError('Feedback lost')
                else:
                    self.archived = source
                super().request(method, endpoint, data, headers)

        with patch.object(flash, 'HTTPSConnection', Reply):
            return original(worktree, files, *args, **kwargs)

    with (
        patch('orchestrator.model_environment', return_value={bench.PROXYAPI_KEY: 'fixture'}),
        patch.object(flash, 'run', serve),
        patch('http.client.HTTPSConnection.request', side_effect=AssertionError),
        patch.object(DockerIsolation, '_run_worker', chain_worker(version)),
    ):
        return main(sys.argv[3:])


def chain_worker(version):
    def simulate(self, tree, files, prompt, model, key, policy, run_dir, events, *args):
        if version not in ('chain', 'blocked') or len(files) != 1:
            raise AssertionError('Unexpected worker')
        path = tree / files[0]
        if files == ['length.py']:
            retry = self.retry_context
            if retry and ('test_length' not in prompt or 'return 1' not in path.read_text()):
                raise AssertionError('Missing feedback')
            expr = 'len(text.strip())' if retry and version == 'chain' else '1'
            path.write_text('def width(text):\n    return ' + expr + '\n', encoding='utf8')
        elif files == ['label.py'] and 'len(text.strip())' in (tree / 'length.py').read_text():
            path.write_text(
                'from length import width\n\ndef label(text):\n    return str(width(text))\n',
                encoding='utf8',
            )
        else:
            raise AssertionError('Unverified dependency')
        events.write_text('{"type":"finish"}\n')
        events.with_name(events.stem + '-proxyapi.jsonl').write_text(
            'REQUEST_STARTED\n{"usage":{"cost_rub":0.1}}\n', encoding='utf8'
        )
        return 'passed', 0

    return simulate


CHAIN_CHECK = """import unittest
from length import width
from label import label

class Width(unittest.TestCase):
    def test_length(self):
        if width(' aa ') is not None:
            self.assertEqual(width(' aa '), 2)
    def test_label(self):
        if label(' aa ') is not None:
            self.assertEqual(label(' aa '), '2')

unittest.main()
"""


def prepare(folder, version):
    chain = version in ('chain', 'blocked')
    request = bench.prepare(folder, dict(next(bench.schedule()), count=1 if chain else 3))
    config = read_object(folder / 'config.json')
    config['automation']['attempts'] = 3
    entry = config['repositories']['orders']
    entry['isolation']['check_feedback'] = True
    if chain:
        repo = folder / 'repo'
        for file, function in [('length.py', 'width'), ('label.py', 'label')]:
            (repo / file).write_bytes(f'def {function}(text):\n    return None\n'.encode())
        (repo / 'check.py').write_bytes(CHAIN_CHECK.encode())
        bench.fixture.command(repo, 'add', '.')
        bench.fixture.command(
            repo,
            '-c',
            'user.name=Fixture',
            '-c',
            'user.email=test@example.invalid',
            'commit',
            '--no-gpg-sign',
            '-qm',
            'Width',
        )
        request['base_ref'] = bench.fixture.command(repo, 'rev-parse', 'HEAD').decode().strip()
        paths = ['length.py', 'label.py']
        entry['worker_files'] = entry['graph_auto_files'] = paths
        entry['isolation'].pop('orders_single_completion')
        request['items'][0].update(
            files=paths,
            goal=(
                '- Fix length.py width(text) returning the length of trimmed text.\n'
                '- Then fix label.py label(text) using width and returning its string representation.'
            ),
        )
    write_json(folder / 'config.json', config)
    write_json(folder / 'request.json', request)
    return request


async def run(folder, version, *, flash_budget=None):
    request = prepare(folder, version)
    config, jobs = folder / 'config.json', folder / 'jobs'
    if flash_budget is not None:
        settings = read_object(config)
        settings['repositories']['orders']['isolation']['flash_budget'] = flash_budget
        write_json(config, settings)

    def start(command, **kwargs):
        if command[1:3] != ['-m', 'orchestrator_mcp'] or '--run-job' not in command:
            raise AssertionError('Unexpected command')
        return subprocess.Popen(
            [sys.executable, '-m', 'benchmarks.stage43', 'worker', version, *command[3:]], **kwargs
        )

    with (
        patch('orchestrator_series.launch'),
        patch('orchestrator_mcp.start_worker', start),
        patch('orchestrator_sessions.codex', side_effect=local.reviewer) as cli,
        patch('http.client.HTTPSConnection.request', side_effect=AssertionError),
    ):
        async with Client(create_server(config, jobs)) as client:
            response = await client.call_tool(
                'run_series', dict(request, authorized=True, review_authorized=True, wait_seconds=0)
            )
            key = response.data['series_id']
            runner = create_server(config, jobs, series_id=key)
            await runner.run()
            state = operation(jobs, key)
    reports = [read_object(path) for path in (folder / 'runs').glob('*/report.json')]
    costs = state['costs']
    if cli.call_count != int(version != 'blocked'):
        raise ValueError('Unexpected review count')
    verify(version, reports, state)
    print(
        json.dumps(
            {
                'source': 'simulation',
                'scenario': version,
                'status': state['status'],
                'accepted': costs['completed'],
                'attempts': costs['worker_attempts'],
                'jobs': costs['worker_runs'],
                'mock_review': cli.call_count,
                'simulated_rub': costs['proxy_rub'],
                'controller_turns': 0,
            }
        ),
        flush=True,
    )
    return state


def verify(version, reports, state):
    expected = {'v3': (9, 15, 3), 'v4': (9, 10, 2), 'chain': (2, 3, 1), 'blocked': (1, 2, 0)}
    jobs, attempts, accepted = expected[version]
    cost = state['costs']
    if (
        len(reports) != jobs
        or cost['worker_runs'] != jobs
        or cost['worker_attempts'] != attempts
        or cost['completed'] != accepted
        or cost['cost_incomplete']
        or cost['proxy_rub'] != attempts / 10
        or state['status'] != ('completed' if version in ('v3', 'chain') else 'incomplete')
    ):
        raise ValueError('Unexpected totals or decisions')
    for graph in state['graphs'].values():
        if graph['status'] == 'accepted' and (
            not graph.get('patch_sha256') or graph.get('checks') != {'orders': 'passed'}
        ):
            raise ValueError('Missing integrated patch checks')
    if version == 'blocked':
        failure, child = state['graphs']['order01']['findings']['nodes']
        if (
            failure['feedback']['reason'] != 'unchanged_patch'
            or not failure['feedback']['issues']
            or child['state'] != 'blocked'
            or child.get('task_id')
        ):
            raise ValueError('Unexpected dependency release or missing diagnosis')
    saved = archive(version) if version in ('v3', 'v4') else {}
    for report in reports:
        (file,) = report['worker_files']
        turns = report['attempts']
        first = turns[0]
        if file in saved and saved.pop(file)['patch_sha256'] != first['after_sha256']:
            raise ValueError('Different archived patch')
        if (
            any(t['cost_rub'] != 0.1 for t in turns)
            or report['patch_sha256'] != turns[-1]['after_sha256']
            or report['baseline']['status'] != 'passed'
        ):
            raise ValueError('Incomplete attempt evidence')
        if len(turns) > 1 and (
            not first['diagnostics']
            or first['decision'] != 'retry'
            or first['after_sha256'] != turns[1]['before_sha256']
        ):
            raise ValueError('Incomplete retry')
        if version == 'blocked' and report['feedback']['reason'] != 'unchanged_patch':
            raise ValueError('Missed no-progress stop')
        if (
            version == 'v4'
            and file == 'order03/report.py'
            and (len(turns) != 1 or report['quality']['level'] != 'independent')
        ):
            raise ValueError('Review bypassed')
    if saved:
        raise ValueError('Incomplete archive coverage')


if __name__ == '__main__':
    if sys.argv[1:2] == ['worker']:
        sys.exit(worker(sys.argv[2]))
    if len(sys.argv) != 2 or sys.argv[1] not in ('v3', 'v4', 'chain', 'blocked'):
        sys.exit('Use v3, v4, chain or blocked')
    root = Path('.orchestrator').resolve() / ('feedback-' + sys.argv[1] + '-' + uuid4().hex[:8])
    print(root, flush=True)
    asyncio.run(run(root, sys.argv[1]))
