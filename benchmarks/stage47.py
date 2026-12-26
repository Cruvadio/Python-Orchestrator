"""Reconstruct the archived v4 CLI packet and measure local, unbilled HTTP request sizes."""

import json
import os
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from benchmarks.stage43 import archive
from orchestrator import read_object
from orchestrator_graph_review import packets_for, render
from orchestrator_inspection import INSTRUCTION
from orchestrator_quality import introduced


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def compare(packets):
    """Deduplicate identical requirements, preserving each reference in order."""
    full, shape = render(packets)
    table = []
    compact = {}
    for key, p in packets.items():
        indexes = []
        for requirement in p['requirements']:
            if requirement not in table:
                table.append(requirement)
            indexes.append(table.index(requirement))
        compact[key] = [indexes, p['diff'], p['findings']]
    instructions = (
        INSTRUCTION + ' Each row is [indexes into requirements, complete diff, findings].\n'
    )
    data = encode({'requirements': table, 'rows': compact})
    decoded = json.loads(data)
    for k, (indexes, code, findings) in decoded['rows'].items():
        if (
            encode([decoded['requirements'][i] for i in indexes])
            != encode(packets[k]['requirements'])
            or code != packets[k]['diff']
            or encode(findings) != encode(packets[k]['findings'])
        ):
            raise ValueError('Lost evidence')
    return full, instructions + data, shape


def archived(root):
    d = next((root / 'jobs-graphs').glob('*/review.json')).parent
    graph = read_object(d / 'graph.json')
    entry = read_object(root / 'config.json')['repositories']['orders']
    rows = []
    for n in graph['groups']:
        path = Path(n['report_path'])
        if not path.resolve().is_relative_to(root / 'runs'):
            raise ValueError('Outside archive')
        rows.append((n, read_object(path), path.parent))
    packets = {'g0_' + k: v for k, v in packets_for(rows, entry, {}, graph).items()}
    review = read_object(d / 'review.json')
    full, compact, shape = compare(packets)
    if (
        len(full.encode()) != review['prompt_bytes']
        or review['patch_sha256']
        != read_object(Path(__file__).with_name('stage41-pilot-v4.json'))['experiment']['results'][
            'order02'
        ]['patch_sha256']
    ):
        raise ValueError('Archived review changed')
    schema = next((root / 'jobs-series').rglob('turn-1-schema.json')).read_bytes()
    if set(json.loads(schema)['required']) != shape.keys():
        raise ValueError('Incomplete schema')
    categories = {}
    for field in ('diff', 'requirements', 'findings'):
        categories[field] = sum(len(encode(p[field]).encode()) for p in packets.values())
    categories['instructions'] = len(full.split('\n', 1)[0].encode()) + 1
    categories['structure'] = len(full.encode()) - sum(categories.values())
    categories['schema'] = len(schema)
    return (
        full,
        compact,
        schema,
        {
            'prompt': len(full.encode()),
            'compact': len(compact.encode()),
            'bytes': categories,
            'recorded_tokens': review['review']['usage']['input_tokens'],
            'tokens_by_component': None,
        },
    )


class Sink(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        if (
            self.path != '/v1/responses'
            or self.headers.get('Authorization')
            or self.headers.get('Content-Encoding')
        ):
            self.send_error(403)
            return
        body = self.rfile.read(int(self.headers['Content-Length']))
        data = json.loads(body)
        by_role = {}
        for item in data.get('input', []):
            role = item.get('role', 'other')
            by_role[role] = by_role.get(role, 0) + len(encode(item).encode())
        self.server.samples.append(
            {
                'body': len(body),
                'by_role': by_role,
                'schema': len(encode(data.get('text')).encode()),
            }
        )
        self.send_error(400)


def wire(prompt, schema):
    with TemporaryDirectory() as tmp, HTTPServer(('127.0.0.1', 0), Sink) as server:
        server.samples = []
        home = Path(tmp)
        shape = home / 'schema.json'
        shape.write_bytes(schema)
        env = {
            k: os.environ[k]
            for k in ('SystemRoot', 'PATH', 'COMSPEC', 'PATHEXT')
            if k in os.environ
        }
        for key in ('CODEX_HOME', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP'):
            env[key] = tmp
        env.update(
            HTTP_PROXY='http://127.0.0.1:1', HTTPS_PROXY='http://127.0.0.1:1', NO_PROXY='127.0.0.1'
        )
        args = [
            shutil.which('codex'),
            'exec',
            '--ignore-user-config',
            '--skip-git-repo-check',
            '--sandbox',
            'read-only',
            '--model',
            'gpt-6.2-sol',
            '--json',
            '--ephemeral',
            '--disable',
            'shell_tool',
            '--disable',
            'unified_exec',
            '--disable',
            'plugins',
            '--disable',
            'apps',
            '--enable',
            'skip_host_skill_discovery',
            '--output-schema',
            str(shape),
        ]
        for opt in [
            'model_provider="fixture"',
            'check_for_update_on_startup=false',
            'analytics.enabled=false',
            'model_reasoning_effort="medium"',
            'model_providers.fixture.name="fixture"',
            f'model_providers.fixture.base_url="http://127.0.0.1:{server.server_port}/v1"',
            'model_providers.fixture.wire_api="responses"',
            'model_providers.fixture.requires_openai_auth=false',
            'model_providers.fixture.request_max_retries=0',
            'model_providers.fixture.stream_max_retries=0',
        ]:
            args.extend(['-c', opt])
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = subprocess.run(
                [*args, '-'],
                input=prompt.encode(),
                cwd=tmp,
                env=env,
                capture_output=True,
                timeout=35,
                check=False,
            )
        finally:
            server.shutdown()
            thread.join()
        if len(server.samples) != 1 or not result.returncode:
            raise ValueError(
                'Expected one refused local request: '
                + result.stderr.decode(errors='replace')[-250:]
            )
        return server.samples[0]


def run(root):
    full, compact, schema, report = archived(root)
    cases = {}
    for v in ['v3', 'v4']:
        records = {}
        for path, row in archive(v).items():
            text = ''.join(row['source'])
            records[path] = {
                'requirements': ['Reproduce the observed failure'],
                'diff': text,
                'findings': introduced('', text),
            }
        a, b, _ = compare(records)
        cases[v] = {
            'count': len(records),
            'full': len(a.encode()),
            'compact': len(b.encode()),
            'warnings': sum(len(p['findings']) for p in records.values()),
        }
    report['cases'] = cases
    report['wire'] = {
        name: wire(value, schema)
        for name, value in [('baseline', '.'), ('full', full), ('compact', compact)]
    }
    report['halved'] = report['wire']['compact']['body'] * 2 <= report['wire']['full']['body']
    return report


if __name__ == '__main__':
    print(json.dumps(run(Path('.orchestrator/orders-41-v4/pilot-1').resolve()), indent=2))
