"""Replay a saved stage 29 receipt locally. Never start a model or a job."""

import argparse
from collections import Counter
import json
from pathlib import Path

from benchmarks.stage28 import session_file, tokens
from benchmarks.summarize import codex_credits
from orchestrator import read_object
from orchestrator_summary import payload_size, response


def measured_inputs(thread, ids):
    """Explicit response IDs, first immediately after the receipt."""
    if not ids and not thread:
        return None
    if not ids or not thread or len(ids) != len(set(ids)):
        raise ValueError('Specify one thread and distinct response IDs')
    selected = set(ids)
    found = {}
    with session_file(thread).open('rb') as stream:
        for line in stream:
            if b'token_usage_record' not in line:
                continue
            row = json.loads(line)
            if row.get('type') != 'token_usage_record':
                continue
            data = row['payload']
            key = data.get('response_id')
            if key not in selected or data.get('thread_id') != thread:
                continue
            usage = tokens(data['usage'])
            if found.setdefault(key, usage) != usage:
                raise ValueError('Conflicting counters for one response')
    if list(found) != list(ids):
        raise ValueError('Missing or unordered response IDs')
    total = Counter()
    for usage in found.values():
        total.update(usage)
    first = found[ids[0]]
    return dict(next_input_tokens=first['input_tokens'],
                next_cached_tokens=first['cached_input_tokens'],
                responses=len(ids), tokens=dict(total),
                chat_credits=codex_credits(total))


def compare(state, *, compact_thread=None, compact_ids=(),
            full_thread=None, full_ids=()):
    if set(compact_ids) & set(full_ids):
        raise ValueError('Control and experiment overlap')
    short = response(state)
    full_size = payload_size(state)
    short_size = payload_size(short)
    report = dict(
        compact_bytes=short_size, full_bytes=full_size,
        reduction_pct=round(100 * (1 - short_size / full_size), 2),
        over_limit=short['over_limit'],
        compact=measured_inputs(compact_thread, compact_ids),
        full=measured_inputs(full_thread, full_ids),
    )
    # The same immutable receipt has one set of worker/review charges.
    report['execution'] = short['costs']
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('receipt', type=Path)
    for side in ('compact', 'full'):
        parser.add_argument(f'--{side}-thread')
        parser.add_argument(f'--{side}-response', dest=f'{side}_ids',
                            action='append', default=[])
    options = vars(parser.parse_args())
    state = read_object(options.pop('receipt'))
    print(json.dumps(compare(state, **options), indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
