import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory, gettempdir
from time import monotonic, sleep
from uuid import uuid4


class DockerIsolation:
    def __init__(self, settings, runner):
        if settings.get('backend') != 'docker':
            raise ValueError('The isolation backend must be docker')
        self.image = settings.get(
            'image', 'python-orchestrator-isolation:local',
        )
        self.run_process = runner
        self.orders_benchmark = settings.get('orders_single_completion') is True
        self.retry_context = None
        self.flash_budget = None

    def docker(self, *args, check=True):
        result = subprocess.run(
            ['docker', *args], capture_output=True, timeout=30, check=False,
            stdin=subprocess.DEVNULL,
        )
        if check and result.returncode:
            detail = result.stderr.decode('utf-8', errors='replace').strip()
            raise ValueError(f'Docker {args[0]} failed: {detail}')
        return result.stdout

    def verify_image(self):
        raw = self.docker(
            'image', 'inspect', '--format', '{{.Id}}', self.image,
        )
        self.image = raw.decode('ascii').strip()

    @staticmethod
    def bind(path, target, *, readonly=False):
        value = str(path.resolve())
        if ',' in value:
            raise ValueError('Docker bind paths cannot contain comma')
        suffix = ',readonly' if readonly else ''
        return f'type=bind,source={value},target={target}{suffix}'

    @staticmethod
    def container(name, network):
        return [
            'docker', 'run', '--rm', '--name', name, '--network', network,
            '--read-only', '--cap-drop', 'ALL', '--security-opt',
            'no-new-privileges', '--pids-limit', '128', '--memory', '2g',
            '--tmpfs', '/tmp:rw,nosuid,nodev,size=512m',
        ]

    def run_check(self, command, worktree, log, limit, env, cancelled):
        name = f'orchestrator-check-{uuid4().hex}'
        target = f'/work/{worktree.name}'
        args = [
            *self.container(name, 'none'), '--mount',
            self.bind(worktree, target, readonly=True), '--workdir', target,
            self.image, *command,
        ]
        try:
            return self.run_process(args, worktree, log, limit, env,
                                    cancelled=cancelled)
        finally:
            self.docker('rm', '-f', name, check=False)

    def run_worker(self, worktree, files, prompt, model, key, policy, run_dir,
                   events, errors, limit, env, cancelled):
        if self.orders_benchmark:
            from benchmarks.stage41_flash import run
            options = {}
            if self.retry_context is not None:
                options['retry'] = self.retry_context
            if self.flash_budget:
                options['budget'] = self.flash_budget
            return run(worktree, files, model, key, events, limit, cancelled,
                       getattr(self, 'remaining', None), **options)
        args = (worktree, files, prompt, model, key, policy, run_dir,
                events, errors, limit, env, cancelled)
        if not model.startswith('ollama/'):
            return self._run_worker(*args)
        from orchestrator_router import ollama_available
        lock = Path(gettempdir()) / 'python-orchestrator-ollama-11434.lock'
        with lock.open('a+b') as handle:
            while not cancelled():
                try:
                    if os.name == 'nt':
                        import msvcrt
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (PermissionError, BlockingIOError):
                    sleep(0.25)
            if cancelled():
                return 'cancelled', None
            if not ollama_available(model):
                raise ValueError('Local model no longer available')
            return self._run_worker(*args)

    def _run_worker(self, worktree, files, prompt, model, key, policy, run_dir,
                    events, errors, limit, env, cancelled):
        if not files:
            raise ValueError('Docker isolation requires explicit worker files')
        provider, separator, upstream = model.partition('/')
        local = provider == 'ollama'
        if (provider not in ('proxyapi', 'ollama')
                or not separator or not upstream):
            raise ValueError('Docker requires ProxyAPI or Ollama')
        if not local and not key:
            raise ValueError('ProxyAPI API key is missing')
        name = f'orchestrator-worker-{uuid4().hex}'
        broker = name + '-broker'
        volume = name + '-relay'
        self.docker('volume', 'create', volume)
        usage_log = events.with_name(events.stem + f'-{provider}.jsonl')
        broker_log = events.with_name(events.stem + '-broker.stderr.log')
        config = dict(policy, model=model, providers={
            provider: {
                'name': 'Ollama' if local else 'ProxyAPI',
                'package': '@opencode/ai/providers/openai-compatible',
                'settings': {
                    'baseURL': 'http://127.0.0.1:8765/v1',
                    'apiKey': 'local-relay',
                },
                'models': {upstream: {
                    'name': upstream, 'capabilities': {'tools': True},
                    'compatibility': {'reasoningField': 'reasoning_content'},
                }},
            },
        })
        try:
            with TemporaryDirectory(prefix='scope-', dir=run_dir) as temporary:
                scope = Path(temporary).resolve()
                for file in files:
                    source = worktree / file
                    if source.resolve() != source or not source.is_file():
                        raise ValueError(f'Cannot stage scoped file: {file}')
                    target = scope / file
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target)
                mount = f'type=volume,source={volume},target=/relay'
                extra_mount = []
                budget = []
                if local or hasattr(self, 'remaining') or self.flash_budget:
                    script = Path(__file__).parent / 'isolation' / 'relay.py'
                    extra_mount = ['--mount', self.bind(
                        script, '/opt/orchestrator/relay.py', readonly=True,
                    )]
                    if self.flash_budget:
                        budget = ['per_request', self.flash_budget.effort,
                                  str(self.flash_budget.policy.max_output)]
                    else:
                        budget = ['ollama'] if local else [str(self.remaining)]
                args = [
                    *self.container(broker, 'bridge'), '--user', '0:0',
                    '-i', '--mount', mount, *extra_mount, self.image, 'python',
                    '/opt/orchestrator/relay.py', 'broker', upstream,
                    run_dir.name, *budget,
                ]
                with usage_log.open('wb') as stdout:
                    with broker_log.open('wb') as stderr:
                        relay = subprocess.Popen(
                            args, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE if self.flash_budget else stdout,
                            stderr=stderr,
                        )
                watcher = None
                try:
                    if self.flash_budget:
                        from threading import Thread
                        from orchestrator_flash_budget import monitor
                        watcher = Thread(target=monitor,
                                         args=(relay, usage_log, self.flash_budget))
                        watcher.start()
                    if not local:
                        relay.stdin.write(key.encode('utf-8') + b'\n')
                        relay.stdin.flush()
                    deadline = monotonic() + 15
                    while usage_log.stat().st_size == 0:
                        if cancelled():
                            return 'cancelled', None
                        if relay.poll() is not None or monotonic() >= deadline:
                            raise ValueError('Model broker failed to start')
                        sleep(0.1)
                    args = [
                        *self.container(name, 'none'), '--mount',
                        self.bind(scope, '/workspace'), '--mount',
                        mount + ',readonly', '--workdir', '/workspace',
                        '-e', 'OPENCODE_DISABLE_PROJECT_CONFIG=1',
                        '-e', 'OPENCODE_DISABLE_CLAUDE_CODE=1',
                        '-e', 'OPENCODE_DISABLE_MODELS_FETCH=1',
                        '-e', 'OPENCODE_CONFIG_CONTENT=' + json.dumps(config),
                        self.image, 'python', '/opt/orchestrator/relay.py',
                        'worker', 'opencode', 'run', '--standalone',
                        '--format', 'json', '--model', model, '--', prompt,
                    ]
                    return self.run_process(
                        args, worktree, events, limit, env, errors,
                        cancelled=cancelled,
                    )
                finally:
                    self.docker('rm', '-f', name, check=False)
                    self.docker('rm', '-f', broker, check=False)
                    if watcher:
                        watcher.join(timeout=10)
                        if watcher.is_alive():
                            relay.kill()
                            watcher.join()
                        relay.stdout.close()
                    relay.stdin.close()
                    try:
                        relay.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        relay.kill()
                        relay.wait()
                    self.restore_scope(scope, worktree, files)
        finally:
            self.docker('volume', 'rm', volume, check=False)

    @staticmethod
    def restore_scope(scope, worktree, files):
        for file in files:
            candidate = scope / file
            destination = worktree / file
            if (
                candidate.resolve() != candidate
                or destination.resolve() != destination
            ):
                raise ValueError(f'Scoped file was replaced by a link: {file}')
            if candidate.is_file():
                shutil.copyfile(candidate, destination)
            elif not candidate.exists():
                destination.unlink(missing_ok=True)
            else:
                raise ValueError(f'Scoped output is not a file: {file}')
