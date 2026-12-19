"""Export only explicitly approved dictionary keys from pinned Git blobs."""

import ast
from hashlib import sha256
import json
import re

from orchestrator import git, locked_config, run_environment
from orchestrator_feedback import public
from orchestrator_sessions import atomic


def extract(source, function, keys):
    module = ast.parse(source)
    matches = [f for f in module.body if isinstance(f, ast.FunctionDef)
               and f.name == function]
    if len(matches) != 1 or matches[0].decorator_list:
        raise ValueError('Expected one plain function')
    fn = matches[0]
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
    return keys


def contract(repo, base, files, profile, keys, cache):
    """Only trusted local settings select source, function and export scope."""
    name = profile['source']
    function = profile['function']
    allowed = profile['keys']
    if (files != [profile['target']] or not public(function)
            or not re.fullmatch(r'[\w./-]+\.py', name)
            or any(p in ('', '.', '..') for p in name.split('/'))
            or not isinstance(allowed, list) or not isinstance(keys, list)
            or not 1 <= len(keys) <= 16 or not all(public(k) for k in keys)
            or len(set(keys)) != len(keys) or not set(keys) <= set(allowed)):
        raise ValueError('Invalid contract scope')
    env = run_environment()
    blob = git(repo, 'rev-parse', '--verify', f'{base}:{name}', env=env)
    oid = blob.decode().strip()
    keys = sorted(keys)
    meta = dict(version=1, blob=oid, function=function, keys=keys)
    digest = sha256(json.dumps(meta, sort_keys=True).encode()).hexdigest()
    path = cache / f'{digest}.json'
    cache.mkdir(parents=True, exist_ok=True)
    with locked_config(path):
        try:
            hit = json.loads(path.read_text('utf8')) == meta
        except (FileNotFoundError, ValueError):
            hit = False
        if not hit:
            verify_blob(repo, oid, function, keys, env)
            atomic(path, meta)
    hint = f"Verified return keys of {function}(): " + ', '.join(keys)
    return hint, dict(meta, cached=hit)


def verify_blob(repo, oid, function, keys, env):
    size = int(git(repo, 'cat-file', '-s', oid, env=env))
    if size > 1000000:
        raise ValueError('Contract source too large')
    data = git(repo, 'cat-file', 'blob', oid, env=env)
    extract(data, function, keys)
