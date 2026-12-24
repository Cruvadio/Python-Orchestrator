"""Synthetic project cases only. Never open a configured working checkout."""

import ast
import json
import re
import sys
from unittest.mock import patch

from orchestrator import git, log_seal, run_checks, run_environment
from orchestrator_checkpoints import Checkpoints, Notes
from orchestrator_diagnostics import summarize
from orchestrator_index import inspect_related, local_paths, refresh
from orchestrator_series import Coordinator, SeriesItem, ordered
from orchestrator_summary import payload_size, response


GETBI = {
    'columns.py': '''def headers(cells):
    names = [str(x).strip() if x is not None else '' for x in cells]
    if not all(names) or len(set(names)) != len(names):
        raise ValueError('bad header')
    return names
''',
    'workbook.py': '''from columns import headers


def sheet(rows):
    keys = headers(rows[0])
    return [dict(zip(keys, row, strict=True)) for row in rows[1:]]
''',
    'test_workbook.py': '''from workbook import sheet


def test_values():
    assert sheet([[' total ', 'item'], [0, None]]) == [{'total': 0, 'item': None}]
    assert sheet([['item', 'total']]) == []


def test_invalid():
    for rows in [[['x', ' x ']], [[None]], [['x', 'y'], [1]]]:
        try:
            sheet(rows)
        except ValueError:
            continue
        raise AssertionError('bad sheet accepted')
''',
}

INFO = {
    'source.py': '''def active(rows):
    return [row for row in rows if row['enabled']]
''',
    'cache.py': '''def latest(rows):
    return {row['key']: row['revision'] for row in rows}
''',
    'summary.py': '''def total(values):
    return sum(values.values())
''',
    'labels.py': '''def normalize(value):
    return (value or '').strip()
''',
}
SOURCES = {'getbi': GETBI, 'infoclinica': INFO}
DECOY = 'unlisted.py'
MARKER = 'outside_scope_sentinel'
MODEL = 'synthetic-codex'
CASES = {
    'getbi': ('related', 'local_tests', 'resume_short', 'resume_hour'),
    'infoclinica': ('logs', 'independent', 'dependent', 'short', 'blocked'),
}
COMMAND = [sys.executable, '-I', '-B', '-S', '-c']
IMPORT = 'import sys; sys.path.insert(0, "."); '
TESTS = {
    'values': 'from test_workbook import test_values; test_values()',
    'invalid': 'from test_workbook import test_invalid; test_invalid()',
}
PACKETS = {
    'source': "from source import active; assert active([{'enabled': False}]) == []",
    'cache': "from cache import latest; assert latest([{'key': 'A', 'revision': 2}]) == {'A': 2}",
    'summary': "from summary import total; assert total({'A': 2, 'B': 1}) == 3",
    'labels': "from labels import normalize; assert normalize(None) == ''",
}


class Halt(Exception):
    """Stop the pilot on any unexpected discrepancy, without exporting data."""


def require(condition, reason):
    if not condition:
        raise Halt(reason)


def command(folder, *args):
    return git(folder, '-c', 'core.autocrlf=false', '-c', 'core.fsmonitor=false',
               '-c', 'core.hooksPath=disabled-hooks', *args, env=run_environment())


class Workspace:
    """A fresh orphan worktree. The Git tree in the index replaces a base commit."""

    def __init__(self, base, project, name):
        self.project = project
        self.path = base / name
        self.output = base / (name + '-receipts')
        self.output.mkdir()
        self.files = SOURCES[project]
        self.reads = set()
        command(base, 'worktree', 'add', '--orphan', '-b', name, str(self.path))
        for filename, code in {**self.files, DECOY: MARKER + ' = True\n'}.items():
            (self.path / filename).write_bytes(code.encode())
        command(self.path, 'add', '--', *self.files, DECOY)
        self.base = command(self.path, 'write-tree').decode().strip()
        self.tree = {}
        for row in command(self.path, 'ls-files', '--stage').splitlines():
            _, oid, _, path = row.decode().split()
            self.tree[path] = oid
        self.entry = dict(path=str(self.path), index_files=list(self.files),
                          worker_files=[], checks={'regression': ['offline']})
        self.allowed = local_paths(self.entry, self.tree)
        require(self.allowed == set(self.files), 'scope_changed')

    def read(self, name):
        require(name in self.allowed, 'scope_violation')
        path = self.path / name
        require(path.resolve() == path, 'scope_violation')
        self.reads.add(name)
        return path.read_text(encoding='utf-8')

    def verify(self):
        require(self.reads <= set(self.files), 'scope_violation')
        require(not command(self.path, 'diff', '--no-ext-diff', '--no-textconv',
                            '--binary', self.base), 'unexpected_diff')
        require(command(self.path, 'write-tree').decode().strip() == self.base,
                'staged_change')
        require({p.name for p in self.path.iterdir()}
                == {*self.files, DECOY, '.git'}, 'unexpected_file')
        require(not command(self.path, 'for-each-ref'), 'unexpected_commit')

    def checks(self, scripts, label):
        commands = {k: [*COMMAND, IMPORT + code] for k, code in scripts.items()}
        return run_checks(commands, self.path, self.output, label, 15, run_environment())

    def regressions(self):
        suite = TESTS if self.project == 'getbi' else PACKETS
        checks = self.checks({'all': '; '.join(suite.values())}, 'regression')
        require(checks[0]['status'] == 'passed' and checks[0]['exit_code'] == 0,
                'regression_failed')


def related(ws, trial):
    target = 'workbook.py'
    if trial:
        docs, _ = refresh(ws.output / 'index', ws.path, ws.tree, ws.allowed)
        require(set(docs) == ws.allowed, 'index_scope')
        page = inspect_related(docs, {k: ws.tree[k] for k in ws.allowed},
                               'sheet headers', [target], 4, 12)
        items = {x['file']: x for x in page['files']}
        require(set(items) == ws.allowed and not page['partial'], 'partial_index')
        root = items[target]
        links = sorted(set(root['imports'] + root['tests']))
        definitions = sorted(d['name'] for x in items.values() for d in x['definitions'])
        pages = [('work', payload_size(page))]
    else:
        modules = {name: ws.read(name) for name in sorted(ws.allowed)}
        trees = {k: ast.parse(v) for k, v in modules.items()}
        links = sorted(k for k, tree in trees.items() if k != target and any(
            isinstance(n, ast.ImportFrom) and n.module == 'workbook'
            for n in tree.body))
        links += [n.module + '.py' for n in trees[target].body
                  if isinstance(n, ast.ImportFrom)]
        definitions = sorted(n.name for tree in trees.values() for n in tree.body
                             if isinstance(n, ast.FunctionDef))
        pages = [('work', len(v.encode())) for v in modules.values()]
    require(sorted(links) == ['columns.py', 'test_workbook.py']
            and definitions == ['headers', 'sheet', 'test_invalid', 'test_values'],
            'missing_relationship')
    return dict(links=len(links), definitions=len(definitions)), pages


def local_tests(ws, trial):
    if trial:
        rows = ws.checks(TESTS, 'workflow')
        pages = [('work', payload_size([dict(name=r['name'], status=r['status'],
                                             exit_code=r['exit_code']) for r in rows]))]
    else:
        rows = [ws.checks({k: v}, k)[0] for k, v in TESTS.items()]
        pages = [('work', payload_size(r)) for r in rows]
    require([r['name'] for r in rows] == list(TESTS)
            and all(r['status'] == 'passed' and r['exit_code'] == 0 for r in rows),
            'test_failure')
    return dict(passed=len(rows)), pages


def resume(ws, trial, pause):
    notes = Notes(goal='Read worksheet columns', acceptance=['Preserve zero values'],
                  decisions=['Reject duplicate column names'], next_step='Check headers')
    if not trial:
        pages = [('work', sum(len(ws.read(k).encode()) for k in sorted(ws.allowed)))]
        names = [n.name for n in ast.parse(ws.read('columns.py')).body
                 if isinstance(n, ast.FunctionDef)]
        decisions = notes.decisions
    else:
        config = ws.output / 'config.json'
        config.write_text(json.dumps({'repositories': {'getbi': ws.entry}}),
                          encoding='utf-8')

        def write(path, data):
            path.write_text(json.dumps(data), encoding='utf-8')

        store = Checkpoints(config, ws.output / 'jobs', lambda: ws.output, write)
        # No HEAD or commits in an orphan tree. Only substitute the base lookup.
        with patch('orchestrator_checkpoints.repository_tree',
                   return_value=(ws.base, ws.tree)):
            saved = store.save('getbi', 'sheet', notes, sorted(ws.allowed),
                               ['regression'], None, None, [], None, 'related')
            key = saved['checkpoint_id']
            state = store.resume('getbi', key, pause, MODEL, True)
            page = store.context('getbi', key, ['columns.py'], ['headers'], 1000, 0)
            denied = store.context('getbi', key, [DECOY], [], 1000, 0)
        require(denied['status'] == 'unavailable' and not denied.get('items')
                and not state['authorized'], 'scope_violation')
        require(page['status'] == state['status'] == 'current'
                and not page['missing_symbols'] and page['next_offset'] is None,
                'checkpoint_changed')
        names = [item['name'] for item in page['items']]
        decisions = state['summary']['decisions']
        pages = [('save', payload_size(notes.model_dump()) + payload_size(saved)),
                 ('verify', payload_size(state)), ('reread', payload_size(page)),
                 ('work', len(ws.read('columns.py').encode()))]
    require(names == ['headers'] and decisions == notes.decisions, 'handoff_mismatch')
    return dict(symbols=1, decisions=1, pause_seconds=pause), pages


def logs(ws, trial):
    errors = [f'FAILED tests/test_cache.py::test_rows[{i}] - AssertionError: mismatch'
              for i in range(6)]
    errors += ['ERROR tests/test_cache.py::test_mapping - ValueError: missing column']
    raw = ('fixture progress\n' * 480 + '\n'.join(errors)
           + '\n6 failed, 1 error in 0.1s\n').encode()
    file = ws.output / 'check-baseline-1.log'
    file.write_bytes(raw)
    if trial:
        record = dict(name='cache', exit_code=1, status='failed',
                      log=file.name, **log_seal(file))
        report = summarize(ws.output, [record], ['cache'], 'baseline', 'failed')
        row = report['checks'][0]
        require(not report['ok'] and set(row['issues']) == {
            'nonzero_exit', 'failure_footer', 'failures', 'failed'}, 'diagnostic_incomplete')
        findings = {g['reason']: sorted(g['tests']) for g in row['groups']}
        require(all(g['count'] == len(g['tests']) for g in row['groups']),
                'diagnostic_counts')
        report.pop('python_ms')
        pages = [('work', payload_size(report))]
    else:
        findings = {}
        for test, reason in re.findall(r'^(?:FAILED|ERROR) (\S+) - (\w+):',
                                       file.read_text(encoding='utf-8'), re.M):
            findings.setdefault(reason, []).append(test)
        pages = [('work', len(raw[i:i + 4096])) for i in range(0, len(raw), 4096)]
    expected = {'AssertionError': [f'tests/test_cache.py::test_rows[{i}]'
                                   for i in range(6)],
                'ValueError': ['tests/test_cache.py::test_mapping']}
    require(findings == expected, 'diagnostic_mismatch')
    return dict(groups=len(findings), errors=7), pages


def packet_plan(case):
    parents = {}
    if case in ('dependent', 'blocked'):
        parents = {'cache': ['source'], 'summary': ['cache']}
    names = ['labels'] if case == 'short' else list(PACKETS)
    return {key: parents.get(key, []) for key in names}


def verify_packets(ws, batch, reject):
    checks = {k: PACKETS[k] for k in batch}
    if reject and 'source' in checks:
        checks['source'] += '; raise ValueError("fixture rejection")'
    records = ws.checks(checks, '-'.join(batch))
    for row in records:
        if reject and row['name'] == 'source':
            require(row['status'] == 'failed' and row['exit_code'] == 1
                    and 'ValueError: fixture rejection' in
                    (ws.output / row['log']).read_text(encoding='utf-8'),
                    'wrong_failure')
        else:
            require(row['status'] == 'passed' and row['exit_code'] == 0,
                    'packet_failed')
    return records


class OfflineSeries(Coordinator):
    """Use the production scheduler with only a local, read-only wave executor."""

    def __init__(self, ws, parents, reject):
        self.ws = ws
        self.reject = reject
        items = ordered([SeriesItem(
            id=k, goal='Verify synthetic ' + k, files=[k + '.py'],
            checks=[k], depends_on=deps, risk='low', requires_investigation=False,
        ) for k, deps in parents.items()])
        self.plan = dict(
            graphs={item.id: dict(depends_on=item.depends_on,
                                  options=dict(model=MODEL), plan=dict(groups=[{}]))
                    for item in items},
            reserve_rub='1', attempts_per_worker=1, reviewer='simulation',
        )
        self.limits = dict(max_parallel=4, max_worker_runs=len(items),
                           budget_rub=len(items))
        self.state = dict(
            id='0' * 32, repo=ws.project, base_ref=ws.base, kind='series',
            graphs={}, events=[], costs=dict(worker_runs=0, completed=0, proxy_rub=0),
        )
        self.reviews = []

    def guard(self):
        require(self.state['costs']['worker_runs'] <= self.limits['max_worker_runs'],
                'worker_limit')

    async def wave(self, batch):
        rows = self.state['graphs']
        require(all(rows[k]['status'] == 'waiting'
                    and all(rows[p]['status'] == 'accepted' for p in rows[k]['depends_on'])
                    for k in batch), 'unexpected_dispatch')
        records = verify_packets(self.ws, batch, self.reject)
        review_bytes = 0
        for record in records:
            key = record['name']
            ok = record['status'] == 'passed'
            rows[key].update(status='accepted' if ok else 'failed',
                             checks={key: record['status']})
            self.state['costs']['worker_runs'] += 1
            self.state['costs']['completed'] += int(ok)
            self.state['costs']['proxy_rub'] += 1
            if ok:
                review_bytes += len(self.ws.read(key + '.py').encode())
        if review_bytes:
            self.reviews.append(('cli', review_bytes))
        self.state['events'].append(dict(batch=batch))


async def packets(ws, trial, case):
    parents = packet_plan(case)
    reject = case == 'blocked'
    expected = dict.fromkeys(parents, 'accepted')
    if reject:
        expected.update(source='failed', cache='blocked', summary='blocked')
    if trial:
        runner = OfflineSeries(ws, parents, reject)
        state = runner.state
        state['status'] = await runner.series()
        require(state['status'] == ('incomplete' if reject else 'completed'),
                'wrong_series_status')
        statuses = {k: v['status'] for k, v in state['graphs'].items()}
        waves = [row['batch'] for row in state['events']]
        wanted = {
            'independent': [list(PACKETS)], 'short': [['labels']],
            'dependent': [['source', 'labels'], ['cache'], ['summary']],
            'blocked': [['source', 'labels']],
        }
        require(waves == wanted[case], 'wrong_wave_order')
        summary = response(state)
        if reject:
            blocked = {r.get('name') for r in summary['blockers']
                       if r.get('status') == 'blocked'}
            require(blocked == {'cache', 'summary'}, 'missing_blocker')
        pages = [('submit', payload_size(parents)), *runner.reviews,
                 ('review', payload_size(summary))]
    else:
        statuses, pages = {}, []
        for key, deps in parents.items():
            if any(statuses[p] != 'accepted' for p in deps):
                statuses[key] = 'blocked'
                continue
            pages.append(('work', len(ws.read(key + '.py').encode())))
            record, = verify_packets(ws, [key], reject)
            pages.append(('verify', payload_size(record)))
            statuses[key] = 'accepted' if record['status'] == 'passed' else 'failed'
    require(statuses == expected, 'packet_outcome')
    return dict(accepted=list(statuses.values()).count('accepted'),
                blocked=list(statuses.values()).count('blocked'),
                failed=list(statuses.values()).count('failed'),
                total=len(statuses)), pages


async def exercise(ws, case, trial):
    require(case in CASES[ws.project], 'project_mismatch')
    if case == 'related':
        return related(ws, trial)
    if case == 'local_tests':
        return local_tests(ws, trial)
    if case.startswith('resume_'):
        return resume(ws, trial, 60 if case == 'resume_short' else 3600)
    if case == 'logs':
        return logs(ws, trial)
    return await packets(ws, trial, case)
