"""Opt-in Flash feedback for isolated tasks. Never forward test output verbatim."""

import json
import re
from hashlib import sha256

from orchestrator_feedback import diagnose, public

_HEADER = re.compile(r'^(?:FAIL|ERROR): (test\w*) \(', re.MULTILINE)
_ERROR = re.compile(
    r'^(AssertionError|ValueError|TypeError|KeyError|IndexError|AttributeError|'
    r'InvalidOperation|ZeroDivisionError|NameError|OverflowError|RuntimeError|'
    r'decimal\.InvalidOperation)(?::.*)?$',
    re.MULTILINE,
)
_FRAME = re.compile(r'^  File "([^"]+)", line (\d{1,7})', re.MULTILINE)
_ENVIRONMENT = re.compile(
    r'^(?:ModuleNotFoundError|ImportError|PermissionError|FileNotFoundError|'
    r'OSError|TimeoutError|ConnectionError|MemoryError):',
    re.MULTILINE,
)


def reasoning_status(usage, choice):
    """Absence of a counter cannot prove zero. Never retain reasoning text."""
    message = choice.get('message') if isinstance(choice, dict) else None
    if isinstance(message, dict) and (message.get('reasoning_content') or message.get('reasoning')):
        return 'observed'
    details = usage.get('completion_tokens_details')
    counts = [
        obj['reasoning_tokens']
        for obj in (usage, details)
        if isinstance(obj, dict) and 'reasoning_tokens' in obj
    ]
    if any(type(n) is int and n > 0 for n in counts):
        return 'observed'
    if counts and all(type(n) is int and n == 0 for n in counts):
        return 'zero'
    return 'unknown'


def unittest_issues(text, files):
    headers = list(_HEADER.finditer(text))
    if not headers or not re.search(r'^FAILED \((?:failures|errors)=', text, re.MULTILINE):
        return []
    issues = []
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        block = text[header.end() : end]
        errors = list(_ERROR.finditer(block))
        if not errors or not public(header[1]):
            return []
        error = errors[-1]
        item = {'test': header[1], 'error': error[1]}
        for path, line in _FRAME.findall(block):
            for name in files:
                if path == name or path.endswith('/' + name):
                    item.update(file=name, line=int(line))
        if error[1] != 'AssertionError' and 'file' not in item:
            return []
        # Derive a numeric constraint from the interpreter, never a fixture answer.
        digits = re.match(r'ValueError: Exceeds the limit \((\d{1,7}) digits\)', error[0])
        if digits:
            item['integer_conversion_limit'] = int(digits[1])
        issues.append(item)
    return issues


def diagnostics(tree, files, directory, attempt):
    issues = []
    for group in ('checks', 'regressions'):
        for index, check in enumerate(attempt.get(group, [])):
            if check['status'] == 'passed':
                continue
            path = directory / check['log']
            if not path.is_file() or path.stat().st_size > 64000:
                return []
            text = path.read_text('utf8', errors='replace')
            if _ENVIRONMENT.search(text):
                return []
            if group == 'regressions':
                if check['exit_code'] != 42 or text.strip().splitlines()[-1:] != [
                    'REGRESSION_MISMATCH'
                ]:
                    return []
                rows = [{'error': 'RegressionError'}]
            elif check['exit_code'] == 1:
                rows = unittest_issues(text, files)
                if not rows:
                    rows = diagnose(tree, files, text)
                    count = sum(
                        line.startswith(('FAILED ', 'ERROR ')) for line in text.splitlines()
                    )
                    if len(rows) != count:
                        return []
            else:
                return []
            if not rows:
                return []
            for row in rows:
                item = dict(row, group=group, index=index)
                if item not in issues:
                    issues.append(item)
    return issues if len(issues) <= 10 else []


class Feedback:
    """One invocation owns all retries. A fingerprint is scoped to the pinned base."""

    def __init__(self, report):
        self.report = report
        self.seen = {sha256(b'').hexdigest()}
        self.current = sha256(b'').hexdigest()
        self.failures = set()
        self.history = set()
        self.context = None

    def record(self, attempt, digest):
        attempt.update(
            number=len(self.report['attempts']),
            before_sha256=self.current,
            after_sha256=digest,
            retry_reason='failed_checks' if self.context else None,
        )
        if attempt['worker'] == 'passed' and digest in self.seen:
            reason = 'unchanged_patch' if digest == self.current else 'repeated_patch'
            self.report['stop_reason'] = reason
            return False
        self.current = digest
        self.seen.add(digest)
        return True

    def retry(self, attempt, issues, limit):
        attempt['diagnostics'] = issues
        if not issues:
            self.report['stop_reason'] = 'unclassified_check_failure'
            return False
        # A line moving within a file is not progress.
        keys = {
            json.dumps({k: v for k, v in item.items() if k != 'line'}, sort_keys=True)
            for item in issues
        }
        attempt['resolved'] = [json.loads(k) for k in sorted(self.failures - keys)]
        attempt['introduced'] = [json.loads(k) for k in sorted(keys - self.failures)]
        if frozenset(keys) in self.history or self.failures and not self.failures - keys:
            self.report['stop_reason'] = 'repeated_failure'
            return False
        if attempt['number'] >= limit:
            self.report['stop_reason'] = 'attempt_limit'
            return False
        self.history.add(frozenset(keys))
        self.failures = keys
        self.context = {'patch_sha256': self.current, 'issues': issues}
        return True

    def finish(self, status):
        attempts = self.report['attempts']
        last = attempts[-1] if attempts else {}
        reason = self.report.get('stop_reason', status)
        baseline = self.report.get('baseline') or {}
        if status in ('cancelled', 'cost_unknown', 'budget_exhausted', 'orchestrator_error'):
            reason = status
        elif 'timed_out' in (status, last.get('worker')) or any(
            row['status'] == 'timed_out'
            for group in ('checks', 'regressions')
            for row in (last or baseline).get(group, [])
        ):
            reason = 'timed_out'
        elif status == 'baseline_failed':
            reason = 'baseline_failure'
        elif status in ('check_error', 'baseline_error') and reason == status:
            reason = 'check_execution_error'
        elif status.startswith('worker_') and reason == status:
            reason = 'incomplete_worker_response'
        if status == 'ready_for_review':
            last.update(resolved=[json.loads(k) for k in sorted(self.failures)], introduced=[])
        if last:
            last['decision'] = reason
        issues = last.get('diagnostics', [])
        if reason in ('unchanged_patch', 'repeated_patch') and self.context:
            issues = self.context['issues']
        self.report['feedback'] = {
            'reason': reason,
            'attempts': len(attempts),
            'issues': issues[:3],
        }
