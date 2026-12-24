"""Repeatable offline diagnostic comparison. No model or network required."""

import json
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from benchmarks.summarize import codex_credits
from orchestrator import log_seal
from orchestrator_diagnostics import FOCUS, explain, summarize
from orchestrator_summary import payload_size


CORPUS = [
    ('unit', 'failed', 1,
     'FAILED tests/test_sum.py::TestSum::test_round[0] - AssertionError: mismatch\n'
     'FAILED tests/test_sum.py::TestSum::test_round[1] - AssertionError: mismatch\n'
     'ERROR tests/test_sum.py::test_import - ImportError: demo\n'
     '2 failed, 1 error in 0.3s\n'),
    ('legacy', 'failed', 1,
     'FAIL: test_empty (tests.test_old.TestOld.test_empty)\n'
     'Traceback (most recent call last):\n  File "tests/test_old.py", line 7, in test_empty\n'
     'ValueError: sample\nRan 3 tests in 0.1s\nFAILED (failures=1)\n'),
    ('lint', 'failed', 2, 'src/core.py:5:8: F401 import\n' * 3 + 'Found 3 errors.\n'),
    ('slow', 'timed_out', None, '1 passed in 0.5s\n'),
    ('cut', 'passed', 0, '1 passed in 0.4s\n'),
    ('opaque', 'failed', 42, 'unrecognized diagnostic\n'),
]
EXPECTED_TESTS = {
    'tests/test_sum.py::TestSum::test_round[0]', 'tests/test_sum.py::TestSum::test_round[1]',
    'tests/test_sum.py::test_import', 'tests.test_old.TestOld.test_empty',
}
EXPECTED_BLOCKERS = {
    ('unit', 'AssertionError'), ('unit', 'ImportError'), ('legacy', 'ValueError'),
    ('lint', 'F401'), ('slow', 'timed_out'), ('cut', 'truncated'),
    ('opaque', 'unknown_format'),
}


def fixture(folder):
    records = []
    for i, (name, status, code, body) in enumerate(CORPUS, 1):
        path = folder / f'check-baseline-{i}.log'
        path.write_bytes((('local fixture progress\n' * 160) + body).encode())
        records.append(dict(name=name, status=status, exit_code=code,
                            log=path.name, **log_seal(path)))
        if name == 'cut':
            path.write_bytes(path.read_bytes()[:-5])
    return records


def coverage(report):
    checks = report['checks']
    tests = {t for c in checks for t in c['failed_tests']}
    reasons = {(c['name'], g['reason']) for c in checks for g in c['groups']}
    reasons.update((c['name'], issue) for c in checks for issue in c['issues'])
    return dict(test_ids=len(tests & EXPECTED_TESTS), expected_ids=len(EXPECTED_TESTS),
                blockers=len(reasons & EXPECTED_BLOCKERS), expected_blockers=len(EXPECTED_BLOCKERS),
                correct=(tests == EXPECTED_TESTS and EXPECTED_BLOCKERS <= reasons
                         and not any(c['ok'] for c in checks) and not report['ok']))


def charge(pages):
    """Illustrative token inputs only. No account data or measured billing."""
    cached = 0
    credits = 0
    for size in pages:
        fresh = ceil(size / 3) + 80
        credits += codex_credits(dict(input_tokens=cached + fresh,
                                      cached_input_tokens=cached, output_tokens=80))
        cached += fresh + 80
    return dict(reads=len(pages), bytes=sum(pages), simulated_credits=round(credits, 8))


def simulate(mode):
    def generate(model, rows):
        if mode == 'unavailable':
            raise OSError('Simulated outage')
        groups = {}
        for row in rows:
            groups.setdefault(row['reason'], []).append(row['id'])
        findings = [dict(reason=k, ids=ids, focus=FOCUS[k]) for k, ids in groups.items()]
        if mode == 'incorrect':
            findings.pop()
        return dict(response=json.dumps(dict(findings=findings)))
    return generate


def compare():
    with TemporaryDirectory() as temp:
        folder = Path(temp).resolve()
        records = fixture(folder)
        started = perf_counter()
        raw = [dict(c, text=(folder / c['log']).read_text(encoding='utf-8')) for c in records]
        size = payload_size(raw)
        raw_ms = (perf_counter() - started) * 1000
        report = summarize(folder, records, [c['name'] for c in records], 'baseline', 'failed')
    quality = coverage(report)
    # Exclude fluctuating timer digits from the simulated transport.
    elapsed = report.pop('python_ms')
    compact = payload_size(report)
    methods = {
        'full': dict(charge([min(4096, size-i) for i in range(0, size, 4096)]),
                     local_ms=round(raw_ms, 3)),
        'python': dict(charge([compact]), local_ms=elapsed),
    }
    for mode in ('correct', 'incorrect', 'unavailable'):
        extra = explain(report, 'ollama/fixture:local', generator=simulate(mode))
        runtime = extra.pop('model_ms')
        pages = [payload_size(dict(report, explanation=extra))]
        if extra['status'] == 'unreliable':
            pages.append(compact)
        startup = 0 if mode == 'unavailable' else 500
        methods['ollama_' + mode] = dict(
            charge(pages), status=extra['status'], rereads=len(pages)-1,
            local_ms=round(elapsed + runtime, 3), stub_ms=runtime,
            simulated_startup_ms=startup, simulated_total_ms=round(elapsed + runtime + startup, 3),
            errors=int(extra['status'] == 'unreliable'))
    return dict(simulated=True, quality=quality, methods=methods, default='python')


def main():
    report = compare()
    print(json.dumps(report, indent=2))
    if not report['quality']['correct']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
