"""Transport across a Unix socket to one pinned model and endpoint."""

import argparse
from decimal import Decimal
from http.client import HTTPConnection, HTTPSConnection
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socket
from socketserver import ThreadingMixIn, UnixStreamServer
import subprocess
import sys
from threading import Lock, Thread


SOCKET = '/relay/proxyapi.sock'
ENDPOINT = '/v1/chat/completions'
HOST = 'api.proxyapi.ru'
MAX_REQUEST = 256 * 1024
MAX_CALLS = 16
MAX_OUTPUT = 8192


class Broker(ThreadingMixIn, UnixStreamServer):
    daemon_threads = True


class Request(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        if self.path != ENDPOINT:
            self.send_error(404)
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= MAX_REQUEST:
                self.send_error(413)
                return
            data = json.loads(self.rfile.read(length))
            if (
                not isinstance(data, dict)
                or data.get('model') != self.server.model
            ):
                self.send_error(403)
                return
        except (ValueError, UnicodeError):
            self.send_error(400)
            return
        with self.server.quota:
            if self.server.remaining is not None:
                if self.server.remaining <= 0:
                    print('BUDGET_STOP', flush=True)
                    self.send_error(402, 'Automation budget reached')
                    return
            self.authorized = False
            try:
                self.forward_request(data)
            finally:
                if self.authorized:
                    print('FLASH_DONE', flush=True)

    def forward_request(self, data):
        if self.server.calls >= MAX_CALLS:
            self.send_error(429, 'Isolated attempt request limit exceeded')
            return
        self.server.calls += 1
        completion_limit = data.pop('max_completion_tokens', MAX_OUTPUT)
        requested = data.get('max_tokens', completion_limit)
        if type(requested) is not int or requested <= 0:
            self.send_error(400)
            return
        data['max_tokens'] = min(requested, MAX_OUTPUT)
        if data.get('stream'):
            data['stream_options'] = {'include_usage': True}
        if getattr(self.server, 'dynamic', False) is True:
            if (data.get('n', 1) != 1
                    or any(key in data for key in ('reasoning', 'thinking', 'max_output_tokens'))):
                self.send_error(400)
                return
            data['reasoning_effort'] = self.server.effort
            data['max_tokens'] = min(data['max_tokens'], self.server.output_limit)
            # Only numbers cross the private broker channel. The worker cannot
            # access the approval pipe, configuration or provider key.
            print('FLASH_QUOTE', len(json.dumps(data).encode()) + 1024,
                  data['max_tokens'], flush=True)
            if sys.stdin.readline().strip() != 'ALLOW':
                self.send_error(402, 'Automation budget reached')
                return
            self.authorized = True
            self.observed_reasoning = False
        local = getattr(self.server, 'ollama', False)
        if local:
            connection = HTTPConnection('host.docker.internal', 11434,
                                        timeout=180)
            headers = {'Content-Type': 'application/json'}
        else:
            connection = HTTPSConnection(HOST, timeout=180)
            headers = {
                'Authorization': f'Bearer {self.server.key}',
                'Content-Type': 'application/json',
                'X-Log-Orchestrator-Run': self.server.run_id,
            }
        if self.server.remaining is not None:
            print('REQUEST_STARTED', flush=True)
            self.previous_balance = self.server.remaining
            self.server.remaining = Decimal(0)
        try:
            connection.request('POST', ENDPOINT, json.dumps(data), headers)
            response = connection.getresponse()
        except (OSError, ValueError):
            connection.close()
            self.send_error(502, 'Model connection failed')
            return
        try:
            self.send_response(response.status)
            self.send_header('Content-Type', response.getheader(
                'Content-Type', 'application/json',
            ))
            self.end_headers()
            for line in response:
                self.record_usage(line)
                self.wfile.write(line)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            connection.close()

    def record_usage(self, line):
        if line.startswith(b'data:'):
            line = line[5:].strip()
        try:
            data = json.loads(line)
        except (ValueError, UnicodeError):
            return
        usage = data.get('usage') if isinstance(data, dict) else None
        if getattr(self, 'authorized', False) is True and isinstance(data, dict):
            choices = data.get('choices')
            for choice in choices if isinstance(choices, list) else ():
                if isinstance(choice, dict):
                    for part in ('message', 'delta'):
                        message = choice.get(part)
                        if isinstance(message, dict) and (
                            message.get('reasoning_content') or message.get('reasoning')
                        ):
                            self.observed_reasoning = True
        if isinstance(usage, dict):
            if self.server.remaining is not None:
                cost = usage.get('cost_rub')
                if cost is not None:
                    charge = Decimal(str(cost))
                    if charge.is_finite() and charge >= 0:
                        self.server.remaining = self.previous_balance - charge
            # Keep numbers and token breakdowns. Never record prompts or keys.
            receipt = {'model': self.server.model, 'usage': usage}
            if getattr(self, 'authorized', False) is True:
                receipt['observed_reasoning'] = self.observed_reasoning
            print(json.dumps(receipt), flush=True)


def forward(incoming):
    with incoming, socket.socket(socket.AF_UNIX) as upstream:
        upstream.connect(SOCKET)

        def copy(source, target):
            try:
                while data := source.recv(65536):
                    target.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    target.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        outgoing = Thread(target=copy, args=(incoming, upstream), daemon=True)
        outgoing.start()
        copy(upstream, incoming)


def worker(args):
    home = Path(os.environ['HOME'])
    home.mkdir(parents=True, exist_ok=True)
    if not Path('/workspace/.git').exists():
        subprocess.run(['git', 'init', '-q', '/workspace'], check=True)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 8765))
        listener.listen()

        def listen():
            while True:
                try:
                    incoming, _ = listener.accept()
                except OSError:
                    return
                Thread(target=forward, args=(incoming,), daemon=True).start()

        Thread(target=listen, daemon=True).start()
        return subprocess.call(args, cwd='/workspace')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('role', choices=('broker', 'worker'))
    parser.add_argument('arguments', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.role == 'worker':
        return worker(args.arguments)
    model, run_id, *budget = args.arguments
    with Broker(SOCKET, Request) as server:
        os.chmod(SOCKET, 0o666)
        server.model = model
        server.run_id = run_id
        server.calls = 0
        server.ollama = budget == ['ollama']
        server.dynamic = budget[:1] == ['per_request']
        if server.dynamic:
            _, server.effort, limit = budget
            server.output_limit = int(limit)
        server.remaining = (Decimal(budget[0])
                            if budget and not server.ollama and not server.dynamic else None)
        server.quota = Lock()
        server.key = '' if server.ollama else sys.stdin.readline().strip()
        if not server.ollama and not server.key:
            raise SystemExit('ProxyAPI key missing')
        print('READY', flush=True)
        server.serve_forever()


if __name__ == '__main__':
    sys.exit(main())
