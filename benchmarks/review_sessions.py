"""Compare session routing offline on the same three stage 23 reviews."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from benchmarks.stage14 import ROOT
from orchestrator import read_object
from orchestrator_graph_review import assess, node_contract, partition
from orchestrator_sessions import Reviewer, graph_session_binding, save


def replay(mode):
    series = ROOT / 'verified23'
    config = series / 'config.json'
    entry = read_object(config)['repositories']['orders']
    turns = []

    def transport(folder, stage, prompt, schema, model, *, session, **kwargs):
        save(
            folder / 'review-thread.json',
            {'id': session or str(uuid4()), 'model': model},
        )
        packets = json.loads(prompt.split('\n', 1)[1])
        if set(packets) != set(schema) or set(schema) != set(original['disputed']):
            raise ValueError('Review scope changed')
        for node, _, patch_folder in disputed:
            if (
                packets[node['id']]['diff']
                != (patch_folder / 'changes.patch').read_bytes().decode()
            ):
                raise ValueError('Patch changed')
        # Only the routing, serialized payloads and archived answers are measured.
        step = int(stage.split('-')[1])
        return (
            original['review']['answer'],
            {'input_tokens': step, 'output_tokens': step},
            0,
        )

    with TemporaryDirectory() as tmp, patch('orchestrator_sessions.codex', transport):
        for number in range(1, 4):
            original = read_object(series / str(number) / 'focused.json')
            graph = read_object(
                series / 'jobs-graphs' / original['graph_id'] / 'graph.json'
            )
            rows = []
            for node in graph['groups']:
                path = Path(node['report_path'])
                rows.append((node, read_object(path), path.parent))
            _, disputed = partition(rows, entry, graph, original['checks'])
            files, guard = graph_session_binding(graph, disputed, mode)
            manager = Reviewer(
                tmp, graph['repo'], entry['path'], graph_scope=files, graph_guard=guard
            )
            contracts = {
                node['id']: node_contract(config, graph, entry, node['files'])[1]
                for node, _, _ in disputed
            }
            result = assess(
                rows,
                entry,
                graph,
                original['checks'],
                original['patch_sha256'],
                manager,
                contracts=contracts,
            )
            turn = result['review']
            turns.append(
                {
                    k: turn[k]
                    for k in (
                        'resumed',
                        'reused_contracts',
                        'prompt_bytes',
                        'full_prompt_bytes',
                        'saved_prompt_bytes',
                    )
                }
            )
    return {
        'sessions': sum(not t['resumed'] for t in turns),
        'bytes': sum(t['prompt_bytes'] for t in turns),
        'turns': turns,
    }


if __name__ == '__main__':
    comparison = {mode: replay(mode) for mode in ('disputed', 'graph')}
    print(comparison)
    save(ROOT / 'session-replay.json', comparison)
