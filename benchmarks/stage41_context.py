"""Measure serialized first requests against a loopback-only fake Responses endpoint."""

import json
import os
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread, Timer
from unittest.mock import patch

from benchmarks import stage41_live as live

V2_PROMPT = (
    'Select run_series for the approved synthetic order import plan: '
    '3 isolated packages, 9 Flash requests maximum, tests and at most '
    '1 joint review. No retry, repair or deployment. Otherwise stop.'
)


class Sink(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_error(404)

    def do_POST(self):
        if self.path != '/v1/responses' or self.headers.get('Authorization'):
            self.send_error(403)
            return
        size = int(self.headers['Content-Length'])
        if not 0 < size <= 1_000_000 or self.headers.get('Content-Encoding'):
            self.send_error(400)
            return
        data = json.loads(self.rfile.read(size))
        if data['model'] == live.MODEL and not data.get('tools'):
            self.server.sizes.append(size)
        # End the request here. No model, generated text, usage or dispatch.
        self.send_error(400)


def measure(root, port, sizes, previous):
    home = root / ('old' if previous else 'new')
    home.mkdir()
    (home / 'config.toml').write_text(
        'model_provider="fixture"\ncheck_for_update_on_startup=false\n'
        '[model_providers.fixture]\nname="fixture"\n'
        f'base_url="http://127.0.0.1:{port}/v1"\nwire_api="responses"\n'
        'requires_openai_auth=false\nrequest_max_retries=0\nstream_max_retries=0\n'
        '[analytics]\nenabled=false\n',
        encoding='utf8',
    )
    env = {
        k: os.environ[k]
        for k in ('SystemRoot', 'PATH', 'TEMP', 'TMP', 'COMSPEC', 'PATHEXT')
        if k in os.environ
    }
    for key in ('CODEX_HOME', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA'):
        env[key] = str(home)
    env.update(
        HTTP_PROXY='http://127.0.0.1:1', HTTPS_PROXY='http://127.0.0.1:1', NO_PROXY='127.0.0.1'
    )
    options = dict(live.thread_options(root), modelProvider='fixture')
    prompt = live.turn_input(False)
    command = live.server_command()
    if previous:
        command = [
            'codex',
            'app-server',
            '--listen',
            'stdio://',
            '--disable',
            'plugins',
            '--disable',
            'apps',
        ]
        options.pop('environments')
        options['config'].pop('web_search')
        options['baseInstructions'] = (
            'Synthetic orders benchmark. Answer only in the requested JSON schema.'
        )
        prompt['input'][0]['text'] = V2_PROMPT
    command[0] = shutil.which('codex')
    before = len(sizes)
    record = {'route': 'experiment', 'events': []}
    with (
        patch.object(live, 'thread_options', return_value=options),
        patch.object(live, 'turn_input', return_value=prompt),
        subprocess.Popen(
            command,
            cwd=root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as process,
    ):
        timer = Timer(25, process.kill)
        timer.start()
        try:
            live.run_turn(process, record, home / 'mock.json', root)
        except ValueError as exc:
            if str(exc) != 'Unknown chat usage':
                raise
        finally:
            timer.cancel()
            process.terminate()
    if len(sizes) != before + 1 or record['events'] or 'answer' in record:
        raise ValueError('Expected exactly one rejected local request without usage')
    return sizes[-1]


def compare():
    with TemporaryDirectory() as temp, HTTPServer(('127.0.0.1', 0), Sink) as server:
        server.sizes = []
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            old, new = (
                measure(Path(temp), server.server_port, server.sizes, previous)
                for previous in (True, False)
            )
        finally:
            server.shutdown()
            thread.join()
    return {
        'source': 'loopback',
        'v2_bytes': old,
        'v3_bytes': new,
        'saved_bytes': old - new,
        'tokens': None,
        'credits': None,
    }


if __name__ == '__main__':
    print(json.dumps(compare()))
