"""Read sealed local check logs. Never execute commands or copy failure messages."""

from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import re
from tempfile import gettempdir
from time import perf_counter

from orchestrator import locked_config
from orchestrator_review import SECRET
from orchestrator_router import ollama_available


MAX_LOG = 16 * 1024 * 1024
ANSI = re.compile(r'\x1b\[[0-9;]*m')
PYTEST = re.compile(r'^(FAILED|ERROR) (?:collecting )?(.+?\.py(?:::[^\[]+?)?(?:\[.*\])?)(?: - (.*))?$')
VERBOSE = re.compile(r'^(\S+\.py::.+?) (FAILED|ERROR)(?:\s+\[.*\])?$')
UNIT = re.compile(r'^(FAIL|ERROR): (\S+) \(([^)]+)\)')
TRACE = re.compile(r'^\s*File "([^"]+)", line (\d+)')
LOCATION = re.compile(r'^(.+?\.py):(\d+)(?::\d+)?:\s*(.*)')
ERROR = re.compile(r'^(?:[\w.]+\.)?(\w*(?:Error|Exception|Failure)|Exception|SystemExit)\b')
LINT = re.compile(r'^([A-Z]{1,6}\d{2,5})\b')
PY_END = re.compile(r'^(?:=+\s*)?\d+ (?:failed|passed|errors?|skipped|xfailed|xpassed|deselected)\b.*\bin \d+(?:\.\d+)?s(?:\s|=|$)')
UNIT_END = re.compile(r'^(?:OK(?: \(.*\))?|FAILED \(.*\))$')
PRIVATE = re.compile(r'[\x00-\x1f]|[\w.+-]+@[\w.-]+|(?:\+?\d[ -]*){11,}|://', re.I)


def public_id(value):
    normalized = value.replace('\\', '/')
    if (len(value) > 512 or SECRET.search(value) or PRIVATE.search(value)
            or normalized.startswith('/') or re.search(r'[a-zA-Z]:/', normalized)
            or '..' in normalized.split('/')):
        return 'redacted-' + sha256(value.encode()).hexdigest()[:16]
    return value


def location(file, line):
    file = file.replace('\\', '/')
    if file.startswith('/') or ':' in file or '..' in file.split('/'):
        file = file.rsplit('/', 1)[-1]
    return public_id(file) + ':' + line


def parse_log(text):
    """Produce check-local group counts and one-based source line references."""
    groups = {}
    tests = {}
    verbose = {}
    formats = set()
    terminal = False
    last_location = None
    pending = None
    unit_count = None
    issues = set()
    reported = 0

    def add(reason, line, where=None, test=None):
        if not where and test and '.py' in test:
            where = public_id(test.partition('::')[0])
        key = reason, where
        if key not in groups:
            groups[key] = dict(reason=reason, location=where, count=0, lines=[], tests={})
        group = groups[key]
        group['count'] += 1
        group['lines'].append(line)
        if test:
            test = public_id(test)
            tests[test] = None
            group['tests'][test] = None

    def flush_unit():
        nonlocal pending
        if pending:
            add(pending[0], pending[1], last_location, pending[2])
            pending = None

    for n, raw in enumerate(text.splitlines(), 1):
        if len(raw) > 65536:
            issues.add('truncated')
            terminal = False
            continue
        line = ANSI.sub('', raw).strip()
        if not line:
            continue
        terminal = False
        if line.lower() in ('[truncated]', '... truncated ...', '[output truncated]'):
            issues.add('truncated')
        if match := re.match(r'^Ran (\d{1,9}) tests? in ', line):
            flush_unit()
            formats.add('unittest')
            unit_count = int(match[1])
            if not unit_count:
                issues.add('no_tests')
            continue
        if UNIT_END.match(line) and unit_count is not None:
            terminal = True
            skipped = re.search(r'\bskipped=(\d+)\b', line)
            if skipped and int(skipped[1][:9]) >= unit_count:
                issues.add('no_tests')
            unit_count = None
            counts = re.findall(r'(?:failures|errors|unexpected successes)=(\d+)', line)
            reported += sum(int(c[:9]) for c in counts)
            if line.startswith('FAILED'):
                issues.add('failure_footer')
            continue
        if re.match(r'^(?:=+\s*)?no tests ran in \d+(?:\.\d+)?s(?:\s|=|$)', line):
            formats.add('pytest')
            issues.add('no_tests')
            terminal = True
            continue
        if PY_END.match(line):
            formats.add('pytest')
            terminal = True
            if not re.search(r'\b[1-9]\d* (?:passed|failed|errors?|xfailed|xpassed)\b', line):
                issues.add('no_tests')
            failed = sum(int(c[:9]) for c in re.findall(r'(\d+) (?:failed|errors?)\b', line))
            reported += failed
            if failed:
                issues.add('failure_footer')
            continue
        if line == 'All checks passed!' or re.match(r'^Found \d+ errors?\.', line):
            formats.add('ruff')
            terminal = True
            if line.startswith('Found '):
                reported += int(line.split()[1][:9])
            continue
        if line.startswith(('=== test session starts', '=== FAILURES', '=== ERRORS')):
            formats.add('pytest')
        if match := UNIT.match(line):
            flush_unit()
            formats.add('unittest')
            last_location = None
            method, owner = match.group(2, 3)
            test = owner if owner.endswith('.' + method) else owner + '.' + method
            pending = (match[1], n, test)
            continue
        if match := PYTEST.match(line):
            formats.add('pytest')
            reason = ERROR.match(match[3] or '')
            add(reason[1] if reason else match[1], n, test=match[2])
            continue
        if match := VERBOSE.match(line):
            formats.add('pytest')
            verbose.setdefault(match[1], []).append((match[2], n))
            continue
        if match := TRACE.match(line):
            last_location = location(match[1], match[2])
            continue
        if match := LOCATION.match(line):
            last_location = location(match[1], match[2])
            if lint := LINT.match(match[3]):
                formats.add('ruff')
                add(lint[1], n, last_location)
            elif error := ERROR.match(match[3]):
                add(error[1], n, last_location)
            continue
        if error := ERROR.match(line):
            if pending:
                add(error[1], n, last_location, pending[2])
                pending = None
            else:
                add(error[1], n, last_location)
            last_location = None
    flush_unit()
    for test, rows in verbose.items():
        if public_id(test) not in tests:
            for reason, line in rows:
                add(reason, line, test=test)
    if not formats:
        issues.add('unknown_format')
    elif not terminal:
        issues.add('missing_footer')
    if reported > sum(g['count'] for g in groups.values() if g['tests'] or
                      LINT.fullmatch(g['reason'])):
        issues.add('missing_failures')
    if text and not text.endswith(('\n', '\r')):
        issues.add('truncated')
    if '\ufffd' in text or '\x00' in text:
        issues.add('invalid_text')
    for group in groups.values():
        group['tests'] = list(group['tests'])
    return dict(formats=sorted(formats), groups=list(groups.values()),
                failed_tests=list(tests), issues=sorted(issues))


def check_summary(folder, check, expected_log):
    """Bind each receipt to its own file. Never follow a caller-supplied path."""
    status = check.get('status', 'missing')
    code = check.get('exit_code')
    row = dict(name=check['name'], status=status, exit_code=code,
               log=expected_log, groups=[], failed_tests=[], formats=[])
    issues = set()
    if status != 'passed':
        issues.add(status)
    if type(code) is not int or code != 0:
        issues.add('nonzero_exit' if type(code) is int else 'missing_exit')
    path = folder / expected_log
    try:
        if (check.get('log') != expected_log or Path(expected_log).name != expected_log
                or path.resolve() != path or not path.is_file()):
            raise ValueError('Unexpected log')
        with path.open('rb') as stream:
            raw = stream.read(MAX_LOG + 1)
        if len(raw) > MAX_LOG:
            issues.add('truncated')
            raw = raw[:MAX_LOG]
        digest = sha256(raw).hexdigest()
        row['log_sha256'] = digest
        if type(check.get('log_bytes')) is not int or 'log_sha256' not in check:
            issues.add('unverified_log')
        elif check['log_bytes'] != len(raw) or check['log_sha256'] != digest:
            issues.add('truncated' if len(raw) < check['log_bytes'] else 'log_changed')
        parsed = parse_log(raw.decode('utf-8-sig', errors='replace'))
        issues.update(parsed.pop('issues'))
        if parsed['groups']:
            issues.add('failures')
        row.update(parsed)
    except (OSError, ValueError):
        issues.add('log_unavailable')
    row.update(issues=sorted(issues), ok=not issues)
    return row


def summarize(folder, records, names, number, status):
    started = perf_counter()
    rows = []
    for i, name in enumerate(names, 1):
        record = records[i - 1] if i <= len(records) else {}
        if record.get('name') != name:
            record = dict(name=name, status='missing')
        rows.append(check_summary(folder, record, f'check-{number}-{i}.log'))
    return dict(status=status, checks=rows,
                ok=bool(rows) and len(records) == len(names)
                and status in ('completed', 'passed') and all(r['ok'] for r in rows),
                python_ms=round((perf_counter() - started) * 1000, 3))


# Limit the model to evidence grouping and a closed selection of follow-up hints.
# Even test names, paths, exception messages and command arguments stay local to Python.
FOCUS = {
    'AssertionError': 'compare_expected_and_actual', 'KeyError': 'check_mapping_keys',
    'TypeError': 'check_argument_types', 'ValueError': 'check_input_values',
    'ImportError': 'check_imports', 'ModuleNotFoundError': 'check_imports',
    'SyntaxError': 'check_syntax', 'lint': 'inspect_lint_location',
    'timeout': 'inspect_timeout', 'incomplete': 'recover_log',
    'other': 'inspect_source_lines',
}


def evidence(report, references=None):
    rows = []
    for index, check in enumerate(report['checks']):
        reasons = []
        for group in check['groups']:
            reason = group['reason']
            if reason not in FOCUS:
                reason = 'lint' if LINT.fullmatch(reason) else 'other'
            reasons.append((reason, group['count']))
        if 'timed_out' in check['issues']:
            reasons.append(('timeout', 1))
        if set(check['issues']) - {'failed', 'failures', 'failure_footer', 'nonzero_exit', 'timed_out',
                                   'missing_exit'}:
            reasons.append(('incomplete', 1))
        if not reasons and not check['ok']:
            reasons.append(('other', 1))
        for group, (reason, count) in enumerate(reasons):
            if references is not None:
                references.append([index, group if group < len(check['groups']) else None])
            rows.append(dict(id=len(rows) + 1, reason=reason, count=count))
    return rows


def generate(model, rows):
    """Fixed loopback only. No redirects, shell, tools, downloads or fallback."""
    name = model.removeprefix('ollama/')
    if not model.startswith('ollama/') or not ollama_available(model, require_tools=False):
        raise ValueError('Local model unavailable')
    request = dict(
        model=name, stream=False, format='json', options=dict(temperature=0, num_predict=1024),
        prompt=('Group all evidence IDs by reason and prioritize the checks. '
                'Return JSON {"findings":[{"reason":"...", "ids":[1], "focus":"..."}]}. '
                'Use only these reason-to-focus choices: ' + json.dumps(FOCUS)
                + '\nEvidence: ' + json.dumps(rows)),
    )
    client = HTTPConnection('127.0.0.1', 11434, timeout=30)
    try:
        client.request('POST', '/api/generate', json.dumps(request),
                       {'Content-Type': 'application/json'})
        response = client.getresponse()
        if response.status != 200:
            raise ValueError('Local generation failed')
        answer = json.loads(response.read(131072))
        if (answer.get('model') != name or answer.get('done') is not True
                or answer.get('done_reason') == 'length'):
            raise ValueError('Incomplete generation')
        return answer
    finally:
        client.close()


def validate_findings(rows, findings):
    expected = {r['id']: r['reason'] for r in rows}
    if not isinstance(findings, list):
        return False
    for item in findings:
        if (set(item) != {'ids', 'reason', 'focus'} or not isinstance(item['ids'], list)
                or not item['ids'] or item['reason'] not in FOCUS
                or FOCUS[item['reason']] != item['focus']):
            return False
        for key in item['ids']:
            if type(key) is not int or expected.pop(key, None) != item['reason']:
                return False
    return not expected


def explain(report, model, *, generator=None):
    references = []
    rows = evidence(report, references)
    if not rows or len(rows) > 100:
        return dict(status='skipped', model_ms=0)
    started = perf_counter()
    result = dict(status='unavailable')
    try:
        lock = Path(gettempdir()) / 'python-orchestrator-ollama-11434'
        with locked_config(lock, blocking=False):
            answer = (generator or generate)(model, rows)
        result['status'] = 'unreliable'
        duration = answer.get('load_duration')
        if type(duration) is int and duration >= 0:
            result['load_ms'] = round(duration / 1e6, 3)
        findings = json.loads(answer['response'])['findings']
        if validate_findings(rows, findings):
            result.update(status='verified', findings=findings, references=references)
    except (OSError, ValueError, HTTPException, AttributeError, KeyError, TypeError,
            OverflowError, RecursionError):
        pass
    result['model_ms'] = round((perf_counter() - started) * 1000, 3)
    return result
