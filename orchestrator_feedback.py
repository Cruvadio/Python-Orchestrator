"""Derive bounded pytest feedback from selected source, never raw logs."""

import ast
import re


IDENT = re.compile(r'[A-Za-z][A-Za-z_0-9]{0,62}')
PRIVATE = re.compile(
    r'passw|secret|token|credential|auth|private|api_?key|bearer|'
    r'^(?:gh[pousr]_|github_pat_|AKIA|sk_)', re.I,
)
LOCATION = re.compile(
    r'^([^:\r\n]+\.py):([1-9]\d{0,6}): '
    r'(KeyError|IndexError|AssertionError|AttributeError|TypeError|'
    r'ValueError|NameError|RuntimeError|ZeroDivisionError|StopIteration)$',
    re.M,
)


def public(value):
    return (isinstance(value, str) and IDENT.fullmatch(value)
            and not PRIVATE.search(value))


def selected(tree, files):
    for name in files or []:
        path = tree / name
        if not name.endswith('.py') or not path.is_relative_to(tree):
            continue
        try:
            if (path.resolve() != path or not path.is_file()
                    or path.stat().st_size > 512_000):
                continue
            source = path.read_text('utf-8-sig')
            yield name, source, ast.parse(source)
        except (OSError, ValueError, SyntaxError, RecursionError):
            continue


def field(node):
    if (isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and isinstance(node.slice, ast.Constant)
            and public(node.value.id) and public(node.slice.value)):
        return node.value.id, node.slice.value


def examples(tree, files):
    """Keep identifier shapes only. Do not copy literals or comments."""
    hints = {}
    for _, _, module in selected(tree, files):
        for node in ast.walk(module):
            pair = field(node)
            if pair:
                hints[f"{pair[0]}['{pair[1]}']"] = None
            elif isinstance(node, ast.Call):
                func = node.func
                if (isinstance(func, ast.Attribute)
                        and isinstance(func.value, ast.Name)
                        and public(func.value.id) and public(func.attr)):
                    args = [a.id if isinstance(a, ast.Name) and public(a.id)
                            else '...' for a in node.args[:5]]
                    args.extend(k.arg + '=...' for k in node.keywords[:4]
                                if public(k.arg))
                    call = f'{func.value.id}.{func.attr}({", ".join(args)})'
                    hints[call] = None
    ordered = sorted(hints, key=lambda x: ('[' not in x, x))
    return [s for s in ordered if len(s) <= 120][:32]


def diagnose(tree, files, text):
    """Accept only a matching pytest summary and actual test location."""
    failures = set(re.findall(
        r'^FAILED ([^:\r\n]+\.py)::(test_\w+)(?: - .*|\[.*)?$',
        text, re.M,
    ))
    found = []
    for name, _, module in selected(tree, files):
        tests = [n for n in module.body if isinstance(n, ast.FunctionDef)
                 and public(n.name) and (name, n.name) in failures]
        for match in LOCATION.finditer(text):
            path, line, error = match.groups()
            if path != name:
                continue
            line = int(line)
            for fn in tests:
                if not fn.lineno <= line <= fn.end_lineno:
                    continue
                item = dict(file=name, test=fn.name, line=line, error=error)
                if error == 'KeyError':
                    keys = {field(n)[1] for n in ast.walk(fn)
                            if field(n) and n.lineno == line}
                    if len(keys) == 1:
                        key = keys.pop()
                        previous = text[:match.start()].rstrip().splitlines()
                        expected = f"E       KeyError: '{key}'"
                        if previous and previous[-1] == expected:
                            item['key'] = key
                if item not in found:
                    found.append(item)
                if len(found) == 10:
                    return found
    return found


def fragments(tree, files, diagnostics):
    wanted = {(d['file'], d['test']) for d in diagnostics}
    remaining = 6000
    pieces = []
    for name, source, module in selected(tree, files):
        for fn in module.body:
            if (not isinstance(fn, ast.FunctionDef)
                    or (name, fn.name) not in wanted):
                continue
            code = ast.get_source_segment(source, fn)
            if len(code) <= remaining:
                pieces.append(dict(file=name, test=fn.name, code=code))
                remaining -= len(code)
    return pieces


def replace_failed(candidate, parts, replacements):
    lines = candidate.splitlines(keepends=True)
    wanted = {p['test']: p['code'] for p in parts}
    if not wanted or wanted.keys() != replacements.keys():
        raise ValueError('Unexpected recovery scope')
    for fn in reversed(ast.parse(candidate).body):
        if not isinstance(fn, ast.FunctionDef) or fn.name not in wanted:
            continue
        if ast.get_source_segment(candidate, fn) != wanted.pop(fn.name):
            raise ValueError('Fragment changed')
        replacement = replacements[fn.name].strip()
        nodes = ast.parse(replacement).body
        if (len(nodes) != 1 or not isinstance(nodes[0], ast.FunctionDef)
                or nodes[0].name != fn.name or nodes[0].decorator_list):
            raise ValueError('Expected one replacement function')
        lines[fn.lineno - 1:fn.end_lineno] = [replacement + '\n']
    if wanted:
        raise ValueError('Missing test')
    return ''.join(lines)
