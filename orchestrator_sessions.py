"""Shared Codex CLI transport and repository-bound review sessions."""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryFile
from time import monotonic, time
from uuid import UUID, uuid4

from orchestrator import locked_config, read_object, stop_process, windows_job


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n',
                    encoding='utf-8')


def codex(path, stage, prompt, schema, model, *, session=None, persist=False,
          reviewer=False, effort='medium', cancelled=None):
    """Keep sessions private by default. Resume only this folder's own ID."""
    if effort not in ('low', 'medium', 'high'):
        raise ValueError('Invalid review effort')
    thread = path / 'review-thread.json'
    if session is not None:
        if not persist or read_object(thread) != dict(id=session, model=model):
            raise ValueError('Resume requires the original benchmark session')
        if str(UUID(session)) != session:
            raise ValueError('Invalid session ID')
    shape = path / f'{stage}-schema.json'
    if schema is not None:
        save(shape, {
            'type': 'object', 'properties': {
                key: {'type': value} for key, value in schema.items()
            },
            'required': list(schema), 'additionalProperties': False,
        })
    result = path / f'{stage}-result.json'
    started = monotonic()
    with (path / f'{stage}.jsonl').open('wb') as stdout:
        with (path / f'{stage}.stderr').open('wb') as stderr:
            command = [
                'codex', 'exec', '--ignore-user-config',
                '--skip-git-repo-check', '--sandbox', 'read-only',
                '-c', f'model_reasoning_effort="{effort}"', '--model', model,
                '--json', '--cd', str(path),
            ]
            if reviewer:
                command.extend(['--disable', 'shell_tool',
                                '--disable', 'unified_exec'])
            if reviewer == 'graph':
                command.extend(['--disable', 'plugins', '--disable', 'apps',
                                '--enable', 'skip_host_skill_discovery'])
            if not persist:
                command.append('--ephemeral')
            if session:
                command.append('resume')
            if schema is not None:
                command.extend(['--output-schema', str(shape)])
            command.extend(['--output-last-message', str(result)])
            if session:
                command.append(session)
            if cancelled is None:
                subprocess.run([*command, '-'], input=prompt.encode('utf-8'),
                               stdout=stdout, stderr=stderr,
                               timeout=900, check=True)
            else:
                cancellable_review([*command, '-'], prompt, stdout, stderr,
                                   cancelled)
    if persist:
        started_ids = [e['thread_id'] for e in events(path, stage)
                       if e.get('type') == 'thread.started']
        if len(started_ids) != 1 or session and started_ids != [session]:
            raise ValueError('Unexpected Codex session')
        save(thread, dict(id=started_ids[0], model=model))
    duration = round(monotonic() - started, 2)
    answer = read_object(result) if schema is not None else result.read_text(encoding='utf8')
    return answer, codex_usage(path, stage), duration


def cancellable_review(command, prompt, stdout, stderr, cancelled):
    if cancelled():
        raise InterruptedError('Review cancelled before launch')
    with TemporaryFile() as source:
        source.write(prompt.encode('utf-8'))
        source.seek(0)
        process = subprocess.Popen(
            command, stdin=source, stdout=stdout, stderr=stderr,
            start_new_session=sys.platform != 'win32',
        )
        with windows_job(process) as terminate:
            deadline = monotonic() + 900
            while process.poll() is None:
                if cancelled() or monotonic() >= deadline:
                    stop_process(process, terminate)
                    raise InterruptedError('Review interrupted')
                try:
                    process.wait(timeout=.2)
                except subprocess.TimeoutExpired:
                    continue
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, command)


def events(path, stage):
    for line in (path / f'{stage}.jsonl').read_text('utf-8-sig').splitlines():
        yield json.loads(line)


def codex_usage(path, stage):
    usage = Counter()
    for event in events(path, stage):
        if event.get('type') == 'turn.completed':
            usage.update(event['usage'])
    if not usage.get('input_tokens'):
        raise ValueError(f'Codex did not report token usage for {stage}')
    return dict(usage)


def delta(total, previous):
    """CLI resume reports cumulative counters, including prior turns."""
    if not previous.keys() <= total.keys():
        raise ValueError('Missing cumulative usage counter')
    diff = {k: v - previous.get(k, 0) for k, v in total.items()}
    if (any(v < 0 for v in diff.values()) or not diff.get('input_tokens')
            or diff.get('cached_input_tokens', 0) > diff['input_tokens']):
        raise ValueError('Expected cumulative usage from resumed CLI')
    return diff


def atomic(path, value):
    temp = path.with_suffix('.tmp')
    save(temp, value)
    temp.replace(path)


def graph_session_binding(graph, disputed, mode='graph'):
    """Choose the conversation boundary separately from the patches sent this turn."""
    if mode not in ('graph', 'disputed'):
        raise ValueError('Expected graph or disputed for reviewer.graph_session_scope')
    groups = graph['groups'] if mode == 'graph' else [n for n, _, _ in disputed]
    files = sorted({name for node in groups for name in node['files']})
    if not files:
        raise ValueError('Empty graph review scope')
    # Never carry contracts across a change of policy, base or dependency structure.
    # Task IDs, attempt counters and patch hashes vary between reviews of the same job.
    structure = [(n['id'], sorted(n['files']), sorted(n['depends_on']))
                 for n in graph['groups']]
    boundary = [mode, graph['base_ref'], graph['options'], sorted(structure)]
    guard = sha256(json.dumps(boundary, sort_keys=True).encode()).hexdigest()
    return files, guard


def compact_requirements(prompt, contracts, known):
    if not contracts or not known:
        return prompt, []
    prefix, data = prompt.split('\n', 1)
    packets = json.loads(data)
    reused = []
    for group, signature in contracts.items():
        if known.get(group) == signature:
            packets[group]['requirements'] = 'Unchanged.'
            reused.append(group)
    if not reused:
        return prompt, []
    compact = prefix + '\n' + json.dumps(packets, ensure_ascii=False, separators=(',', ':'))
    if len(compact.encode()) >= len(prompt.encode()):
        return prompt, []
    return compact, reused


def graph_effort(graph, disputed, option):
    if option != 'auto':
        return option
    if graph['options']['risk'] != 'low':
        return 'high'
    if all(n['task_type'] in ('unit_test', 'small_fix')
           and not n.get('depends_on') and len(r['attempts']) == 1
           and (r.get('quality') or {}).get('level') == 'local'
           for n, r, _ in disputed):
        return 'low'
    return 'medium'


def review_batches(candidates, batch_size):
    """Keep compatible turns adjacent, serving expiring sessions first."""
    if type(batch_size) is not int or not 1 <= batch_size <= 32:
        raise ValueError('Expected review batch_size between 1 and 32')
    groups = {}
    now = time()
    for graph_id, manager in candidates:
        if manager is None:
            key = (graph_id,)
        else:
            key = manager.batch_key()
        if key not in groups:
            cache = manager.cache_status(manager.state(), now) if manager else {}
            groups[key] = (cache, [])
        groups[key][1].append(graph_id)

    def priority(item):
        cache, ids = item
        if cache.get('warm'):
            return (0, cache['remaining_seconds'])
        return (1 if cache else 2, -len(ids))

    batches = []
    for cache, ids in sorted(groups.values(), key=priority):
        for start in range(0, len(ids), batch_size):
            batches.append({'graph_ids': ids[start:start + batch_size],
                            'cache': cache or None})
    return batches


def review_usage(results):
    """Count only fresh CLI calls, never usage from a saved receipt."""
    turns = {(t['generation'], t['turn']): t for r in results.values()
             if (t := r.get('review')) and not t.get('cached')}.values()
    tokens = sum(t['usage']['input_tokens'] for t in turns)
    cached = sum(t['usage'].get('cached_input_tokens', 0) for t in turns)
    return {
        'cli_calls': len(turns),
        'resumed': sum(t['resumed'] for t in turns),
        'input_tokens': tokens,
        'cached_input_tokens': cached,
        'cache_hit_pct': round(100 * cached / tokens, 2) if tokens else None,
    }


class Reviewer:
    """One serialized stream per configured checkout, with durable receipts."""

    def __init__(self, root, alias, repo, model='gpt-6.2-sol',
                 context_limit=100000, max_turns=20, *, graph_scope=None,
                 graph_guard=None, cache_window_seconds=600, adaptive_cache=False,
                 effort='medium', cancelled=None):
        self.cancelled = cancelled
        if (type(context_limit) is not int or context_limit < 24000
                or type(max_turns) is not int or max_turns < 1
                or type(cache_window_seconds) is not int or cache_window_seconds < 0
                or type(adaptive_cache) is not bool
                or effort not in ('low', 'medium', 'high')
                or not isinstance(model, str) or not model.strip()):
            raise ValueError('Invalid reviewer settings')
        self.binding = dict(repo=alias, path=str(Path(repo).resolve()))
        self.graph = graph_scope is not None
        self.graph_guard = graph_guard
        if self.graph:
            self.binding['graph_files'] = sorted(set(graph_scope))
        key = sha256(json.dumps(self.binding).encode()).hexdigest()
        self.folder = Path(root).resolve() / key
        self.folder.mkdir(parents=True, exist_ok=True)
        if self.folder.resolve() != self.folder:
            raise ValueError('Redirected reviewer directory')
        self.path = self.folder / 'state.json'
        self.model = model
        self.limit = context_limit
        self.max_turns = max_turns
        self.window = cache_window_seconds
        self.adaptive = adaptive_cache
        self.effort = effort

    def batch_key(self):
        return self.folder, self.model, self.graph_guard, self.effort

    def cache_status(self, state, now):
        last = state.get('last_turn_at')
        age = now - last if last is not None else None
        window = self.window
        if self.adaptive and window and state.get('base_window') == window:
            window = state.get('learned_window', window)
        remaining = max(0, window - age) if age is not None and age >= 0 else 0
        compatible = (state.get('session') and not state.get('pending')
                      and state['model'] == self.model
                      and (not self.graph_guard or state.get('graph_guard') == self.graph_guard)
                      and state['turns'] < self.max_turns
                      and state['context'] + 4096 < self.limit)
        return dict(warm=bool(compatible and remaining), window_seconds=window,
                    remaining_seconds=int(remaining) if compatible else 0,
                    idle_seconds=int(age) if age is not None else None,
                    last_cached_tokens=state.get('last_cached_tokens'),
                    last_input_tokens=state.get('last_input_tokens'))

    def state(self):
        if not self.path.exists():
            return dict(binding=self.binding, turns=0, context=0)
        state = read_object(self.path)
        if state['binding'] != self.binding:
            raise ValueError('Session belongs to a different repository')
        return state

    def status(self):
        state = self.state()
        return dict(repo=self.binding['repo'], model=self.model,
                    cache=self.cache_status(state, time()),
                    context_limit=self.limit, max_turns=self.max_turns,
                    active=bool(state.get('session')),
                    pending=bool(state.get('pending')),
                    turns=state['turns'], context=state['context'],
                    generation=state.get('generation'),
                    graph_files=self.binding.get('graph_files'),
                    saved_prompt_bytes=state.get('saved_prompt_bytes', 0))

    def reset(self):
        with locked_config(self.path):
            atomic(self.path, dict(binding=self.binding, turns=0, context=0))
            return self.status()

    def run(self, request_id, prompt, schema, *, contracts=None):
        def encode(text):
            fields = [self.model, request_id, text, schema]
            if self.effort != 'medium':
                fields.append(self.effort)
            if self.graph_guard:
                fields.append(self.graph_guard)
            return json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()

        payload = encode(prompt)
        key = sha256(payload).hexdigest()
        receipt = self.folder / f'{key}.json'
        with locked_config(self.path):
            state = self.state()
            if receipt.exists():
                return dict(read_object(receipt), cached=True)
            if state.get('pending'):
                raise ValueError('Previous call uncertain. Inspect and reset '
                                 'the reviewer before another paid call.')
            # Conservative estimate. Actual CLI usage includes tool overhead.
            original_bytes = len(prompt.encode())
            known = {}
            reused = []
            reason = None
            cache = self.cache_status(state, time())
            if not state.get('session'):
                reason = 'new'
            elif state['model'] != self.model:
                reason = 'model_changed'
            elif state.get('effort', 'medium') != self.effort:
                reason = 'effort_changed'
            elif state.get('graph_guard') != self.graph_guard:
                reason = 'graph_changed'
            elif state['turns'] >= self.max_turns:
                reason = 'max_turns'
            elif (self.graph and self.window and not cache['warm']
                  and (not self.adaptive or state['context'] >= 20000
                       or state.get('cache_misses', 0) >= 2)):
                reason = ('context_limit' if state['context'] + 4096 >= self.limit
                          else 'cache_expired')
            else:
                known = state.get('contracts', {})
                compact, reused = compact_requirements(prompt, contracts, known)
                if state['context'] + len(encode(compact)) + 4096 > self.limit:
                    reason = 'context_limit'
                else:
                    prompt = compact
            if reason:
                if 20000 + len(payload) + 4096 > self.limit:
                    raise ValueError('Request exceeds fresh session budget')
                known = {}
                reused = []
                state = dict(binding=self.binding, turns=0, context=0,
                             graph_guard=self.graph_guard,
                             generation=uuid4().hex, model=self.model)
            generation = UUID(state['generation']).hex
            folder = self.folder / generation
            folder.mkdir(exist_ok=True)
            if folder.resolve() != folder:
                raise ValueError('Redirected session directory')
            stage = f"turn-{state['turns'] + 1}"
            session = state.get('session')
            if self.cancelled and self.cancelled():
                raise InterruptedError('Review stopped before dispatch')
            state['pending'] = key
            atomic(self.path, state)
            answer, total, seconds = codex(
                folder, stage, prompt, schema, self.model, session=session,
                persist=True, reviewer='graph' if self.graph else True,
                **({'cancelled': self.cancelled} if self.cancelled else {}),
                **({'effort': self.effort} if self.effort != 'medium' else {}),
            )
            thread = read_object(folder / 'review-thread.json')
            if (session and session != thread['id']
                    or thread['model'] != self.model):
                raise ValueError('Unexpected Codex session')
            usage = delta(total, state.get('usage', {}))
            if (set(answer) != set(schema)
                    or not all(isinstance(v, str) for v in answer.values())):
                raise ValueError('Invalid reviewer response')
            if self.adaptive and self.window:
                window = cache['window_seconds']
                idle = cache['idle_seconds']
                if session and idle is not None and 'cached_input_tokens' in usage:
                    ratio = usage['cached_input_tokens'] / usage['input_tokens']
                    if ratio >= 0.8:
                        window = max(window, min(4 * self.window, idle + 1))
                        state['cache_misses'] = 0
                    elif ratio < 0.1:
                        window = max(1, min(window, max(self.window // 4, idle // 2)))
                        state['cache_misses'] = state.get('cache_misses', 0) + 1
                state.update(base_window=self.window, learned_window=window)
            state.update(session=thread['id'], effort=self.effort, turns=state['turns'] + 1,
                         last_turn_at=time(), last_input_tokens=usage['input_tokens'],
                         last_cached_tokens=usage.get('cached_input_tokens'),
                         usage=total, context=usage['input_tokens']
                         + usage['output_tokens'])
            result = dict(answer=answer, usage=usage, seconds=seconds,
                          effort=self.effort,
                          idle_seconds=cache['idle_seconds'],
                          expected_warm=cache['warm'],
                          generation=generation, turn=state['turns'],
                          resumed=bool(session), rotation=reason, cached=False)
            if contracts:
                state['contracts'] = dict(known, **contracts)
                size = len(prompt.encode())
                saved = original_bytes - size
                state['saved_prompt_bytes'] = state.get('saved_prompt_bytes', 0) + saved
                result.update(reused_contracts=reused, prompt_bytes=size,
                              full_prompt_bytes=original_bytes, saved_prompt_bytes=saved,
                              graph_files=self.binding.get('graph_files'))
            atomic(receipt, result)
            del state['pending']
            atomic(self.path, state)
            return result
