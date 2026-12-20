"""Count actual worker attempts and distinct reviewer turns per graph."""

from pathlib import Path

from benchmarks.summarize import codex_credits
from orchestrator import read_object


def record(directory, graph, result, write):
    """Retain charges across retries even if the latest decision changes."""
    review = result.get('review')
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
            'rejected': [
                key
                for key, answer in (review or {}).get('answer', {}).items()
                if answer != 'PASS'
            ],
        },
    )


def costs(paths):
    """Compute portfolio cost per acceptance, including rejected work."""
    seen = set()
    credits = rubles = 0
    completed = 0
    turns = set()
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
            for run in [*node.get('previous', []), node]:
                if not run.get('task_id') or run['task_id'] in seen:
                    continue
                seen.add(run['task_id'])
                if not run.get('report_path'):
                    unknown = True
                    continue
                report = read_object(Path(run['report_path']))
                rubles += report.get('cost_rub') or 0
                unknown |= bool(
                    report.get('cost_incomplete') or report.get('cost_rub') is None
                )
        for turn in (directory / 'review-usage').glob('*.json'):
            if turn.name not in turns:
                credits += codex_credits(read_object(turn))
                turns.add(turn.name)
    return {
        'graphs': details,
        'completed': completed,
        'worker_runs': len(seen),
        'review_turns': len(turns),
        'proxy_rub': round(rubles, 6),
        'cli_credits': round(credits, 8),
        'cost_incomplete': unknown,
        'rub_per_completed': round(rubles / completed, 6)
        if completed and not unknown
        else None,
        'credits_per_completed': round(credits / completed, 8) if completed else None,
    }
