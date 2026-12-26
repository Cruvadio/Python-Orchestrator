"""Independent, offline stage 41 acceptance and reconstruction of Git patches."""

import argparse
import json
from hashlib import sha256
from pathlib import Path
from time import monotonic

from benchmarks.stage41_live import PILOT, ROOT, bench, image
from orchestrator import read_object, run_environment
from orchestrator_graph import integrate
from orchestrator_mcp import write_json
from orchestrator_series import operation


def audit(route):
    started = monotonic()
    docker = image()
    direct = route == 'direct'
    folder = ROOT / 'control' if direct else PILOT
    repo = folder / 'repo'
    base = read_object(ROOT / 'plan.json')['base']
    command = bench.fixture.command
    if command(repo, 'rev-parse', 'HEAD').decode().strip() != base:
        raise ValueError('Different starting tree')
    if direct:
        chat = read_object(folder / 'chat.json')
        sources = json.loads(chat['answer'])
        if set(sources) != set(bench.FILES):
            raise ValueError('Unrequested files')
    else:
        state = operation(folder / 'jobs', read_object(folder / 'compact.json')['series_id'])
    target = PILOT / route
    target.mkdir(exist_ok=True)
    results = {}
    for name in bench.names(3):
        work = target / name
        work.mkdir(exist_ok=True)
        allowed = {f'{name}/{file}' for file in bench.FILES}
        partial = False
        flags = ['--binary', '--full-index', '--no-ext-diff', '--no-textconv']
        if direct:
            for file, text in sources.items():
                (repo / name / file).write_bytes(text.encode())
            refs = [base, '--', name]
            decision = {}
        else:
            row = state['graphs'][name]
            path = folder / 'jobs-graphs' / row['graph_id']
            graph = read_object(path / 'graph.json')
            partial = not row.get('patch_sha256')
            nodes = graph['groups']
            if partial:
                # Inspect only, without modifying a graph, branch or decision.
                nodes = [
                    dict(n, digest=read_object(Path(n['report_path']))['patch_sha256'])
                    for n in nodes
                    if n['state'] in ('accepted', 'ready_for_review')
                ]
            tip = integrate(repo, base, nodes, path)
            refs = [base, tip]
            decision = {'graph_id': row['graph_id']}
        data = command(repo, 'diff', *flags, *refs)
        digest = sha256(data).hexdigest()
        if not direct and not partial and digest != row['patch_sha256']:
            raise ValueError('Unexpected aggregate patch')
        (target / (name + '.patch')).write_bytes(data)
        files = set(command(repo, 'diff', '--name-only', *refs).decode().splitlines())
        if not files <= allowed or not partial and files != allowed:
            raise ValueError('Unexpected scope')
        for file in sorted(allowed):
            source = (
                (repo / file).read_bytes() if direct else command(repo, 'show', tip + ':' + file)
            )
            (work / Path(file).name).write_bytes(source)
        (work / 'orders_checks.py').write_bytes(bench.fixture.CHECKS)
        (work / 'regression.py').write_bytes(bench.fixture.EXTRA)
        codes = []
        for script in (['orders_checks.py', '--all'], ['regression.py']):
            log = target / (name + '-' + script[0] + '.log')
            status, code = docker.run_check(
                ['python', '-B', *script], work, log, 90, run_environment(), lambda: False
            )
            codes.append(code if status == 'passed' else code or -1)
        passed = not partial and codes == [0, 0] and (direct or row['status'] == 'accepted')
        if partial:
            decision.update(partial=True, missing=sorted(allowed - files))
            if name + '/amounts.py' in files:
                probe = (
                    'from amounts import cents\n'
                    "assert cents('1'+'0'*4500)==10**4502\n"
                    "assert cents('1.2')==120 and cents('-0.005')==-1"
                )
                status, _ = docker.run_check(
                    ['python', '-B', '-X', 'int_max_str_digits=640', '-c', probe],
                    work,
                    target / (name + '-digits.log'),
                    90,
                    run_environment(),
                    lambda: False,
                )
                decision['digits'] = status
        results[name] = dict(
            decision,
            patch_sha256=digest,
            file_scope=True,
            exit_codes=codes,
            independent_tests=codes[0] == 0,
            no_regressions=codes[1] == 0,
            accepted=passed,
            blockers=[] if passed else ['acceptance'],
        )
    if direct and set(command(repo, 'diff', '--name-only', base).decode().splitlines()) != {
        f'{name}/{file}' for name in results for file in bench.FILES
    }:
        raise ValueError('Control scope changed')
    record = {
        'passed': all(r['accepted'] for r in results.values()),
        'results': results,
        'audit_seconds': round(monotonic() - started, 3),
    }
    write_json(folder / 'audit.json', record)
    print(json.dumps(record))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('route', choices=['direct', 'experiment'])
    audit(parser.parse_args().route)
