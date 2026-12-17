import argparse
import codecs
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID, uuid4

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from orchestrator import read_object, run_task, tail


LOG_LIMIT = 2_000
DIFF_PAGE_SIZE = 8_000


def write_json(path, value):
    pending = path.with_suffix('.tmp')
    pending.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + '\n',
        encoding='utf-8',
    )
    pending.replace(path)


def run_job(folder, config):
    status_path = folder / 'status.json'
    write_json(status_path, {'state': 'running'})
    try:
        run_dir, report = run_task(folder / 'task.json', config)
        report_path = run_dir / 'report.json'
        write_json(report_path, report)
        write_json(status_path, {
            'state': 'finished', 'outcome': report['status'],
            'report_path': str(report_path),
        })
    except Exception as error:
        write_json(status_path, {
            'state': 'failed', 'error': str(error),
        })


def open_job(jobs, task_id):
    try:
        if UUID(task_id).hex != task_id:
            raise ValueError
    except ValueError as error:
        raise ToolError('Invalid task ID') from error
    folder = jobs / task_id
    if not (folder / 'task.json').is_file():
        raise ToolError('Unknown task ID')
    return folder


def create_server(config, jobs):
    repositories = read_object(config).get('repositories')
    if not isinstance(repositories, dict) or not repositories:
        raise ValueError('Configure at least one repository before starting MCP')
    jobs.mkdir(parents=True, exist_ok=True)
    mcp = FastMCP(
        'Python Orchestrator',
        instructions=(
            'Delegate scoped local coding changes. Use list_repositories to '
            'find allowed repository and check names, then submit_task. '
            'Poll get_task_status with the returned ID. When finished, read '
            'get_task_result and get_task_diff, then review the changes.'
        ),
    )
    active = {}

    def job_status(folder):
        state = read_object(folder / 'status.json')
        process = active.get(folder.name)
        if process is not None and process.poll() is not None:
            active.pop(folder.name, None)
            # The worker may have published its report just before exiting.
            state = read_object(folder / 'status.json')
            if state['state'] in ('queued', 'running'):
                state = {
                    'state': 'failed',
                    'error': f'Worker exited early ({process.returncode})',
                }
                write_json(folder / 'status.json', state)
        return state

    @mcp.tool
    def list_repositories() -> dict:
        """List repository aliases and check names available for delegation."""
        return {
            name: sorted(settings.get('checks', {}))
            for name, settings in repositories.items()
        }

    @mcp.tool
    def submit_task(repo: str, goal: str, acceptance: list[str],
                    checks: list[str], base_ref: str = 'HEAD') -> dict:
        """Start a local job. Use a configured repository and named checks."""
        settings = repositories.get(repo)
        if settings is None:
            raise ToolError('Unknown repository alias. Use list_repositories.')
        if not checks or set(checks) - settings.get('checks', {}).keys():
            raise ToolError('Select checks configured for this repository.')
        task_id = uuid4().hex
        folder = jobs / task_id
        folder.mkdir()
        write_json(folder / 'task.json', {
            'repo': repo, 'base_ref': base_ref, 'goal': goal,
            'acceptance': acceptance, 'checks': checks,
        })
        write_json(folder / 'status.json', {'state': 'queued'})
        options = {'start_new_session': True}
        if os.name == 'nt':
            options = {'creationflags': (
                subprocess.DETACHED_PROCESS
                | subprocess.CREATE_NEW_PROCESS_GROUP
            )}
        command = [
            sys.executable, '-m', 'orchestrator_mcp', '--config', str(config),
            '--run-job', str(folder),
        ]
        try:
            with (folder / 'runner.log').open('wb') as log:
                active[task_id] = subprocess.Popen(
                    command, stdin=subprocess.DEVNULL, stdout=log,
                    stderr=subprocess.STDOUT, **options,
                )
        except OSError as error:
            write_json(folder / 'status.json', {
                'state': 'failed', 'error': str(error),
            })
            return {'task_id': task_id, 'state': 'failed', 'error': str(error)}
        return {'task_id': task_id, 'state': 'queued'}

    @mcp.tool
    def get_task_status(task_id: str) -> dict:
        """Read job state. A finished job also includes its outcome."""
        folder = open_job(jobs, task_id)
        state = job_status(folder)
        return {'task_id': task_id, **state}

    @mcp.tool
    def get_task_result(task_id: str) -> dict:
        """Read the final report and a short tail from each test run."""
        folder = open_job(jobs, task_id)
        state = job_status(folder)
        if state['state'] != 'finished':
            return {'task_id': task_id, **state}
        path = Path(state['report_path'])
        report = read_object(path)
        for attempt in report['attempts']:
            for check in attempt['checks']:
                log = path.parent / check['log']
                if log.is_file():
                    check['output_tail'] = tail(log, LOG_LIMIT)
        return {'task_id': task_id, 'report_path': str(path), 'report': report}

    @mcp.tool
    def get_task_diff(task_id: str, offset: int = 0) -> dict:
        """Read a page of the final diff. Use next_offset for the next page."""
        folder = open_job(jobs, task_id)
        state = job_status(folder)
        if state['state'] != 'finished':
            return {'task_id': task_id, **state}
        if offset < 0:
            raise ToolError('offset must be non-negative')
        report = read_object(Path(state['report_path']))
        if report['patch'] is None:
            return {'task_id': task_id, 'patch_path': None, 'diff': None}
        path = Path(report['patch'])
        with path.open('rb') as stream:
            stream.seek(offset)
            data = stream.read(DIFF_PAGE_SIZE)
            more = bool(stream.read(1))
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        diff = decoder.decode(data, final=not more)
        pending, _ = decoder.getstate()
        next_offset = offset + len(data) - len(pending) if more else None
        return {
            'task_id': task_id, 'patch_path': str(path),
            'offset': offset, 'next_offset': next_offset,
            'diff': diff,
        }

    return mcp


def main(argv=None):
    parser = argparse.ArgumentParser(prog='orchestrator-mcp')
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--jobs-dir', type=Path)
    parser.add_argument('--run-job', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    config = args.config.resolve()
    if args.run_job:
        run_job(args.run_job.resolve(), config)
        return
    jobs = args.jobs_dir or config.parent / '.orchestrator/mcp-jobs'
    create_server(config, jobs.resolve()).run(transport='stdio')


if __name__ == '__main__':
    main()
