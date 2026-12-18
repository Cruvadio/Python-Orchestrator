import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == 'nt', 'Uses Windows Credential Manager')
class ProxyApiKeyTest(unittest.TestCase):
    def test_explicit_key_takes_precedence_over_the_saved_key(self):
        from orchestrator import PROXYAPI_KEY, provider_environment

        with patch.dict(os.environ, {PROXYAPI_KEY: 'override'}, clear=True):
            with patch('orchestrator.proxyapi_keyring') as vault:
                self.assertEqual(provider_environment([PROXYAPI_KEY]),
                                 {PROXYAPI_KEY: 'override'})
                vault.assert_not_called()

    def test_saved_key_is_only_loaded_for_the_configured_provider(self):
        from orchestrator import (
            PROXYAPI_KEY, PROXYAPI_SERVICE, provider_environment,
        )

        with patch.dict(os.environ, {}, clear=True):
            with patch('orchestrator.proxyapi_keyring') as vault:
                vault.return_value.get_password.return_value = 'test-secret'
                self.assertEqual(
                    provider_environment(['DEEPSEEK_API_KEY']), {},
                )
                vault.assert_not_called()
                self.assertEqual(provider_environment([PROXYAPI_KEY]),
                                 {PROXYAPI_KEY: 'test-secret'})
                vault.return_value.get_password.assert_called_once_with(
                    PROXYAPI_SERVICE, PROXYAPI_KEY,
                )
                self.assertNotIn(PROXYAPI_KEY, os.environ)


class McpTest(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_submission_status_result_and_diff(self):
        from orchestrator import (
            configured_models, register_repository, remove_repository,
            save_models, save_worker_files,
        )

        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
        except ImportError:
            self.skipTest('Install the mcp extra for the stdio test')
        scratch = ROOT / '.orchestrator'
        scratch.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='mcp-test-', dir=scratch) as temporary:
            root = Path(temporary)
            repo = root / 'repo'
            repo.mkdir()
            (repo / 'value.txt').write_text('0', encoding='utf-8')
            (repo / 'other.txt').write_text('safe', encoding='utf-8')
            (repo / '.env').write_text('fixture only', encoding='utf-8')
            for args in (
                ['init'], ['add', '.'],
                ['-c', 'user.name=Test', '-c',
                 'user.email=test@example.invalid',
                 '-c', 'commit.gpgsign=false', 'commit', '-m', 'Fixture'],
            ):
                subprocess.run(
                    ['git', '-C', str(repo), *args], check=True,
                    capture_output=True,
                )
            alternate = root / 'alternate'
            subprocess.run(
                ['git', 'clone', '--local', str(repo), str(alternate)],
                check=True, capture_output=True,
            )
            worker = root / 'worker.py'
            worker.write_text(
                'import json\n'
                'import os\n'
                'import subprocess\n'
                'import sys\n'
                'import time\n'
                'from pathlib import Path\n'
                'model_index = sys.argv.index("--model") + 1\n'
                'assert sys.argv[model_index] == "alt/flash"\n'
                'policy = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])\n'
                'rules = {rule["resource"]: rule["effect"]\n'
                '         for rule in policy["policies"]}\n'
                'assert rules["read:*"] == rules["grep:*"] == "deny"\n'
                'assert rules["read:value.txt"] == "allow"\n'
                'assert "read:other.txt" not in rules\n'
                'if "Cancel after edit" in sys.argv[-1]:\n'
                '    Path("value.txt").write_text("partial")\n'
                '    print(\'{"type":"text","text":"Saved partial edit"}\', '
                'flush=True)\n'
                '    late = Path(__file__).with_name("late-child")\n'
                '    subprocess.Popen([sys.executable, "-c",\n'
                '        "from pathlib import Path; import sys, time; "\n'
                '        "time.sleep(3); Path(sys.argv[1]).touch()",\n'
                '        str(late)])\n'
                '    Path(__file__).with_name("ready-to-cancel").touch()\n'
                '    time.sleep(30)\n'
                '    sys.exit(0)\n'
                'retry = "Expected 80, got 100" in sys.argv[-1]\n'
                'value = "80" if retry else "100"\n'
                'for limit in ("90", "95"):\n'
                '    if "Set fixture to " + limit in sys.argv[-1]:\n'
                '        value = limit\n'
                'Path("value.txt").write_text(value)\n'
                'print(\'{"type":"text"}\')\n',
                encoding='utf-8',
            )
            settings = root / 'settings.json'
            checks = {'unit': [
                sys.executable, '-c',
                'from pathlib import Path; '
                'value = Path("value.txt").read_text(); '
                'print("value=" + value); '
                'assert value in ("0", "80", "90", "95"), '
                '"Expected 80, got 100"',
            ]}
            settings.write_text(json.dumps({
                'repositories': {},
                'opencode_command': [sys.executable, str(worker)],
                'additional_models': ['alt/flash'],
                'runs_dir': 'runs', 'worktrees_dir': 'worktrees',
            }), encoding='utf-8')
            params = StdioServerParameters(
                command=sys.executable,
                args=['-m', 'orchestrator_mcp', '--config', str(settings)],
                env=dict(os.environ, PYTHONPATH=str(ROOT)),
            )

            async def call(session, name, arguments=None):
                result = await session.call_tool(name, arguments)
                self.assertFalse(result.isError, result)
                return result.structuredContent

            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    self.assertEqual(await call(session, 'list_repositories'),
                                     {})
                    register_repository(settings, 'fixture', str(repo), checks)
                    with self.assertRaisesRegex(ValueError, 'уже занято'):
                        register_repository(
                            settings, 'fixture', str(repo), checks,
                        )
                    aliases = await call(session, 'list_repositories')
                    self.assertEqual(aliases, {'fixture': ['unit']})
                    config = json.loads(settings.read_text('utf-8'))
                    save_worker_files(
                        settings, 'fixture', config['repositories']['fixture'],
                        ['value.txt', 'other.txt'],
                    )
                    save_models(settings, configured_models(config),
                                ['alt/flash'], True)
                    defaults = await call(session, 'get_settings')
                    self.assertEqual(defaults['default_model'], 'alt/flash')
                    self.assertTrue(defaults['baseline'])
                    self.assertEqual(
                        defaults['repositories']['fixture']['files'],
                        ['value.txt', 'other.txt'],
                    )
                    task_args = {
                        'repo': 'fixture', 'goal': 'Adjust the value',
                        'acceptance': ['Value equals 80'],
                    }
                    denied = await session.call_tool(
                        'submit_task', dict(task_args, files=['.env']),
                    )
                    self.assertTrue(denied.isError)
                    submitted = await call(
                        session, 'submit_task',
                        dict(task_args, files=['value.txt']),
                    )
                    self.assertEqual(submitted['state'], 'queued')
                    task = {'task_id': submitted['task_id']}
                    _, entries = register_repository(
                        settings, 'renamed', str(alternate),
                        {'lint': [sys.executable, '-V']},
                        original_alias='fixture',
                    )
                    self.assertEqual(Path(entries['renamed']['path']),
                                     alternate)
                    self.assertEqual(await call(session, 'list_repositories'),
                                     {'renamed': ['lint']})
                    remove_repository(settings, 'renamed')
                    self.assertEqual(await call(session, 'list_repositories'),
                                     {})
                    self.assertTrue((alternate / '.git').is_dir())
                    self.assertEqual(
                        (alternate / 'value.txt').read_text(), '0',
                    )
                    for _ in range(100):
                        status = await call(session, 'get_task_status', task)
                        if status['state'] not in ('running', 'queued'):
                            break
                        await asyncio.sleep(0.1)
                    self.assertEqual(status['outcome'], 'ready_for_review')
                    self.assertEqual(status['stages'], [
                        'preparing', 'baseline', 'worker', 'checks', 'retry',
                        'retry_checks', 'saving',
                    ])
                    response = await call(session, 'get_task_result', task)
                    self.assertEqual(response['report']['model'], 'alt/flash')
                    self.assertEqual(response['report']['worker_files'],
                                     ['value.txt'])
                    baseline = response['report']['baseline']
                    self.assertEqual(baseline['status'], 'passed')
                    self.assertIn('value=0',
                                  baseline['checks'][0]['output_tail'])
                    attempts = response['report']['attempts']
                    self.assertEqual(len(attempts), 2)
                    self.assertIn('Expected 80',
                                  attempts[0]['checks'][0]['output_tail'])
                    self.assertEqual(attempts[1]['checks'][0]['status'],
                                     'passed')
                    brief = await call(session, 'get_task_summary', task)
                    compact = await call(session, 'get_task_result',
                                         dict(task, compact=True))
                    self.assertEqual(brief, compact)
                    self.assertNotIn('output_tail', json.dumps(brief))
                    self.assertNotIn('worktree', brief['report'])
                    self.assertEqual(brief['report']['baseline']['unit'],
                                     'passed')
                    self.assertEqual(
                        [a['checks']['unit']
                         for a in brief['report']['attempts']],
                        ['failed', 'passed'],
                    )
                    preview = await call(session, 'get_relevant_diff',
                                         dict(task, file='value.txt', hunk=1))
                    self.assertIn('+80', preview['diff'])
                    self.assertEqual(preview['patch_sha256'],
                                     brief['report']['patch_sha256'])
                    history = await call(session, 'list_tasks')
                    self.assertEqual(
                        [(item['task_id'], item['source'], item['outcome'])
                         for item in history['tasks']],
                        [(task['task_id'], 'mcp', 'ready_for_review')],
                    )
                    _, entries = register_repository(
                        settings, 'fixture', str(repo), checks,
                    )
                    save_worker_files(settings, 'fixture', entries['fixture'],
                                      ['value.txt'])
                    pending = await call(session, 'submit_task', dict(
                        task_args, goal='Cancel after edit',
                    ))
                    cancelled = {'task_id': pending['task_id']}
                    for _ in range(100):
                        if (root / 'ready-to-cancel').exists():
                            break
                        await asyncio.sleep(0.1)
                    self.assertTrue((root / 'ready-to-cancel').exists())
                    status = await call(session, 'get_task_status', cancelled)
                    self.assertEqual(status['phase'], 'worker')
                    requested = await call(session, 'cancel_task', cancelled)
                    self.assertTrue(requested['cancel_requested'])
                    for _ in range(100):
                        status = await call(session, 'get_task_status',
                                            cancelled)
                        if status['state'] == 'finished':
                            break
                        await asyncio.sleep(0.1)
                    self.assertEqual(status['outcome'], 'cancelled')
                    response = await call(session, 'get_task_result',
                                          cancelled)
                    report = response['report']
                    self.assertEqual(report['attempts'][0]['worker'],
                                     'cancelled')
                    self.assertEqual(report['attempts'][0]['checks'], [])
                    run_dir = Path(response['report_path']).parent
                    events = run_dir / report['attempts'][0]['events']
                    self.assertIn('Saved partial edit', events.read_text())
                    self.assertTrue(Path(report['worktree']).is_dir())
                    patch = await call(session, 'get_task_diff', cancelled)
                    self.assertIn('+partial', patch['diff'])
                    await asyncio.sleep(3.2)
                    self.assertFalse((root / 'late-child').exists())
            cli_id = 'orchestrator-0123456789ab'
            cli_dir = root / 'runs' / cli_id
            cli_dir.mkdir()
            cli_patch = cli_dir / 'changes.patch'
            cli_patch.write_text('+CLI fixture\n', encoding='utf-8')
            (cli_dir / 'report.json').write_text(json.dumps({
                'id': cli_id, 'repo': 'fixture', 'status': 'ready_for_review',
                'patch': str(cli_patch), 'attempts': [],
            }), encoding='utf-8')
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    patch = await call(session, 'get_task_diff', task)
                    self.assertIn('+80', patch['diff'])
                    self.assertIsNone(patch['next_offset'])
                    first = await call(session, 'list_tasks', {'limit': 2})
                    second = await call(session, 'list_tasks', {
                        'offset': first['next_offset'], 'limit': 2,
                    })
                    self.assertEqual(
                        {item['source'] for item in
                         first['tasks'] + second['tasks']},
                        {'cli', 'mcp'},
                    )
                    self.assertIsNone(second['next_offset'])
                    stats = await call(session, 'get_statistics')
                    self.assertEqual(stats['started'], 2)
                    self.assertEqual(stats['completed'], 1)
                    self.assertEqual(stats['ready'], 1)
                    self.assertEqual(stats['first_pass'], 0)
                    self.assertIsNone(stats['codex_savings_percent'])
                    await call(session, 'record_review',
                               dict(task, decision='accepted'))
                    stats = await call(session, 'get_statistics',
                                       {'repo': 'fixture', 'days': 1})
                    self.assertEqual(stats['accepted'], 1)
                    await call(session, 'record_review',
                               dict(task, decision='rework'))
                    stats = await call(session, 'get_statistics')
                    self.assertEqual(stats['accepted'], 0)
                    self.assertEqual(stats['rework'], 1)
                    rejected = await session.call_tool(
                        'record_review', dict(cancelled, decision='accepted'),
                    )
                    self.assertTrue(rejected.isError)
                    cli_task = {'task_id': cli_id}
                    report = await call(session, 'get_task_result', cli_task)
                    self.assertEqual(report['report']['id'], cli_id)
                    patch = await call(session, 'get_task_diff', cli_task)
                    self.assertIn('+CLI fixture', patch['diff'])
                    async def inspect():
                        return await call(session, 'review_task', task)

                    self.assertFalse((await inspect())['eligible'])
                    await call(session, 'record_review',
                               dict(task, decision='pending'))
                    review = await inspect()
                    self.assertTrue(review['eligible'], review)
                    args = dict(task, patch_sha256=review['patch_sha256'],
                                reviewed=True)

                    async def blocked(name, arguments):
                        result = await session.call_tool(name, arguments)
                        self.assertTrue(result.isError, result)

                    await blocked('apply_task', dict(args, reviewed=False))
                    await blocked('commit_task', task)
                    await blocked('apply_task', dict(args, patch_sha256='bad'))
                    await call(session, 'reject_task',
                               dict(task, reason='Needs review'))
                    await blocked('apply_task', args)
                    again = await call(session, 'retry_task',
                                       dict(task, feedback='Use exactly 80'))
                    self.assertEqual(again['retry_of'], task['task_id'])
                    retry = {'task_id': again['task_id']}
                    for _ in range(150):
                        status = await call(session, 'get_task_status', retry)
                        if status['state'] not in ('running', 'queued'):
                            break
                        await asyncio.sleep(0.1)
                    result = await call(session, 'get_task_result', retry)
                    self.assertEqual(result['report']['status'],
                                     'ready_for_review')
                    self.assertIn('Use exactly 80', result['report']['goal'])
                    self.assertEqual(result['report']['worker_files'],
                                     ['value.txt'])
                    self.assertFalse((await inspect())['eligible'])
                    await call(session, 'record_review',
                               dict(task, decision='pending'))
                    await blocked('apply_task', args)
                    value = repo / 'value.txt'
                    value.write_text('local')
                    self.assertFalse((await inspect())['eligible'])
                    self.assertEqual(value.read_text(), 'local')
                    value.write_text('0')
                    other = repo / 'other.txt'
                    other.write_text('my change')
                    subprocess.run(
                        ['git', '-C', str(repo), 'add', 'other.txt'],
                        check=True,
                    )
                    self.assertTrue((await inspect())['eligible'])
                    patch = await call(session, 'get_task_diff', task)
                    path = Path(patch['patch_path'])
                    original = path.read_bytes()
                    path.write_bytes(original.replace(b'+80', b'+90'))
                    await blocked('get_relevant_diff',
                                  dict(task, file='value.txt'))
                    await blocked('apply_task', args)
                    self.assertEqual(value.read_text(), '0')
                    path.write_bytes(original)
                    applied = await call(session, 'apply_task', args)
                    self.assertTrue(applied['applied'])
                    self.assertNotIn('commit', applied)
                    await blocked('apply_task', args)
                    self.assertEqual(value.read_text(), '80')
                    self.assertEqual(other.read_text(), 'my change')
                    staged = subprocess.check_output([
                        'git', '-C', str(repo), 'diff', '--cached',
                        '--name-only',
                    ])
                    self.assertEqual(staged.strip(), b'other.txt')
                    result = await call(session, 'get_task_result', task)
                    tree = Path(result['report']['worktree'])
                    self.assertTrue(result['report']['applied'])
                    (tree / 'value.txt').write_text('extra')
                    await blocked('cleanup_task', dict(task, confirm=True))
                    self.assertTrue(tree.exists())
                    (tree / 'value.txt').write_text('80')
                    await call(session, 'cleanup_task',
                               dict(task, confirm=True))
                    self.assertFalse(tree.exists())
                    patch = await call(session, 'get_task_diff', task)
                    self.assertIn('+80', patch['diff'])

                    def git_output(*arguments):
                        return subprocess.check_output(
                            ['git', '-C', str(repo), *arguments],
                        ).strip()

                    git_output('config', 'user.name', 'Test')
                    git_output('config', 'user.email', 'test@example.invalid')
                    git_output('config', 'commit.gpgsign', 'false')
                    head = git_output('rev-parse', 'HEAD')
                    value.write_text('81')
                    await blocked('commit_task', task)
                    self.assertEqual(value.read_text(), '81')
                    self.assertEqual(head, git_output('rev-parse', 'HEAD'))
                    value.write_text('80')
                    git_output('add', 'value.txt')
                    await blocked('commit_task', task)
                    git_output('restore', '--staged', '--', 'value.txt')
                    other.write_text('new unstaged edit')
                    untracked = repo / 'untracked.txt'
                    untracked.write_text('untracked')
                    committed = await call(session, 'commit_task', dict(
                        task, message='Verify graph commit scope',
                    ))
                    self.assertEqual(committed['commit'].encode(),
                                     git_output('rev-parse', 'HEAD'))
                    self.assertEqual(git_output('rev-parse', 'HEAD^'), head)
                    self.assertEqual(git_output(
                        'diff', 'HEAD^', 'HEAD', '--name-only'), b'value.txt')
                    self.assertEqual(git_output('show', 'HEAD:value.txt'),
                                     b'80')
                    self.assertEqual(git_output(
                        'diff', '--cached', '--name-only'), b'other.txt')
                    self.assertEqual(git_output('show', ':other.txt'),
                                     b'my change')
                    self.assertEqual(other.read_text(), 'new unstaged edit')
                    self.assertEqual(untracked.read_text(), 'untracked')
                    self.assertEqual(await call(session, 'commit_task', task),
                                     committed)

                    async def next_patch(limit):
                        submitted = await call(session, 'submit_task', dict(
                            task_args, goal=f'Set fixture to {limit}',
                            files=['value.txt'],
                        ))
                        job = {'task_id': submitted['task_id']}
                        for _ in range(150):
                            status = await call(session, 'get_task_status',
                                                job)
                            if status['state'] == 'finished':
                                break
                            await asyncio.sleep(0.1)
                        self.assertEqual(status['outcome'], 'ready_for_review')
                        review = await call(session, 'review_task', job)
                        self.assertTrue(review['eligible'], review)
                        return dict(job, reviewed=True, commit=True,
                                    patch_sha256=review['patch_sha256'])

                    combined = await next_patch('90')
                    parent = git_output('rev-parse', 'HEAD')
                    await blocked('apply_task', dict(combined, reviewed=False))
                    await blocked('apply_task', dict(combined, message=' '))
                    self.assertEqual(value.read_text(), '80')
                    result = await call(session, 'apply_task', dict(
                        combined, message='Apply and commit 90',
                    ))
                    self.assertTrue(result['applied'])
                    self.assertEqual(result['files'], ['value.txt'])
                    self.assertEqual(result['commit'].encode(),
                                     git_output('rev-parse', 'HEAD'))
                    self.assertEqual(git_output('rev-parse', 'HEAD^'), parent)
                    self.assertEqual(git_output('log', '-1', '--format=%s'),
                                     b'Apply and commit 90')
                    replay = await call(session, 'apply_task', combined)
                    self.assertEqual(replay, result)

                    recover = await next_patch('95')
                    parent = git_output('rev-parse', 'HEAD')
                    git_output('config', 'gpg.program',
                               str(root / 'missing-gpg'))
                    git_output('config', 'commit.gpgsign', 'true')
                    denied = await session.call_tool('apply_task', recover)
                    self.assertTrue(denied.isError)
                    self.assertIn('Patch applied.', denied.content[0].text)
                    self.assertEqual(value.read_text(), '95')
                    self.assertEqual(git_output('rev-parse', 'HEAD'), parent)
                    git_output('config', 'commit.gpgsign', 'false')
                    value.write_text('local edit after apply')
                    await blocked('apply_task', recover)
                    self.assertEqual(value.read_text(),
                                     'local edit after apply')
                    value.write_text('95')
                    result = await call(session, 'apply_task', recover)
                    self.assertEqual(result['commit'].encode(),
                                     git_output('rev-parse', 'HEAD'))
                    self.assertEqual(git_output('show', 'HEAD:value.txt'),
                                     b'95')
                    self.assertEqual(git_output(
                        'diff', 'HEAD^', 'HEAD', '--name-only'), b'value.txt')
                    self.assertEqual(git_output(
                        'diff', '--cached', '--name-only'), b'other.txt')
                    self.assertEqual(git_output('show', ':other.txt'),
                                     b'my change')
                    self.assertEqual(other.read_text(), 'new unstaged edit')
                    self.assertEqual(untracked.read_text(), 'untracked')
