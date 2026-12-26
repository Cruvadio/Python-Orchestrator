"""Rehearse per-request accounting without provider credentials or a real CLI review."""

import asyncio
import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from threading import Timer
from time import time
from uuid import uuid4

from benchmarks import stage43
from orchestrator_flash_budget import Budget, digest, monitor, read_ledger
from orchestrator_isolation import DockerIsolation
from orchestrator_mcp import write_json


def profile():
    now = time()
    return {
        'experiment': 'stage44-local',
        'model': stage43.flash.FLASH,
        'tariff': 'simulation-v1',
        'input_per_million': 26,
        'output_per_million': 100,
        'surcharge_rub': 0,
        'max_input': 8192,
        'max_output': 8192,
        'graph_rub': 10,
        'experiment_rub': 30,
        'key_rub': 30,
        'balance_rub': 30,
        'balance_at': now,
        'valid_until': now + 1800,
        'graph_calls': 15,
        'series_calls': 45,
        'repairs': 3,
        'minimal_after_progress': False,
    }


async def run(root, version):
    if version not in ('v3', 'v4'):
        raise ValueError('Expected v3 or v4')
    state = await stage43.run(root, version, flash_budget=profile())
    rows = read_ledger(root / 'config.json')
    costs = state['costs']
    if (
        len(rows) != costs['worker_attempts']
        or costs['flash_calls'] != len(rows)
        or Decimal(costs['flash_reserved_rub']) != 0
        or Decimal(str(costs['proxy_rub'])) != sum(Decimal(r['rub']) for r in rows.values())
        or any(
            r['state'] != 'settled'
            or r['reserved']
            or r['effort'] != 'none'
            or [e['state'] for e in r['events']] != ['reserved', 'sent', 'settled']
            for r in rows.values()
        )
        or any(e.get('event') == 'reserved' and Decimal(e['rub']) for e in state['events'])
    ):
        raise ValueError('Unreconciled Flash ledger')
    print(
        json.dumps(
            {
                'source': 'simulation',
                'flash_calls': costs['flash_calls'],
                'reserved_rub': costs['flash_reserved_rub'],
                'series': version,
                'largest_request_rub': str(
                    max(Decimal(r['events'][0]['rub']) for r in rows.values())
                ),
            }
        )
    )


PROBE = r"""
import json, socket, sys, threading
from http.client import HTTPConnection
sys.path.insert(0, '/tmp')
import relay

class Fixture:
    status=200
    calls=0
    def __init__(self,*args,**kwargs): pass
    def request(self,method,endpoint,data,headers):
        body=json.loads(data)
        assert body['max_tokens']==512 and body['reasoning_effort']=='none'
        Fixture.calls+=1
    def getresponse(self): return self
    def getheader(self,*args): return 'text/event-stream'
    def close(self): pass
    def __iter__(self):
        yield b'data: {"usage":{"cost_rub":0.01}}\n'
        yield b'data: [DONE]\n'

def exercise(server):
    threading.Thread(target=serve,args=(server,),daemon=True).start()
    try:
        for expected in [200,200,402]:
            conn=HTTPConnection('local',timeout=10)
            conn.sock=socket.socket(socket.AF_UNIX)
            conn.sock.settimeout(10)
            conn.sock.connect(relay.SOCKET)
            conn.request('POST',relay.ENDPOINT,json.dumps({'model':server.model,
                         'stream':True,'max_tokens':8192,'reasoning_effort':'high'}))
            response=conn.getresponse()
            assert response.status==expected,response.status
            response.read()
            conn.close()
        assert Fixture.calls==2
    finally:
        server.shutdown()

relay.HTTPSConnection=Fixture
relay.SOCKET='/tmp/probe.sock'
serve=relay.Broker.serve_forever
relay.Broker.serve_forever=exercise
relay.main()
"""


def probe(folder):
    """Run the real broker and Unix socket with a fake upstream and no network."""
    folder.mkdir(parents=True)
    config = folder / 'config.json'
    policy = dict(profile(), max_output=512, graph_calls=2)
    settings = {'repositories': {'sample': {'isolation': {'flash_budget': policy}}}}
    write_json(config, settings)
    plan = {
        'id': 'demo',
        'repo': 'sample',
        'limits': {'budget_rub': 30},
        'flash_budget': policy,
        'config_hash': digest(settings),
        'attempts_per_worker': 3,
    }
    task = {
        'repo': 'sample',
        'model': policy['model'],
        'series_id': 'demo',
        'graph_id': 'graph',
        'node_id': 'node',
        'phase': 'implementation',
    }
    gate = Budget(config, plan, task, 'fixture', time() + 60, lambda: False)
    gate.start_attempt(1)
    name = 'budget44-' + uuid4().hex
    script = Path(__file__).resolve().parents[1] / 'isolation' / 'relay.py'
    command = [
        *DockerIsolation.container(name, 'none'),
        '--pull',
        'never',
        '--user',
        '0:0',
        '-i',
        '--mount',
        DockerIsolation.bind(script, '/tmp/relay.py', readonly=True),
        stage43.bench.IMAGE,
        'python',
        '-B',
        '-c',
        PROBE,
        'broker',
        policy['model'].split('/', 1)[1],
        'simulation',
        'per_request',
        gate.effort,
        str(gate.policy.max_output),
    ]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as broker:
        timer = Timer(45, broker.kill)
        timer.start()
        try:
            broker.stdin.write(b'fixture\n')
            broker.stdin.flush()
            monitor(broker, folder / 'usage.jsonl', gate)
            if (
                broker.wait() != 0
                or gate.calls != 2
                or gate.spent != Decimal('0.02')
                or gate.stop != 'Flash call limit'
                or gate.unknown
            ):
                raise ValueError('Broker accounting failed')
        finally:
            timer.cancel()
    print(
        json.dumps(
            {'source': 'simulation', 'calls': gate.calls, 'denied': 1, 'rub': str(gate.spent)}
        )
    )


if __name__ == '__main__':
    folder = Path('.orchestrator').resolve() / ('budget44-' + uuid4().hex[:8])
    print(folder, flush=True)
    if sys.argv[1:] == ['relay']:
        probe(folder)
    else:
        asyncio.run(run(folder, sys.argv[1]))
