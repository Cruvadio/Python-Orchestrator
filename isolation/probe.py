import argparse
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from orchestrator import run_environment, run_process
from orchestrator_isolation import DockerIsolation


PROBE = '''
import errno
from pathlib import Path
import socket

assert Path('visible.txt').read_text() == 'visible'
assert not Path('/work/host-only.txt').exists()
assert not Path('/run/docker.sock').exists()
assert not Path('/relay/proxyapi.sock').exists()
status = Path('/proc/self/status').read_text()
capabilities = status.split('CapEff:')[1].split()
assert int(capabilities[0], 16) == 0

try:
    Path('cannot-write').touch()
except OSError as error:
    assert error.errno in (errno.EROFS, errno.EACCES)
else:
    raise AssertionError('Repository mount is writable')

try:
    socket.create_connection(('192.0.2.1', 443), 0.3)
except OSError as error:
    assert error.errno == errno.ENETUNREACH
else:
    raise AssertionError('Unexpected external connectivity')

print('Read-only repository; no sibling host files, Docker socket, relay, '
      'capabilities or direct network.')
'''

WORKER_PROBE = '''
import errno
from http.client import HTTPConnection
import os
from pathlib import Path
import socket

assert {path.name for path in Path('.').iterdir()} == {'.git', 'visible.txt'}
assert Path('visible.txt').read_text() == 'visible'
assert 'probe-secret' not in repr(dict(os.environ))
assert not Path('/run/docker.sock').exists()
try:
    socket.create_connection(('192.0.2.1', 443), 0.3)
except OSError as error:
    assert error.errno == errno.ENETUNREACH
else:
    raise AssertionError('Unexpected external connectivity')

for method, path, body, expected in (
    ('GET', '/v1/models', None, 501),
    ('POST', '/v1/other', '{}', 404),
    ('POST', '/v1/chat/completions', '{"model":"other"}', 403),
    ('POST', '/v1/chat/completions', '{"model":"probe-model"}', 402),
):
    with_connection = HTTPConnection('127.0.0.1', 8765, timeout=5)
    with_connection.request(method, path, body)
    assert with_connection.getresponse().status == expected
    with_connection.close()
Path('visible.txt').write_text('edited')
Path('extra.txt').write_text('discarded')
print('Worker can edit only projected output; relay rejects other routes '
      'and models; no direct network or API key.')
'''


def run_worker_probe(script, command, *args, **kwargs):
    worker = command.index('worker') + 1
    command[worker:] = ['python', '-c', script]
    return run_process(command, *args, **kwargs)


def check_worker(sandbox, root, selected):
    sandbox.remaining = 0
    (selected / 'unselected.txt').write_text('private', encoding='utf-8')
    sandbox.run_process = partial(run_worker_probe, WORKER_PROBE)
    log = root / 'worker.log'
    state, code = sandbox.run_worker(
        selected, ['visible.txt'], 'probe', 'proxyapi/probe-model',
        'probe-secret', {}, root, log, root / 'worker.stderr', 30,
        run_environment(), lambda: False,
    )
    print(log.read_text('utf-8'), end='')
    if state != 'passed':
        raise RuntimeError(f'Worker probe: {state}, exit {code}')
    assert (selected / 'visible.txt').read_text('utf-8') == 'edited'
    assert (selected / 'unselected.txt').read_text('utf-8') == 'private'
    assert not (selected / 'extra.txt').exists()
    usage = (root / 'worker-proxyapi.jsonl').read_text('utf-8')
    assert 'BUDGET_STOP' in usage and 'REQUEST_STARTED' not in usage
    print('Zero budget blocked an otherwise allowed request.')


def check_cancellation(sandbox, root, selected):
    log = root / 'cancel.log'
    script = (
        "from pathlib import Path; from time import sleep; "
        "Path('visible.txt').write_text('partial'); "
        "print('saved partial edit', flush=True); sleep(60)"
    )
    sandbox.run_process = partial(run_worker_probe, script)

    def cancelled():
        return log.is_file() and log.stat().st_size > 0

    state, _ = sandbox.run_worker(
        selected, ['visible.txt'], 'probe', 'proxyapi/probe-model',
        'probe-secret', {}, root, log, root / 'cancel.stderr', 15,
        run_environment(), cancelled,
    )
    assert state == 'cancelled'
    assert log.read_text('utf-8').strip() == 'saved partial edit'
    assert (selected / 'visible.txt').read_text('utf-8') == 'partial'
    print('Cancellation stopped the worker and preserved its log and edit.')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        '--image', default='python-orchestrator-isolation:local',
    )
    args = parser.parse_args()
    sandbox = DockerIsolation({'backend': 'docker', 'image': args.image},
                              run_process)
    sandbox.verify_image()
    with TemporaryDirectory(prefix='docker-os-probe-', dir=Path.cwd()) as temp:
        root = Path(temp).resolve()
        selected = root / 'selected'
        selected.mkdir()
        (selected / 'visible.txt').write_text('visible', encoding='utf-8')
        (root / 'host-only.txt').write_text('unmounted', encoding='utf-8')
        log = root / 'check.log'
        state, code = sandbox.run_check(
            ['python', '-c', PROBE], selected, log, 30,
            run_environment(), None,
        )
        print(log.read_text('utf-8'), end='')
        if state != 'passed':
            raise RuntimeError(f'Isolation probe: {state}, exit {code}')
        check_worker(sandbox, root, selected)
        check_cancellation(sandbox, root, selected)


if __name__ == '__main__':
    main()
