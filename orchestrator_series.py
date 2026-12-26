"""Durable, single-owner orchestration of graph waves and local checks."""

import asyncio
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from orchestrator import (
    automation, check_digest, check_field, config_path,
    configured_repositories, locked_config, read_object, resolve_base,
    run_baseline, run_environment, run_process, strings, timeout,
)
from orchestrator_graph import integrate
from orchestrator_graph_costs import costs
from orchestrator_diagnostics import check_summary
from orchestrator_isolation import DockerIsolation
from orchestrator_summary import graph_findings


class SeriesItem(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,64}$')
    goal: str = Field(min_length=1, max_length=16000)
    files: list[str] = Field(min_length=1)
    checks: list[str] = Field(min_length=1)
    depends_on: list[str] = Field(default_factory=list)
    risk: Literal['low']
    requires_investigation: Literal[False]


class Limits(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    budget_rub: float = Field(gt=0, allow_inf_nan=False)
    max_worker_runs: int = Field(ge=1, le=100)
    max_cli_calls: int = Field(default=0, ge=0, le=64)
    max_parallel: int = Field(default=2, ge=1, le=8)
    timeout_seconds: int = Field(default=3600, ge=1, le=86400)
    auto_repair: bool = False
    single_review_per_wave: bool = False
    review_credit_threshold: float | None = Field(default=None, gt=0, allow_inf_nan=False)


def fingerprint(data):
    return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def ordered(items):
    """Reject ambiguous ownership and invalid dependencies before dispatch."""
    if not 1 <= len(items) <= 32:
        raise ValueError('Expected 1–32 graphs')
    pending = {item.id: item for item in items}
    if len(pending) != len(items):
        raise ValueError('Duplicate graph name')
    used = set()
    for item in items:
        paths = {p.casefold() for p in strings(item.files, 'files')}
        if len(paths) != len(item.files) or paths & used:
            raise ValueError('Overlapping files require replanning')
        used.update(paths)
    result = {}
    while pending:
        ready = [k for k, item in pending.items()
                 if set(item.depends_on) <= result.keys()]
        if not ready:
            raise ValueError('Missing dependency or cycle')
        for key in ready:
            result[key] = pending.pop(key)
    return list(result.values())


def series_root(jobs):
    return jobs.with_name(jobs.name + '-series')


def directory(jobs, key):
    if not re.fullmatch('[a-f0-9]{32}', key):
        raise ValueError('Invalid operation ID')
    path = series_root(jobs) / key
    if path.resolve() != path:
        raise ValueError('Redirected operation directory')
    return path


def operation(jobs, key, kind=None):
    folder = directory(jobs, key)
    data = read_object(folder / 'status.json')
    if data['id'] != key or kind and data['kind'] != kind:
        raise ValueError('Unexpected operation')
    return data


def stop_reason(folder, deadline):
    if (folder / 'cancel.requested').exists():
        return 'cancelled'
    if time() >= deadline:
        return 'timed_out'


def describe(config, repo, base_ref):
    settings = read_object(config)
    entry = configured_repositories(settings)[repo]
    path = config_path(entry['path'], config.parent, repo)
    base = resolve_base(path, 'HEAD', run_environment())
    if base_ref not in ('HEAD', base):
        raise ValueError('Use HEAD or the exact current commit')
    return settings, entry, path, base


def workflow_plan(entry, name):
    """Use a registered command or a named sequence, never client argv."""
    configured = entry[check_field(entry)]
    names = strings(entry.get('workflows', {}).get(name, [name]), 'checks')
    if len(set(names)) != len(names) or set(names) - configured.keys():
        raise ValueError('Unknown or repeated workflow check')
    for key in names:
        strings(configured[key], key)
    return dict(checks=names, digest=check_digest(entry, names))


def verify_workflow(entry, plan):
    """A workflow name can be reassigned even when all old checks still exist."""
    current = workflow_plan(entry, plan['name'])
    if current['checks'] != plan['checks'] or current['digest'] != plan['digest']:
        raise ValueError('Workflow checks changed')


def launch(config, jobs, key):
    folder = directory(jobs, key)
    args = [sys.executable, '-m', 'orchestrator_mcp', '--config',
            str(config), '--jobs-dir', str(jobs), '--run-series', key]
    opts = {'start_new_session': True}
    if os.name == 'nt':
        opts = {'creationflags': subprocess.DETACHED_PROCESS
                | subprocess.CREATE_NEW_PROCESS_GROUP}
    with (folder / 'coordinator.log').open('ab') as log:
        return subprocess.Popen(args, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, **opts)


class Operations:
    """Store an immutable request and a separate, read-only client view."""

    def __init__(self, config, jobs, write, prepare):
        self.config = config
        self.jobs = jobs
        self.write = write
        self.prepare = prepare
        self.children = {}

    def submit(self, request_id, request):
        if not re.fullmatch('[a-zA-Z0-9_-]{1,128}', request_id):
            raise ValueError('Invalid request ID')
        key = sha256(request_id.encode()).hexdigest()[:32]
        folder = directory(self.jobs, key)
        folder.mkdir(parents=True, exist_ok=True)
        with locked_config(folder / 'submit'):
            for child_id, child in list(self.children.items()):
                if child.poll() is not None:
                    self.children.pop(child_id, None)
            path = folder / 'plan.json'
            if path.exists():
                if read_object(path)['fingerprint'] != fingerprint(request):
                    raise ValueError('Request ID reused with another plan')
            else:
                plan = self.plan(request)
                plan.update(id=key, fingerprint=fingerprint(request))
                self.write(path, plan)
            plan = read_object(path)
            if not (folder / 'status.json').exists():
                state = dict(
                    id=key, kind=plan['kind'], repo=plan['repo'],
                    base_ref=plan['base_ref'], status='queued',
                    created=time(), events=[], graphs={}, costs={},
                )
                state[plan['kind'] + '_id'] = key
                state['total'] = len(plan.get('graphs', plan.get('checks', [])))
                self.write(folder / 'status.json', state)
            state = operation(self.jobs, key)
            if state['status'] in ('queued', 'running'):
                if fingerprint(read_object(self.config)) != plan['config_hash']:
                    raise ValueError('Configuration changed. Read operation by ID.')
                # Recover only on an explicit, identical request. A live
                # owner holds this lock for its whole lifetime.
                try:
                    with locked_config(folder / 'owner', blocking=False):
                        if key not in self.children:
                            self.children[key] = launch(
                                self.config, self.jobs, key,
                            )
                except BlockingIOError:
                    pass
        return key

    def plan(self, request):
        settings, entry, path, base = describe(
            self.config, request['repo'], request['base_ref'],
        )
        plan = dict(request, base_ref=base, path=str(path),
                    config_hash=fingerprint(settings))
        if request['kind'] == 'workflow':
            plan.update(workflow_plan(entry, request['name']))
            return plan
        limits = Limits(**request['limits'])
        if limits.auto_repair and not limits.max_cli_calls:
            raise ValueError('Repair requires an authorized review budget')
        items = ordered([SeriesItem(**s) for s in request['items']])
        if limits.review_credit_threshold is not None and not limits.single_review_per_wave:
            raise ValueError('A post-response threshold requires one review per wave')
        if limits.single_review_per_wave:
            reviewer = settings.get('reviewer', {})
            batch_size = reviewer.get('batch_size', 8)
            if (reviewer.get('joint') is not True or limits.auto_repair
                    or any(item.depends_on for item in items)
                    or type(batch_size) is not int or not limits.max_parallel <= batch_size <= 32
                    or limits.max_cli_calls * limits.max_parallel < len(items)):
                raise ValueError('Incompatible single-review wave limits')
        graphs = {}
        for item in items:
            graph, options = self.prepare(item, plan['repo'], base)
            graphs[item.id] = dict(plan=graph, options=options,
                                   depends_on=item.depends_on)
        rules = automation(settings, entry)
        common = automation(settings)
        cap = min(rules['task_usd'], common['task_usd'])
        reserve = Decimal(str(cap)) * Decimal(str(common['rub_per_usd']))
        isolation = entry.get('isolation') or {}
        if 'flash_budget' in isolation:
            from orchestrator_flash_budget import Policy, preflight
            policy = Policy(**isolation['flash_budget'])
            sizes = [len(g['plan']['groups']) for g in graphs.values()]
            if (isolation.get('check_feedback') is not True
                    or any(g['options']['model'] != policy.model for g in graphs.values())
                    or sum(sizes) > limits.max_worker_runs
                    or (limits.auto_repair and not policy.repairs)):
                raise ValueError('Incompatible per-request Flash plan')
            preflight(self.config, settings, request['repo'], policy, sizes, limits.budget_rub)
            plan['flash_budget'] = policy.model_dump()
            reserve = Decimal(0)
        plan.update(graphs=graphs, reserve_rub=str(reserve),
                    attempts_per_worker=rules['attempts'],
                    reviewer=settings.get('reviewer', {}).get(
                        'model', 'gpt-6.2-sol'))
        return plan

    async def start(self, request_id, request, wait_seconds):
        if not 0 <= wait_seconds <= 3600:
            raise ValueError('Invalid client wait')
        key = await asyncio.to_thread(self.submit, request_id, request)
        return await self.wait(key, request['kind'], wait_seconds)

    async def wait(self, key, kind, wait_seconds):
        """Bounded read-only wait, including after client reconnection."""
        if not 0 <= wait_seconds <= 3600:
            raise ValueError('Invalid client wait')
        until = monotonic() + wait_seconds
        while True:
            result = operation(self.jobs, key, kind)
            if result['status'] not in ('queued', 'running'):
                return result
            if monotonic() >= until:
                return result
            await asyncio.sleep(min(.2, max(0, until - monotonic())))

    def cancel(self, key, kind):
        result = operation(self.jobs, key, kind)
        if result['status'] in ('queued', 'running'):
            (directory(self.jobs, key) / 'cancel.requested').touch()
            result['cancel_requested'] = True
        return result


class Stopped(Exception):
    """Stop admitting work and preserve the evidence already collected."""


class Coordinator:
    def __init__(self, ops, key, graphs, drive, review, repair, cancel):
        self.ops = ops
        self.folder = directory(ops.jobs, key)
        self.plan = read_object(self.folder / 'plan.json')
        self.key = key
        self.graphs = graphs
        self.drive = drive
        self.review = review
        self.repair = repair
        self.cancel = cancel
        self.limits = self.plan['limits']

    def save(self, event, **details):
        self.state['events'].append(dict(at=time(), event=event, **details))
        self.state['elapsed_seconds'] = round(time() - self.state['created'], 3)
        self.ops.write(self.folder / 'status.json', self.state)

    def stopped(self):
        reason = stop_reason(self.folder, self.deadline)
        if reason:
            return reason
        try:
            if fingerprint(read_object(self.ops.config)) != self.plan['config_hash']:
                return 'configuration_changed'
        except (OSError, ValueError):
            return 'configuration_changed'

    def guard(self):
        reason = self.stopped()
        if reason:
            raise Stopped(reason)
        settings, entry, path, _ = describe(
            self.ops.config, self.plan['repo'], self.plan['base_ref'],
        )
        if (str(path) != self.plan['path']
                or fingerprint(settings) != self.plan['config_hash']):
            raise Stopped('configuration_changed')
        return settings, entry, path

    def review_binding(self, graph):
        """One private session for independent, pre-authorized graphs of this series."""
        self.guard()
        if (graph['options'].get('series_id') != self.key
                or graph['repo'] != self.plan['repo']
                or graph['base_ref'] != self.plan['base_ref']):
            raise Stopped('review_scope_changed')
        files = sorted(path for item in self.plan['items'] for path in item['files'])
        matched = [name for name, row in self.state['graphs'].items()
                   if row.get('graph_id') == graph['graph_id']]
        if len(matched) != 1:
            raise Stopped('review_scope_changed')
        spec = self.plan['graphs'][matched[0]]
        if (graph['options'] != dict(spec['options'], series_id=self.key,
                                     head=self.plan['base_ref'])
                or [(n['id'], n['files'], n['depends_on']) for n in graph['groups']]
                != [(n['id'], n['files'], n['depends_on']) for n in spec['plan']['groups']]):
            raise Stopped('review_scope_changed')
        return files, fingerprint([self.key, self.plan])

    async def workflow(self):
        settings, entry, repo = self.guard()
        check = workflow_plan(entry, self.plan['name'])
        if check['digest'] != self.plan['digest']:
            raise Stopped('configuration_changed')
        commands = entry[check_field(entry)]
        checks = {name: commands[name] for name in check['checks']}
        isolation = None
        if entry.get('isolation'):
            isolation = DockerIsolation(entry['isolation'], run_process)
            isolation.verify_image()
        self.save('workflow_started')
        start = monotonic()
        results = await asyncio.to_thread(
            run_baseline, repo, self.plan['base_ref'], self.folder,
            self.folder, checks, timeout(settings, 'check_timeout_seconds', 120),
            run_environment(), self.stopped, isolation,
        )
        # A registered command can legitimately be silent. Reject explicit
        # evidence of an empty suite or a damaged log even with exit code 0.
        for index, row in enumerate(results, 1):
            if row['status'] != 'passed':
                continue
            diagnostic = await asyncio.to_thread(
                check_summary, self.folder, row, f'check-baseline-{index}.log',
            )
            blockers = {'no_tests', 'truncated', 'log_changed', 'failure_footer',
                        'log_unavailable', 'unverified_log'} & set(diagnostic['issues'])
            if blockers:
                row.update(status='failed', issues=sorted(blockers))
        self.state.update(checks=results,
                          wait_seconds=round(monotonic() - start, 3))
        if self.stopped():
            return self.stopped()
        if len(results) != len(checks) or any(
                row['status'] != 'passed' for row in results):
            return 'failed'
        return 'completed'

    def refresh(self):
        paths = []
        for row in self.state['graphs'].values():
            if 'graph_id' not in row:
                continue
            path = self.graphs.path(row['graph_id'])
            paths.append(path)
            graph = read_object(path)
            if graph['options'].get('series_id') != self.key:
                raise ValueError('Graph belongs to another operation')
            row['tasks'] = [
                run['task_id'] for node in graph['groups']
                for run in [*node.get('previous', []), node]
                if run.get('task_id')
            ]
        self.state['costs'] = costs(paths)
        if 'flash_budget' in self.plan:
            from orchestrator_flash_budget import read_ledger
            entries = [r for r in read_ledger(self.ops.config).values()
                       if r.get('series') == self.key]
            usage = self.state['costs']
            usage['flash_calls'] = sum(any(e['state'] == 'sent' for e in r['events'])
                                       for r in entries)
            usage['flash_reserved_rub'] = str(sum(
                (Decimal(r['rub']) for r in entries if r['reserved']), Decimal(0)))
            if any(r['reserved'] for r in entries):
                usage['cost_incomplete'] = True
        if self.state.get('uncertain_call'):
            self.state['costs']['cost_incomplete'] = True

    def reserve(self, count, cli=0):
        guarded = self.guard()
        usage = self.state['costs']
        if usage.get('cost_incomplete'):
            raise Stopped('cost_unknown')
        threshold = self.limits.get('review_credit_threshold')
        if threshold is not None and usage.get('cli_credits', 0) >= threshold:
            raise Stopped('budget_exhausted')
        total = Decimal(str(usage.get('proxy_rub', 0)))
        reserve = Decimal(self.plan['reserve_rub']) * count
        if 'flash_budget' in self.plan:
            from orchestrator_flash_budget import Denied, Policy, preflight
            try:
                preflight(self.ops.config, guarded[0], self.plan['repo'],
                          Policy(**self.plan['flash_budget']), [1] * count,
                          self.limits['budget_rub'], series_id=self.key)
            except Denied as exc:
                raise Stopped('budget_exhausted') from exc
        if (('flash_budget' not in self.plan
             and total + reserve > Decimal(str(self.limits['budget_rub'])))
                or usage.get('worker_runs', 0) + count
                > self.limits['max_worker_runs']
                or self.state['cli_reserved'] + cli
                > self.limits['max_cli_calls']):
            raise Stopped('budget_exhausted')
        # CLI reservations are conservative, including cache hits.
        self.state['cli_reserved'] += cli
        self.save('reserved', workers=count, rub=str(reserve), cli=cli)

    def base_for(self, name):
        specs = self.plan['graphs']
        parents = set(specs[name]['depends_on'])
        if not parents:
            return self.plan['base_ref']
        for key in reversed(specs):
            if key in parents:
                parents.update(specs[key]['depends_on'])
        nodes = []
        for key in specs:
            if key not in parents:
                continue
            row = self.state['graphs'][key]
            path = self.graphs.path(row['graph_id'])
            graph = read_object(path)
            decision = read_object(path.parent / 'decision.json')
            if (graph['cancelled'] or decision['status'] != 'accepted'
                    or decision['requires_review']
                    or decision['patch_sha256'] != row['patch_sha256']
                    or decision['tasks'] != row['tasks_current']
                    or decision['tasks'] != [
                        n.get('task_id') for n in graph['groups']]
                    or any(n['state'] != 'accepted' for n in graph['groups'])):
                raise Stopped('predecessor_changed')
            nodes.extend(graph['groups'])
        return integrate(Path(self.plan['path']), self.plan['base_ref'],
                         nodes, self.folder)

    def create(self, key):
        spec = self.plan['graphs'][key]
        base = self.base_for(key)
        plan = dict(deepcopy(spec['plan']), base_ref=base)
        options = dict(spec['options'], series_id=self.key,
                       head=self.plan['base_ref'])
        graph_id = self.graphs.create(plan, options, 1)
        row = self.state['graphs'][key]
        row.update(graph_id=graph_id, status='running', base_ref=base)
        self.save('graph_created', name=key, graph_id=graph_id)

    def verdict(self, row, result):
        status = result['status']
        if status == 'accepted' and result.get('requires_review', True):
            status = 'needs_review'
        row['status'] = status
        row.pop('findings', None)
        if status != 'accepted':
            findings = graph_findings(result)
            if findings:
                row['findings'] = findings
        if result.get('patch_sha256'):
            row['patch_sha256'] = result['patch_sha256']
        if 'checks' in result:
            row['checks'] = result['checks']
        graph = read_object(self.graphs.path(row['graph_id']))
        row['tasks_current'] = [n.get('task_id') for n in graph['groups']]
        self.refresh()
        self.save('verdict', graph_id=row['graph_id'], status=status,
                  patch_sha256=row.get('patch_sha256'),
                  tasks=row['tasks_current'])

    async def wave(self, batch):
        rows = self.state['graphs']
        self.reserve(sum(len(self.plan['graphs'][k]['plan']['groups'])
                         for k in batch))
        for key in batch:
            self.create(key)
        active = {rows[k]['graph_id']: rows[k] for k in batch}
        ready = {}
        waited = 0.0
        while active:
            self.guard()
            for graph_id, row in list(active.items()):
                result = await self.drive(graph_id, 0, True)
                if result['status'] == 'running':
                    tasks = [node['task_id'] for node in result['nodes']
                             if node.get('task_id')]
                    if tasks != row.get('tasks'):
                        row['tasks'] = tasks
                        self.save('workers_started', graph_id=graph_id,
                                  tasks=tasks)
                    continue
                del active[graph_id]
                self.verdict(row, result)
                if row['status'] == 'ready_for_review':
                    ready[graph_id] = row
            if active:
                started = monotonic()
                await asyncio.sleep(.2)
                waited += monotonic() - started
        self.refresh()
        self.save('wave_finished', names=batch, wait_seconds=round(waited, 3))
        self.guard()
        if self.state['costs']['cost_incomplete']:
            raise Stopped('cost_unknown')
        if not ready or not self.limits['max_cli_calls']:
            return
        patches = {k: row['patch_sha256'] for k, row in ready.items()}
        preview = await self.review(patches, False)
        self.reserve(0, preview['max_cli_calls'])
        self.save('review_started', patches=patches)
        reviewed = await self.review(patches, True)
        for key, row in ready.items():
            self.verdict(row, reviewed['results'][key])
        if self.state['costs']['cost_incomplete']:
            raise Stopped('cost_unknown')
        if self.limits['auto_repair']:
            for key, row in ready.items():
                if row['status'] != 'rework':
                    continue
                target = {key: patches[key]}
                if key not in (await self.repair(target, False))['eligible']:
                    continue
                self.reserve(1, 1)
                row['status'] = 'running'
                self.save('repair_started', patches=target)
                fixed = await self.repair(target, True)
                result = fixed['results'][key]
                if result['status'] == 'running':
                    raise Stopped('repair_timeout')
                if fixed['review']:
                    result = fixed['review']['results'][key]
                self.verdict(row, result)
                if self.state['costs']['cost_incomplete']:
                    raise Stopped('cost_unknown')

    async def series(self):
        rows = self.state['graphs']
        specs = self.plan['graphs']
        self.state.update(cli_reserved=0, limits=self.limits,
                          reviewer=self.plan['reviewer'],
                          attempts_per_worker=self.plan['attempts_per_worker'])
        for key, spec in specs.items():
            rows[key] = dict(status='waiting', model=spec['options']['model'],
                             depends_on=spec['depends_on'])
        while True:
            ready = []
            for key, row in rows.items():
                if row['status'] != 'waiting':
                    continue
                parents = [rows[k]['status'] for k in row['depends_on']]
                if any(s not in ('accepted', 'waiting') for s in parents):
                    row.update(status='blocked', reason='predecessor')
                elif all(s == 'accepted' for s in parents):
                    ready.append(key)
            if not ready:
                break
            cap = Decimal(self.plan['reserve_rub'])
            usage = self.state['costs']
            left = (Decimal(str(self.limits['budget_rub']))
                    - Decimal(str(usage.get('proxy_rub', 0))))
            slots = self.limits['max_worker_runs'] - usage.get('worker_runs', 0)
            if 'flash_budget' not in self.plan:
                slots = min(int(left / cap), slots)
            batch = []
            for key in ready[:self.limits['max_parallel']]:
                size = len(specs[key]['plan']['groups'])
                if size > slots:
                    break
                batch.append(key)
                slots -= size
            if not batch:
                raise Stopped('budget_exhausted')
            await self.wave(batch)
        self.guard()
        if self.state['costs']['completed'] != len(rows):
            return 'incomplete'
        return ('completed' if all(r['status'] == 'accepted'
                                   for r in rows.values()) else 'incomplete')

    async def reconcile(self):
        """Recover receipts only. Never replay a possibly paid operation."""
        rows = self.state['graphs']
        self.refresh()
        if (set(rows) == set(self.plan.get('graphs', {})) and rows
                and self.state['costs']['completed'] == len(rows)
                and not self.state['costs']['cost_incomplete']):
            for row in rows.values():
                path = self.graphs.path(row['graph_id'])
                self.verdict(row, read_object(path.parent / 'decision.json'))
            return 'completed'
        return 'uncertain'

    async def stop_children(self):
        active = {r['graph_id']: r for r in self.state['graphs'].values()
                  if r['status'] == 'running'}
        for _ in range(100):
            for key, row in list(active.items()):
                graph = await asyncio.to_thread(self.cancel, key)
                if not any(n['state'] in ('queued', 'running')
                           for n in graph['groups']):
                    row['status'] = 'cancelled'
                    del active[key]
            if not active:
                return
            await asyncio.sleep(.2)
        raise Stopped('uncertain')

    async def run(self):
        with locked_config(self.folder / 'owner'):
            self.state = operation(self.ops.jobs, self.key)
            stage = self.state['status']
            if stage not in ('queued', 'running'):
                return
            self.deadline = (self.state['created']
                             + self.limits['timeout_seconds'])
            self.state['status'] = 'running'
            self.save('recovery' if stage == 'running' else 'started')
            status = 'uncertain'
            try:
                if stage == 'running':
                    status = await self.reconcile()
                elif self.plan['kind'] == 'workflow':
                    status = await self.workflow()
                else:
                    status = await self.series()
            except Stopped as exc:
                status = str(exc)
            except Exception as exc:
                self.state['uncertain_call'] = True
                status = self.stopped() or 'uncertain'
                self.save('interrupted', error=type(exc).__name__)
            if status != 'completed' and self.state['graphs']:
                try:
                    await self.stop_children()
                    self.refresh()
                except Exception as exc:
                    self.save('stop_unconfirmed', error=type(exc).__name__)
                    status = 'uncertain'
            if status != 'uncertain' and self.stopped():
                status = self.stopped()
            if status == 'uncertain' and self.state['graphs']:
                self.state['costs']['cost_incomplete'] = True
            for row in self.state['graphs'].values():
                if row['status'] == 'waiting':
                    row.update(status='blocked', reason=status)
            self.state['status'] = status
            self.save('finished', status=status)
