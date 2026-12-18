"""Local statistics from run reports, review decisions and paired trials."""

from collections import Counter
from datetime import datetime
from decimal import Decimal
import json
import math
from pathlib import Path
from statistics import median

from benchmarks.summarize import compare_pairs
from orchestrator import config_path, read_object


def valid_amount(value):
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def proxy_cost(folder, report):
    amount, partial = worker_cost(folder, report)
    path = folder / 'pro-review.json'
    if not path.exists():
        return amount, partial
    try:
        fee = read_object(path).get('cost_rub')
    except (ValueError, OSError):
        return amount, True
    if not valid_amount(fee):
        return amount, True
    return float(Decimal(str(amount or 0)) + Decimal(str(fee))), partial


def worker_cost(folder, report):
    """Prefer the run total. Older runs may have only per-request records."""
    amount = report.get('cost_rub')
    if valid_amount(amount) and (amount or not report.get('cost_incomplete')):
        return amount, bool(report.get('cost_incomplete'))
    attempts = report.get('attempts', [])
    total = Decimal(0)
    incomplete = bool(report.get('cost_incomplete'))
    records = 0
    for number in range(1, len(attempts) + 1):
        filename = f'worker-{number}-proxyapi.jsonl'
        log = folder / filename
        if not log.is_file():
            incomplete = True
            continue
        started = 0
        priced = 0
        try:
            for line in log.read_text('utf-8').splitlines():
                if line == 'REQUEST_STARTED':
                    started += 1
                elif line.startswith('{'):
                    cost = json.loads(line)['usage'].get('cost_rub')
                    if valid_amount(cost):
                        total += Decimal(str(cost))
                        records += 1
                        priced += 1
                    else:
                        incomplete = True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            incomplete = True
        if not priced or started > priced:
            incomplete = True
    return (float(total) if records else None), incomplete


def review_state(folder):
    path = folder / 'review.json'
    try:
        decision = read_object(path).get('decision')
    except (OSError, ValueError):
        return None
    if decision in ('accepted', 'rework', 'pending'):
        return decision
    return None


def pair_index(config):
    settings = read_object(config)
    roots = settings.get('benchmark_dirs')
    if roots is None:
        parent = config.parent
        if parent.parent.name == '.orchestrator':
            parent = parent.parent
        roots = list(parent.glob('benchmark-*'))
    index = {}
    for root in roots:
        directory = config_path(str(root), config.parent, 'benchmark_dirs')
        for link in directory.glob('*/delegated/delegated-run.json'):
            try:
                report = Path(read_object(link)['report']).resolve()
                index[report] = link.parent.parent
            except (OSError, ValueError, TypeError, KeyError):
                continue
    return index


def load_pair(case, report):
    pair = {}
    for arm in ('codex', 'delegated'):
        row = read_object(case / arm / 'measurement.json')
        usage = row['codex_usage']
        if (row['arm'] != arm or row['case'] != case.name
                or row['base'] != report.get('base_commit')
                or row['codex_model'] != 'gpt-6.2-sol'
                or type(row['accepted']) is not bool
                or not isinstance(usage, dict)
                or not all(valid_amount(n) for n in usage.values())
                or not usage.get('input_tokens')
                or 'output_tokens' not in usage
                or usage.get('cached_input_tokens', 0) > usage['input_tokens']
                or not valid_amount(row['elapsed_seconds'])
                or (row['review_seconds'] is not None
                    and not valid_amount(row['review_seconds']))):
            raise ValueError('Invalid or incompatible benchmark')
        pair[arm] = row
    return pair


def statistics(history, config, repo=None, days=None, automatic_only=False):
    now = datetime.now().timestamp()
    cutoff = now - days * 86400 if days else 0
    pairs = []
    benchmarks = pair_index(config)
    counts = Counter()
    outcomes = Counter()
    models = Counter()
    routes = Counter()
    times = []
    total = Decimal(0)
    repositories = sorted({item['repo'] for item in history if item['repo']})
    for item in history:
        if item['created_at'] < cutoff or (repo and item['repo'] != repo):
            continue
        if automatic_only and not item.get('automatic'):
            continue
        if item['state'] in ('running', 'queued'):
            counts['active'] += 1
            continue
        status = item.get('outcome') or item['state']
        outcomes[status] += 1
        if not item.get('report_path'):
            counts['no_report'] += 1
            continue
        path = Path(item['report_path']).resolve()
        try:
            report = read_object(path)
            attempts = report['attempts']
            if not isinstance(attempts, list) or not all(
                isinstance(a, dict) for a in attempts
            ):
                raise ValueError('Invalid attempts')
        except (OSError, ValueError, KeyError):
            counts['no_report'] += 1
            continue
        if not attempts:
            counts['before_worker'] += 1
            continue
        counts['started'] += 1
        counts['attempts'] += len(attempts)
        route = report.get('route') or {}
        if isinstance(route, dict) and route:
            counts['automatic'] += 1
            assessment = route.get('routing') or {}
            routes[assessment.get('task_type', 'unknown')] += 1
        previous = None
        for attempt in attempts:
            model = attempt.get('model') or report.get('model') or 'unknown'
            models[model] += 1
            if previous and previous != model:
                counts['switches'] += 1
            previous = model
        if valid_amount(report.get('elapsed_seconds')):
            times.append(report['elapsed_seconds'])
        if status != 'cancelled':
            counts['completed'] += 1
            if status == 'ready_for_review':
                counts['ready'] += 1
                counts['first_pass'] += len(attempts) == 1
                decision = review_state(path.parent)
                if decision in ('accepted', 'rework'):
                    counts[decision] += 1
        if str(report.get('model', '')).startswith('proxyapi/'):
            cost, incomplete = proxy_cost(path.parent, report)
            counts['proxy_runs'] += 1
            if cost is not None:
                total += Decimal(str(cost))
                counts['priced'] += 1
                counts['partial'] += incomplete
        if path in benchmarks:
            try:
                pairs.append(load_pair(benchmarks[path], report))
            except (ValueError, OSError, KeyError, TypeError):
                counts['excluded_pairs'] += 1
    keys = (
        'active no_report before_worker started completed ready first_pass '
        'attempts switches automatic accepted rework proxy_runs priced '
        'partial excluded_pairs'
    )
    completed = counts['completed']
    return {
        **{key: counts[key] for key in keys.split()},
        'repositories': repositories, 'outcomes': dict(outcomes),
        'model_attempts': dict(models), 'task_types': dict(routes),
        'cost_rub': float(total) if counts['priced'] else None,
        'success_percent': 100 * counts['ready'] / completed
        if completed else None,
        'median_seconds': median(times) if times else None,
        'paired_samples': len(pairs), **compare_pairs(pairs),
    }
