import argparse
import ast
from collections import Counter
from difflib import SequenceMatcher
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from orchestrator import (
    config_path, git, read_object, resolve_base, run_environment,
    run_process, run_task, snapshot,
)
from orchestrator_isolation import DockerIsolation


TARGET = 'tests/unit_tests/getbi/test_mcp_excel_parser.py'
REPO = 'getbi-superset-mcp'
CHECK = ['python', '-m', 'pytest', '-q', '--noconftest', '-p',
         'no:cacheprovider', TARGET]
MODEL = 'proxyapi/deepseek/deepseek-v4.1-flash-1214'
HERE = Path(__file__).resolve().parent


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n',
                    encoding='utf-8')


def codex(path, stage, prompt, schema, model, *, session=None, persist=False):
    """Keep sessions private by default. Resume only this folder's own ID."""
    thread = path / 'review-thread.json'
    if session is not None:
        if not persist or read_object(thread) != dict(id=session, model=model):
            raise ValueError('Resume requires the original benchmark session')
        from uuid import UUID
        if str(UUID(session)) != session:
            raise ValueError('Invalid session ID')
    shape = path / f'{stage}-schema.json'
    save(shape, {
        'type': 'object', 'properties': {
            key: {'type': value} for key, value in schema.items()
        },
        'required': list(schema), 'additionalProperties': False,
    })
    result = path / f'{stage}-result.json'
    started = monotonic()
    with (path / f'{stage}.jsonl').open('wb') as stdout:
        with (path / f'{stage}.stderr').open('wb') as stderr:
            command = [
                'codex', 'exec', '--ignore-user-config',
                '--skip-git-repo-check', '--sandbox', 'read-only',
                '-c', 'model_reasoning_effort="medium"', '--model', model,
                '--json', '--cd', str(path),
            ]
            if not persist:
                command.append('--ephemeral')
            if session:
                command.append('resume')
            command.extend(['--output-schema', str(shape),
                            '--output-last-message', str(result)])
            if session:
                command.append(session)
            subprocess.run([*command, '-'], input=prompt.encode('utf-8'),
                           stdout=stdout, stderr=stderr,
                           timeout=900, check=True)
    if persist:
        started_ids = [e['thread_id'] for e in events(path, stage)
                       if e.get('type') == 'thread.started']
        if len(started_ids) != 1 or session and started_ids != [session]:
            raise ValueError('Unexpected Codex session')
        save(thread, dict(id=started_ids[0], model=model))
    duration = round(monotonic() - started, 2)
    return read_object(result), codex_usage(path, stage), duration


def events(path, stage):
    for line in (path / f'{stage}.jsonl').read_text('utf-8-sig').splitlines():
        yield json.loads(line)


def codex_usage(path, stage):
    usage = Counter()
    for event in events(path, stage):
        if event.get('type') == 'turn.completed':
            usage.update(event['usage'])
    if not usage.get('input_tokens'):
        raise ValueError(f'Codex did not report token usage for {stage}')
    return dict(usage)


def read_added_test(base, candidate, expected):
    old = ast.parse(base)
    new = ast.parse(candidate)
    functions = [node for node in new.body if isinstance(node, ast.FunctionDef)
                 and node.name == expected]
    if len(functions) != 1:
        raise ValueError(f'Expected exactly one added test: {expected}')
    added = functions[0]
    new.body.remove(added)
    edited = SequenceMatcher(
        None, [ast.dump(node) for node in old.body],
        [ast.dump(node) for node in new.body], autojunk=False,
    )
    imports = []
    for kind, _, _, start, end in edited.get_opcodes():
        if kind == 'equal':
            continue
        inserted = new.body[start:end]
        if kind != 'insert' or not all(
            isinstance(node, (ast.Import, ast.ImportFrom)) for node in inserted
        ):
            raise ValueError('Source changes code outside the new test')
        imports.extend(ast.get_source_segment(candidate, node)
                       for node in inserted)
    return '\n'.join([*imports, ast.get_source_segment(candidate, added)])


def test_worktree(isolation, worktree, path, file):
    state, _ = isolation.run_check(
        CHECK, worktree, path / file, 90, run_environment(), None,
    )
    return state


def direct(case, repo, base, original, path, isolation, codex_model,
           retry=False):
    env = run_environment()
    worktrees = Path.home() / '.codex/worktrees'
    with TemporaryDirectory(prefix='excel-bench-', dir=worktrees) as folder:
        worktree = Path(folder) / repo.name
        git(repo, 'worktree', 'add', '--detach', str(worktree), base, env=env)
        try:
            request = (
                f'{case["goal"]}\nWrite only one pytest function named '
                f'{case["test"]}. Preserve all existing code. Reuse book and '
                'parser from the selected test module below. Return its code '
                'as the JSON function field. Dependencies used only by the '
                'new function may be imported inside it.\n\n' + original
            )
            stage, log = 'implementation', 'final.log'
            if retry:
                initial = read_object(path / 'implementation-result.json')
                failure = (path / 'final.log').read_text('utf-8')
                request += (
                    '\n\nPrevious function:\n' + initial['function']
                    + '\n\nLocal test failure:\n' + failure[-6000:]
                )
                stage, log = 'repair', 'retry.log'
            else:
                baseline = test_worktree(
                    isolation, worktree, path, 'baseline.log',
                )
                if baseline != 'passed':
                    raise ValueError('Direct arm baseline failed')
            result, usage, seconds = codex(
                path, stage, request, {'function': 'string'},
                codex_model,
            )
            candidate = original.rstrip('\n') + '\n\n\n'
            candidate += result['function'].strip() + '\n'
            read_added_test(original, candidate, case['test'])
            (worktree / TARGET).write_text(candidate, encoding='utf-8')
            checked = test_worktree(isolation, worktree, path, log)
            if retry:
                (path / 'first-attempt.patch').write_bytes(
                    (path / 'changes.patch').read_bytes(),
                )
            snapshot(worktree, base, path, env)
            return candidate, checked, usage, seconds
        finally:
            if worktree.resolve().parent != Path(folder).resolve():
                raise ValueError('Temporary benchmark worktree path changed')
            git(repo, 'worktree', 'remove', '--force', str(worktree), env=env)


def delegated(case, base, path, settings, repository, codex_model):
    completed = path / 'delegated-run.json'
    if completed.is_file():
        report = read_object(Path(read_object(completed)['report']))
        if report['base_commit'] != base:
            raise ValueError('Saved run uses a different base commit')
        usage = codex_usage(path, 'planning')
        seconds = elapsed_between(
            path, 'planning-schema.json', 'planning.jsonl',
        )
        return delegated_output(path, report, usage, seconds)
    plan_prompt = (
        f'Task: {case["goal"]}\nWrite one concise execution plan for a coding '
        f'agent. The only approved file is {TARGET}. Name the new test '
        f'{case["test"]}. Preserve the task criteria. No code in the plan.'
    )
    plan, usage, seconds = codex(
        path, 'planning', plan_prompt, {'instructions': 'string'}, codex_model,
    )
    task = path / 'task.json'
    save(task, {
        'repo': REPO, 'base_ref': base, 'baseline': True, 'model': MODEL,
        'goal': case['goal'],
        'acceptance': [
            f'Add exactly one test named {case["test"]} in {TARGET}.',
            'Preserve every existing test and all production code.',
            'Implementation plan: ' + plan['instructions'],
        ],
        'checks': ['excel-parser'],
    })
    run_dir, report = run_task(task, settings, repository=repository)
    save(run_dir / 'report.json', report)
    save(completed, {'report': str(run_dir / 'report.json')})
    return delegated_output(path, report, usage, seconds)


def delegated_output(path, report, usage, seconds):
    run_dir = Path(read_object(path / 'delegated-run.json')['report']).parent
    if not report['patch'] or not report['worktree']:
        raise ValueError(f'Flash did not produce a patch: {report["status"]}')
    patch = Path(report['patch']).read_bytes()
    (path / 'changes.patch').write_bytes(patch)
    changed = git(
        Path(report['worktree']), 'diff', '--name-only', report['base_commit'],
        '--', env=run_environment(),
    ).decode().splitlines()
    if changed != [TARGET]:
        raise ValueError(f'Model changed files outside the task: {changed}')
    usage_rows = []
    for log in run_dir.glob('worker-*-proxyapi.jsonl'):
        for line in log.read_text('utf-8').splitlines():
            if line.startswith('{'):
                usage_rows.append(json.loads(line))
    save(path / 'proxyapi-usage.json', usage_rows)
    candidate = (Path(report['worktree']) / TARGET).read_text('utf-8')
    return candidate, report['status'], usage, seconds


def elapsed_between(path, first, last):
    started = (path / first).stat().st_mtime
    finished = (path / last).stat().st_mtime
    return round(finished - started, 2)


def run_case(case, arm, repo, base, source, output, settings, repository,
             isolation, codex_model):
    path = output / case['id'] / arm
    done = path / 'measurement.json'
    if done.exists():
        return
    path.mkdir(parents=True, exist_ok=True)
    lease = path / 'running'
    try:
        lease.touch(exist_ok=False)
    except FileExistsError:
        raise ValueError(f'Benchmark arm already running: {case["id"]} {arm}')
    try:
        if not done.exists():
            measure_case(case, arm, repo, base, source, path, done, settings,
                         repository, isolation, codex_model)
    finally:
        lease.unlink()


def measure_case(case, arm, repo, base, source, path, done, settings,
                 repository, isolation, codex_model):
    print(f'{case["id"]} {arm} started', flush=True)
    started = monotonic()
    prior_elapsed = 0
    if arm == 'codex':
        candidate, checked, usage, implementation_seconds = direct(
            case, repo, base, source, path, isolation, codex_model,
        )
    else:
        if (path / 'delegated-run.json').is_file():
            prior_elapsed = elapsed_between(
                path, 'planning-schema.json', 'delegated-run.json',
            )
        candidate, checked, usage, implementation_seconds = delegated(
            case, base, path, settings, repository, codex_model,
        )
    verdict, review_usage, review_seconds = review(
        case, source, candidate, checked, path, 'review', codex_model,
    )
    total = Counter(usage)
    total.update(review_usage)
    save(done, {
        'case': case['id'], 'arm': arm, 'base': base,
        'accepted': (
            verdict['accepted'] and checked in ('passed', 'ready_for_review')
        ),
        'check_result': checked, 'review_reason': verdict['reason'],
        'codex_model': codex_model, 'codex_usage': dict(total),
        'review_seconds': review_seconds, 'review_usage': review_usage,
        'implementation_or_planning_seconds': implementation_seconds,
        'elapsed_seconds': round(prior_elapsed + monotonic() - started, 2),
        'elapsed_from_file_times': bool(prior_elapsed),
    })
    print(f'{case["id"]} {arm} finished: {verdict["accepted"]}', flush=True)


def review(case, source, candidate, checked, path, stage, codex_model):
    try:
        function = read_added_test(source, candidate, case['test'])
    except (ValueError, SyntaxError) as error:
        return {'accepted': False, 'reason': str(error)}, {}, None
    review_prompt = (
        f'Review only the added function below for this regression-test '
        f'task: {case["goal"]}\nLocal check result: {checked}. '
        'Accept only if the function verifies every stated behavior with '
        'appropriate assertions. Return accepted=true or false and a short '
        f'reason. Do not write code.\n\n{function}'
    )
    return codex(
        path, stage, review_prompt,
        {'accepted': 'boolean', 'reason': 'string'}, codex_model,
    )


def finish_direct_retry(case, repo, base, source, path, isolation, model):
    done = path / 'measurement.json'
    first = read_object(done)
    if first['base'] != base or first['codex_model'] != model:
        raise ValueError('Cannot retry with a different commit or Codex model')
    if first['check_result'] != 'failed' or first.get('retried'):
        return
    with (path / 'repair-started').open('x'):
        pass
    print(f'{case["id"]} codex repair started', flush=True)
    started = monotonic()
    candidate, checked, usage, seconds = direct(
        case, repo, base, source, path, isolation, model, retry=True,
    )
    verdict, review_usage, review_seconds = review(
        case, source, candidate, checked, path, 'retry-review', model,
    )
    save(path / 'first-attempt-measurement.json', first)
    total = Counter(first['codex_usage'])
    total.update(usage)
    total.update(review_usage)
    reviews = Counter(first['review_usage'])
    reviews.update(review_usage)
    elapsed = first['elapsed_seconds'] + monotonic() - started
    first.update({
        'accepted': verdict['accepted'] and checked == 'passed',
        'check_result': checked, 'review_reason': verdict['reason'],
        'codex_usage': dict(total), 'review_usage': dict(reviews),
        'review_seconds': round(
            (first['review_seconds'] or 0) + (review_seconds or 0), 2,
        ),
        'implementation_or_planning_seconds': round(
            first['implementation_or_planning_seconds'] + seconds, 2,
        ),
        'elapsed_seconds': round(elapsed, 2),
        'retried': True,
    })
    save(done, first)
    accepted = first['accepted']
    print(f'{case["id"]} codex repair finished: {accepted}', flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--base', required=True)
    parser.add_argument('--only')
    parser.add_argument('--arm', choices=('codex', 'delegated'))
    parser.add_argument('--repair-direct', action='store_true')
    parser.add_argument('--model', default='gpt-6.2-sol')
    args = parser.parse_args()
    settings = args.config.resolve()
    output = args.output.resolve()
    config = read_object(settings)
    repository = dict(config['repositories'][REPO], worker_files=[TARGET])
    repository['isolation'] = {'backend': 'docker'}
    repository['container_checks'] = {'excel-parser': CHECK}
    path = config_path(repository['path'], settings.parent, 'repo')
    env = run_environment()
    base = resolve_base(path, args.base, env)
    source = git(path, 'show', f'{base}:{TARGET}', env=env).decode('utf-8')
    isolation = DockerIsolation(repository['isolation'], run_process)
    isolation.verify_image()
    cases = json.loads((HERE / 'getbi-excel.json').read_text('utf-8'))
    for index, case in enumerate(cases):
        if args.only and case['id'] != args.only:
            continue
        if args.repair_direct:
            finish_direct_retry(
                case, path, base, source, output / case['id'] / 'codex',
                isolation, args.model,
            )
            continue
        order = ('codex', 'delegated')
        if index % 2:
            order = tuple(reversed(order))
        for arm in order:
            if args.arm and arm != args.arm:
                continue
            run_case(case, arm, path, base, source, output, settings,
                     repository, isolation, args.model)


if __name__ == '__main__':
    main()
