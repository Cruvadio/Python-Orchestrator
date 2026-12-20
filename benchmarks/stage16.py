"""Replay local order patches in Docker. No model or provider calls."""

from hashlib import sha256
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from benchmarks.stage14 import CHECK, FILES, ROOT, control, fixture
from orchestrator import (
    git, read_object, run_checks, run_environment, run_process, snapshot,
)
from orchestrator_isolation import DockerIsolation
from orchestrator_quality import assess
from orchestrator_sessions import save


PROFILE = dict(function='cents', kind='decimal_cents', digits=4501,
               repair=True)


def replay(source, output, docker):
    output.mkdir(parents=True, exist_ok=True)
    receipt = read_object(source / 'summary.json')
    patch = source / 'changes.patch'
    if sha256(patch.read_bytes()).hexdigest() != receipt['patch_sha256']:
        raise ValueError('Saved patch changed')
    env = run_environment()
    checks = {'orders': CHECK + ['--all']}
    with TemporaryDirectory(dir=output) as temp:
        repo = Path(temp) / 'repo'
        fixture(repo)
        base = git(repo, 'rev-parse', 'HEAD', env=env).decode().strip()
        subprocess.run(['git', 'apply', str(patch)], cwd=repo,
                       env=env, check=True)
        initial = run_checks(checks, repo, output, 'original', 90, env,
                             isolation=docker)
        if initial[0]['status'] != 'passed':
            raise ValueError('Original checks failed')
        report = dict(base_commit=base, worker_files=list(FILES),
                      source_digest=receipt['patch_sha256'], checks=initial,
                      isolation_image=docker.image)
        settings = {'boundary_checks': {'amounts.py': PROFILE}}
        report['status'] = assess(repo, output, report, settings, checks,
                                  docker, 90, env, lambda: False)
        data, report['diff_stat'] = snapshot(repo, base, output, env)
        report['patch_sha256'] = sha256(data).hexdigest()
        save(output / 'result.json', report)
        print(source.name, report['status'], report['quality'])
        if (report['status'] != 'ready_for_review'
                or not report['quality']['repair']['accepted']):
            raise ValueError('Local repair was not verified')


def main():
    receipt = control()
    docker = DockerIsolation({'backend': 'docker'}, run_process)
    docker.verify_image()
    for name in ('graph-pilot', 'graph-index15'):
        source = ROOT / name
        if read_object(source / 'measurement.json')['key'] != receipt['key']:
            raise ValueError('Different benchmark')
        replay(source, ROOT / 'stage16' / name, docker)


if __name__ == '__main__':
    main()
