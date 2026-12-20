"""Bounded static examples and scoped diagnostics for graph workers."""

import ast
import json
import re
from hashlib import sha256

from orchestrator import (
    git,
    read_object,
    repository_tree,
    run_environment,
    safe_worker_path,
)
from orchestrator_feedback import PRIVATE, public
from orchestrator_review import SECRET
from orchestrator_router import SENSITIVE_PATH


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':'))


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


def bind(target, value, env):
    if isinstance(target, ast.Name):
        env[target.id] = value
    elif isinstance(target, (ast.Tuple, ast.List)) and len(target.elts) == len(value):
        for part, item in zip(target.elts, value):
            bind(part, item, env)
    else:
        raise ValueError('unsupported binding')


class Static:
    """Only construct JSON-like values. No imports, eval or calls into a checkout."""

    def __init__(self):
        self.remaining = 6000

    def value(self, n, env):
        self.remaining -= 1
        if self.remaining < 0:
            raise ValueError('expression limit')

        def read(item):
            return self.value(item, env)

        if isinstance(n, ast.Constant) and type(n.value) in (
            str,
            int,
            float,
            bool,
            type(None),
        ):
            if isinstance(n.value, str) and (
                len(n.value) > 512 or PRIVATE.search(n.value)
            ):
                raise ValueError('sensitive or large string')
            return n.value
        if isinstance(n, ast.Name):
            return env[n.id]
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
            return -read(n.operand)
        if isinstance(n, (ast.Tuple, ast.List)) and len(n.elts) <= 64:
            return [read(i) for i in n.elts]
        if isinstance(n, ast.Dict) and len(n.keys) <= 32:
            return {read(k): read(v) for k, v in zip(n.keys, n.values)}
        if isinstance(n, ast.Subscript):
            return read(n.value)[read(n.slice)]
        if (
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id not in env
        ):
            if (
                n.func.id == 'dict'
                and not n.args
                and all(k.arg and public(k.arg) for k in n.keywords)
            ):
                return {k.arg: read(k.value) for k in n.keywords}
            if n.func.id == 'enumerate' and len(n.args) == 1 and not n.keywords:
                return list(enumerate(read(n.args[0])))
        if isinstance(n, ast.ListComp) and len(n.generators) == 1:
            g = n.generators[0]
            if not g.ifs and not g.is_async:
                out = []
                for item in self.sequence(g.iter, env):
                    scope = env.copy()
                    bind(g.target, item, scope)
                    result = self.value(n.elt, scope)
                    if len(encode(result)) > 8192:
                        raise ValueError('large result')
                    out.append(result)
                return out
        raise ValueError('dynamic expression')

    def sequence(self, node, env):
        if isinstance(node, (ast.Tuple, ast.List)) and len(node.elts) <= 64:
            for n in node.elts:
                yield self.value(n, env)
        else:
            items = self.value(node, env)
            if not isinstance(items, list) or len(items) > 64:
                raise ValueError('unsupported loop')
            yield from items


SKIP = (
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    OverflowError,
    RecursionError,
    AttributeError,
)


def extract(source, test_file, target):
    tree = ast.parse(source)
    module = target[:-3].replace('/', '.')
    functions = {}
    for node in tree.body:
        if (
            isinstance(node, ast.ImportFrom)
            and not node.level
            and node.module == module
        ):
            for alias in node.names:
                if public(alias.name):
                    functions[alias.asname or alias.name] = alias.name
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == module:
                    functions[(alias.asname or module) + '.'] = None
    if not functions:
        return []
    rows = []
    engine = Static()

    def call(n, env):
        if not isinstance(n, ast.Call) or n.keywords:
            return None
        name = ast.unparse(n.func)
        if name in env:
            return None
        fn = functions.get(name)
        if (
            isinstance(n.func, ast.Attribute)
            and ast.unparse(n.func.value) + '.' in functions
        ):
            fn = n.func.attr
        if not public(fn):
            return None
        args = []
        iterators = []
        for i, arg in enumerate(n.args):
            if (
                isinstance(arg, ast.Call)
                and isinstance(arg.func, ast.Name)
                and arg.func.id == 'iter'
                and len(arg.args) == 1
                and not arg.keywords
            ):
                iterators.append(i)
                arg = arg.args[0]
            args.append(engine.value(arg, env))
        value = {'file': target, 'function': fn, 'args': args}
        if iterators:
            value['iterator_args'] = iterators
        return value

    def emit(case, outcome, stmt, test):
        if not case:
            return
        data = {**case, **outcome}
        text = encode(data)
        if len(text) > 4096 or SECRET.search(text):
            return
        rows.append(
            {
                'id': digest(data),
                'source': test_file,
                'test': test,
                'line': stmt.lineno,
                'end': stmt.end_lineno,
                'case': data,
            }
        )

    def walk(body, test, env, calls, raises=None):
        for stmt in body:
            if len(rows) >= 128 or engine.remaining <= 0:
                return
            engine.remaining -= 1
            try:
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                    key = stmt.targets[0]
                    if isinstance(key, ast.Name):
                        calls.pop(key.id, None)
                        env.pop(key.id, None)
                        value = call(stmt.value, env)
                        if value:
                            calls[key.id] = value
                            continue
                    val = engine.value(stmt.value, env)
                    if len(encode(val)) <= 8192:
                        bind(key, val, env)
                elif isinstance(stmt, ast.For):
                    if isinstance(stmt.iter, (ast.List, ast.Tuple)):
                        if len(stmt.iter.elts) > 64:
                            continue
                        for item in stmt.iter.elts:
                            try:
                                scope = env.copy()
                                bind(stmt.target, engine.value(item, env), scope)
                                walk(stmt.body, test, scope, calls.copy(), raises)
                            except SKIP:
                                continue
                elif isinstance(stmt, ast.With):
                    error = raises
                    for ctx in stmt.items:
                        expr = ctx.context_expr
                        op = ast.unparse(expr.func)
                        if op in ('self.assertRaises', 'pytest.raises') and isinstance(
                            expr.args[0], ast.Name
                        ):
                            error = expr.args[0].id
                            if error not in (
                                'ValueError',
                                'TypeError',
                                'KeyError',
                                'IndexError',
                                'AssertionError',
                            ):
                                raise ValueError('unrecognized exception')
                        elif op != 'self.subTest':
                            raise ValueError('unsupported context')
                    walk(stmt.body, test, env.copy(), calls.copy(), error)
                elif isinstance(stmt, ast.Expr) and raises:
                    emit(call(stmt.value, env), {'raises': raises}, stmt, test)
                else:
                    if (
                        isinstance(stmt, ast.Expr)
                        and isinstance(stmt.value, ast.Call)
                        and ast.unparse(stmt.value.func) == 'self.assertEqual'
                    ):
                        left, right = stmt.value.args[:2]
                    elif (
                        isinstance(stmt, ast.Assert)
                        and isinstance(stmt.test, ast.Compare)
                        and len(stmt.test.ops) == 1
                        and isinstance(stmt.test.ops[0], ast.Eq)
                    ):
                        left, right = stmt.test.left, stmt.test.comparators[0]
                    else:
                        continue
                    actual = (
                        calls.get(left.id)
                        if isinstance(left, ast.Name)
                        else call(left, env)
                    )
                    if actual:
                        emit(actual, {'expected': engine.value(right, env)}, stmt, test)
            except SKIP:
                continue

    for test in ast.walk(tree):
        if (
            isinstance(test, ast.FunctionDef)
            and test.name.startswith('test_')
            and public(test.name)
        ):
            walk(test.body, test.name, {}, {})
    return rows


def table(repo, base, entry, files, checks):
    mapping = entry.get('graph_test_files', {})
    registered = entry.get('container_checks', {})
    sources = {a for key in checks for a in registered[key] if a.endswith('.py')}
    pairs = set()
    for target in files:
        if not target.endswith('.py'):
            continue
        tests = mapping.get(target, [])
        for path in sources.union(tests):
            if (
                path.endswith('.py')
                and safe_worker_path(path)
                and not SENSITIVE_PATH.search(path)
            ):
                pairs.add((target, path))
    if not pairs:
        return []
    _, tracked = repository_tree(repo, base)
    rows = []
    env = run_environment()
    for target, path in sorted(pairs)[:32]:
        oid = tracked.get(path)
        if not oid or int(git(repo, 'cat-file', '-s', oid, env=env)) > 256000:
            continue
        source = git(repo, 'cat-file', 'blob', oid, env=env)
        try:
            rows.extend(extract(source, path, target))
        except (SyntaxError, ValueError, RecursionError):
            continue
    return rows[:256]


def shared(rows, entry):
    allowed = set(entry.get('graph_shared_cases', []))
    result = {r['id']: r['case'] for r in rows if r['id'] in allowed}
    if len(encode(result)) > 12000:
        raise ValueError('Approved examples exceed the input budget')
    return result


HEADER = re.compile(r'^(?:FAIL|ERROR): (test_\w+) \(', re.MULTILINE)
FRAME = re.compile(r'^  File "([^"\n]+)", line (\d{1,7}), in (\w+)', re.MULTILINE)
ERROR = re.compile(
    r'^(AssertionError|ValueError|TypeError|KeyError|IndexError|AttributeError|RuntimeError|ZeroDivisionError)(?:: (.*))?$',
    re.MULTILINE,
)


def frame_matches(path, name):
    return path.replace('\\', '/') in (name, './' + name) or path.replace(
        '\\', '/'
    ).endswith('/' + name)


def unittest_failures(text, rows, approved):
    """Match traceback locations to committed expectations, never return log text."""
    hits = list(HEADER.finditer(text))
    results = []
    for i, header in enumerate(hits[:10]):
        block = text[
            header.end() : hits[i + 1].start() if i + 1 < len(hits) else len(text)
        ]
        frames = FRAME.findall(block)
        errors = ERROR.findall(block)
        if not errors:
            continue
        error, message = errors[-1]
        matches = [
            r
            for r in rows
            if r['test'] == header[1]
            and any(
                fn == r['test']
                and frame_matches(path, r['source'])
                and r['line'] <= int(num) <= r['end']
                for path, num, fn in frames
            )
        ]
        if not matches:
            continue
        ids = sorted({r['id'] for r in matches})
        # A loop can have multiple examples on one line. Avoid attributing a
        # failure to one approved iteration when the actual one is unknown.
        exposed = ids if all(key in approved for key in ids) else []
        item = {
            'error': error,
            'signature': digest([ids, error, message]),
            'cases': exposed,
        }
        if exposed:
            item['line'] = matches[0]['line']
            file = matches[0]['case']['file']
            locations = [
                int(num) for path, num, _ in frames if frame_matches(path, file)
            ]
            if locations:
                item['worker_line'] = locations[-1]
        if len(ids) == len(exposed) == 1:
            case = approved[ids[0]]
            expected = case.get('expected')
            if (
                error == 'AssertionError'
                and isinstance(expected, dict)
                and len(message) < 2048
            ):
                try:
                    actual = ast.literal_eval(message.split(' != ', 1)[0])
                    if isinstance(actual, dict):
                        known = set(re.findall(r'[A-Za-z0-9_]+', encode(case['args'])))
                        extra = [k for k in actual if k not in expected and k in known]
                        item['unexpected_keys'] = extra[:6]
                        item['missing_keys'] = [k for k in expected if k not in actual][
                            :6
                        ]
                except (ValueError, SyntaxError, RecursionError, TypeError):
                    pass
        results.append(item)
    return results


def feedback(items, approved):
    """Only allowlisted identifiers and numeric locations enter a prompt."""
    output = []
    for item in items[-12:]:
        error = item.get('error')
        if not isinstance(error, str) or (
            error != 'RegressionError' and (not ERROR.fullmatch(error) or ':' in error)
        ):
            continue
        ids = [k for k in item.get('cases', []) if k in approved]
        row = {'error': error}
        if ids:
            row['case_ids' if len(ids) == 1 else 'candidate_case_ids'] = ids[:12]
            for field in ('line', 'worker_line'):
                value = item.get(field)
                if type(value) is int and 0 < value < 10000000:
                    row[field] = value
            if len(ids) == 1:
                tokens = set(re.findall(r'[A-Za-z0-9_]+', encode(approved[ids[0]])))
                for field in ('unexpected_keys', 'missing_keys'):
                    keys = [k for k in item.get(field, []) if k in tokens]
                    if keys:
                        row[field] = keys[:6]
        if row not in output:
            output.append(row)
    return encode(output) if output else ''


def previous(runs, ids, report):
    history = []
    for rid in ids[-5:]:
        if not re.fullmatch('orchestrator-[a-f0-9]{12}', rid):
            raise ValueError('Invalid prior run ID')
        path = runs / rid / 'report.json'
        if path.resolve() != path:
            raise ValueError('Redirected prior report')
        old = read_object(path)
        # Reintegrating the same ancestors can produce a new commit timestamp.
        keys = ('graph_id', 'repo', 'repository_path', 'worker_files', 'check_digest')
        keys += (
            'base_tree'
            if report.get('base_tree') and old.get('base_tree')
            else 'base_commit',
        )
        if old.get('id') != rid or any(old.get(k) != report[k] for k in keys):
            raise ValueError('Prior graph scope changed')
        for attempt in old['attempts']:
            if attempt.get('worker') == 'passed':
                history.append(attempt.get('failures', []))
    return history[-10:]


def repeated(history):
    if len(history) < 2:
        return False

    def keys(group):
        return {r['signature'] for r in group if r.get('signature')}

    return bool(keys(history[-2]) & keys(history[-1]))
