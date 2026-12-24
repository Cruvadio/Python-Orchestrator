"""Revision-scoped Python metadata. No imports or execution of indexed code."""

import ast
from collections import defaultdict
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
from pathlib import PurePosixPath
import re
import sqlite3

from orchestrator import git, repository_tree, run_environment
from orchestrator_router import SENSITIVE_PATH


VERSION = 2
MAX_BYTES = 256 * 1024
MAX_HINT = 1800


def words(value):
    return {w for w in re.findall(r'[^\W_]+', value.casefold()) if len(w) > 2}


def module_name(path):
    parts = list(PurePosixPath(path).with_suffix('').parts)
    if parts[0] == 'src' and len(parts) > 1:
        parts.pop(0)
    if parts and parts[-1] == '__init__':
        parts.pop()
    return '.'.join(parts)


def is_test(path):
    stem = PurePosixPath(path).stem
    return stem.startswith('test_') or stem.endswith('_test')


def dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        head = dotted(node.value)
        if head:
            return head + '.' + node.attr
    return ''


def fixture_module(path, node):
    """Resolve a literal Path(__file__).resolve().parents[n] / ... in Git."""
    parts = []
    while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        if not (isinstance(node.right, ast.Constant)
                and isinstance(node.right.value, str)):
            return None
        parts.append(node.right.value)
        node = node.left
    if not parts:
        return None
    if (isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == 'parents'
            and isinstance(node.slice, ast.Constant)
            and type(node.slice.value) is int):
        level = node.slice.value
        node = node.value.value
    elif isinstance(node, ast.Attribute) and node.attr == 'parent':
        level = 0
        node = node.value
    else:
        return None
    parents = PurePosixPath(path).parents
    if level >= len(parents) or ast.unparse(node) not in (
        'Path(__file__)', 'Path(__file__).resolve()',
    ):
        return None
    target = parents[level].joinpath(*reversed(parts))
    if (target.is_absolute() or '..' in target.parts
            or target.suffix != '.py'):
        return None
    return module_name(target.as_posix())


class Metadata(ast.NodeVisitor):
    """Collect names and locations only. Never copy defaults or docstrings."""

    def __init__(self, path):
        self.path = path
        self.specs = {}
        self.module = module_name(path)
        self.package = self.module.split('.') if self.module else []
        if not path.endswith('__init__.py'):
            self.package = self.package[:-1]
        self.stack = []
        self.symbols = []
        self.imports = []
        self.calls = []

    def definition(self, node, kind, arguments=None):
        name = '.'.join([*(n for n, _ in self.stack), node.name])
        item = dict(name=name, kind=kind, line=node.lineno)
        if arguments is not None:
            item['parameters'] = arguments
        self.symbols.append(item)
        self.stack.append((node.name, kind))
        self.generic_visit(node)
        self.stack.pop()

    def visit_ClassDef(self, node):
        self.definition(node, 'class')

    def visit_FunctionDef(self, node):
        a = node.args
        params = [x.arg for x in a.posonlyargs + a.args]
        if a.vararg:
            params.append('*' + a.vararg.arg)
        params.extend(x.arg for x in a.kwonlyargs)
        if a.kwarg:
            params.append('**' + a.kwarg.arg)
        method = self.stack and self.stack[-1][1] == 'class'
        self.definition(node, 'method' if method else 'function', params)

    visit_AsyncFunctionDef = visit_FunctionDef

    def scope(self):
        return '.'.join(n for n, _ in self.stack)

    def visit_Import(self, node):
        for a in node.names:
            root = a.name.split('.')[0]
            self.imports.append([self.scope(), a.asname or root,
                                 a.name if a.asname else root, a.name])

    def visit_ImportFrom(self, node):
        prefix = []
        if node.level:
            if node.level > len(self.package):
                return
            prefix = self.package[:len(self.package) + 1 - node.level]
        module = '.'.join(prefix + ([node.module] if node.module else []))
        for a in node.names:
            target = f'{module}.{a.name}' if module else a.name
            self.imports.append([self.scope(), a.asname or a.name,
                                 target, target])

    def visit_Assign(self, node):
        call = node.value
        if (len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and isinstance(call, ast.Call)):
            name = node.targets[0].id
            key = self.scope(), name
            function = dotted(call.func)
            self.specs.pop(key, None)
            if (function == 'importlib.util.spec_from_file_location'
                    and len(call.args) >= 2):
                self.specs[key] = fixture_module(self.path, call.args[1])
            elif (function == 'importlib.util.module_from_spec'
                  and len(call.args) == 1):
                module = self.specs.get((self.scope(), dotted(call.args[0])))
                if module:
                    self.imports.append([self.scope(), name, module, module])
        self.generic_visit(node)

    def visit_Call(self, node):
        name = dotted(node.func)
        if name:
            self.calls.append([self.scope(), name, node.lineno])
        self.generic_visit(node)


def parse(path, data):
    try:
        index = Metadata(path)
        index.visit(ast.parse(data))
        return dict(symbols=index.symbols, imports=index.imports,
                    calls=index.calls)
    except (SyntaxError, ValueError, RecursionError, LookupError,
            OverflowError):
        return None


def read_blobs(repo, changed):
    """Use bounded batches, including on Windows, without paths in Git args."""
    env = run_environment()
    for start in range(0, len(changed), 32):
        chunk = changed[start:start + 32]
        ids = b''.join(oid.encode() + b'\n' for _, oid in chunk)
        stats = git(repo, 'cat-file', '--batch-check', env=env, data=ids)
        small = []
        for pair, row in zip(chunk, stats.splitlines(), strict=True):
            oid, kind, size = row.split()
            if oid.decode() != pair[1] or kind != b'blob':
                raise ValueError('Unexpected Git object')
            if int(size) <= MAX_BYTES:
                small.append(pair)
            else:
                yield pair[0], pair[1], None
        if not small:
            continue
        ids = b''.join(oid.encode() + b'\n' for _, oid in small)
        stream = BytesIO(git(repo, 'cat-file', '--batch', env=env, data=ids))
        for path, oid in small:
            key, kind, size = stream.readline().split()
            if key.decode() != oid or kind != b'blob':
                raise ValueError('Unexpected Git blob')
            data = stream.read(int(size))
            if stream.read(1) != b'\n':
                raise ValueError('Incomplete Git response')
            yield path, oid, parse(path, data)


def local_paths(entry, tree):
    """Local discovery grants do not extend execution permissions."""
    extra = entry.get('index_files', [])
    if not isinstance(extra, list) or not all(isinstance(p, str)
                                              for p in extra):
        raise ValueError('index_files must be a list of paths')
    return (set(extra) | set(entry.get('worker_files') or [])) & tree.keys()


def refresh(directory, repo, tree, allowed, selected=None):
    """Diff Git tree object IDs. Rebuild only changed Python records."""
    paths = {p: tree[p] for p in allowed if p in tree and p.endswith('.py')
             and not SENSITIVE_PATH.search(p)}
    wanted = paths.keys() if selected is None else paths.keys() & set(selected)
    directory.mkdir(parents=True, exist_ok=True)
    key = sha256(str(repo.resolve()).encode()).hexdigest()
    database = directory / f'{key}-v{VERSION}.sqlite3'
    with closing(sqlite3.connect(database, timeout=30)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS files '
                   '(path TEXT PRIMARY KEY, oid TEXT, metadata TEXT)')
        existing = dict(db.execute('SELECT path,oid FROM files'))
        stale = existing.keys() - paths.keys()
        db.executemany('DELETE FROM files WHERE path=?', [(p,) for p in stale])
        changed = [(p, paths[p]) for p in sorted(wanted)
                   if existing.get(p) != paths[p]]
        for path, oid, doc in read_blobs(repo, changed):
            db.execute('INSERT OR REPLACE INTO files VALUES (?,?,?)',
                       (path, oid, json.dumps(doc)))
        docs = {}
        for path in sorted(wanted):
            row = db.execute('SELECT metadata FROM files WHERE path=?',
                             (path,)).fetchone()
            doc = json.loads(row[0])
            if doc is not None:
                docs[path] = dict(doc, root=repo.name)
    return docs, dict(indexed=len(docs), refreshed=len(changed),
                      reused=len(wanted) - len(changed), removed=len(stale),
                      skipped=len(wanted) - len(docs))


def links(docs):
    """Resolve unambiguous in-scope module, symbol and self references."""
    modules = defaultdict(list)
    by_name = defaultdict(list)
    symbols = {}
    for path, doc in docs.items():
        modules[module_name(path)].append(path)
        by_name[PurePosixPath(path).stem].append(path)
        symbols[path] = {s['name'] for s in doc['symbols']}

    root = next(iter(docs.values()), {}).get('root')

    def lookup(name):
        prefix = name
        while prefix:
            if prefix in modules:
                if len(modules[prefix]) != 1:
                    return None, ''
                return modules[prefix][0], name[len(prefix):].lstrip('.')
            prefix = prefix.rpartition('.')[0]
        return None, ''

    def resolve(name):
        destination = lookup(name)
        parts = name.split('.')
        # A checkout may itself be mounted below another namespace.
        if (not destination[0] and root and root.isidentifier()
                and root in parts[:-1]):
            return lookup('.'.join(parts[parts.index(root) + 1:]))
        return destination

    edges = defaultdict(set)
    calls = defaultdict(list)
    for path, doc in docs.items():
        aliases = defaultdict(dict)
        for scope, alias, binding, target in doc['imports']:
            aliases[scope][alias] = binding
            dest, _ = resolve(target)
            if dest and dest != path:
                edges[path].add((dest, 'import'))
                edges[dest].add((path, 'imports_target'))
        for caller, name, line in doc['calls']:
            first, _, tail = name.partition('.')
            scope = caller
            dest = None
            while True:
                if first in aliases[scope]:
                    full = aliases[scope][first] + name[len(first):]
                    dest, symbol = resolve(full)
                    break
                if first in ('self', 'cls') and tail and scope:
                    dest = path
                    symbol = scope.rpartition('.')[0] + '.' + tail
                    break
                symbol = f'{scope}.{name}' if scope else name
                if symbol in symbols[path]:
                    dest = path
                    break
                if not scope:
                    break
                scope = scope.rpartition('.')[0]
            if dest and symbol in symbols[dest]:
                calls[path].append(dict(caller=caller, line=line,
                                        file=dest, symbol=symbol))
                if dest != path:
                    edges[path].add((dest, 'calls'))
                    edges[dest].add((path, 'called_by'))
        if is_test(path):
            stem = PurePosixPath(path).stem
            target = stem[5:] if stem.startswith('test_') else stem[:-5]
            matches = by_name[target]
            if len(matches) == 1:
                edges[path].add((matches[0], 'test_target'))
                edges[matches[0]].add((path, 'test_name'))
    return edges, calls


def rank(docs, paths, goal, seeds, edges):
    terms = words(goal)
    scores = {}
    for path in paths:
        names = docs.get(path, {}).get('symbols', [])
        terms_in_file = words(' '.join(s['name'] for s in names))
        scores[path] = (len(terms & words(path)) * 3
                        + len(terms & terms_in_file) * 2)
    order = sorted(paths, key=lambda p: (-scores[p], p))
    roots = seeds or {p for p in order[:3] if scores[p]}
    reasons = dict.fromkeys(seeds, 'selected')
    for root in sorted(roots):
        for other, kind in sorted(edges[root]):
            if other not in reasons:
                reasons[other] = kind
                scores[other] += 5
    return sorted((p for p in paths if scores[p] or p in seeds),
                  key=lambda p: (p not in seeds, -scores[p], p)), reasons


def suggestions(docs, paths, goal, seeds, limit):
    edges, _ = links(docs)
    matches, reasons = rank(docs, paths, goal, seeds, edges)
    return dict(candidates=[
        dict(file=p, match=reasons.get(p, 'keyword'), test=is_test(p))
        for p in matches[:limit]
    ], more=max(0, len(matches) - limit),
        partial=any(p.endswith('.py') and p not in docs for p in paths))


def inspect_file(docs, path, offset, limit, *, relations=None):
    edges, calls = relations if relations is not None else links(docs)
    records = [dict(kind='module', name=module_name(path))]
    records.extend(docs[path]['symbols'])
    records.extend(dict(kind=kind, file=other)
                   for other, kind in sorted(edges[path]))
    records.extend(dict(kind='call', **c) for c in calls[path])
    records.extend(dict(kind='caller', source=p, **c)
                   for p in sorted(calls) if p != path
                   for c in calls[p] if c['file'] == path)
    end = offset + limit
    tests = sorted({p for p, _ in edges[path] if is_test(p)})
    return dict(file=path, records=records[offset:end],
                next_offset=end if end < len(records) else None,
                tests=tests[:limit])


def inspect_related(docs, paths, goal, seeds, limit, per_file):
    """Rank once and inspect a single revision. Only expose in-scope import edges."""
    relations = links(docs)
    edges, _ = relations
    ranked, reasons = rank(docs, paths, goal, seeds, edges)
    roots = sorted(seeds) or ranked[:3]
    related = set(roots)
    for root in roots:
        related.update(p for p, _ in edges[root])
    order = [p for p in dict.fromkeys([*roots, *sorted(related - set(roots)), *ranked])
             if p in docs]
    items = []
    skipped = sorted(set(paths) - docs.keys())
    for name in order[:limit]:
        # Skip the module record; inspect_code offsets include it.
        page = inspect_file(docs, name, 1, per_file, relations=relations)
        # A definition, import or call can be reached from multiple roots.
        definitions = [r for r in page['records']
                       if r['kind'] in ('class', 'function', 'method')]
        imports = sorted(p for p, kind in edges[name] if kind == 'import')
        tests = sorted({p for p, _ in edges[name] if is_test(p)})
        items.append(dict(file=name, blob=paths[name], match=reasons.get(name, 'keyword'),
                          definitions=definitions, imports=imports[:per_file],
                          tests=tests[:per_file],
                          next_offset=page['next_offset']))
    more = max(0, len(order) - limit)
    return dict(files=items, skipped=skipped[:limit], skipped_count=len(skipped), more=more,
                partial=bool(skipped or more or any(i['next_offset'] for i in items)),
                scope='registered_python_static', detail_tool='inspect_code')


def hint(docs, goal):
    """Resolve again inside the exact worker selection, never broader."""
    edges, calls = links(docs)
    terms = words(goal)
    lines = []
    for path, doc in docs.items():
        outgoing = defaultdict(set)
        for call in calls[path]:
            outgoing[call['caller']].add(call['file'] + ':' + call['symbol'])
        for symbol in doc['symbols']:
            name = symbol['name']
            hits = len(words(name) & terms)
            params = symbol.get('parameters')
            label = name if params is None else (
                name + '(' + ', '.join(params) + ')')
            targets = sorted(outgoing[name])
            text = f"{path}:{symbol['line']} {label}"
            if targets:
                text += ' -> ' + ', '.join(targets[:3])
            if len(text) <= 320:
                lines.append((-hits, path, symbol['line'], text))
        for other, kind in sorted(edges[path]):
            if kind in ('import', 'test_name'):
                lines.append((0, path, 0, f'{path} {kind} {other}'))
    result = []
    remaining = MAX_HINT
    for _, _, _, line in sorted(lines):
        if len(result) == 12 or remaining < len(line) + 1:
            break
        result.append(line)
        remaining -= len(line) + 1
    return '\n'.join(result)


def worker_context(parent, repo, base, entry, files, goal):
    """Worker metadata is strictly narrower than local discovery."""
    _, tree = repository_tree(repo, base)
    selected = set(files) & set(entry.get('worker_files') or [])
    docs, stats = refresh(parent / '.orchestrator/index', repo, tree,
                          local_paths(entry, tree), selected=selected)
    text = hint(docs, goal)
    return text, dict(stats, characters=len(text))
