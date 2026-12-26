"""Local review of Python edits. Execute candidate code only in Docker."""

import ast
from collections import Counter
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from orchestrator import git, run_checks, safe_worker_path, tail


MAX_SOURCE = 256 * 1024


def decimal_proof(file, profile):
    """Build an opt-in graph_review_checks command for the decimal_cents contract."""
    validate(profile)
    if (profile['kind'] != 'decimal_cents' or not file.endswith('.py')
            or not file[:-3].isidentifier()):
        raise ValueError('Expected a top-level Python module')
    return ['python', '-X', 'int_max_str_digits=640', '-c',
            f"module={file[:-3]!r}\nname={profile['function']!r}\n"
            f"digits={profile.get('digits', 4501)}\n" + DECIMAL_PROOF]


# Runs only in the isolated checkout. The mutant must be killed by the same oracle.
DECIMAL_PROOF = """
import ast
from pathlib import Path
tree = ast.parse(Path(module + '.py').read_bytes())
fn, = [f for f in tree.body if isinstance(f, ast.FunctionDef) and f.name == name]
args = fn.args
assert len(args.posonlyargs + args.args) == 1
assert not (args.vararg or args.kwarg or args.kwonlyargs or args.defaults)
assert not any(isinstance(n, ast.Constant) and type(n.value) is float
               or isinstance(n, ast.Name) and n.id == 'float' for n in ast.walk(tree))

def verify(convert):
    for sign, factor in [('', 1), ('-', -1), ('+', 1)]:
        for separator in '.,':
            for whole in (0, 1, 999, 10000000000000001):
                for frac in (0, 4, 5, 6, 14, 15, 994, 995, 999):
                    raw = f' {sign}00{whole}{separator}{frac:03}0 '
                    actual = convert(raw)
                    assert type(actual) is int
                    assert actual == factor * (whole * 100 + (frac + 5) // 10)
    for raw in (None, 1, True, '', '+', '1.', '.5', '1e3', '1_2', '1,2.3', '１２'):
        try:
            convert(raw)
        except ValueError:
            continue
        raise AssertionError('invalid input accepted')
    assert convert('-' + '9' * digits + '.995') == -(10 ** (digits + 2))
    assert convert('1' + '0' * (digits - 1)) == 10 ** (digits + 1)

convert = getattr(__import__(module), name)
verify(convert)
try:
    verify(lambda value: abs(convert(value)))
except AssertionError:
    pass
else:
    raise AssertionError('sign mutant survived')
"""


HELPER = '_bounded_decimal_integer'
HIGH = {'dynamic_code', 'silent_exception', 'mutable_default',
        'digit_limit', 'unreadable_python', 'syntax_error'}


def _len_shadowed(tree):
    """Keep warnings when a length check might not use the builtin."""
    for node in ast.walk(tree):
        if (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
                and node.id == 'len'):
            return True
        if (isinstance(node, ast.alias)
                and (node.asname or node.name.split('.')[0]) in ('len', '*')):
            return True
        if (getattr(node, 'arg', None) == 'len'
                or getattr(node, 'name', None) == 'len'
                or getattr(node, 'rest', None) == 'len'):
            return True
    return False


def _bounded_calls(fn):
    """Prove a bound only in the first, immediate expression of a true branch."""
    for branch in ast.walk(fn):
        if not isinstance(branch, ast.If):
            continue
        match branch.test:
            case ast.Compare(
                left=ast.Call(func=ast.Name(id='len'),
                              args=[ast.Name(id=name)], keywords=[]),
                ops=[ast.Eq() | ast.LtE() | ast.Lt()],
                comparators=[ast.Constant(value=limit)],
            ):
                if type(limit) is not int or not 0 <= limit <= 640:
                    continue
            case _:
                continue
        # No propagation past assignments, calls, deferred execution or loops.
        match branch.body[0]:
            case ast.Return(value=value) | ast.Assign(value=value) | ast.AnnAssign(value=value):
                pass
            case ast.AugAssign(target=ast.Name(), value=value):
                pass
            case _:
                continue
        while isinstance(value, ast.BinOp):
            value = value.left
        if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                and value.func.id == 'int' and len(value.args) == 1
                and isinstance(value.args[0], ast.Name)
                and value.args[0].id == name and not value.keywords):
            yield value


def findings(tree):
    """Report only locations and rule IDs, never source or literal values."""
    shadowed = _len_shadowed(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            broad = node.type is None or (
                isinstance(node.type, ast.Name)
                and node.type.id in ('Exception', 'BaseException'))
            if broad:
                silent = all(isinstance(s, ast.Pass) for s in node.body)
                yield ('silent_exception' if silent else 'broad_exception',
                       node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for arg in node.args.defaults + node.args.kw_defaults:
                if isinstance(arg, (ast.Dict, ast.List, ast.Set)):
                    yield 'mutable_default', node
            calls = integer_calls(node)
            if (node.name != HELPER and calls
                    and (shadowed or set(calls).difference(_bounded_calls(node)))
                    and any(isinstance(n, ast.Attribute)
                            and n.attr in ('fullmatch', 'isdigit', 'isdecimal')
                            for n in ast.walk(node))):
                yield 'digit_limit', node
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id in ('eval', 'exec')):
            yield 'dynamic_code', node


def integer_calls(fn):
    return [n for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            and n.func.id == 'int' and len(n.args) == 1
            and isinstance(n.args[0], ast.Name) and not n.keywords]


def introduced(before, after):
    def records(source):
        return [((rule, ast.dump(node)), node.lineno)
                for rule, node in findings(ast.parse(source))]

    try:
        existing = Counter(key for key, _ in records(before))
    except (SyntaxError, ValueError, RecursionError, LookupError):
        existing = Counter()
    try:
        current = records(after)
    except (SyntaxError, ValueError, RecursionError, LookupError):
        return [('syntax_error', 0)]
    changes = []
    for key, line in current:
        if existing[key]:
            existing[key] -= 1
        else:
            changes.append((key[0], line))
    return changes


def validate(profile):
    if (not isinstance(profile, dict)
            or profile.keys() - {'function', 'kind', 'digits', 'repair'}
            or profile.get('kind') not in ('decimal_cents', 'decimal_integer')
            or not isinstance(profile.get('function'), str)
            or not profile['function'].isidentifier()
            or type(profile.get('repair', False)) is not bool
            or type(profile.get('digits', 4501)) is not int
            or not 641 <= profile.get('digits', 4501) <= 8192):
        raise ValueError('Invalid decimal boundary contract')


def probe(path, profile):
    """Generate an independent oracle without converting a long string."""
    validate(profile)
    cents = profile['kind'] == 'decimal_cents'
    digits = profile.get('digits', 4501)
    return f"""import runpy, sys
sys.path.insert(0, '.')
fn = runpy.run_path({path!r})[{profile['function']!r}]
limit = getattr(sys, 'get_int_max_str_digits', lambda: 0)()
sizes = {{1, 18, 19, {digits}}}
if 0 < limit < {digits}:
    sizes.update((limit - 1, limit, limit + 1))
cases = []
for n in sorted(sizes):
    raw = '1' + '0' * (n - 1)
    expected = 10 ** (n - 1) * {100 if cents else 1}
    cases.extend([(raw, expected), ('-' + raw, -expected)])
if {cents}:
    cases.extend([('0.005', 1), ('-0.005', -1), ('9.995', 1000)])
errors = []
for value, expected in cases:
    try:
        actual = fn(value)
        if type(actual) is not int or actual != expected:
            errors.append('wrong_result')
    except ValueError as exc:
        if 'Exceeds the limit' in str(exc) and 'digits' in str(exc):
            errors.append('digit_limit')
        else:
            errors.append('value_error')
    except Exception:
        errors.append('exception')
print('BOUNDARY', len(cases), len(errors), sorted(set(errors)))
if errors:
    sys.exit(42 if set(errors) == {{'digit_limit'}} else 43)
"""


def correction(source, profile):
    """Rewrite a single simple call. Preserve unrelated bytes and comments."""
    validate(profile)
    if not profile.get('repair'):
        return None
    try:
        text = source.decode('utf8')
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef)
             and n.name == profile['function']]
    if len(funcs) != 1 or funcs[0].decorator_list or HELPER in text:
        return None
    fn = funcs[0]
    protected = {'int', 'len', 'range', 'type', 'str', 'ValueError'}
    definitions = (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        if (isinstance(node, ast.Name) and node.id in protected
                and isinstance(node.ctx, ast.Store)):
            return None
        if isinstance(node, ast.arg) and node.arg in protected:
            return None
        if isinstance(node, definitions) and node.name in protected:
            return None
        if (isinstance(node, ast.alias)
                and (node.asname or node.name) in protected | {'*'}):
            return None
    calls = integer_calls(fn)
    if len(calls) != 1:
        return None
    call = calls[0]
    if call.lineno != call.end_lineno:
        return None
    lines = source.splitlines(keepends=True)
    row = lines[call.lineno - 1]
    pos = call.col_offset
    if row[pos:pos + 3] != b'int':
        return None
    lines[call.lineno - 1] = row[:pos] + HELPER.encode() + row[pos + 3:]
    digits = profile.get('digits', 4501)
    helper = f"""def {HELPER}(value):
    try:
        return int(value)
    except ValueError:
        if type(value) is not str:
            raise
        sign = -1 if value.startswith('-') else 1
        raw = value[1:] if value.startswith(('-', '+')) else value
        if not (641 <= len(raw) <= {digits} and raw.isascii()
                and raw.isdecimal()):
            raise
        number = 0
        for start in range(0, len(raw), 18):
            chunk = raw[start:start + 18]
            number = number * 10 ** len(chunk) + int(chunk)
        return sign * number


"""
    if b'\r\n' in source:
        helper = helper.replace('\n', '\r\n')
    lines.insert(fn.lineno - 1, helper.encode())
    candidate = b''.join(lines)
    ast.parse(candidate)
    return candidate


def replace(path, original, replacement):
    if path.resolve() != path or path.read_bytes() != original:
        raise ValueError('Review target changed')
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        handle.write(replacement)
    try:
        temp.chmod(path.stat().st_mode)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def run_probes(tree, folder, profiles, stage, isolation, limit, env,
               cancelled):
    results = []
    for i, (name, profile) in enumerate(profiles.items(), 1):
        if cancelled():
            break
        script = probe(name, profile)
        stem = f'boundary-{stage}-{i}'
        (folder / (stem + '.py')).write_text(script, encoding='utf8')
        log = folder / (stem + '.log')
        status, code = isolation.run_check(
            ['python', '-I', '-X', 'int_max_str_digits=640', '-c', script], tree, log, limit, env, cancelled,
        )
        result = dict(file=name, function=profile['function'], status=status,
                      log=log.name)
        match = re.search(
            r"BOUNDARY (\d{1,2}) (\d{1,2}) (\[.*\])\s*\Z", tail(log, 512),
        ) if log.is_file() else None
        if match:
            result.update(cases=int(match[1]), failed=int(match[2]))
        if status == 'passed':
            if not match or not result['cases']:
                result.update(status='failed', error='missing_evidence')
            elif result['failed'] or match[3] != '[]':
                result.update(status='failed', error='inconsistent_evidence')
        elif (status == 'failed' and code == 42 and match
              and result['failed'] and match[3] == "['digit_limit']"):
            result['error'] = 'digit_limit'
        else:
            result['error'] = 'contract_failed' if code == 43 else status
        results.append(result)
    return results


def assess(tree, folder, report, entry, checks, isolation, limit, env,
           cancelled):
    """Review checked edits before snapshotting. No additional model calls."""
    profiles = entry.get('boundary_checks', {})
    if not isinstance(profiles, dict):
        raise ValueError('boundary_checks must be a mapping')
    selected = {}
    sources = {}
    issues = []
    outcome = dict(level='local', issues=issues)
    report['quality'] = outcome
    base = report['base_commit']
    for name in report['worker_files']:
        if not name.endswith('.py'):
            continue
        path = tree / name
        if (not safe_worker_path(name) or path.resolve() != path
                or not path.is_file() or path.stat().st_size > MAX_SOURCE):
            issues.append(dict(file=name, rule='unreadable_python'))
            if name in profiles:
                outcome['level'] = 'blocked'
                return 'boundary_failed'
            continue
        source = path.read_bytes()
        ref = f'{base}:{name}'
        size = int(git(tree, 'cat-file', '-s', ref, env=env))
        before = (git(tree, 'cat-file', 'blob', ref, env=env)
                  if size <= MAX_SOURCE else b'')
        if before.replace(b'\r\n', b'\n') == source.replace(b'\r\n', b'\n'):
            continue
        sources[name] = source
        if name in profiles:
            validate(profiles[name])
            selected[name] = profiles[name]
        for rule, line in introduced(before, source):
            issues.append(dict(file=name, line=line, rule=rule))

    risk = ((report.get('route') or {}).get('routing') or {}).get('risk')
    if risk == 'high' or any(i['rule'] in HIGH for i in issues):
        outcome['level'] = 'codex'
    elif issues or risk == 'medium':
        outcome['level'] = 'independent'
    if not selected:
        return 'ready_for_review'
    initial = run_probes(tree, folder, selected, 'initial', isolation,
                         limit, env, cancelled)
    outcome['probes'] = initial
    if cancelled() or any(r['status'] == 'cancelled' for r in initial):
        return 'cancelled'
    failed = [r for r in initial if r['status'] != 'passed']
    if not failed:
        return 'ready_for_review'
    outcome['level'] = 'blocked'
    if len(failed) != 1 or failed[0]['error'] != 'digit_limit':
        return 'boundary_failed'
    name = failed[0]['file']
    source = sources[name]
    fixed = correction(source, selected[name])
    if not fixed:
        return 'boundary_failed'
    repair = dict(file=name, rule='digit_limit', accepted=False)
    outcome['repair'] = repair
    path = tree / name
    replace(path, source, fixed)
    try:
        after = run_probes(tree, folder, selected, 'fixed', isolation,
                           limit, env, cancelled)
        outcome['recheck'] = after
        if cancelled() or any(r['status'] == 'cancelled' for r in after):
            return 'cancelled'
        if len(after) != len(selected) or any(
                r['status'] != 'passed' for r in after):
            return 'boundary_failed'
        rerun = run_checks(checks, tree, folder, 'fixed', limit, env,
                           cancelled, isolation)
        outcome['checks'] = rerun
        if cancelled() or any(r['status'] == 'cancelled' for r in rerun):
            return 'cancelled'
        if (not rerun or len(rerun) != len(checks)
                or any(c['status'] != 'passed' for c in rerun)):
            return 'boundary_failed'
        if path.read_bytes() != fixed:
            raise ValueError('Repair target changed during validation')
        repair['accepted'] = True
        outcome['level'] = 'codex'
        return 'ready_for_review'
    finally:
        if not repair['accepted']:
            replace(path, fixed, source)


def brief(quality):
    result = dict(level=quality['level'],
                  findings=len(quality['issues']),
                  rules=sorted({i['rule'] for i in quality['issues']}))
    if 'probes' in quality:
        result['boundaries'] = {
            r['file']: r['status']
            for r in quality.get('recheck', quality['probes'])
        }
    if 'repair' in quality:
        result['repaired'] = quality['repair']['accepted']
    return result
