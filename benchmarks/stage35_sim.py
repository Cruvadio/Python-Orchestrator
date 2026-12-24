"""Train and check in separate disposable orders suites, with no model calls."""

import argparse
import asyncio
import json
from pathlib import Path
from unittest.mock import patch

from benchmarks import stage34_sim as fixture
from benchmarks.stage35 import run, save
from orchestrator import read_object


# New starting bugs: truncation, duplicate retention, and ignored totals.
HOLDOUT = {
    'amounts.py': 'def cents(value):\n    return int(float(value) * 100)\n',
    'duplicates.py': 'def latest(rows):\n    return list(rows)\n',
    'report.py': 'def summarize(rows):\n    return dict.fromkeys(rows, 0)\n',
}


def configure(root, baseline, size=10):
    settings = read_object(baseline / f'orders-{size}-1' / 'config.json')
    entry = settings['repositories']['orders']
    entry['forecast'] = dict(model=fixture.MODEL, reasoning='medium',
                             revision='orders-v1')
    task = dict(
        repo='orders', files=entry['worker_files'][:3], checks=['orders'],
        routing=dict(task_type='small_fix', risk='low', complexity='small',
                     has_tests=True, requires_investigation=False,
                     batch_size=size, flash_only=True),
    )
    save(root / 'config.json', settings)
    save(root / 'task.json', task)
    return task


async def simulate(root):
    root.mkdir(parents=True, exist_ok=False)
    train = root / 'train'
    check = root / 'check'
    config = root / 'config.json'
    await fixture.simulate(train)
    task = configure(root, train)
    before = run(config, task, train=train)
    original = fixture.trace

    def trace(path, steps, **kwargs):
        # The pilot is unchanged. Inject a reread in each held-out series.
        if path == check and any(k == 'submit' for k, _ in steps):
            index = kwargs['start'] // 300
            if index:
                steps = list(steps)
                steps.insert(-1, ('reload', fixture.usage(1000 * index)))
                if index == 3:
                    steps.insert(-1, ('fallback', fixture.usage(100000)))
        refs, log = original(path, steps, **kwargs)
        for ref in refs:
            if ref['phase'] == 'fallback':
                ref['fallback_reason'] = 'review_rejected'
        return refs, log

    with patch.object(fixture, 'FILES', HOLDOUT), patch.object(fixture, 'trace', trace):
        await fixture.simulate(check)
    actual = run(config, task, check=check, forecast_id=before['forecast_id'])
    after = run(config, task)
    report = dict(before=before, check=actual, after=after)
    save(root / 'report.json', report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    report = asyncio.run(simulate(parser.parse_args().directory.resolve()))
    before = report['before']
    print(json.dumps(dict(direct=before['direct']['credits'],
                          delegate=before['delegate']['credits'],
                          recommendation=before['recommendation'],
                          validation=report['check']['summary'],
                          after=report['after']['reason'],
                          auto_select=report['after']['auto_select']), indent=2))


if __name__ == '__main__':
    main()
