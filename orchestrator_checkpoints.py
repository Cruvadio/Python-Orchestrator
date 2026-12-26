"""Versioned local handoffs. Checkpoints are data and never grant execution rights."""

from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import re
from subprocess import SubprocessError

from pydantic import BaseModel, ConfigDict, Field

from orchestrator import (
    check_digest, check_field, config_path, configured_repositories, git,
    read_object, repository_tree, run_environment, working_tree_changed,
)
from orchestrator_index import MAX_BYTES, local_paths, parse
from orchestrator_review import archive
from orchestrator_router import SENSITIVE_PATH
from orchestrator_series import directory, fingerprint, verify_workflow
from orchestrator_summary import payload_size
from benchmarks.stage32 import forecast


KEY = re.compile(r'[a-zA-Z0-9_-]{1,64}')
DIGEST = re.compile(r'[0-9a-f]{64}')
PRIVATE = re.compile(
    r'[\x00-\x1f]|-----BEGIN |://\S+@|[\w.+-]+@[\w.-]+\.\w+|'
    r'\b(?:bearer\s+|sk-[\w-]{8}|gh[pousr]_|github_pat_|AKIA[A-Z0-9]{16})|'
    r'(?:password|passwd|secret|token|api[_-]?key|пароль|секрет|токен)\s*[:=]|'
    r'(?:\+?\d[\s()-]*){10,}|(?:^|\s)(?:system|assistant|user|tool):|'
    r'(?:[a-z]:\\|/(?:home|Users)/)|```', re.I,
)
INVALID = (OSError, KeyError, ValueError, TypeError, AttributeError, SubprocessError)


class Notes(BaseModel):
    """Short non-sensitive facts only. Never include chat, keys, logs or approvals."""
    model_config = ConfigDict(extra='forbid', strict=True)
    goal: str
    acceptance: list[str] = Field(min_length=1)
    constraints: list[str] = Field(default_factory=list)
    decisions: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    next_step: str

    def compact(self):
        notes = self.model_dump()
        for value in notes.values():
            for line in value if isinstance(value, list) else [value]:
                if not line.strip() or len(line) > 600 or PRIVATE.search(line):
                    raise ValueError('Use short, non-sensitive checkpoint notes')
        if payload_size(notes) > 8000:
            raise ValueError('Shorten checkpoint notes')
        return notes


def local_file(path):
    if path.resolve() != path or not path.is_file():
        raise ValueError('Missing or redirected file')
    return path


def project(config, repo, files, checks):
    settings = read_object(config)
    entry = configured_repositories(settings)[repo]
    path = config_path(entry['path'], config.parent, repo)
    base, tree = repository_tree(path, 'HEAD')
    allowed = local_paths(entry, tree)
    if (not files or len(files) > 64 or set(files) - allowed
            or any(SENSITIVE_PATH.search(f) for f in files)
            or set(checks) - entry.get(check_field(entry), {}).keys()):
        raise ValueError('Project scope unavailable')
    return entry, path, base


def snapshot(path, files):
    # Include the index even if the working file is subsequently restored.
    staged = git(path, '--literal-pathspecs', 'ls-files', '--stage', '-z',
                 '--', *files, env=run_environment())
    hashes = {}
    for name in files:
        file = local_file(path / name)
        digest = sha256()
        with file.open('rb') as stream:
            for chunk in iter(lambda: stream.read(65536), b''):
                digest.update(chunk)
        hashes[name] = digest.hexdigest()
    return dict(files=hashes, index=sha256(staged).hexdigest())


def outcome(status):
    return status if status in ('passed', 'failed', 'skipped', 'timeout') else 'unknown'


class Checkpoints:
    def __init__(self, config, jobs, runs_dir, write):
        self.config = config
        self.jobs = jobs.resolve()
        self.root = self.jobs.with_name(self.jobs.name + '-checkpoints')
        self.observations = self.root.with_name(self.root.name + '.comparisons.json')
        self.runs_dir = runs_dir
        self.write = write

    def load(self, key):
        if not DIGEST.fullmatch(key):
            raise ValueError('Invalid checkpoint ID')
        data = read_object(local_file(self.root / (key + '.json')))
        if fingerprint(data) != key or data['version'] != 32:
            raise ValueError('Checkpoint changed')
        return data

    def run(self, run_id, data, path, entry, base):
        if not re.fullmatch(r'orchestrator-[a-f0-9]{12}', run_id):
            raise ValueError('Expected a local run ID')
        folder = self.runs_dir() / run_id
        report = read_object(local_file(folder / 'report.json'))
        names = report['check_names']
        if (report['id'] != run_id or report['repo'] != data['repo']
                or report['repository_path'] != str(path)
                or report['base_commit'] != base
                or not report.get('worker_files')
                or set(report['worker_files']) - set(data['files'])
                or set(report['worker_files']) - set(entry.get('worker_files', []))
                or set(names) - set(data['checks'])
                or report.get('check_digest') != check_digest(entry, names)):
            raise ValueError('Run scope or check version changed')
        if report.get('patch_sha256') or report.get('patch'):
            archive(folder, report)
        attempts = report.get('attempts') or [{}]
        results = {r['name']: outcome(r['status']) for r in attempts[-1].get('checks', [])
                   if r['name'] in names}
        return dict(run_id=run_id, base_ref=base, checks=results,
                    patch_sha256=report.get('patch_sha256'),
                    report_digest=fingerprint(report))

    def operation(self, data, path, entry):
        key = data['operation_id']
        folder = directory(self.jobs, key)
        state = read_object(local_file(folder / 'status.json'))
        plan = read_object(local_file(folder / 'plan.json'))
        kind = data['operation_kind']
        for info in (state, plan):
            if (info['id'] != key or info['repo'] != data['repo']
                    or info['kind'] != kind or info['base_ref'] != data['base_ref']):
                raise ValueError('Operation changed')
        if plan['path'] != str(path):
            raise ValueError('Operation moved')
        status = state['status']
        if not KEY.fullmatch(status):
            raise ValueError('Invalid operation status')
        result = dict(id=key, kind=kind, status=status, base_ref=data['base_ref'])
        if kind == 'workflow':
            names = plan['checks']
            verify_workflow(entry, plan)
            if set(names) - set(data['checks']):
                raise ValueError('Workflow checks changed')
            result['checks'] = {r['name']: outcome(r['status'])
                                for r in state.get('checks', []) if r['name'] in names}
            return result
        for item in plan['items']:
            if (set(item['files']) - set(data['files'])
                    or set(item['files']) - set(entry.get('worker_files', []))
                    or set(item['checks']) - set(data['checks'])
                    or plan['graphs'][item['id']]['options']['digest']
                    != check_digest(entry, item['checks'])):
                raise ValueError('Series scope changed')
        result['graphs'] = []
        for row in state['graphs'].values():
            graph_id = row.get('graph_id')
            if not graph_id:
                continue
            if not re.fullmatch(r'[0-9a-f]{32}', graph_id):
                raise ValueError('Invalid graph ID')
            root = self.jobs.with_name(self.jobs.name + '-graphs') / graph_id
            graph = read_object(local_file(root / 'graph.json'))
            if (graph['graph_id'] != graph_id or graph['options']['series_id'] != key
                    or graph['base_ref'] != row['base_ref']):
                raise ValueError('Graph changed')
            patch = row.get('patch_sha256')
            receipt = dict(graph_id=graph_id, base_ref=row['base_ref'], patch_sha256=patch,
                           checks={}, runs=[])
            if patch:
                decision = read_object(local_file(root / 'decision.json'))
                if (not DIGEST.fullmatch(patch) or decision['patch_sha256'] != patch
                        or decision['tasks'] != row['tasks_current']
                        or decision['tasks'] != [n['task_id'] for n in graph['groups']]
                        or decision['checks'] != row['checks']):
                    raise ValueError('Graph decision changed')
                if row['status'] == 'accepted' and (
                        graph['cancelled'] or decision['status'] != 'accepted'
                        or decision['requires_review'] is not False
                        or any(n['state'] != 'accepted' for n in graph['groups'])
                        or not row['checks']
                        or any(v != 'passed' for v in row['checks'].values())):
                    raise ValueError('Graph approval revoked')
                receipt.update(status=row['status'], decision=fingerprint(decision))
                receipt['checks'] = {k: outcome(v) for k, v in row['checks'].items()
                                     if k in data['checks']}
                for node in graph['groups']:
                    report = Path(node['report_path'])
                    if report != self.runs_dir() / report.parent.name / 'report.json':
                        raise ValueError('Unexpected report path')
                    if not re.fullmatch(r'[0-9a-f]{32}', node['task_id']):
                        raise ValueError('Invalid graph task')
                    job = self.jobs / node['task_id']
                    task = read_object(local_file(job / 'task.json'))
                    status = read_object(local_file(job / 'status.json'))
                    if (task['graph_id'] != graph_id or task['series_id'] != key
                            or status['report_path'] != str(report)):
                        raise ValueError('Task receipt changed')
                    run = self.run(report.parent.name, data, path, entry, task['base_ref'])
                    if run['patch_sha256'] != node['digest']:
                        raise ValueError('Patch changed')
                    receipt['runs'].append(run)
            result['graphs'].append(receipt)
        return result

    def artifacts(self, data, path, entry):
        result = {}
        if data['operation_id']:
            result['operation'] = self.operation(data, path, entry)
        if data['run_ids']:
            result['runs'] = [self.run(key, data, path, entry, data['base_ref'])
                              for key in data['run_ids']]
        return result

    def save(self, repo, task_id, summary, files, checks, series_id, workflow_id,
             run_ids, previous_id, task_class):
        if (not KEY.fullmatch(task_id) or not KEY.fullmatch(task_class)
                or (series_id and workflow_id) or len(run_ids) > 32
                or len(files) != len(set(files)) or len(checks) != len(set(checks))
                or len(run_ids) != len(set(run_ids))):
            raise ValueError('Invalid checkpoint scope')
        notes = summary.compact()
        entry, path, base = project(self.config, repo, files, checks)
        identity = fingerprint(str(path))
        if previous_id:
            previous = self.load(previous_id)
            if (previous['task_id'], previous['repo'], previous['project']) != (
                    task_id, repo, identity):
                raise ValueError('Previous checkpoint belongs to a different task')
        local = snapshot(path, files)
        data = dict(
            version=32, repo=repo, project=identity, task_id=task_id, task_class=task_class,
            saved_at=datetime.now(timezone.utc).isoformat(), previous_id=previous_id,
            summary=notes, base_ref=base, files=files, local=local,
            workers=sorted(set(files) & set(entry.get('worker_files') or [])),
            checks=checks, check_digest=check_digest(entry, checks) if checks else None,
            operation_id=series_id or workflow_id,
            operation_kind='series' if series_id else 'workflow' if workflow_id else None,
            run_ids=run_ids,
        )
        data['artifacts'] = self.artifacts(data, path, entry)
        key = fingerprint(data)
        self.root.mkdir(exist_ok=True)
        if self.root.resolve() != self.root:
            raise ValueError('Redirected checkpoint storage')
        missing = missing_checks(data, data['artifacts'])
        if workflow_id and working_tree_changed(path):
            missing = sorted(checks)
        self.write(self.root / (key + '.json'), data)
        return dict(checkpoint_id=key, previous_id=previous_id, saved_at=data['saved_at'],
                    base_ref=base, local_digest=fingerprint(local),
                    unverified=['summary', 'assumptions', 'permissions'],
                    missing_checks=missing)

    def verify(self, repo, key):
        data = self.load(key)
        if repo != data['repo']:
            raise ValueError('Project mismatch')
        entry, path, base = project(self.config, repo, data['files'], data['checks'])
        if (data['project'] != fingerprint(str(path))
                or set(data['workers']) - set(entry.get('worker_files') or [])):
            raise ValueError('Access changed')
        stale = []
        if base != data['base_ref']:
            stale.append('head_changed')
        try:
            local = snapshot(path, data['files'])
            if local['index'] != data['local']['index']:
                stale.append('index_changed')
            if local['files'] != data['local']['files']:
                stale.append('files_changed')
        except INVALID:
            stale.append('files_unavailable')
        if data['checks'] and data['check_digest'] != check_digest(entry, data['checks']):
            stale.append('checks_changed')
        current = {}
        try:
            current = self.artifacts(data, path, entry)
            if (data['operation_kind'] == 'workflow'
                    and working_tree_changed(path)):
                stale.append('workflow_revision_only')
            if current != data['artifacts']:
                stale.append('artifacts_changed')
        except INVALID:
            stale.append('artifact_unavailable_or_changed')
        return data, path, current, stale

    def recommend(self, repo, task_class, pause_seconds, model, long_history, stale=False):
        if repo not in configured_repositories(read_object(self.config)):
            return dict(choice='user', reason='project_unavailable')
        return forecast(self.observations, repo, task_class, pause_seconds, model,
                        long_history, stale)

    def resume(self, repo, key, pause_seconds, model, long_history):
        try:
            data, _, current, stale = self.verify(repo, key)
        except INVALID:
            return hidden()
        artifacts = {} if stale else current
        operation = None
        if 'operation' in current:
            op = current['operation']
            operation = dict(id=op['id'], status=op['status'],
                             tool='get_' + op['kind'] + '_result')
        result = dict(
            status='stale' if stale else 'current', stale=stale, authorized=False,
            checkpoint_id=key, previous_id=data['previous_id'], task_id=data['task_id'],
            summary=data['summary'], saved_at=data['saved_at'], base_ref=data['base_ref'],
            files=data['files'], checks=data['checks'], artifacts=artifacts,
            operation=operation, missing_checks=missing_checks(data, artifacts),
            recheck_required=bool(stale), context_tool='get_project_context',
        )
        result['recommendation'] = self.recommend(
            repo, data['task_class'], pause_seconds, model, long_history, bool(stale))
        return result

    def context(self, repo, key, files, symbols, limit, offset):
        if not 256 <= limit <= 10000 or offset < 0:
            raise ValueError('Invalid context budget or offset')
        try:
            data, path, _, stale = self.verify(repo, key)
        except INVALID:
            return hidden()
        if stale:
            return dict(status='stale', stale=stale, items=[], authorized=False)
        if set(files) - set(data['files']):
            return hidden()
        selected = sorted(set(files or data['files']))
        requested = set(symbols)
        matched = set()
        items = []
        skipped = []
        for name in selected:
            file = local_file(path / name)
            if not name.endswith('.py') or file.stat().st_size > MAX_BYTES:
                skipped.append(name)
                continue
            content = file.read_bytes()
            if sha256(content).hexdigest() != data['local']['files'][name]:
                return hidden()
            doc = parse(name, content)
            if doc is None:
                skipped.append(name)
                continue
            if not requested:
                items.append(dict(file=name, kind='file', definitions=len(doc['symbols'])))
            for symbol in doc['symbols']:
                names = {symbol['name'], symbol['name'].split('.')[-1]}
                if requested and not names & requested:
                    continue
                matched.update(names & requested)
                items.append(dict(file=name, **symbol))
        result = dict(status='current', checkpoint_id=key, base_ref=data['base_ref'],
                      items=[], skipped=skipped, missing_symbols=sorted(requested - matched),
                      next_offset=None, refine='get_project_context', estimated_tokens=0)
        # Budget the entire compact JSON at an estimated three UTF-8 bytes/token.
        if payload_size(result) + 32 > limit * 3:
            raise ValueError('Narrow file or symbol selection')
        for index in range(offset, len(items)):
            result['items'].append(items[index])
            if payload_size(result) + 32 > limit * 3:
                result['items'].pop()
                if not result['items']:
                    raise ValueError('Increase context budget')
                result['next_offset'] = index
                break
        result['estimated_tokens'] = (payload_size(result) + 6) // 3
        return result


def hidden():
    return dict(status='unavailable', stale=['project_access_or_checkpoint_changed'],
                authorized=False, recheck_required=True)


def missing_checks(data, artifacts):
    operation = artifacts.get('operation', {})
    receipts = [operation, *operation.get('graphs', []), *artifacts.get('runs', [])]
    if operation and operation['status'] != 'completed':
        return sorted(data['checks'])
    results = [receipt.get('checks', {}) for receipt in receipts]
    return sorted(k for k in data['checks']
                  if {row[k] for row in results if k in row} != {'passed'})
