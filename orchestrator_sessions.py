"""Shared Codex CLI transport and repository-bound review sessions."""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from time import monotonic
from uuid import UUID, uuid4

from orchestrator import locked_config, read_object


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n',
                    encoding='utf-8')


def codex(path, stage, prompt, schema, model, *, session=None, persist=False,
          reviewer=False):
    """Keep sessions private by default. Resume only this folder's own ID."""
    thread = path / 'review-thread.json'
    if session is not None:
        if not persist or read_object(thread) != dict(id=session, model=model):
            raise ValueError('Resume requires the original benchmark session')
        if str(UUID(session)) != session:
            raise ValueError('Invalid session ID')
    shape = path / f'{stage}-schema.json'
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
                '-c', 'model_reasoning_effort="medium"', '--model', model,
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
            command.extend(['--output-schema', str(shape),
                            '--output-last-message', str(result)])
            if session:
                command.append(session)
            subprocess.run([*command, '-'], input=prompt.encode('utf-8'),
                           stdout=stdout, stderr=stderr,
                           timeout=900, check=True)
    if persist:
        started_ids = [e['thread_id'] for e in events(path, stage)
                       if e.get('type') == 'thread.started']
        if len(started_ids) != 1 or session and started_ids != [session]:
            raise ValueError('Unexpected Codex session')
        save(thread, dict(id=started_ids[0], model=model))
    duration = round(monotonic() - started, 2)
    return read_object(result), codex_usage(path, stage), duration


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


class Reviewer:
    """One serialized stream per configured checkout, with durable receipts."""

    def __init__(self, root, alias, repo, model='gpt-6.2-sol',
                 context_limit=100000, max_turns=20, *, graph_scope=None):
        if (type(context_limit) is not int or context_limit < 24000
                or type(max_turns) is not int or max_turns < 1
                or not isinstance(model, str) or not model.strip()):
            raise ValueError('Invalid reviewer settings')
        self.binding = dict(repo=alias, path=str(Path(repo).resolve()))
        self.graph = graph_scope is not None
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
                    context_limit=self.limit, max_turns=self.max_turns,
                    active=bool(state.get('session')),
                    pending=bool(state.get('pending')),
                    turns=state['turns'], context=state['context'],
                    generation=state.get('generation'))

    def reset(self):
        with locked_config(self.path):
            atomic(self.path, dict(binding=self.binding, turns=0, context=0))
            return self.status()

    def run(self, request_id, prompt, schema):
        payload = json.dumps([self.model, request_id, prompt, schema],
                             sort_keys=True, ensure_ascii=False).encode()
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
            reserve = len(payload) + 4096
            if 20000 + reserve > self.limit:
                raise ValueError('Request exceeds fresh session budget')
            reason = None
            if not state.get('session'):
                reason = 'new'
            elif state['model'] != self.model:
                reason = 'model_changed'
            elif state['turns'] >= self.max_turns:
                reason = 'max_turns'
            elif state['context'] + reserve > self.limit:
                reason = 'context_limit'
            if reason:
                state = dict(binding=self.binding, turns=0, context=0,
                             generation=uuid4().hex, model=self.model)
            generation = UUID(state['generation']).hex
            folder = self.folder / generation
            folder.mkdir(exist_ok=True)
            if folder.resolve() != folder:
                raise ValueError('Redirected session directory')
            stage = f"turn-{state['turns'] + 1}"
            session = state.get('session')
            state['pending'] = key
            atomic(self.path, state)
            answer, total, seconds = codex(
                folder, stage, prompt, schema, self.model, session=session,
                persist=True, reviewer='graph' if self.graph else True,
            )
            thread = read_object(folder / 'review-thread.json')
            if (session and session != thread['id']
                    or thread['model'] != self.model):
                raise ValueError('Unexpected Codex session')
            usage = delta(total, state.get('usage', {}))
            if (set(answer) != set(schema)
                    or not all(isinstance(v, str) for v in answer.values())):
                raise ValueError('Invalid reviewer response')
            state.update(session=thread['id'], turns=state['turns'] + 1,
                         usage=total, context=usage['input_tokens']
                         + usage['output_tokens'])
            result = dict(answer=answer, usage=usage, seconds=seconds,
                          generation=generation, turn=state['turns'],
                          resumed=bool(session), rotation=reason, cached=False)
            atomic(receipt, result)
            del state['pending']
            atomic(self.path, state)
            return result
