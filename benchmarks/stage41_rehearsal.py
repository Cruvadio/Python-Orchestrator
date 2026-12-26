"""Local smoke test, with network transports replaced and real Docker checks."""

import asyncio
import json
import subprocess
import sys
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from time import time
from unittest.mock import patch
from uuid import uuid4

from fastmcp import Client

from benchmarks import stage41 as bench
from benchmarks import stage41_dispatch as driver
from benchmarks import stage41_flash as flash
from benchmarks import stage41_live as live
from benchmarks import stage41_report
from orchestrator import read_object
from orchestrator_mcp import create_server, write_json
from orchestrator_series import operation
from orchestrator_summary import response as compact

AMOUNTS = r"""import re


def cents(value):
    if not isinstance(value, str):
        raise ValueError()
    text = value.strip().replace(',', '.')
    if not re.fullmatch(r'[+-]?[0-9]+(?:\.[0-9]+)?', text):
        raise ValueError()
    whole, _, frac = text.lstrip('+-').partition('.')
    total = 0
    for ch in whole:
        total = total * 10 + ord(ch) - ord('0')
    total *= 100
    if len(frac) == 1:
        total += int(frac) * 10
    elif len(frac) >= 2:
        total += int(frac[:2])
        if len(frac) > 2 and frac[2] >= '5':
            total += 1
    return -total if text.startswith('-') else total
"""


class LocalFlash:
    """Exercise the real request and usage parser against a fixed reply."""

    status = 200
    archived = None

    def __init__(self, host, timeout):
        self.payload = None

    def request(self, method, endpoint, data, headers):
        request = json.loads(data)
        text = request['messages'][0]['content']
        name = next(n for n in bench.FILES if 'Only implement ' + n + '.' in text)
        if (
            self.payload
            or request.get('reasoning_effort') != 'none'
            or request['max_tokens'] != flash.OUTPUT_LIMITS[name]
        ):
            raise AssertionError('Unexpected Flash policy')
        source = AMOUNTS if name == 'amounts.py' else bench.fixture.EXPERIMENT[name]
        if self.archived is not None:
            source = self.archived
        self.payload = json.dumps(
            {
                'usage': {
                    'cost_rub': 0.1,
                    'completion_tokens_details': {'reasoning_tokens': 0},
                },
                'choices': [{'finish_reason': 'stop', 'message': {'content': source}}],
            }
        ).encode()

    def getresponse(self):
        return self

    def read(self, size):
        return self.payload[:size]

    def close(self):
        pass


def compare():
    """Replay the old counters under explicit assumptions. No model or Docker."""
    data = read_object(Path(__file__).with_name('stage41-pilot.json'))
    old = stage41_report.replay(data)
    repeat = read_object(Path(__file__).with_name('stage41-pilot-v2.json'))
    second = stage41_report.replay(repeat)
    workers = data['workers']
    both = workers + repeat['workers']
    first = old['initial']
    third = read_object(Path(__file__).with_name('stage41-pilot-v3.json'))
    v3 = stage41_report.replay(third)
    return {
        'source': 'simulation',
        'version': bench.VERSION,
        'flash': {
            'effort': flash.EFFORT,
            'output_limits': flash.OUTPUT_LIMITS,
            'max_rub_per_package': str(
                sum(flash.max_price(limit) for limit in flash.OUTPUT_LIMITS.values())
            ),
            'old_reasoning_tokens': sum(w['reasoning'] for w in workers),
            'old_output_tokens': sum(w['output'] for w in workers),
            'old_completed_outputs_above_limit': sum(
                w['output'] > flash.OUTPUT_LIMITS[Path(w['file']).name]
                for w in workers
                if w['status'] == 'ready_for_review'
            ),
            'max_old_nonreasoning_tokens': max(w['output'] - w['reasoning'] for w in workers),
            'max_nonreasoning_both_pilots': max(w['output'] - w['reasoning'] for w in both),
            'historical_truncations': sum(w['status'] == 'worker_failed' for w in both),
            'v2_reasoning_tokens': second['flash_reasoning'],
            'v2_output_tokens': second['flash_output'],
            'max_rub_per_pilot': str(flash.MAX_RUB * 9),
            'request_bytes': {k: len(flash.body(k, v)) for k, v in bench.FILES.items()},
        },
        'controller': {
            'old_responses': len(data['experiment']['samples']),
            'old_main_credits': old['M'],
            'one_response_at_old_first_cost': first,
            'credits_after_first_in_old_chat': round(old['M'] - first, 8),
            'above_old_target_without_cli': round(first - old['target_main'], 8),
            'prompt_bytes': len(live.turn_input(False)['input'][0]['text'].encode()),
            'v2_input_tokens': repeat['experiment']['samples'][0]['input_tokens'],
            'v3_input_tokens': sum(e['input_tokens'] for e in third['experiment']['samples']),
            'v3_main_credits': v3['M'],
            'v4_controller_responses': 0,
            'v4_controller_credits': 0,
        },
        'saving_pct': None,
        'advance': False,
    }


def archived_source(file):
    records = read_object(Path(__file__).with_name('stage41-v3-failures.json'))
    record = records[file]
    source = ''.join(record['source'])
    if sha256(source.encode()).hexdigest() != record['source_sha256']:
        raise ValueError('Corrupt v3 source')
    return source


def worker(archive=False):
    from orchestrator_mcp import main

    original = flash.run

    def serve(worktree, files, *args):
        source = archived_source(files[0]) if archive else None
        with patch.object(LocalFlash, 'archived', source):
            return original(worktree, files, *args)

    with (
        patch('orchestrator.model_environment', return_value={bench.PROXYAPI_KEY: 'fixture'}),
        patch.object(flash, 'run', serve),
        patch('benchmarks.stage41_flash.HTTPSConnection', LocalFlash),
        patch('http.client.HTTPSConnection.request', side_effect=AssertionError),
        patch('orchestrator_isolation.DockerIsolation._run_worker', side_effect=AssertionError),
    ):
        return main(sys.argv[2:])


def run_worker(command, *, archive=False, **kwargs):
    if command[1:3] != ['-m', 'orchestrator_mcp'] or '--run-job' not in command:
        raise AssertionError('Unexpected command')
    return subprocess.Popen(
        [
            sys.executable,
            '-m',
            'benchmarks.stage41_rehearsal',
            'archived-worker' if archive else 'worker',
            *command[3:],
        ],
        **kwargs,
    )


def reviewer(folder, stage, prompt, schema, model, **kwargs):
    thread = kwargs.get('session') or str(uuid4())
    write_json(folder / 'review-thread.json', {'id': thread, 'model': model})
    count = int(stage.split('-')[1])
    return dict.fromkeys(schema, 'PASS'), bench.fixture.usage(100 * count, 0, 100 * count), 0.1


async def run(folder, pair, archive=False):
    config, jobs = folder / 'config.json', folder / 'jobs'
    bench.prepare(folder, pair)
    digest = driver.preview(folder, pair)
    calls = []

    def balance():
        ledger = config.with_suffix('.budget.json')
        rows = read_object(ledger) if ledger.exists() else {}
        return float(Decimal(pair['rub']) - sum(Decimal(r['rub']) for r in rows.values()))

    async def simulated_dispatch(target, request):
        if target != folder or calls:
            raise AssertionError('Unexpected dispatch')
        calls.append(request['request_id'])
        async with Client(create_server(config, jobs)) as client:
            response = await client.call_tool('run_series', dict(request, wait_seconds=0))
            key = response.data['series_id']
            runner = create_server(config, jobs, series_id=key)
            await runner.run()
            return compact(operation(jobs, key))

    def start(command, **kwargs):
        return run_worker(command, archive=archive, **kwargs)

    with (
        patch('orchestrator_series.launch'),
        patch('orchestrator_mcp.start_worker', start),
        patch('orchestrator_sessions.codex', side_effect=reviewer) as transport,
        patch.object(live, 'chat', side_effect=AssertionError),
        patch.object(live, 'run_turn', side_effect=AssertionError),
        patch.object(live, 'balance', side_effect=AssertionError),
        patch('http.client.HTTPSConnection.request', side_effect=AssertionError),
    ):
        result = await driver.dispatch(
            folder,
            pair,
            approved_digest=digest,
            authorized=True,
            review_authorized=True,
            credits=0,
            reserved=0,
            deadline=time() + 1800,
            balance=balance,
            send=simulated_dispatch,
            source='simulation',
        )
    costs = result['costs']
    summary = {
        'source': 'simulation',
        'version': bench.VERSION,
        'status': result['status'],
        'accepted': result['accepted'],
        'workers': costs['worker_runs'],
        'cli': transport.call_count,
        'controller_responses': result['controller_responses'],
        'dispatches': len(calls),
        'model_summary_bytes': result['model_summary_bytes'],
    }
    if archive:
        rejected = {}
        for path in (folder / 'runs').glob('*/report.json'):
            report = read_object(path)
            (file,) = report['worker_files']
            if report['status'] != 'checks_failed':
                raise ValueError('An archived defect got past the early checks')
            log = path.with_name('check-1-1.log').read_text('utf8')
            names = [
                name
                for name in ('test_rounding', 'test_long_digits', 'test_exact_revision')
                if 'FAIL: ' + name in log or 'ERROR: ' + name in log
            ]
            if (
                not names
                or report['patch_sha256']
                != read_object(Path(__file__).with_name('stage41-v3-failures.json'))[file][
                    'patch_sha256'
                ]
            ):
                raise ValueError('Unexpected archived patch or failure')
            rejected[file] = names
        expected = {
            f'{name}/{file}' for name in bench.names(3) for file in ('amounts.py', 'duplicates.py')
        }
        if set(rejected) != expected:
            raise ValueError('Missing archive coverage')
        summary['early_rejections'] = rejected
    print(json.dumps(summary))
    if (
        result['status'] != ('incomplete' if archive else 'completed')
        or result['accepted'] != (0 if archive else pair['count'])
        or transport.call_count != (0 if archive else pair['reviews'])
        or costs['worker_runs'] != (6 if archive else pair['flash'])
        or len(calls) != 1
        or costs['cost_incomplete']
    ):
        raise ValueError('Rehearsal failed')
    return summary


if __name__ == '__main__':
    if sys.argv[1:] in (['pilot'], ['main'], ['validation'], ['archive']):
        root = Path('.orchestrator').resolve() / ('rehearsal-' + uuid4().hex[:6])
        print(root, flush=True)
        archive = sys.argv[1] == 'archive'
        part = 'pilot' if archive else sys.argv[1]
        asyncio.run(run(root, next(p for p in bench.schedule() if p['part'] == part), archive))
    elif sys.argv[1:] == ['compare']:
        print(json.dumps(compare(), indent=2))
    elif sys.argv[1:2] in (['worker'], ['archived-worker']):
        sys.exit(worker(sys.argv[1] == 'archived-worker'))
    else:
        sys.exit('Use compare, archive, pilot, main or validation')
