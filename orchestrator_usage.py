"""Local Codex usage. Keep counters and identifiers, discard message content."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import re

from benchmarks.stage28 import FIELDS, stamp, tokens
from benchmarks.summarize import codex_credits
from orchestrator_usage_links import link_operations


VERSION = 31
KINDS = ('chat', 'cli', 'review', 'unknown')
ZERO = dict.fromkeys(FIELDS, 0)
UUID_FILE = re.compile(r'-([a-fA-F0-9-]{36})\.jsonl$')


def instant(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError('Specify a timezone')
        return value.astimezone(timezone.utc)
    return stamp(value)


def window(start, end):
    start, end = instant(start), instant(end)
    if start >= end:
        raise ValueError('Expected a positive interval')
    return start, end


def identifier(value):
    return value if isinstance(value, str) and value else None


def source(meta):
    origin = meta.get('source')
    if meta.get('thread_source') == 'guardian_review':
        return 'review'
    if isinstance(origin, dict):
        subagent = origin.get('subagent')
        return ('review' if isinstance(subagent, dict)
                and subagent.get('other') == 'guardian_review' else 'unknown')
    if origin in ('cli', 'exec'):
        return 'cli'
    if origin in ('vscode', 'desktop', 'appServer', 'app_server'):
        return 'chat'
    return 'unknown'


def totals(samples):
    usage = Counter(ZERO)
    for sample in samples:
        usage.update(sample)
    return dict(usage, new_input_tokens=usage['input_tokens']
                - usage['cached_input_tokens'],
                credits=round(codex_credits(usage), 8))


def operation_tag(data):
    """Only inspect well-known tool markers, never keep the argument."""
    name = data.get('name')
    if name in ('wait', 'write_stdin', 'get_task_status'):
        return 'waiting'
    if name == 'exec' and isinstance(data.get('input'), str):
        if re.search(r'\btools\.(write_stdin|mcp__python_orchestrator__'
                     r'get_task_status)\s*\(', data['input']):
            return 'waiting'
    return 'unknown'


READ = re.compile(
    r'\b(?:Get-Content|Select-String|rg|cat|grep|head|tail|sed)\b',
    re.IGNORECASE,
)


def activity(data):
    """Keep only flags for known tools. Arguments never leave this function."""
    name = data.get('name')
    if not isinstance(name, str):
        return set()
    body = data.get('input') or data.get('arguments') or ''
    body = body if isinstance(body, str) else ''
    names = {name.split('__')[-1]}
    if name == 'exec':
        names.update(re.findall(
            r'\btools\.(?:mcp__python_orchestrator__)?(\w+)\s*\(', body))
    flags = set()
    if names & {'inspect_code', 'inspect_task_context', 'get_project_context',
                'read_file', 'search_files'} or (
            'exec_command' in names and READ.search(body)):
        flags.add('read')
    if names & {'get_series_result', 'get_workflow_result', 'get_task_status', 'get_task_graph'}:
        flags.add('poll')
    if 'get_check_diagnostics' in names:
        flags.add('diagnostics')
    if 'resume_checkpoint' in names:
        flags.add('resume')
    if names & {'get_workflow_result', 'get_series_result', 'get_task_result', 'get_task_graph',
                'run_series', 'run_workflow'} and re.search(
                    r"""['"]?\bcompact['"]?\s*:\s*false\b|['"]?\bdetail['"]?\s*:\s*['"]full['"]""",
                    body):
        flags.add('full')
    return flags


@dataclass
class Sample:
    at: datetime
    usage: dict
    model: str
    response: str | None = None
    wait: bool = False
    repeated: bool = False
    flags: frozenset = frozenset()


@dataclass
class Turn:
    thread: str
    key: str
    project: str
    kind: str
    start: datetime
    end: datetime | None = None
    last: datetime | None = None
    records: list = field(default_factory=list)
    deltas: list = field(default_factory=list)
    issues: set = field(default_factory=set)
    compactions: int = 0
    primary_seen: bool = False
    last_wait: bool = False
    pending_wait: bool = False
    pending_flags: set = field(default_factory=set)
    last_read: bool = False
    models: set = field(default_factory=set)
    efforts: set = field(default_factory=set)

    def reconcile(self):
        if 'inherited_turn' in self.issues:
            return [], 'unverified'
        if self.end and self.end < self.start:
            self.issues.add('invalid_interval')
        if self.end is None:
            self.issues.add('unfinished_turn')
        if self.primary_seen:
            if not self.deltas:
                self.issues.add('missing_counters')
            elif totals(s.usage for s in self.records) != totals(
                    s.usage for s in self.deltas):
                self.issues.add('counter_mismatch')
            return self.records, 'responses'
        if not self.deltas:
            self.issues.add('missing_usage')
        if self.issues:
            return [], 'unverified'
        return self.deltas, 'deltas'


class Reader:
    def __init__(self):
        self.turns = {}
        self.seen = {}
        self.errors = []
        self.parents = {}

    def scan(self, path):
        match = UUID_FILE.search(path.name)
        file_id = match.group(1) if match else None
        thread = file_id
        meta = {}
        previous = None
        active = latest = None
        own_response = False
        model = 'unknown'
        at = None
        with path.open('rb') as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    data = row['payload']
                    if not isinstance(data, dict):
                        raise ValueError()
                    at = stamp(row['timestamp'])
                    kind = row['type']
                    if kind == 'event_msg':
                        kind = data.get('type')
                except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                    problem = ('malformed_event' if line.endswith(b'\n')
                               else 'truncated_record')
                    if latest:
                        latest.issues.add(problem)
                    else:
                        self.errors.append((thread, at, problem))
                    continue
                if kind == 'session_meta':
                    own = identifier(data.get('id') or data.get('session_id'))
                    if file_id and own and own != file_id:
                        continue
                    thread = own or file_id
                    meta = {k: data.get(k) for k in (
                        'thread_source', 'source', 'cwd', 'forked_from_id',
                        'parent_thread_id', 'history_base',
                    )}
                    continue
                if not thread:
                    self.errors.append((None, at, 'unknown_thread'))
                    break
                turn_id = identifier(data.get('turn_id'))
                if kind == 'task_started':
                    if not turn_id:
                        self.errors.append((thread, at, 'unknown_turn'))
                        active = None
                        continue
                    if active:
                        active.issues.add('unfinished_turn')
                    project = identifier(meta.get('cwd')) or 'unknown'
                    active = Turn(thread, turn_id, project, source(meta), at)
                    parent = meta.get('forked_from_id') or meta.get('parent_thread_id')
                    if identifier(parent):
                        self.parents[thread] = parent
                    if not own_response and (parent or meta.get('history_base')):
                        active.issues.add('unverified_branch')
                    latest = active
                    prior = self.turns.setdefault((thread, turn_id), active)
                    if prior is not active:
                        prior.issues.add('repeated_turn')
                        active = None
                    model = 'unknown'
                elif kind == 'turn_context':
                    model = identifier(data.get('model')) or model
                    if active:
                        active.models.add(model)
                        effort = identifier(data.get('effort') or data.get('reasoning_effort'))
                        if effort:
                            active.efforts.add(effort)
                elif kind in ('task_complete', 'turn_aborted'):
                    if active and active.key == turn_id:
                        active.end = at
                        if kind == 'turn_aborted':
                            active.issues.add('aborted_turn')
                        active = None
                elif kind == 'compacted' and active:
                    active.compactions += 1
                elif kind == 'response_item' and active and data.get(
                        'type') in ('function_call', 'custom_tool_call'):
                    active.pending_wait |= operation_tag(data) == 'waiting'
                    active.pending_flags.update(activity(data))
                elif kind == 'token_usage_record':
                    if data.get('thread_id') != thread:
                        if active:
                            active.primary_seen = True
                            active.issues.add('foreign_response' if data.get('thread_id')
                                              else 'unknown_thread')
                        elif not data.get('thread_id'):
                            self.errors.append((thread, at, 'unknown_thread'))
                        continue
                    own_response = True
                    target = self.turns.get((thread, turn_id))
                    if target is None:
                        # Preserve the expense without guessing the active user turn.
                        orphan = turn_id or 'unbound-' + str(len(self.turns))
                        target = Turn(thread, orphan, identifier(meta.get('cwd')) or 'unknown',
                                      'unknown', at)
                        target.issues.add('unbound_response')
                        self.turns[thread, orphan] = target
                        if active:
                            active.issues.add('unbound_response')
                    target.issues.discard('unverified_branch')
                    self.record(target, data, at, model)
                    target.last = at
                elif kind == 'token_count' and data.get('info'):
                    previous = self.delta(active, data['info'], at, model,
                                          previous, meta)
                if active:
                    active.last = at

    def record(self, turn, data, at, model):
        turn.primary_seen = True
        key = identifier(data.get('response_id'))
        if not key:
            turn.issues.add('missing_response_id')
            return
        try:
            usage = tokens(data.get('usage'))
        except ValueError:
            turn.issues.add('invalid_usage')
            return
        model = identifier(data.get('model')) or model
        turn.models.add(model)
        if key in self.seen:
            owner, first = self.seen[key]
            if (owner is not turn or first.usage != usage
                    or first.model != model):
                owner.issues.add('conflicting_response')
                turn.issues.add('conflicting_response')
            return
        if turn.last_read and 'read' in turn.pending_flags:
            turn.pending_flags.add('consecutive_reads')
        waiting = turn.pending_wait or 'poll' in turn.pending_flags
        item = Sample(at, usage, model, key, waiting,
                      waiting and turn.last_wait,
                      frozenset(turn.pending_flags))
        turn.last_read = 'read' in turn.pending_flags
        turn.pending_flags.clear()
        turn.last_wait, turn.pending_wait = waiting, False
        turn.records.append(item)
        self.seen[key] = (turn, item)

    @staticmethod
    def delta(turn, info, at, model, previous, meta):
        try:
            current = tokens(info.get('total_token_usage'))
        except (ValueError, AttributeError):
            if turn:
                turn.issues.add('invalid_counter')
            return None
        if turn is None or previous == current:
            return current
        try:
            last = tokens(info.get('last_token_usage'))
            if info.get('last_usage_includes_reasoning') is False:
                raise ValueError()
        except ValueError:
            turn.issues.add('invalid_counter')
            return current
        if previous is None and (current != last or any(
                meta.get(k) for k in ('forked_from_id', 'parent_thread_id',
                                      'history_base'))):
            turn.issues.add('unknown_base')
            return current
        base = previous or ZERO
        delta = {k: current[k] - base[k] for k in FIELDS}
        if any(n < 0 for n in delta.values()):
            turn.issues.add('counter_reset')
        elif delta != last:
            turn.issues.add('counter_gap')
        else:
            turn.deltas.append(Sample(at, delta, model))
        return current


    @classmethod
    def load(cls, sessions):
        root = Path(sessions).resolve()
        if not root.is_dir():
            raise ValueError('Каталог сессий не найден')
        reader = cls()
        for path in sorted(root.rglob('*.jsonl')):
            try:
                if path.resolve() != path:
                    reader.errors.append((None, None, 'redirected_file'))
                    continue
                reader.scan(path)
            except OSError:
                reader.errors.append((None, None, 'unreadable_file'))
        for (thread, key), turn in reader.turns.items():
            if (reader.parents.get(thread), key) in reader.turns and not turn.records:
                turn.issues.add('inherited_turn')
        return reader

    def report(self, start, end, *, jobs=None, bindings=(), exclude=(),
               project=None, thread=None, model=None, kind=None):
        start, end = window(start, end)
        blocked = set(exclude) - {''}
        rows = []
        selected = []
        by_kind = defaultdict(list)
        by_model = defaultdict(list)
        issues = []
        for owner, at, reason in self.errors:
            if owner in blocked or (thread and owner and owner != thread):
                continue
            if at is None or start <= at < end:
                issues.append(dict(thread=owner, start=(at or start).isoformat(),
                                   end=(at or end).isoformat(), reason=reason))
        for turn in self.turns.values():
            if (turn.thread in blocked or (thread and thread != turn.thread)
                    or (project and project != turn.project)
                    or (kind and kind != turn.kind)):
                continue
            samples, method = turn.reconcile()
            part = [s for s in samples if start <= s.at < end
                    and (not model or model == s.model)]
            finish = turn.end or turn.last or turn.start
            if not part and (not turn.issues or turn.start >= end or finish < start
                             or (model and model not in (turn.models or {'unknown'}))):
                continue
            if not part and 'inherited_turn' in turn.issues:
                continue
            usage = [s.usage for s in part]
            selected.extend(usage)
            by_kind[turn.kind].extend(usage)
            for s in part:
                by_model[s.model].append(s.usage)
            waiting = [s.usage for s in part if s.wait]
            rows.append(dict(
                project=turn.project, thread=turn.thread, turn=turn.key,
                kind=turn.kind, models=sorted({s.model for s in part} or turn.models),
                start=turn.start.isoformat(), end=finish.isoformat(),
                duration_seconds=(finish - turn.start).total_seconds() if turn.end else None,
                partial_selection=len(part) != len(samples),
                compactions=turn.compactions, method=method,
                responses=sum(bool(s.response) for s in part), samples=len(part),
                polling=len(waiting), repeated_polls=sum(s.repeated for s in part),
                inferred_wait_credits=totals(waiting)['credits'],
                repeated_poll_credits=totals(s.usage for s in part if s.repeated)['credits'],
                control=totals(s.usage for s in turn.deltas),
                issues=sorted(turn.issues), **totals(usage),
            ))
        rows.sort(key=lambda r: (-r['credits'], r['thread'], r['turn']))
        operations = link_operations(jobs, bindings, rows, start, end, issues,
                                     blocked, thread, bool(project or thread or model or kind),
                                     known_turns=self.turns)
        return dict(version=VERSION, start=start.isoformat(), end=end.isoformat(),
                    totals=totals(selected), turns=rows,
                    by_kind={k: totals(v) for k, v in sorted(by_kind.items())},
                    by_model={k: totals(v) for k, v in sorted(by_model.items())},
                    complete=not issues and not any(r['issues'] for r in rows),
                    issues=issues, operations=operations)


class Aliases:
    def __init__(self):
        self.names = defaultdict(dict)

    def __call__(self, field, value):
        if not value:
            return None
        values = self.names[field]
        return values.setdefault(value, f'{field}-{len(values) + 1}')


def export(report, alias=None):
    """Replace local identifiers, paths and arbitrary metadata with report-local aliases."""
    alias = alias or Aliases()
    # Every remaining string comes from fixed categories, reasons or ISO timestamps.
    result = {k: report[k] for k in ('version', 'start', 'end', 'totals',
                                    'by_kind', 'complete')}
    result['by_model'] = {alias('model', k): v for k, v in report['by_model'].items()}
    result['turns'] = [
        dict(row, project=alias('project', row['project']),
             thread=alias('thread', row['thread']), turn=alias('turn', row['turn']),
             models=[alias('model', m) for m in row['models']],
             series=alias('series', row['series']))
        for row in report['turns']
    ]
    result['issues'] = [dict(row, thread=alias('thread', row.get('thread')))
                        for row in report['issues']]
    if 'operations' not in report:
        return result
    ops = report['operations']
    result['operations'] = {
        'summary': ops['summary'],
        'series': [dict({k: v for k, v in row.items()
                         if k not in ('id', 'tasks', 'graphs', 'reviews')},
                        id=alias('series', row['id']))
                   for row in ops['series']],
    }
    return result


def write_report(report, path):
    Path(path).write_text(json.dumps(export(report), indent=2, ensure_ascii=False,
                                     allow_nan=False) + '\n', encoding='utf-8')
