"""One-shot dispatch of a pinned orders series without a controller model."""

from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from time import time
from uuid import UUID

from fastmcp import Client

from benchmarks import stage41 as bench
from benchmarks import stage41_flash as flash
from orchestrator import read_object
from orchestrator_mcp import create_server, write_json
from orchestrator_series import fingerprint, operation


def preview(folder, pair):
    """Return a reviewable digest. Preparing a plan grants no permissions."""
    if pair not in list(bench.schedule()) or folder.resolve() != folder:
        raise ValueError('Unknown series or redirected folder')
    repo = folder / 'repo'
    if any((folder / p).resolve() != folder / p for p in ('repo', 'config.json', 'request.json')):
        raise ValueError('Redirected plan')
    request = read_object(folder / 'request.json')
    config = read_object(folder / 'config.json')
    base = bench.fixture.command(repo, 'rev-parse', 'HEAD').decode().strip()
    if bench.fixture.command(repo, 'status', '--porcelain', '--untracked-files=all'):
        raise ValueError('Changed checkout')
    expected_files = dict(bench.fixture_files(pair))
    if set(bench.fixture.command(repo, 'ls-files').decode().splitlines()) != set(expected_files):
        raise ValueError('Unexpected fixture scope')
    for name, content in expected_files.items():
        path = repo / name
        if path.resolve() != path or path.read_bytes() != content:
            raise ValueError('Changed fixture')
    key = request['request_id']
    expected = bench.specification(repo, pair, base, key)
    if UUID(key).hex != key or fingerprint([config, request]) != fingerprint(expected):
        raise ValueError('Changed series settings or scope')
    initial = bench.HOLDOUT if pair['part'] == 'validation' else bench.FILES
    prompts = {k: sha256(flash.body(k, v)).hexdigest() for k, v in initial.items()}
    files = [
        *Path(__file__).parent.glob('stage41*.py'),
        *Path(__file__).parents[1].glob('orchestrator*.py'),
    ]
    return fingerprint(
        {
            'version': bench.VERSION,
            'pair': pair,
            'config': config,
            'request': request,
            'prompts': prompts,
            'tools': {p.name: sha256(p.read_bytes()).hexdigest() for p in files},
        }
    )


async def send_mcp(folder, request):
    async with Client(create_server(folder / 'config.json', folder / 'jobs')) as client:
        seconds = request['limits']['timeout_seconds']
        response = await client.call_tool(
            'run_series', dict(request, wait_seconds=seconds + 15), timeout=seconds + 40
        )
        return response.data


async def dispatch(
    folder,
    pair,
    *,
    approved_digest,
    authorized,
    review_authorized,
    credits,
    reserved,
    deadline,
    balance=None,
    send=None,
    source,
):
    """The trusted host supplies approval, budget and transport separately from the plan."""
    if authorized is not True or review_authorized is not True:
        raise ValueError('Both provider and CLI review approvals are required')
    if source == 'measured' and send is None and balance is None:
        from benchmarks import stage41_live

        send, balance = send_mcp, stage41_live.balance
    elif source != 'simulation' or send is send_mcp or not callable(send) or not callable(balance):
        raise ValueError('Wrong transport for this series')
    if not bench.stage34.amount(deadline) or deadline <= time():
        raise ValueError('Expired series')
    if preview(folder, pair) != approved_digest:
        raise ValueError('Plan differs from approval')
    ledger = folder / 'config.budget.json'
    if any(
        (folder / p).exists()
        for p in ('dispatch.json', 'chat.json', 'jobs-series', 'config.budget.json', 'compact.json')
    ):
        raise ValueError('Already attempted')
    before = balance()
    left = bench.remaining(
        pair, balance=before, reserved=reserved, credits=credits, charged=0, flash=0, reviews=0
    )
    seconds = min(int(deadline - time()), 1800) - 90
    if seconds < 180 or bench.MAX_RUB > 3:
        raise ValueError('Insufficient time or reserve')
    request = read_object(folder / 'request.json')
    if preview(folder, pair) != approved_digest or request != read_object(folder / 'request.json'):
        raise ValueError('Plan changed before dispatch')
    request['limits'].update(review_credit_threshold=left['credits'], timeout_seconds=seconds)
    request.update(authorized=authorized, review_authorized=review_authorized)
    record = {
        'version': bench.VERSION,
        'source': source,
        'approval_digest': approved_digest,
        'request_id': request['request_id'],
        'controller_responses': 0,
        'controller_credits': 0,
        'model_summary_bytes': 0,
        'submitted': time(),
    }
    marker = folder / 'dispatch.json'
    # Exclusive even under two callers. An interrupted submission is never retried.
    marker.touch(exist_ok=False)
    write_json(marker, record)
    data = await send(folder, request)
    write_json(folder / 'compact.json', data)
    if data['series_id'] != sha256(request['request_id'].encode()).hexdigest()[:32]:
        raise ValueError('Foreign MCP receipt')
    state = operation(folder / 'jobs', data['series_id'], 'series')
    cost = state['costs']
    after = balance()
    write_json(
        folder / 'settlement.json',
        {'before': before, 'after': after, 'costs': cost, 'source': source},
    )
    rows = read_object(ledger)
    charged = sum(Decimal(row['rub']) for row in rows.values())
    if (
        state['status'] in ('queued', 'running', 'uncertain')
        or data['status'] != state['status']
        or state['total'] != pair['count']
        or data['total'] != pair['count']
        or data['accepted'] != cost['completed']
        or any(
            data['costs'][k] != cost[k]
            for k in (
                'worker_runs',
                'worker_attempts',
                'review_turns',
                'proxy_rub',
                'cli_credits',
                'cost_incomplete',
            )
        )
        or state['base_ref'] != request['base_ref']
        or cost['cost_incomplete']
        or cost['worker_runs'] != len(rows)
        or cost['worker_attempts'] != cost['worker_runs']
        or cost['worker_attempts'] > pair['flash']
        or state['cli_reserved'] > pair['reviews']
        or cost['review_turns'] > pair['reviews']
        or cost['cli_credits'] >= left['credits']
        or any(row['reserved'] or row.get('unresolved') for row in rows.values())
        or not 0 <= charged <= pair['rub']
        or abs(charged - Decimal(str(cost['proxy_rub']))) > Decimal('.000001')
        or not bench.stage34.amount(after)
        or abs(Decimal(str(before)) - Decimal(str(after)) - charged) > Decimal('.00001')
    ):
        raise ValueError('Reconcile series before continuing')
    record.update(
        returned=time(),
        series_id=data['series_id'],
        status=data['status'],
        accepted=data['accepted'],
        costs=data['costs'],
    )
    write_json(marker, record)
    return record
