"""Replay old synthetic reviews in Docker and seed a separate benchmark registry."""

import json
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from benchmarks.stage14 import ROOT
from orchestrator import read_object
from orchestrator_cases import digest
from orchestrator_graph_review import registry, verify_counterexamples
from orchestrator_sessions import save

EXACT = {
    'file': 'duplicates.py',
    'function': 'latest',
    'args': [[{'id': 'x', 'rev': 1}]],
    'int_subclass': [0, 0, 'rev'],
    'raises': 'ValueError',
}


def replay():
    results = []
    seeds = {}
    for series, number, expected in [
        ('cases20', 2, 'confirmed'),
        ('repair22', 2, 'refuted'),
        ('repair22', 1, 'confirmed'),
    ]:
        root = ROOT / series
        folder = root / str(number)
        result = read_object(folder / 'focused.json')
        graph = read_object(root / 'jobs-graphs' / result['graph_id'] / 'graph.json')
        assert (
            result['patch_sha256']
            == sha256((folder / 'changes.patch').read_bytes()).hexdigest()
        )
        if number == 1:
            result['review']['answer'] = {'group-2': json.dumps(EXACT)}
        with TemporaryDirectory() as tmp:
            config = Path(tmp).resolve() / 'config.json'
            settings = read_object(root / 'config.json')
            save(config, settings)
            policy = dict(
                settings['repositories']['orders'], graph_verified_cases=[digest(EXACT)]
            )
            verify_counterexamples(config, graph, config.parent, policy, result)
            evidence = result['counterexamples']
            print(series, number, evidence, flush=True)
            if [r['status'] for r in evidence.values()] != [expected]:
                raise ValueError('Unexpected verification result')
            path = registry(config, graph)
            if path.exists():
                seeds.update(read_object(path))
            results.append({'series': series, 'number': number, 'evidence': evidence})
    if len(seeds) != 2:
        raise ValueError('Missing confirmed regression')
    save(ROOT / 'stage23-replay.json', {'results': results, 'seeds': seeds})


if __name__ == '__main__':
    replay()
