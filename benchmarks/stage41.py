"""Stage 41 orders experiment. Preflight and replay never call a model."""

import argparse
import asyncio
import json
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch
from uuid import uuid4

from fastmcp import Client

from benchmarks import stage34, stage35
from benchmarks import stage34_sim as fixture
from benchmarks.stage14 import FILES, MODEL
from benchmarks.stage34 import names
from benchmarks.stage35_sim import HOLDOUT
from benchmarks.stage41_flash import FLASH, MAX_RUB, REQUIREMENTS, body
from orchestrator import PROXYAPI_KEY, update_budget
from orchestrator_mcp import create_server, write_json
from orchestrator_series import fingerprint, operation

PILOT_VERSION = 'orders-41-v1'
REPEAT_VERSION = 'orders-41-v2'
V3_VERSION = 'orders-41-v3'
VERSION = 'orders-41-v4'
IMAGE = 'sha256:41daba15f963fe4a5b5f7be151132965c117da9fa3000fb2af7072717bbfef17'
PARTS = ('pilot', 'main', 'validation')
CHECK = """import subprocess, sys
from pathlib import Path
for folder in sorted(Path('.').glob('order*')):
    if not folder.is_dir():
        continue
    changed = sorted(f.name for f in (folder / 'original').glob('*.py')
                     if (folder / f.name).read_bytes() != f.read_bytes())
    if changed:
        subprocess.run([sys.executable, '-B', '-X', 'int_max_str_digits=640',
                        'edges.py', *changed], cwd=folder, check=True)
        subprocess.run([sys.executable, '-B', 'orders_checks.py'], cwd=folder, check=True)
"""


def schedule():
    for index in range(7):
        pilot = index == 0
        part = PARTS[0 if pilot else 1 if index <= 3 else 2]
        yield {
            'id': f'{part}-{index - 3 if index > 3 else index or 1}',
            'part': part,
            'count': 3 if pilot else 10,
            'first': 'experiment' if index % 2 else 'direct',
            'rub': 30 if pilot else 100,
            'credits': 30 if pilot else 60,
            'flash': 9 if pilot else 30,
            'reviews': 1 if pilot else 4,
        }


def remaining(pair, *, balance, reserved, credits, charged, flash, reviews):
    """Check external balances separately from the coordinator's task ledger."""
    if any(not stage34.amount(x) for x in (balance, reserved, credits, charged)) or any(
        type(x) is not int or x < 0 for x in (flash, reviews)
    ):
        raise ValueError('Unknown balance or cost')
    if (
        reserved
        or credits >= pair['credits']
        or charged >= pair['rub']
        or flash > pair['flash']
        or reviews > pair['reviews']
    ):
        raise ValueError('Unsettled charge or exhausted pair')
    required = (pair['flash'] - flash) * 3
    if min(balance, pair['rub'] - charged) < required:
        raise ValueError('Insufficient funds for outstanding reservations')
    return {
        'credits': round(pair['credits'] - credits, 8),
        'rub': round(pair['rub'] - charged, 8),
        'reserve_rub': required,
    }


def reconcile(result):
    """Apply the agreed limits to recomputed stage 34 receipts, never to estimates."""
    schedule_rows = list(schedule())
    plan = result['plan']
    if (
        result['decision']['status'] == 'simulation'
        or plan['model'] != MODEL
        or plan['reasoning'] != 'medium'
        or len(result['pairs']) > 4
    ):
        raise ValueError('Expected the measured pilot and at most three main pairs')
    reasons = []
    rows = []
    for pair, row in zip(schedule_rows, result['pairs']):
        d, e = row['direct'], row['experiment']
        issues = list(row['issues']) + list(row['exceeded'])
        if any(row[k] != pair[k] for k in ('count', 'first', 'id')):
            issues.append('unexpected_pair')
        attempts = e['worker_attempts']
        if (
            d['api_rub'] != 0
            or d['cli_credits']
            or e['api_source'] != 'provider'
            or len(attempts) != pair['flash']
            or not 1 <= len(e['reviews']) <= pair['reviews']
            or any(a['attempt'] != 1 or a['outcome'] != 'passed' for a in attempts)
        ):
            issues.append('wrong_execution')
        if any(
            s['seconds'] > 1800
            or s['manual_minutes'] > 5
            or s['interventions'] > 2
            or s['local_seconds']
            or len(s['passed']) != pair['count']
            for s in (d, e)
        ):
            issues.append('side_limits_or_acceptance')
        credits = round(d['credits'] + e['credits'], 8)
        if credits > pair['credits'] or e['api_rub'] > pair['rub']:
            issues.append('pair_budget')
        if not row['usage_complete']:
            issues.append('incomplete_cost')
        phases = None
        if not issues:
            phases = stage35.measure(e, pair['flash'])['phases']
            if phases['repair'] or phases['fallback']:
                issues.append('unplanned_actions')
        rows.append(
            dict(
                id=pair['id'],
                issues=issues,
                known_credits=credits,
                api_rub=e['api_rub'],
                phases=phases,
                saving_pct=None if issues else row['saving_pct'],
                main_over_target=None if issues else round(row['M'] - row['target_main'], 8),
                **{k: row[k] for k in 'DMLE'},
            )
        )
        reasons.extend(issues)
    if not result['decision']['pilot_passed']:
        reasons.append('pilot_not_passed')
    if len(rows) == 4 and not result['decision']['confirmed']:
        reasons.append('main_not_confirmed')
    return {
        'version': VERSION,
        'pairs': rows,
        'stop': sorted(set(reasons)),
        'main': result['decision']['ten'],
        'known_rub': round(sum(r['api_rub'] for r in rows), 8),
        'known_credits': round(sum(r['known_credits'] for r in rows), 8),
        'may_freeze_forecast': len(rows) == 4 and not reasons,
        'auto_select': False,
    }


def fixture_files(pair):
    """Public worker tests only. Independent acceptance remains outside this tree."""
    initial = HOLDOUT if pair['part'] == 'validation' else FILES
    edges = Path(__file__).with_name('stage41_edges.py').read_bytes()
    yield 'check.py', CHECK.encode()
    for name in names(pair['count']):
        for file, text in initial.items():
            body(file, text)
            yield f'{name}/{file}', text.encode()
            yield f'{name}/original/{file}', text.encode()
        yield f'{name}/orders_checks.py', fixture.CHECKS
        yield f'{name}/edges.py', edges


def prepare(folder, pair):
    """No solutions, historical chats or hidden checks enter either checkout."""
    folder.mkdir(parents=True, exist_ok=False)
    repo = folder / 'repo'
    for relative, content in fixture_files(pair):
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    fixture.command(repo, 'init', '-q')
    fixture.command(repo, 'config', '--local', 'core.autocrlf', 'false')
    fixture.command(repo, 'add', '.')
    from orchestrator import git, run_environment

    stamp = '2000-01-01T00:00:00Z'
    git(
        repo,
        '-c',
        'user.name=Fixture',
        '-c',
        'user.email=test@example.invalid',
        'commit',
        '--no-gpg-sign',
        '-qm',
        'Orders',
        env=dict(run_environment(), GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp),
    )
    base = fixture.command(repo, 'rev-parse', 'HEAD').decode().strip()
    config, request = specification(repo, pair, base, uuid4().hex)
    write_json(folder / 'config.json', config)
    write_json(folder / 'request.json', request)
    return request


def specification(repo, pair, base, request_id):
    """Rebuild the allowed request from the fixed suite rather than client options."""
    tasks = names(pair['count'])
    files = [f'{t}/{f}' for t in tasks for f in FILES]
    entry = {
        'path': str(repo.resolve()),
        'worker_files': files,
        'graph_auto_files': files,
        'container_checks': {'orders': ['python', '-B', 'check.py']},
        'isolation': {'backend': 'docker', 'orders_single_completion': True, 'image': IMAGE},
    }
    config = {
        'model': FLASH,
        'provider_env_vars': [PROXYAPI_KEY],
        'automation': {
            'simple': 'flash',
            'medium': 'flash',
            'attempts': 1,
            'escalate': False,
            'task_usd': 0.03,
            'rub_per_usd': 100,
            'monthly_usd': pair['rub'] / 100,
        },
        'reviewer': {'model': MODEL, 'effort': 'medium', 'joint': True, 'batch_size': 3},
        'repositories': {'orders': entry},
        'worktrees_dir': 'trees',
        'runs_dir': 'runs',
    }
    request = {
        'request_id': request_id,
        'repo': 'orders',
        'base_ref': base,
        'items': [
            {
                'id': t,
                'files': [f'{t}/{f}' for f in FILES],
                'checks': ['orders'],
                'risk': 'low',
                'requires_investigation': False,
                'goal': REQUIREMENTS,
            }
            for t in tasks
        ],
        'limits': {
            'budget_rub': pair['rub'],
            'max_worker_runs': pair['flash'],
            'max_cli_calls': pair['reviews'],
            'max_parallel': 3,
            'auto_repair': False,
            'single_review_per_wave': True,
            'review_credit_threshold': float(pair['credits']),
            'timeout_seconds': 1800,
        },
    }
    return config, request


async def preflight(folder, pair):
    request = prepare(folder, pair)
    config, jobs = folder / 'config.json', folder / 'jobs'
    # Stop before process launch. Exercise the real MCP planner and both ledgers.
    with patch('orchestrator_series.launch') as launch:
        async with Client(create_server(config, jobs)) as client:
            receipt = await client.call_tool(
                'run_series', dict(request, authorized=True, review_authorized=True, wait_seconds=0)
            )
        launch.assert_called_once()
    key = receipt.data['series_id']
    runner = create_server(config, jobs, series_id=key)
    plan = runner.plan
    if (
        Decimal(plan['reserve_rub']) != 3
        or MAX_RUB > 3
        or plan['attempts_per_worker'] != 1
        or plan['reviewer'] != MODEL
        or not plan['limits']['single_review_per_wave']
        or any(
            g['options']['model'] != FLASH
            or len(g['plan']['groups']) != 3
            or any(len(n['files']) != 1 for n in g['plan']['groups'])
            for g in plan['graphs'].values()
        )
    ):
        raise ValueError('Unsafe worker plan')
    runner.state = operation(jobs, key)
    runner.state['cli_reserved'] = 0
    runner.deadline = time() + 1800
    runner.reserve(pair['flash'], pair['reviews'])
    for i in range(pair['flash']):
        if update_budget(config, 'orders', str(i)) != 3:
            raise ValueError('Insufficient task reserve')
    for i in range(pair['flash']):
        update_budget(config, 'orders', str(i), spent=Decimal(0))
    return {
        'pair': pair['id'],
        'base': request['base_ref'],
        'reserve_rub': 3 * pair['flash'],
        'worker_limit_rub': str(MAX_RUB),
        'review_reserve': runner.state['cli_reserved'],
        'scope': fingerprint(request['items']),
    }


async def check():
    with TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        rows = [
            await preflight(root / p['id'], p) for i, p in enumerate(schedule()) if i in (0, 1, 4)
        ]
        mechanisms = fixture.mechanisms(root)
        if not all(m['ok'] for m in mechanisms.values()):
            raise ValueError('Failed mechanism checks')
        return {
            'version': VERSION,
            'source': 'offline',
            'model': MODEL,
            'effort': 'medium',
            'flash': FLASH,
            'reservations': rows,
            'mechanisms': mechanisms,
        }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('preflight')
    actions.add_parser('replay').add_argument('root', type=Path)
    args = parser.parse_args()
    report = (
        asyncio.run(check())
        if args.action == 'preflight'
        else reconcile(stage34.evaluate(args.root))
    )
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))
