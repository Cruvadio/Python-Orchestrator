"""Persistent scheduling and isolated bases for reviewed task graphs."""

from hashlib import sha256
import json
from pathlib import Path
from subprocess import SubprocessError
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from orchestrator import (
    check_digest, config_path, configured_repositories, git, locked_config,
    read_object, resolve_base, run_baseline, run_environment, run_process,
    timeout,
)
from orchestrator_isolation import DockerIsolation
from orchestrator_review import archive


ACTIVE = {'queued', 'running'}
FAILED = {'failed', 'rejected', 'cancelled', 'local', 'blocked'}


def integrate(repo, original, nodes, directory):
    """Replay approved patches in order without changing a branch or index."""
    nodes = list(nodes)
    if not nodes:
        return original
    with TemporaryDirectory(dir=directory) as tmp:
        env = dict(run_environment(), GIT_INDEX_FILE=str(Path(tmp) / 'index'))
        env.update(GIT_AUTHOR_DATE='2000-01-01T00:00:00Z',
                   GIT_COMMITTER_DATE='2000-01-01T00:00:00Z')
        git(repo, 'read-tree', original, env=env)
        patch = Path(tmp) / 'approved.patch'
        for node in nodes:
            path = Path(node['report_path'])
            report = read_object(path)
            if report['patch_sha256'] != node['digest']:
                raise ValueError('Approved predecessor patch changed')
            patch.write_bytes(archive(path.parent, report))
            git(repo, 'apply', '--cached', '--whitespace=nowarn',
                str(patch), env=env)
        tree = git(repo, 'write-tree', env=env).decode().strip()
        return git(
            repo, '-c', 'user.name=Task Orchestrator',
            '-c', 'user.email=orchestrator@localhost', 'commit-tree',
            tree, '-p', original, '-m', 'Reviewed task graph inputs',
            env=env,
        ).decode().strip()


def graph_digest(graph):
    """Local summary without prompts, logs, worktree paths or raw diffs."""
    nodes = []
    cost = 0
    unknown = False
    for group in graph['groups']:
        state = group['state']
        node = dict(id=group['id'], state=state)
        if group.get('recheck'):
            node['recheck'] = group['recheck']
        if group.get('repair'):
            node['repair'] = group['repair']
        if group.get('previous'):
            node['previous_tasks'] = [r['task_id'] for r in group['previous']]
            for prior in group['previous']:
                saved = read_object(Path(prior['report_path']))
                cost += saved.get('cost_rub') or 0
                unknown |= bool(saved.get('cost_incomplete') or saved.get('cost_rub') is None)
        if group.get('task_id'):
            node['task_id'] = group['task_id']
        if group.get('report_path'):
            report = read_object(Path(group['report_path']))
            if report.get('quality'):
                from orchestrator_quality import brief
                node['quality'] = brief(report['quality'])
            attempts = report.get('attempts', [])
            for key in ('escalation', 'prior_failures', 'test_cases', 'feedback'):
                if key in report:
                    node[key] = report[key]
            node['attempts'] = len(attempts)
            last = attempts[-1] if attempts else report.get('baseline') or {}
            node['checks'] = {c['name']: c['status']
                              for c in last.get('checks', [])}
            if last.get('regressions'):
                node['regressions'] = {c['name']: c['status']
                                       for c in last['regressions']}
            node['changes'] = report.get('diff_stat', '')[:400]
            if state == 'ready_for_review':
                node['patch_sha256'] = report.get('patch_sha256')
            cost += report.get('cost_rub') or 0
            unknown |= bool(report.get('cost_incomplete')
                            or report.get('cost_rub') is None)
            if state == 'failed':
                node['outcome'] = report['status']
            if state == 'failed' and attempts:
                node['issues'] = attempts[-1].get('diagnostics', [])[:3]
        elif group.get('task_id'):
            unknown = True
        nodes.append(node)
    states = {n['state'] for n in nodes}
    if graph['cancelled']:
        status = 'cancelled'
    elif states & ACTIVE:
        status = 'running'
    elif 'ready_for_review' in states:
        status = 'needs_review'
    elif states == {'accepted'}:
        status = 'accepted'
    else:
        status = 'incomplete'
    return dict(graph_id=graph['graph_id'], status=status, nodes=nodes,
                cost_rub=round(cost, 6), cost_incomplete=unknown,
                requires_review=True)


def review_digest(entry):
    shared = entry.get('graph_shared_regressions', [])
    if not isinstance(shared, list) or not all(
        isinstance(k, str) and len(k) == 64 and all(c in '0123456789abcdef' for c in k)
        for k in shared
    ):
        raise ValueError('Expected full regression SHA-256 identifiers')
    mapping = entry.get('graph_review_checks', {})
    if not isinstance(mapping, dict):
        raise ValueError('Expected graph_review_checks mapping')
    verified = entry.get('graph_verified_cases', [])
    if not isinstance(verified, list) or not all(
        isinstance(k, str) and len(k) == 64 and all(c in '0123456789abcdef' for c in k)
        for k in verified
    ):
        raise ValueError('Expected full verified case SHA-256 identifiers')
    cases = entry.get('graph_shared_cases', [])
    sources = entry.get('graph_test_files', {})
    if not isinstance(cases, list) or not all(
        isinstance(k, str) and len(k) == 64 and all(c in '0123456789abcdef' for c in k)
        for k in cases
    ):
        raise ValueError('Expected full case SHA-256 identifiers')
    if not isinstance(sources, dict) or any(
        not isinstance(v, list) or not all(isinstance(p, str) for p in v)
        for v in sources.values()
    ):
        raise ValueError('Expected graph_test_files mapping to lists of paths')
    probes = entry.get('graph_review_probes', [])
    from orchestrator_cases import digest
    if (not isinstance(probes, list) or len(probes) > 8
            or any(not isinstance(p, dict) or digest(p) not in verified for p in probes)):
        raise ValueError('Expected up to eight verified graph review probes')
    if mapping or shared or cases or sources or verified:
        policy = [mapping, entry.get('graph_auto_files', [])]
        if shared:
            policy.append(sorted(shared))
        if cases or sources:
            policy.append(dict(cases=sorted(cases), sources=sources))
        if verified:
            policy.append(dict(verified=sorted(verified)))
        if probes:
            policy.append(dict(probes=probes))
        return sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()


def final_checks(config, graph, directory, *, probe=None, cancelled=None):
    """Test the union, including changes from independent siblings."""
    settings = read_object(config)
    entry = configured_repositories(settings)[graph['repo']]
    opts = graph['options']
    repo = Path(opts['path'])
    env = run_environment()
    base = graph['base_ref']
    if (graph['cancelled'] or not graph['groups']
            or any(n['state'] != 'accepted' for n in graph['groups'])
            or resolve_base(repo, 'HEAD', env) != opts.get('head', base)
            or config_path(entry['path'], config.parent, 'repo') != repo
            or any(set(node['files']) - set(entry.get('worker_files') or [])
                   for node in graph['groups'])
            or opts.get('review_digest') != review_digest(entry)
            or check_digest(entry, opts['checks']) != opts['digest']):
        raise ValueError('Graph or configuration changed')
    docker = DockerIsolation(entry['isolation'], run_process)
    docker.verify_image()
    for node in graph['groups']:
        report = read_object(Path(node['report_path']))
        if report['isolation_image'] != docker.image:
            raise ValueError('Docker image changed')
    tip = integrate(repo, base, graph['groups'], directory)
    checks = {k: entry['container_checks'][k] for k in opts['checks']}
    from orchestrator_graph_review import extra_checks
    extra = extra_checks(config, graph, entry)
    if checks.keys() & extra.keys():
        raise ValueError('Reserved graph check name')
    checks.update(extra)
    if probe is not None:
        checks = {'reproduction': probe}
    return run_baseline(
        repo, tip, directory, directory, checks,
        timeout(settings, 'check_timeout_seconds', 120), env,
        isolation=docker, cancelled=cancelled,
    )


class Graphs:
    def __init__(self, directory, write):
        self.directory = directory
        self.write = write

    def path(self, graph_id):
        if UUID(graph_id).hex != graph_id:
            raise ValueError('Invalid graph ID')
        return self.directory / graph_id / 'graph.json'

    def create(self, plan, options, parallel):
        graph_id = uuid4().hex
        path = self.path(graph_id)
        path.parent.mkdir(parents=True)
        for group in plan['groups']:
            group.pop('submission', None)
            if group['state'] != 'local':
                group.update(state='waiting', reason=None)
        self.write(path, dict(plan, graph_id=graph_id, options=options,
                              parallel=parallel, cancelled=False))
        return graph_id

    @staticmethod
    def refresh(graph, status):
        for node in graph['groups']:
            if node['state'] not in ACTIVE:
                continue
            try:
                current = status(node['task_id'])
            except (ValueError, OSError):
                # Submission may have been interrupted. Keep its assigned
                # ID and never automatically issue another paid request.
                node.update(state='failed', reason='Submission interrupted')
                continue
            state = current['state']
            if state == 'finished':
                state = current['outcome']
                if current.get('report_path'):
                    node['report_path'] = current['report_path']
                if state not in ('ready_for_review', 'cancelled'):
                    node['reason'] = state
                    state = 'failed'
            node['state'] = state

    def retry(self, graph_id, node_id, task_id, status, launch, regression_names=None,
              *, preserve_dependents=False, reviewed_rule=None, reviewed_digest=None,
              confirmed=None):
        """Only explicit retries may replace a finished worker."""
        def requeue(graph):
            nodes = {n['id']: n for n in graph['groups']}
            node = nodes.get(node_id)
            if (graph['cancelled'] or not node or node.get('task_id') != task_id
                    or not node.get('report_path')
                    or not (graph['options']['flash_only'] or graph['options'].get('allow_pro_on_repeat'))
                    or any(n['state'] in ACTIVE or n['state']=='waiting' for n in nodes.values())
                    or any(nodes[p]['state']!='accepted' for p in node['depends_on'])):
                raise ValueError('Stale or nonterminal graph retry')
            report = read_object(Path(node['report_path']))
            if confirmed is not None:
                directory = self.path(graph_id).parent
                result = read_object(directory / 'review.json')
                decision = read_object(directory / 'decision.json')
                item = result.get('counterexamples', {}).get(node_id, {})
                marker = directory / 'automatic-repair.json'
                if (marker.exists() or node.get('previous') or node['state'] != 'accepted'
                        or confirmed['task_id'] != task_id or confirmed['node_id'] != node_id
                        or result.get('status') != 'rework'
                        or result.get('patch_sha256') != confirmed['patch_sha256']
                        or decision.get('patch_sha256') != confirmed['patch_sha256']
                        or decision.get('rejected') != [node_id]
                        or decision.get('repairs', {}).get(node_id) != confirmed['rule']
                        or item.get('status') != 'confirmed'
                        or item.get('id') != confirmed['case_id']):
                    raise ValueError('Stale or repeated automatic repair')
            if report.get('cost_incomplete') or report.get('cost_rub') is None:
                raise ValueError('Resolve unknown cost before retrying')
            if reviewed_rule is not None:
                from orchestrator_graph_costs import HINTS
                if (node['state'] != 'accepted' or reviewed_rule not in HINTS
                        or not reviewed_digest or reviewed_digest != node.get('digest')
                        or report.get('patch_sha256') != reviewed_digest):
                    raise ValueError('Review the exact accepted package before reporting a defect')
                archive(Path(node['report_path']).parent, report)
                node['repair'] = reviewed_rule
            elif node['state'] == 'accepted':
                receipt = read_object(self.path(graph_id).parent/'decision.json')
                if receipt['tasks'] != [n.get('task_id') for n in nodes.values()]:
                    raise ValueError('Stale graph decision')
                failures = {name for name, value in receipt['checks'].items()
                            if value == 'failed'}
                owned = set(report.get('regression_ids', []))
                if regression_names:
                    owned.update(regression_names(graph, node))
                owned.update('extended:'+f for f in node['files'])
                if not failures & owned and node_id not in receipt['rejected']:
                    raise ValueError('No failure for this package')
                node['repair'] = receipt.get('repairs', {}).get(node_id, 'contract')
            elif node['state'] not in ('failed', 'rejected'):
                raise ValueError('No failed package')
            elif node['state'] == 'rejected':
                issues = (report.get('quality') or {}).get('issues', [])
                node['repair'] = ('digits' if any(i.get('rule') == 'digit_limit' for i in issues)
                                  else 'contract')
            affected = {node_id}
            for child in graph['groups']:
                if affected.intersection(child['depends_on']):
                    if (preserve_dependents and child['state'] in ('accepted', 'recheck')
                            and child.get('task_id') and child.get('report_path') and child.get('digest')):
                        child.update(state='recheck', recheck={'status': 'pending'})
                        affected.add(child['id'])
                        continue
                    if child['state'] != 'blocked' or child.get('task_id'):
                        raise ValueError('Dependent work already exists')
                    affected.add(child['id'])
                    child.update(state='waiting', reason=None)
            if confirmed is not None:
                self.write(marker, {'request': confirmed, 'review': result, 'decision': decision})
            node.setdefault('previous', []).append({
                key: node.pop(key) for key in ('task_id','report_path')
            })
            node.pop('digest', None)
            node.pop('automatic', None)
            verification = node.pop('recheck', None)
            if verification:
                node['history_start'] = len(node['previous'])
                if verification['status'] == 'failed' and not reviewed_rule:
                    node['repair'] = 'integration'
            node.update(state='waiting', reason=None)
        return self.tick(graph_id, status, launch, requeue)

    def tick(self, graph_id, status, launch, action=None, *, recheck=None):
        path = self.path(graph_id)
        if not path.is_file():
            raise ValueError('Unknown graph')
        with locked_config(path):
            graph = read_object(path)
            self.refresh(graph, status)
            if action:
                action(graph)
            self.write(path, graph)
            if graph['cancelled']:
                return graph
            nodes = {node['id']: node for node in graph['groups']}
            slots = graph['parallel'] - sum(
                node['state'] in ACTIVE for node in nodes.values()
            )
            for node in nodes.values():
                if node['state'] == 'recheck' and recheck:
                    if all(nodes[p]['state'] == 'accepted' for p in node['depends_on']):
                        node['recheck'] = recheck(graph, node)
                        if node['recheck']['status'] == 'passed':
                            node.update(state='accepted', reason=None)
                        elif node['recheck']['status'] == 'failed':
                            node.update(state='failed', reason='Dependency checks failed')
                        self.write(path, graph)
                    continue
                if node['state'] != 'waiting':
                    continue
                parents = [nodes.get(key) for key in node['depends_on']]
                if any(p is None or p['state'] in FAILED for p in parents):
                    node.update(state='blocked', reason='Prerequisite stopped')
                    continue
                if slots <= 0 or any(
                    p['state'] != 'accepted' for p in parents
                ):
                    continue
                node.update(state='queued', task_id=uuid4().hex)
                self.write(path, graph)
                try:
                    node['state'] = launch(graph, node)['state']
                except (ValueError, OSError, SubprocessError) as exc:
                    node.update(state='failed', reason=str(exc))
                if node['state'] in ACTIVE:
                    slots -= 1
                self.write(path, graph)
            self.write(path, graph)
            return graph
