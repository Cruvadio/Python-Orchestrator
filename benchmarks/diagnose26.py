"""Five explicit, one-shot synthetic CLI probes. Never launched by a graph."""

import json

from benchmarks.stage14 import GOAL, MODEL, ROOT
from benchmarks.summarize import codex_credits
from orchestrator_graph_review import render
from orchestrator_sessions import codex, save


def probes():
    requirements = [GOAL, 'Only the singleton True cancels. Other values stay active.']
    schema = {'report': 'string'}
    brief = 'Return OK.'
    yield 'bare', brief, None, 'medium'
    yield 'schema', brief, schema, 'medium'
    yield 'contract', brief + '\n' + json.dumps(requirements), schema, 'medium'
    for label, series, effort in [
        ('valid', 'batch25/sessions24/1', 'medium'),
        ('defect', 'learning17/2', 'low'),
    ]:
        diff = (ROOT / series / 'changes.patch').read_bytes().decode()
        marker = 'diff --git a/report.py b/report.py'
        if diff.count(marker) != 1:
            raise ValueError('Missing report patch')
        prompt, shape = render({'report': {
            'requirements': requirements,
            'diff': diff[diff.index(marker):],
            'findings': [],
        }})
        yield label, prompt, shape, effort


def main():
    directory = ROOT / 'diagnostics26'
    directory.mkdir(exist_ok=True)
    for label, prompt, schema, effort in probes():
        path = directory / label
        if (path / 'metrics.json').exists():
            continue
        path.mkdir()
        answer, usage, seconds = codex(
            path, label, prompt, schema, MODEL, reviewer='graph', effort=effort
        )
        row = {
            'answer': answer, 'usage': usage, 'seconds': seconds,
            'credits': codex_credits(usage), 'effort': effort,
            'prompt_bytes': len(prompt.encode()),
        }
        save(path / 'metrics.json', row)
        print(label, row, flush=True)


if __name__ == '__main__':
    main()
