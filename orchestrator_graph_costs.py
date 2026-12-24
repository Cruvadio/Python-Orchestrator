"""Count actual worker attempts and distinct reviewer turns per graph."""

from math import isfinite
from pathlib import Path

from benchmarks.summarize import codex_credits
from orchestrator import read_object


def repair_hint(text):
    """Translate a review into fixed instructions without forwarding reviewer text."""
    import re

    rules = [
        (r'exact int|int subclass|subclass of int', 'exact_int'),
        (r'\b640\b|int_max_str_digits', 'digits'),
        (r'cancelled|canceled', 'cancelled'),
        (r'rounding|half away', 'rounding'),
        (r'mutate|mutation', 'mutation'),
        (r'missing|invalid|required', 'validation'),
    ]
    return next(
        (key for pattern, key in rules if re.search(pattern, text, re.IGNORECASE)),
        'contract',
    )


HINTS = {
    'exact_int': 'Enforce the stated exact integer requirement with type(value) is int. Reject bool and all other subclasses of int.',
    'digits': 'Handle valid decimal inputs even when Python limits integer string conversions to 640 digits. Use small chunks without changing global limits.',
    'cancelled': 'Skip cancelled winners before reading or validating amount and currency, even when both fields are missing. Only literal True means cancelled.',
    'rounding': 'Recheck exact rounding at half units for both signs.',
    'mutation': 'Preserve the original inputs and avoid in-place mutation.',
    'validation': 'Check missing and invalid fields against the stated contract.',
    'contract': 'Recheck the requirements and boundary cases. A previous implementation failed review.',
    'integration': 'Recheck compatibility with the updated dependencies and their public interfaces.',
}


def record(directory, graph, result, write):
    """Retain charges across retries even if the latest decision changes."""
    review = result.get('review')
    verified = result.get('counterexamples', {})
    failures = dict(result.get('probe_failures', {}))
    for key, answer in (review or {}).get('answer', {}).items():
        if answer != 'PASS' and (
            not verified or verified.get(key, {}).get('status') == 'confirmed'
        ):
            failures[key] = repair_hint(answer)
    if review:
        usage_dir = directory / 'review-usage'
        usage_dir.mkdir(exist_ok=True)
        from uuid import UUID

        name = UUID(review['generation']).hex + '-' + str(int(review['turn'])) + '.json'
        write(usage_dir / name, review['usage'])
    write(
        directory / 'decision.json',
        {
            'tasks': [node['task_id'] for node in graph['groups']],
            'status': result['status'],
            'checks': result.get('checks', {}),
            'patch_sha256': result.get('patch_sha256'),
            'requires_review': result.get('requires_review', True),
            'repairs': failures,
            'rejected': list(failures),
        },
    )


def amount(value):
    return type(value) in (float, int) and isfinite(value) and value >= 0


def costs(paths):
    """Compute portfolio cost per acceptance, including rejected work."""
    seen = set()
    reports = set()
    credits = rubles = 0
    initial = repairs = unattributed = 0
    completed = 0
    turns = {}
    attempts = 0
    unknown = False
    details = []
    for path in paths:
        graph = read_object(path)
        directory = path.parent
        decision = directory / 'decision.json'
        receipt = read_object(decision) if decision.exists() else {}
        tasks = [n.get('task_id') for n in graph['groups']]
        accepted = bool(
            not graph['cancelled']
            and tasks
            and all(tasks)
            and all(n['state'] == 'accepted' for n in graph['groups'])
            and receipt.get('tasks') == tasks
            and receipt.get('status') == 'accepted'
            and receipt.get('requires_review') is False
            and receipt.get('patch_sha256')
            and receipt.get('checks')
            and all(s == 'passed' for s in receipt['checks'].values())
        )
        completed += int(accepted)
        details.append({'graph_id': graph['graph_id'], 'accepted': accepted})
        for node in graph['groups']:
            for index, run in enumerate([*node.get('previous', []), node]):
                if not run.get('task_id'):
                    continue
                if run['task_id'] in seen:
                    unknown = True
                    continue
                seen.add(run['task_id'])
                if not run.get('report_path'):
                    unknown = True
                    continue
                path_to_report = Path(run['report_path']).resolve()
                if path_to_report in reports:
                    unknown = True
                    continue
                reports.add(path_to_report)
                report = read_object(path_to_report)
                history = report.get('attempts')
                # Legacy one-run reports did not always include attempt details.
                if 'attempts' not in report:
                    attempts += 1
                elif isinstance(history, list) and all(isinstance(a, dict) for a in history):
                    attempts += len(history)
                else:
                    unknown = True
                    history = None
                total = report.get('cost_rub')
                if not amount(total):
                    unknown = True
                    continue
                rubles += total
                if history == [] and total:
                    unknown = True
                first = None
                if history:
                    charges = [a.get('cost_rub') for a in history]
                    if (all(amount(c) for c in charges)
                            and round(sum(charges), 6) == round(total, 6)):
                        first = min(charges[0], total)
                    elif total or any(c is not None for c in charges):
                        unknown = True
                if index:
                    repairs += total
                elif first is None:
                    unattributed += total
                else:
                    initial += first
                    repairs += total - first
                unknown |= report.get('cost_incomplete') is not False
        for turn in (directory / 'review-usage').glob('*.json'):
            receipt = read_object(turn)
            usage = (receipt.get('input_tokens'), receipt.get('cached_input_tokens', 0),
                     receipt.get('output_tokens'))
            if (not all(type(n) is int and n >= 0 for n in usage)
                    or usage[1] > usage[0]):
                unknown = True
                continue
            if turn.name in turns:
                unknown |= turns[turn.name] != receipt
            else:
                turns[turn.name] = receipt
                credits += codex_credits(receipt)
    return {
        'graphs': details,
        'completed': completed,
        'worker_runs': len(seen),
        'worker_attempts': attempts,
        'review_turns': len(turns),
        'proxy_rub': round(rubles, 6),
        'cli_credits': round(credits, 8),
        'stages': {
            'planning': {'local': True, 'cli_credits': 0},
            'implementation_rub': round(initial, 6),
            'repair_rub': round(repairs, 6),
            'unattributed_rub': round(unattributed, 6),
            'review_cli_credits': round(credits, 8),
        },
        'cost_incomplete': unknown,
        'rub_per_completed': round(rubles / completed, 6)
        if completed and not unknown
        else None,
        'credits_per_completed': round(credits / completed, 8)
        if completed and not unknown else None,
    }
