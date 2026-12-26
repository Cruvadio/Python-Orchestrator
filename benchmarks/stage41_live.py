"""One-shot stage 41 pilot. Each invocation can start at most one clean chat."""

import argparse
import asyncio
import json
import subprocess
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from http.client import HTTPSConnection
from pathlib import Path
from threading import Timer
from time import time

from fastmcp import Client

from benchmarks import stage28
from benchmarks import stage41 as bench
from benchmarks import stage41_dispatch as driver
from benchmarks.stage41_flash import HOST
from orchestrator import PROXYAPI_KEY, provider_environment, read_object, run_process
from orchestrator_isolation import DockerIsolation
from orchestrator_mcp import create_server, write_json
from orchestrator_series import fingerprint, operation
from orchestrator_summary import payload_size
from orchestrator_usage import totals

ARCHIVE = Path(__file__).resolve().parents[1] / '.orchestrator' / 'live41'
ROOT = ARCHIVE.with_name(bench.VERSION)
PAIR = next(bench.schedule())
REPEAT = None
PILOT = ROOT / PAIR['id']
MODEL = bench.MODEL
IMAGE = bench.IMAGE
INSTRUCTIONS = 'Synthetic orders. JSON only.'
DISABLED_FEATURES = (
    'plugins',
    'apps',
    'browser_use',
    'computer_use',
    'shell_tool',
    'image_generation',
    'goals',
    'shell_snapshot',
    'code_mode_host',
)


def server_command():
    """Only for the two structured, tool-free orders fixture chats."""
    flags = [arg for feature in DISABLED_FEATURES for arg in ('--disable', feature)]
    return ['codex', 'app-server', '--listen', 'stdio://', *flags]


def turn_input(direct):
    if direct:
        prompt = (
            'Solve directly for three identical synthetic packages. '
            'Return complete Python sources once. The harness writes and tests all copies.\n'
            + bench.REQUIREMENTS
            + '\n'
            + json.dumps(bench.FILES)
        )
        fields = {k: {'type': 'string'} for k in bench.FILES}
    else:
        prompt = (
            'Run approved 3 isolated packages, tests, <=9 Flash calls, <=1 joint review. '
            'No retry, repair or deploy. Else stop.'
        )
        fields = {'action': {'type': 'string', 'enum': ['run_series', 'stop']}}
    return {
        'input': [{'type': 'text', 'text': prompt}],
        'outputSchema': {
            'type': 'object',
            'properties': fields,
            'required': list(fields),
            'additionalProperties': False,
        },
    }


async def finish_series(record, spent, deadline, output):
    """The chat has ended. Only the local driver waits for MCP and reports results."""
    if record.get('status') != 'completed' or record.get('route') != 'experiment':
        raise ValueError('Missing completed controller turn')
    if 'submit' in record or json.loads(record.get('answer', 'null')) != {'action': 'run_series'}:
        raise ValueError('No fresh dispatch decision')
    if not bench.stage34.amount(spent) or not bench.stage34.amount(deadline):
        raise ValueError('Unknown prior usage or deadline')
    credits = spent + usage(record['events'])['credits']
    if credits >= (REPEAT or PAIR)['credits'] or deadline <= time():
        raise ValueError('Controller budget exhausted')
    record['submit'] = now()
    write_json(output, record)
    data = await series(credits, deadline)
    record.update(
        returned=now(),
        summary_bytes=payload_size(data),
        model_summary_bytes=0,
        controller_result={
            k: data[k] for k in ('series_id', 'status', 'accepted', 'total', 'blockers', 'costs')
        },
    )
    write_json(output, record)
    return record['controller_result']


def now():
    return datetime.now(timezone.utc).isoformat()


def balance():
    config = ROOT.parent / 'deepseek-live/orchestrator.json'
    ledger = read_object(config.with_suffix('.budget.json'))
    if any(row['reserved'] for row in ledger.values()):
        raise ValueError('Outstanding live reservation')
    key = provider_environment([PROXYAPI_KEY])[PROXYAPI_KEY]
    conn = HTTPSConnection(HOST, timeout=15)
    try:
        conn.request('GET', '/proxyapi/balance', headers={'Authorization': 'Bearer ' + key})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError('Balance unavailable')
        available = json.loads(response.read())['balance']
        if not bench.stage34.amount(available):
            raise ValueError('Invalid balance')
        return available
    finally:
        conn.close()


def image():
    docker = DockerIsolation({'backend': 'docker'}, run_process)
    docker.verify_image()
    if docker.image != IMAGE:
        raise ValueError('Changed test environment')
    return docker


def repeat_limits():
    """One explicitly approved v2 pair, debiting v1 from both pilot ceilings."""
    from benchmarks.stage41_report import collect, replay

    evidence = collect()
    if evidence != read_object(Path(__file__).with_name('stage41-pilot.json')):
        raise ValueError('Unverified previous pilot')
    prior = replay(evidence)
    return dict(
        PAIR,
        rub=float(Decimal(PAIR['rub']) - Decimal(prior['rub'])),
        credits=round(PAIR['credits'] - prior['credits'], 8),
        reviews=PAIR['reviews'] - evidence['reviews'],
    )


def v3_limits():
    """Reserve one nine-task wave against the overall stage 41 budget."""
    from benchmarks.stage41_report import collect, replay

    evidence = collect(True)
    if evidence != read_object(Path(__file__).with_name('stage41-pilot-v2.json')):
        raise ValueError('Unverified v2 pilot')
    prior = replay(evidence)
    probe = ROOT.parent / 'orders-41-v3-single-flash'
    receipt = read_object(probe / 'settlement.json')
    row = read_object(probe / 'config.budget.json')['flash-once']
    charge = Decimal(row['rub'])
    if (
        row['reserved']
        or not receipt['settled']
        or charge != Decimal(receipt['delta'])
        or charge != Decimal(receipt['charged'])
        or charge != Decimal('0.023876')
        or Decimal(prior['remaining_rub']) - charge < 27
        or prior['remaining_credits'] <= 360
        or bench.MAX_RUB * 9 > 27
    ):
        raise ValueError('Unreconciled probe or insufficient total budget')
    return dict(PAIR, rub=27, credits=round(prior['remaining_credits'] - 360, 8))


def v4_prior():
    """Reconcile the previous three pairs and the single probe before new work."""
    from benchmarks.stage41_report import collect, replay

    evidence = collect(v3=True)
    if evidence != read_object(Path(__file__).with_name('stage41-pilot-v3.json')):
        raise ValueError('Unverified previous pair')
    prior = replay(evidence)
    if Decimal(prior['remaining_rub']) < PAIR['rub'] or prior['remaining_credits'] <= 360:
        raise ValueError('Insufficient stage budget')
    return round(390 - prior['remaining_credits'], 8)


def require_unused_pilot(*, v4=False):
    if v4:
        if (
            bench.VERSION != 'orders-41-v4'
            or Path(__file__).with_name('stage41-pilot-v4.json').exists()
            or any(
                (PILOT / p).exists() for p in ('dispatch.json', 'config.budget.json', 'chat.json')
            )
        ):
            raise ValueError('Pilot already measured or wrong version')
        return PAIR
    if (
        REPEAT is None
        or bench.VERSION != 'orders-41-v3'
        or REPEAT != dict(PAIR, rub=27, credits=25.425315)
        or Path(__file__).with_name('stage41-pilot-v3.json').exists()
        or (PILOT / 'config.budget.json').exists()
    ):
        raise ValueError('Pilot already measured or repeat not authorized')
    return REPEAT


def freeze(*, v4=False):
    pair = require_unused_pilot(v4=v4)
    prior = v4_prior() if v4 else 0
    checks = asyncio.run(bench.check())
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as tmp:
        checks['repeat'] = asyncio.run(bench.preflight(Path(tmp).resolve() / 'pilot', pair))
    image()
    available = balance()
    bench.remaining(pair, balance=available, reserved=0, credits=0, charged=0, flash=0, reviews=0)
    ROOT.mkdir(exist_ok=False)
    direct = bench.prepare(ROOT / 'control', pair)
    experiment = bench.prepare(PILOT, pair)
    if not direct['base_ref'] == experiment['base_ref'] == checks['reservations'][0]['base']:
        raise ValueError('Different fixtures')
    for folder in (ROOT / 'control', PILOT):
        config = read_object(folder / 'config.json')
        config['repositories']['orders']['isolation']['image'] = IMAGE
        write_json(folder / 'config.json', config)
    plan = {
        'version': bench.VERSION,
        'prior_credits': prior,
        'dispatch_digest': driver.preview(PILOT, pair),
        'control_digest': driver.preview(ROOT / 'control', pair),
        'schedule': [pair],
        'checks': checks,
        'model': MODEL,
        'effort': 'medium',
        'image': IMAGE,
        'base': direct['base_ref'],
        'frozen': now(),
        'starting_balance': available,
        'config': fingerprint(read_object(PILOT / 'config.json')),
        'request': fingerprint(experiment),
        'goal': fingerprint(bench.REQUIREMENTS),
        'tests': sha256(bench.fixture.CHECKS + bench.fixture.EXTRA).hexdigest(),
        'tools': {
            p.name: sha256(p.read_bytes()).hexdigest()
            for p in [
                *ROOT.parents[1].glob('orchestrator*.py'),
                *Path(__file__).parent.glob('stage41*.py'),
            ]
        },
    }
    archive = ROOT / 'tools'
    archive.mkdir()
    for name in plan['tools']:
        source = (
            ROOT.parents[1] / name
            if name.startswith('orchestrator')
            else Path(__file__).parent / name
        )
        (archive / name).write_bytes(source.read_bytes())
    write_json(ROOT / 'plan.json', plan)
    print(plan['base'], plan['frozen'], plan['dispatch_digest'])


def counters(value):
    keys = (
        'inputTokens',
        'cachedInputTokens',
        'outputTokens',
        'reasoningOutputTokens',
        'cacheWriteInputTokens',
    )
    if not set(keys[:4]) <= value.keys():
        raise ValueError('Missing app-server counters')
    return stage28.tokens(dict(zip(stage28.FIELDS, (value.get(k, 0) for k in keys))))


def usage(events):
    samples = []
    for item in events:
        total = counters(item['total'])
        if total == {k: totals(samples)[k] for k in stage28.FIELDS}:
            continue
        samples.append(counters(item['last']))
        if total != {k: totals(samples)[k] for k in stage28.FIELDS}:
            raise ValueError('Missing or inconsistent response counts')
    if not samples:
        raise ValueError('Unknown chat usage')
    return totals(samples)


async def series(credits, deadline):
    pair = require_unused_pilot()
    available = balance()
    left = bench.remaining(
        pair,
        balance=available,
        reserved=0,
        credits=credits,
        charged=0,
        flash=0,
        reviews=0,
    )
    request = read_object(PILOT / 'request.json')
    plan = read_object(ROOT / 'plan.json')
    config = PILOT / 'config.json'
    if (
        fingerprint(request) != plan['request']
        or fingerprint(read_object(config)) != plan['config']
        or config.with_suffix('.budget.json').exists()
    ):
        raise ValueError('Changed or previously attempted series')
    seconds = int(deadline - time()) - 90
    if seconds < 180:
        raise ValueError('Insufficient time')
    request['limits'].update(review_credit_threshold=left['credits'], timeout_seconds=seconds)
    jobs = PILOT / 'jobs'
    async with Client(create_server(config, jobs)) as client:
        receipt = await client.call_tool(
            'run_series',
            dict(
                request,
                authorized=True,
                review_authorized=True,
                wait_seconds=seconds + 15,
            ),
            timeout=seconds + 40,
        )
    data = receipt.data
    write_json(PILOT / 'compact.json', data)
    state = operation(jobs, data['series_id'])
    cost = state['costs']
    actual = balance()
    write_json(PILOT / 'settlement.json', {'before': available, 'after': actual, 'costs': cost})
    ledger = read_object(config.with_suffix('.budget.json'))
    charged = sum(Decimal(r['rub']) for r in ledger.values())
    if (
        state['status'] in ('queued', 'running', 'uncertain')
        or cost['cost_incomplete']
        or any(r['reserved'] for r in ledger.values())
        or abs(charged - Decimal(str(cost['proxy_rub']))) > Decimal('.000001')
        or abs(available - actual - float(charged)) > 0.00001
        or cost['cli_credits'] >= left['credits']
    ):
        raise ValueError('Reconcile provider and reviewer before continuing')
    return data


def chat(route, *, v4=False, approved_digest=None, review_authorized=False):
    pair = require_unused_pilot(v4=v4)
    direct = route == 'direct'
    folder = ROOT / 'control' if direct else PILOT
    plan = read_object(ROOT / 'plan.json')
    repo = folder / 'repo'
    if (
        plan['version'] != bench.VERSION
        or plan['schedule'] != [pair]
        or plan['model'] != MODEL
        or fingerprint(bench.REQUIREMENTS) != plan['goal']
        or bench.fixture.command(repo, 'rev-parse', 'HEAD').decode().strip() != plan['base']
        or bench.fixture.command(repo, 'status', '--porcelain')
    ):
        raise ValueError('Fixture changed')
    for name, digest in plan['tools'].items():
        path = (
            ROOT.parents[1] / name
            if name.startswith('orchestrator')
            else Path(__file__).parent / name
        )
        if sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError('Tool version changed')
    image()
    spent = v4_prior() if v4 else 0
    if v4 and (
        plan['prior_credits'] != spent
        or plan['dispatch_digest'] != approved_digest
        or driver.preview(PILOT, pair) != approved_digest
        or direct
        and driver.preview(folder, pair) != plan['control_digest']
    ):
        raise ValueError('Changed v4 approval or plan')
    if not direct:
        previous = read_object(ROOT / 'control' / 'chat.json')
        spent = round(spent + usage(previous['events'])['credits'], 8)
        if (
            previous['status'] != 'completed'
            or not read_object(ROOT / 'control' / 'audit.json')['passed']
        ):
            raise ValueError('Incomplete control')
        if v4:
            result = asyncio.run(
                driver.dispatch(
                    folder,
                    pair,
                    approved_digest=approved_digest,
                    authorized=v4,
                    review_authorized=review_authorized,
                    credits=spent,
                    reserved=0,
                    deadline=time() + 1800,
                    source='measured',
                )
            )
            print(json.dumps(result))
            return
    available = balance()
    bench.remaining(
        pair,
        balance=available,
        reserved=0,
        credits=spent,
        charged=0,
        flash=0,
        reviews=0,
    )
    record = {
        'start': now(),
        'route': route,
        'available': available,
        'events': [],
        'status': 'started',
    }
    output = folder / 'chat.json'
    output.touch(exist_ok=False)
    write_json(output, record)
    deadline = time() + 1800
    process = subprocess.Popen(
        server_command(),
        cwd=repo,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    timer = Timer(1799, process.kill)
    timer.start()
    try:
        run_turn(process, record, output, repo)
    finally:
        timer.cancel()
        process.terminate()
        process.wait(timeout=10)
    if not direct:
        print(json.dumps(asyncio.run(finish_series(record, spent, deadline, output))))


def thread_options(repo):
    return {
        'ephemeral': True,
        'isolatedDynamicTools': True,
        'dynamicTools': [],
        'environments': [],
        'baseInstructions': INSTRUCTIONS,
        'model': MODEL,
        'allowProviderModelFallback': False,
        'config': {'model_reasoning_effort': 'medium', 'web_search': 'disabled'},
        'cwd': str(repo),
        'sandbox': 'read-only',
        'approvalPolicy': 'never',
    }


def run_turn(process, record, output, repo, *, request=None, instructions=None):
    """Run one structured turn. Do not send MCP results or progress back."""
    direct = record['route'] == 'direct'

    def send(**message):
        process.stdin.write((json.dumps(message) + '\n').encode())
        process.stdin.flush()

    def rpc(i, method, **params):
        send(id=i, method=method, params=params)
        for line in process.stdout:
            response = json.loads(line)
            if response.get('id') == i:
                if 'error' in response:
                    raise ValueError(response['error']['message'][:160])
                return response['result']
        raise ValueError('Server disconnected')

    try:
        rpc(
            1,
            'initialize',
            clientInfo={'name': 'orders_benchmark', 'version': '1'},
            capabilities={'experimentalApi': True},
        )
        send(method='initialized')
        options = thread_options(repo)
        if instructions is not None:
            options['baseInstructions'] = instructions
        result = rpc(2, 'thread/start', **options)
        thread = result['thread']
        if (
            result['model'] != MODEL
            or (
                'modelProvider' in options
                and result.get('modelProvider') != options['modelProvider']
            )
            or result['reasoningEffort'] != 'medium'
            or thread['turns']
            or thread.get('forkedFromId')
        ):
            raise ValueError('Unexpected chat context')
        record.update(thread=thread['id'], model=result['model'], effort=result['reasoningEffort'])
        write_json(output, record)
        reply = rpc(
            3,
            'turn/start',
            threadId=thread['id'],
            model=MODEL,
            effort='medium',
            **(request if request is not None else turn_input(direct)),
        )
        turn = reply['turn']['id']
        record.update(turn=turn, event_times=[])
        write_json(output, record)
        for line in process.stdout:
            message = json.loads(line)
            method = message.get('method')
            data = message.get('params', {})
            if 'id' in message or method == 'item/tool/call':
                raise ValueError('Unplanned server request')
            if method == 'thread/tokenUsage/updated':
                if data['threadId'] != thread['id'] or data['turnId'] != turn:
                    raise ValueError('Foreign usage')
                record['events'].append(data['tokenUsage'])
                record['event_times'].append(now())
            elif method == 'item/completed' and data['item']['type'] == 'agentMessage':
                if data['threadId'] != thread['id'] or data['turnId'] != turn or 'answer' in record:
                    raise ValueError('Unexpected controller response')
                record['answer'] = data['item']['text']
            elif method == 'turn/completed':
                if data['turn']['id'] != turn or data['threadId'] != thread['id']:
                    raise ValueError('Unrelated turn')
                record.update(status=data['turn']['status'], end=now())
                write_json(output, record)
                print(record['status'], usage(record['events']))
                break
            else:
                continue
            write_json(output, record)
        else:
            raise ValueError('Unexpected disconnect')
    except Exception:
        record['status'] = 'interrupted'
        write_json(output, record)
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['freeze', 'direct', 'experiment'])
    parser.add_argument('--approved-v4-pilot', action='store_true')
    parser.add_argument('--approved-digest')
    parser.add_argument('--review-authorized', action='store_true')
    args = parser.parse_args()
    if not args.approved_v4_pilot:
        parser.error('An explicit v4 approval is required')
    action = args.action
    if action == 'freeze':
        freeze(v4=True)
    else:
        chat(
            action,
            v4=True,
            approved_digest=args.approved_digest,
            review_authorized=args.review_authorized,
        )
