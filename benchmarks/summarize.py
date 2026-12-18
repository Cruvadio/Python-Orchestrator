import argparse
from collections import Counter
from decimal import Decimal
import json
from pathlib import Path
from statistics import median


def codex_credits(usage):
    cached = usage.get('cached_input_tokens', 0)
    return (
        (usage['input_tokens'] - cached) * 50 + cached * 2.5
        + usage['output_tokens'] * 250
    ) / 1_000_000


def proxy_rubles(rows):
    reported = Decimal(0)
    estimated = Decimal(0)
    estimated_requests = 0
    if not rows:
        raise ValueError('No provider usage records')
    for row in rows:
        usage = row['usage']
        if usage.get('cost_rub') is not None:
            reported += Decimal(str(usage['cost_rub']))
            continue
        estimated_requests += 1
        cached = usage.get('prompt_tokens_details', {}).get(
            'cached_tokens', usage.get('prompt_cache_hit_tokens', 0),
        )
        estimated += (usage['prompt_tokens'] - cached) * 26
        estimated += Decimal('1.30') * cached
        estimated += usage['completion_tokens'] * 100
    return float(reported + estimated / 1_000_000), estimated_requests


def summary(root):
    pairs = []
    for case in sorted(root.iterdir()):
        direct = case / 'codex/measurement.json'
        delegated = case / 'delegated/measurement.json'
        if not direct.is_file() or not delegated.is_file():
            continue
        first = json.loads(direct.read_text('utf-8'))
        second = json.loads(delegated.read_text('utf-8'))
        if first['base'] != second['base']:
            raise ValueError(f'Base commits differ for {case.name}')
        if first['codex_model'] != second['codex_model']:
            raise ValueError(f'Codex models differ for {case.name}')
        proxy = case / 'delegated/proxyapi-usage.json'
        rubles, estimates = proxy_rubles(json.loads(proxy.read_text('utf-8')))
        pairs.append({
            'case': case.name, 'codex': first, 'delegated': second,
            'proxyapi_rub': rubles, 'proxyapi_estimated_requests': estimates,
        })
    return {
        'pairs': pairs, **compare_pairs(pairs),
        'proxyapi_rub_total': sum(pair['proxyapi_rub'] for pair in pairs),
        'proxyapi_estimated_requests': sum(
            pair['proxyapi_estimated_requests'] for pair in pairs
        ),
    }


def compare_pairs(pairs):
    aggregates = {}
    for name in ('codex', 'delegated'):
        arms = [pair[name] for pair in pairs]
        if not arms:
            continue
        usage = Counter()
        for arm in arms:
            usage.update(arm['codex_usage'])
        accepted = sum(arm['accepted'] for arm in arms)
        credits = codex_credits(usage)
        reviews = [arm['review_seconds'] for arm in arms
                   if arm['review_seconds'] is not None]
        aggregates[name] = {
            'accepted': accepted, 'samples': len(arms), 'usage': dict(usage),
            'credits_equivalent': credits,
            'credits_per_accepted': credits / accepted if accepted else None,
            'median_review_seconds': median(reviews) if reviews else None,
            'reviewed': len(reviews),
            'median_elapsed_seconds': median(
                arm['elapsed_seconds'] for arm in arms
            ),
        }
    savings = None
    if aggregates and all(a['accepted'] for a in aggregates.values()):
        first = aggregates['codex']['credits_per_accepted']
        second = aggregates['delegated']['credits_per_accepted']
        if first:
            savings = (1 - second / first) * 100
    return {
        'aggregates': aggregates,
        'codex_savings_percent': savings,
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    print(json.dumps(summary(args.output), indent=2, ensure_ascii=False))
