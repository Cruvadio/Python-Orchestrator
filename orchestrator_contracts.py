"""Opt-in public API hints from pinned Git blobs. Never import project code."""

import ast
from hashlib import sha256
import json
import re

from orchestrator import git, locked_config, run_environment
from orchestrator_feedback import public
from orchestrator_sessions import atomic


TYPES = frozenset("""
    bool bytes complex float int str object list tuple set frozenset dict
    Any Optional Union List Dict Tuple Set FrozenSet Mapping MutableMapping
    Sequence Iterable Iterator Generator Callable Awaitable AsyncIterator
    AsyncIterable Coroutine Collection LiteralString NoReturn Never Type type
    Path Decimal datetime date time timedelta UUID
""".split())


def annotation(node, depth=0):
    """Render a small type grammar without exposing expressions or literals."""
    if depth > 6:
        return None
    if isinstance(node, ast.Name) and node.id in TYPES:
        return node.id
    if isinstance(node, ast.Constant):
        if node.value is None:
            return 'None'
        if node.value is Ellipsis:
            return '...'
        if not depth and isinstance(node.value, str) and len(node.value) < 160:
            try:
                return annotation(ast.parse(node.value, mode='eval').body, 1)
            except SyntaxError:
                return None
    if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id in ('typing', 'pathlib', 'decimal', 'datetime')
            and node.attr in TYPES):
        return node.attr
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left = annotation(node.left, depth + 1)
        right = annotation(node.right, depth + 1)
        if left and right:
            return f'{left} | {right}'
    if isinstance(node, ast.Subscript):
        base = annotation(node.value, depth + 1)
        elements = (node.slice.elts if isinstance(node.slice, ast.Tuple)
                    else [node.slice])
        parts = [annotation(n, depth + 1) for n in elements]
        if base in TYPES and parts and all(parts):
            return base + '[' + ', '.join(parts) + ']'
    return None


def signature_of(fn, approved, typed):
    args = fn.args
    ordered = [*args.posonlyargs, *args.args, args.vararg,
               *args.kwonlyargs, args.kwarg]
    if [a.arg for a in ordered if a] != approved:
        raise ValueError('Contract parameter list changed')

    def parameter(arg, optional=False):
        kind = annotation(arg.annotation) if typed else None
        text = arg.arg + (f': {kind}' if kind else '')
        return text + ('=...' if optional else '')

    positional = args.posonlyargs + args.args
    required = len(positional) - len(args.defaults)
    parts = [parameter(a, i >= required) for i, a in enumerate(positional)]
    if args.posonlyargs:
        parts.insert(len(args.posonlyargs), '/')
    if args.vararg:
        parts.append('*' + parameter(args.vararg))
    elif args.kwonlyargs:
        parts.append('*')
    parts.extend(parameter(a, d is not None)
                 for a, d in zip(args.kwonlyargs, args.kw_defaults))
    if args.kwarg:
        parts.append('**' + parameter(args.kwarg))
    prefix = 'async ' if isinstance(fn, ast.AsyncFunctionDef) else ''
    result = prefix + fn.name + '(' + ', '.join(parts) + ')'
    returns = annotation(fn.returns) if typed else None
    return result + (' -> ' + returns if returns else '')


def function_node(source, function):
    module = ast.parse(source)
    matches = [f for f in module.body
               if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
               and f.name == function]
    if len(matches) != 1 or matches[0].decorator_list:
        raise ValueError('Expected one plain function')
    return matches[0]


def fields(fn, keys):
    returns = [node for node in ast.walk(fn) if isinstance(node, ast.Return)]
    if (len(returns) != 1 or returns[0] is not fn.body[-1]
            or not isinstance(returns[0].value, ast.Dict)
            or any(isinstance(n, (ast.Yield, ast.YieldFrom))
                   for n in ast.walk(fn))):
        raise ValueError('Expected a single final dictionary return')
    literals = returns[0].value.keys
    if any(not isinstance(k, ast.Constant) or not isinstance(k.value, str)
           for k in literals):
        raise ValueError('Dynamic dictionary keys')
    found = [k.value for k in literals]
    if any(found.count(k) != 1 for k in keys):
        raise ValueError('Contract changed')
    return {k.value: v for k, v in zip(literals, returns[0].value.values)
            if k.value in keys}


def extract(source, function, keys):
    fields(function_node(source, function), keys)
    return keys


def expression_type(node):
    if isinstance(node, ast.Constant):
        if node.value is None:
            return 'None'
        kind = type(node.value).__name__
        return kind if kind in TYPES else None
    if isinstance(node, ast.IfExp):
        left = expression_type(node.body)
        return left if left == expression_type(node.orelse) else None
    if isinstance(node, (ast.ListComp, ast.List)):
        items = [node.elt] if isinstance(node, ast.ListComp) else node.elts
        kinds = {expression_type(x) for x in items}
        if len(kinds) == 1 and None not in kinds:
            return 'list[' + kinds.pop() + ']'
        return 'list'
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id in ('str', 'float', 'int', 'bool', 'list', 'dict'):
            return node.func.id
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == 'strip'
            and expression_type(node.func.value) == 'str'):
        return 'str'
    return None


def field_type(fn, value):
    if not isinstance(value, ast.Name):
        return expression_type(value)
    name = value.id
    args = fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs
    kinds = [annotation(a.annotation) for a in args if a.arg == name]
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        else:
            continue
        if not any(isinstance(t, ast.Name) and t.id == name for t in targets):
            continue
        if isinstance(node, ast.AnnAssign):
            kinds.append(annotation(node.annotation))
        elif isinstance(node, ast.AugAssign):
            if not isinstance(node.op, ast.Add) or not kinds:
                return None
            kinds.append(expression_type(node.value))
        else:
            kinds.append(expression_type(node.value))
    return kinds[0] if len(set(kinds)) == 1 else None


def describe(data, meta, field_types=None):
    fn = function_node(data, meta['function'])
    lines = []
    if meta['parameters'] is not None:
        lines.append('Signature: ' + signature_of(
            fn, meta['parameters'], meta['typed']))
    if meta['keys']:
        values = fields(fn, meta['keys'])
        if meta['typed']:
            types = {k: field_type(fn, values[k]) or 'unknown'
                     for k in meta['keys']}
            if field_types is not None:
                field_types.update(types)
            hints = [k + ': ' + t for k, t in types.items()]
            lines.append('Static field type hints: ' + ', '.join(hints))
    result = '\n'.join(lines)
    if len(result) > 1600:
        raise ValueError('Contract too large')
    return result


def contract(repo, base, files, profile, keys, cache, *,
             signature=False, typed=False):
    """Only trusted local settings select source, function and export scope."""
    name = profile['source']
    function = profile['function']
    allowed = profile.get('keys', [])
    if keys is None and signature:
        keys = []
    parameters = profile.get('parameters') if signature else None
    if signature and (not isinstance(parameters, list)
                      or len(parameters) > 32
                      or not all(public(p) for p in parameters)):
        raise ValueError('Signature not approved')
    if typed and profile.get('types') is not True:
        raise ValueError('Types not approved')
    if (files != [profile['target']] or not public(function)
            or not re.fullmatch(r'[\w./-]+\.py', name)
            or any(p in ('', '.', '..') for p in name.split('/'))
            or not isinstance(allowed, list) or not isinstance(keys, list)
            or (not keys and not signature) or len(keys) > 16
            or not all(public(k) for k in keys)
            or len(set(keys)) != len(keys) or not set(keys) <= set(allowed)):
        raise ValueError('Invalid contract scope')
    env = run_environment()
    blob = git(repo, 'rev-parse', '--verify', f'{base}:{name}', env=env)
    oid = blob.decode().strip()
    keys = sorted(keys)
    meta = dict(version=1, blob=oid, function=function, keys=keys)
    if typed or signature:
        meta.update(version=3, parameters=parameters, typed=typed)
    digest = sha256(json.dumps(meta, sort_keys=True).encode()).hexdigest()
    path = cache / f'{digest}.json'
    cache.mkdir(parents=True, exist_ok=True)
    with locked_config(path):
        try:
            saved = json.loads(path.read_text('utf8'))
            if not isinstance(saved, dict):
                raise ValueError('Invalid cache')
            extra = saved.pop('extra', '')
            types = saved.pop('field_types', {})
            checksum = saved.pop('checksum', None)
            hit = saved == meta and isinstance(extra, str)
            if meta['version'] == 3:
                hit = hit and checksum == sha256(
                    (digest + extra + json.dumps(types)).encode()).hexdigest()
            else:
                hit = hit and not extra
        except (FileNotFoundError, ValueError):
            hit = False
        if not hit:
            data = read_blob(repo, oid, env)
            if meta['version'] == 3:
                types = {}
                extra = describe(data, meta, types)
                checksum = sha256(
                    (digest + extra + json.dumps(types)).encode()).hexdigest()
                atomic(path, dict(meta, extra=extra, checksum=checksum,
                                  field_types=types))
            else:
                extract(data, function, keys)
                extra = ''
                atomic(path, meta)
    hint = ''
    if keys:
        hint = (f"Selected return keys of {function}() (not exhaustive): "
                + ', '.join(keys))
    if typed:
        meta['field_types'] = types
    if extra:
        hint = (hint + '\n' + extra).lstrip()
    return hint, dict(meta, cached=hit)


def read_blob(repo, oid, env):
    size = int(git(repo, 'cat-file', '-s', oid, env=env))
    if size > 1000000:
        raise ValueError('Contract source too large')
    return git(repo, 'cat-file', 'blob', oid, env=env)
