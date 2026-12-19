from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fastmcp import Client
from fastmcp.exceptions import ToolError

from orchestrator import check_digest, git, read_object, run_environment
from orchestrator_audit import inputs
from orchestrator_contracts import contract, extract
from orchestrator_mcp import create_server, write_json
from orchestrator_review import added_tests, appended_tests


class ExecuteTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.repo = root / 'repo'
        self.repo.mkdir()
        self.file = self.repo / 'test_value.py'
        self.old = b'def value():\n    return 1\n'
        self.new = self.old + b'\n\ndef test_new():\n    assert value() == 1\n'
        self.file.write_bytes(self.old)
        self.git('init')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'commit.gpgsign', 'false')
        self.git('add', '.')
        self.git('commit', '-m', 'base')
        self.base = self.git('rev-parse', 'HEAD')
        self.run = root / 'runs' / 'orchestrator-123456abcdef'
        self.run.mkdir(parents=True)
        self.config = root / 'config.json'
        self.entry = dict(
            path=str(self.repo), worker_files=[self.file.name],
            isolation={'backend': 'docker'},
            container_checks={'unit': ['python', '-m', 'pytest']},
            auto_review=dict(files=[self.file.name], calls=['value'],
                             apply=True, commit=True),
        )
        self.params = dict(
            repo='fixture', files=[self.file.name], goal='Add test_new',
            acceptance=['Check value'], checks=['unit'],
            routing=dict(task_type='unit_test', complexity='small',
                         risk='low', requires_investigation=False,
                         has_tests=True),
        )
        self.count = 2

    def git(self, *args):
        return git(self.repo, *args, env=run_environment()).decode().strip()

    def worker(self, command, **kwargs):
        job = Path(command[-1])
        task = read_object(job / 'task.json')
        self.assertTrue(task['baseline'])
        self.assertTrue(task['route']['routing']['flash_only'])
        self.file.write_bytes(self.new)
        data = git(self.repo, 'diff', '--full-index', '--', self.file.name,
                   env=run_environment())
        self.file.write_bytes(self.old)
        archive = self.run / 'changes.patch'
        archive.write_bytes(data)

        def checks(name, n):
            (self.run / name).write_text(f'{n} passed in 0.1s\n')
            return [dict(name='unit', log=name, status='passed')]

        path = self.run / 'report.json'
        write_json(path, dict(
            id=self.run.name, repo='fixture', repository_path=str(self.repo),
            status='ready_for_review', route=task['route'],
            review_scope=task.get('review_scope'),
            model=task['model'], isolation_image='fixture',
            goal=task['goal'], acceptance=task['acceptance'],
            worker_files=[self.file.name], base_commit=self.base,
            check_names=['unit'], check_digest=check_digest(self.entry,
                                                            ['unit']),
            baseline=dict(status='passed', checks=checks('before', 1)),
            attempts=[dict(worker='passed',
                           checks=checks('after', self.count))],
            patch=str(archive), patch_sha256=sha256(data).hexdigest(),
            diff_stat='added test',
        ))
        write_json(job / 'status.json', dict(state='finished',
                                             report_path=str(path)))
        return Mock()

    async def execute(self, **flags):
        write_json(self.config, dict(
            model='proxyapi/deepseek/deepseek-flash', runs_dir='runs',
            repositories={'fixture': self.entry}, worktrees_dir='.',
        ))
        server = create_server(self.config, self.config.parent / 'jobs')
        with patch('orchestrator_mcp.start_worker', self.worker):
            async with Client(server) as client:
                return (await client.call_tool(
                    'execute_task', dict(self.params, **flags),
                )).data

    async def test_scoped_contract_and_blob_invalidation(self):
        source = self.repo / 'api.py'
        source.write_text("raise RuntimeError('never import')\n"
                          "def plan():\n"
                          "    return {'labels': 'private', 'other': 1}\n")
        self.git('add', 'api.py')
        self.git('commit', '-m', 'API')
        self.base = self.git('rev-parse', 'HEAD')
        profile = dict(source='api.py', target=self.file.name,
                       function='plan', keys=['labels'])
        self.entry['contracts'] = {'excel': profile}
        for keys in (['other'], ['token'], [], ['labels', 'labels']):
            with self.assertRaises(ToolError):
                await self.execute(contract_name='excel', contract_keys=keys)
        self.assertFalse((self.run / 'report.json').exists())
        source.write_text("def plan():\n    return {'new': 1}\n")
        result = await self.execute(contract_name='excel',
                                    contract_keys=['labels'])
        self.assertFalse(result['contract']['cached'])
        report = read_object(self.run / 'report.json')
        self.assertEqual(report['worker_files'], [self.file.name])
        self.assertEqual(report['goal'], self.params['goal'] +
                         '\n\nSelected return keys of plan() '
                         '(not exhaustive): labels')
        cache = self.config.parent / 'contract-cache'
        args = ([self.file.name], profile, ['labels'], cache)
        with patch('orchestrator_contracts.extract') as parse:
            _, evidence = contract(self.repo, self.base, *args)
            self.assertTrue(evidence['cached'])
            parse.assert_not_called()
        self.git('commit', '-am', 'change API')
        with self.assertRaisesRegex(ValueError, 'Contract changed'):
            contract(self.repo, self.git('rev-parse', 'HEAD'), *args)

    async def test_signature_and_type_permissions_are_independent(self):
        source = self.repo / 'api.py'
        source.write_text("def analyze(*, sheet: str = 'internal') -> int:\n"
                          "    return 1\n")
        self.git('add', 'api.py')
        self.git('commit', '-m', 'API')
        self.base = self.git('rev-parse', 'HEAD')
        profile = dict(source='api.py', target=self.file.name,
                       function='analyze')
        self.entry['contracts'] = {'excel': profile}
        flags = dict(contract_name='excel', contract_signature=True)
        with self.assertRaises(ToolError):
            await self.execute(**flags)
        profile['parameters'] = ['sheet']
        with self.assertRaises(ToolError):
            await self.execute(**flags, contract_types=True)
        self.assertFalse((self.run / 'report.json').exists())
        profile['types'] = True
        result = await self.execute(**flags, contract_types=True)
        self.assertFalse(result['contract']['cached'])
        report = read_object(self.run / 'report.json')
        self.assertEqual(report['goal'], self.params['goal'] +
                         '\n\nSignature: analyze(*, sheet: str=...) -> int')
        args = (self.repo, self.base, [self.file.name], profile, None,
                self.config.parent / 'contract-cache')
        hint, evidence = contract(*args, signature=True)
        self.assertFalse(evidence['cached'])
        self.assertEqual(hint, 'Signature: analyze(*, sheet=...)')
        with patch('orchestrator_contracts.read_blob') as read:
            hint, evidence = contract(*args, signature=True, typed=True)
            self.assertTrue(evidence['cached'])
            read.assert_not_called()
        self.assertNotIn('internal', hint)
        profile['types'] = False
        with self.assertRaises(ValueError):
            contract(*args, signature=True, typed=True)

    def test_contract_rejects_ambiguous_returns(self):
        for body in ("return {**data}", "return {key: 1}",
                     "return {'x': 1, 'x': 2}", "return dict(x=1)",
                     "if ok: return {}\n    return {'x': 1}"):
            with self.subTest(body=body), self.assertRaises(ValueError):
                extract('def plan():\n    ' + body, 'plan', ['x'])

    def test_only_plain_insertions_can_be_relocated(self):
        body = 'def test_new():\n    assert value() == 1\n'
        original = self.old.decode()
        names = ['test_new']
        candidate = body + '\n\n' + original
        self.assertEqual(appended_tests(original, candidate, names),
                         original + '\n\n' + body)
        for changed in (candidate.replace('return 1', 'return 0'),
                        '@skip\n' + candidate, 'import os\n' + candidate,
                        candidate + '# extra\n'):
            with self.assertRaises(ValueError):
                appended_tests(original, changed, names)

    async def test_repeated_reviewer_error_stops_before_third_turn(self):
        docker = Mock(image='fixture')

        def verify(command, tree, log, *args, **kwargs):
            log.write_text('test_value.py:6: AssertionError\n'
                           'FAILED test_value.py::test_new - assert 1 == 0\n')
            return 'failed', 1

        docker.run_check.side_effect = verify
        with patch('orchestrator_audit.DockerIsolation',
                   return_value=docker), \
                patch('orchestrator_mcp.Reviewer.run') as reviewer:
            reviewer.side_effect = lambda *a: dict(answer={'test_new': ''})
            result = await self.execute(auto_review=True, review_retries=2,
                                        persistent_review=True,
                                        expected_tests=['test_new'])
            self.assertEqual(reviewer.call_count, 2)
            self.assertEqual(result['candidate']['stop_reason'],
                             'repeated_failure')
            self.assertEqual(result['candidate']['audit'], 'manual')

    async def test_default_and_invalid_flags(self):
        with self.assertRaises(ToolError):
            await self.execute(commit=True)
        result = await self.execute()
        self.assertTrue(result['requires_review'])
        self.assertEqual(self.file.read_bytes(), self.old)

    async def test_focused_clean_patch_still_requires_independent_audit(self):
        flags = dict(auto_review=True, expected_tests=['test_new'],
                     focused_review=True)
        with self.assertRaises(ToolError):
            await self.execute(**flags)
        docker = Mock(image='fixture')

        def verify(command, tree, log, *args, **kwargs):
            log.write_text('2 passed in 0.1s\n')
            return 'passed', 0

        docker.run_check.side_effect = verify
        self.entry['auto_review']['skip_independent'] = True
        with patch('orchestrator_audit.DockerIsolation',
                   return_value=docker), \
                patch('orchestrator_mcp.Reviewer.run') as reviewer:
            result = await self.execute(**flags, persistent_review=True)
        reviewer.assert_not_called()
        docker.run_check.assert_called_once()
        self.assertTrue(result['requires_review'])
        self.assertEqual(result['candidate']['audit'], 'batch')
        self.assertEqual(result['candidate']['turns'], [])

    async def test_local_type_fix_precedes_review_and_preserves_flash(self):
        self.new = self.old + (
            b"\n\ndef test_new():\n    rows = list(parser.typed_rows(path))\n"
            b"    assert rows == [{'c001': '7'}, {'c001': 'unknown'}]\n"
        )
        docker = Mock(image='fixture')

        def verify(command, tree, log, *args, **kwargs):
            data = (tree / self.file.name).read_text()
            self.assertTrue(data.startswith(self.new.decode()))
            self.assertEqual(data.count(' is str'), 2)
            log.write_text('2 passed in 0.1s\n')
            return 'passed', 0

        docker.run_check.side_effect = verify
        with patch('orchestrator_audit.DockerIsolation',
                   return_value=docker), \
                patch('orchestrator_mcp.Reviewer.run') as reviewer:
            result = await self.execute(auto_review=True, focused_review=True,
                                        persistent_review=True,
                                        expected_tests=['test_new'])
        reviewer.assert_not_called()
        docker.run_check.assert_called_once()
        candidate = result['candidate']
        self.assertEqual(candidate['local_fixes'], {'test_new': 2})
        self.assertEqual(candidate['issues'], {})
        self.assertEqual(candidate['audit'], 'batch')
        self.assertNotEqual(candidate['digest'], result['patch_sha256'])
        self.assertNotIn(' is str', (self.run / 'changes.patch').read_text())
        self.assertEqual(self.file.read_bytes(), self.old)

    async def test_review_verifies_and_audits_without_applying(self):
        flags = dict(auto_review=True, expected_tests=['test_new'],
                     persistent_review=True)
        with self.assertRaises(ToolError):
            await self.execute(**flags, apply=True)
        check = Mock()
        check.image = 'fixture'

        def verify(command, tree, log, *args, **kwargs):
            self.assertNotEqual(tree, self.repo)
            self.assertIn('== 1', (tree / self.file.name).read_text())
            log.write_text('2 passed in 0.1s\n')
            return 'passed', 0

        check.run_check.side_effect = verify
        self.new = self.new.replace(b'== 1', b'== 0')
        replacement = 'def test_new():\n    assert value() == 1'
        with patch('orchestrator_audit.DockerIsolation', return_value=check), \
                patch('orchestrator_mcp.Reviewer.run') as reviewer, \
                patch('orchestrator_audit.codex') as independent:
            reviewer.return_value = dict(answer={'test_new': replacement})
            independent.return_value = ({'test_new': True}, {}, 1)
            result = await self.execute(**flags)
            candidate = result['candidate']
            self.assertEqual(candidate['audit'], 'batch')
            self.assertNotEqual(candidate['digest'], result['patch_sha256'])
            self.assertIn('== 0', (self.run / 'changes.patch').read_text())
            server = create_server(self.config, self.config.parent / 'jobs')
            async with Client(server) as client:
                args = dict(authorized=True, candidates={
                    result['task_id']: candidate['digest'],
                })
                for cached in (False, True):
                    audit = await client.call_tool('audit_test_batch', args)
                    self.assertEqual(audit.data['cached'], cached)
                    self.assertEqual(audit.data['accepted'], ['test_new'])
                    self.assertEqual(list(audit.data['candidates'].values()),
                                     [candidate['digest']])
                report = read_object(self.run / 'report.json')
                task = self.run, report, candidate['digest']
                with self.assertRaisesRegex(ValueError, 'overlapping'):
                    inputs(self.config, [task, task])
                other = dict(report, base_commit='0' * 40)
                with self.assertRaisesRegex(ValueError, 'Different'):
                    inputs(self.config, [task, (self.run, other, task[2])])
                Path(candidate['patch']).write_bytes(b'tampered')
                with self.assertRaises(ToolError):
                    await client.call_tool('audit_test_batch', args)
            independent.assert_called_once()
            self.assertEqual(check.run_check.call_count, 2)
        self.assertEqual(self.file.read_bytes(), self.old)
        self.assertEqual(self.base, self.git('rev-parse', 'HEAD'))

    async def test_failed_docker_check_blocks_audit(self):
        docker = Mock(image='fixture')
        docker.run_check.return_value = 'failed', 1
        with patch('orchestrator_audit.DockerIsolation',
                   return_value=docker), \
                patch('orchestrator_mcp.Reviewer.run', return_value={
                    'answer': {'test_new': ''},
                }):
            result = await self.execute(auto_review=True,
                                        persistent_review=True,
                                        expected_tests=['test_new'])
        self.assertEqual(result['candidate']['audit'], 'manual')
        self.assertTrue(result['requires_review'])

    async def test_feedback_requires_failed_digest_and_keeps_history(self):
        docker = Mock(image='fixture')

        def verify(command, tree, log, *args, **kwargs):
            if '== 0' in (tree / self.file.name).read_text():
                log.write_text('1 failed, 1 passed in 0.1s\n')
                return 'failed', 1
            log.write_text('2 passed in 0.1s\n')
            return 'passed', 0

        docker.run_check.side_effect = verify
        self.new = self.new.replace(b'== 1', b'== 0')
        replacement = 'def test_new():\n    assert value() == 1'
        with patch('orchestrator_audit.DockerIsolation',
                   return_value=docker), \
                patch('orchestrator_mcp.Reviewer.run') as reviewer:
            reviewer.side_effect = [
                dict(answer={'test_new': ''}),
                dict(answer={'test_new': replacement}),
            ]
            result = await self.execute(auto_review=True,
                                        persistent_review=True,
                                        expected_tests=['test_new'])
            first = result['candidate']
            args = dict(task_id=result['task_id'], authorized=True,
                        patch_sha256=result['patch_sha256'],
                        expected_tests=['test_new'], feedback='Expect one',
                        failed_digest='0' * 64)
            server = create_server(self.config, self.config.parent / 'jobs')
            async with Client(server) as client:
                with self.assertRaises(ToolError):
                    await client.call_tool('verify_test_review', args)
                args['failed_digest'] = first['digest']
                for _ in range(2):
                    reply = await client.call_tool('verify_test_review', args)
                    self.assertEqual(reply.data['status'], 'passed')
                    self.assertEqual(len(reply.data['turns']), 2)
                    self.assertEqual(reply.data['previous_digest'],
                                     first['digest'])
                args['feedback'] = 'Different'
                with self.assertRaises(ToolError):
                    await client.call_tool('verify_test_review', args)
            self.assertEqual(reviewer.call_count, 2)
            self.assertIn('== 0', Path(first['patch']).read_text())

    async def test_skip_only_with_explicit_local_policy_and_collection(self):
        self.entry['auto_review']['skip_independent'] = True
        docker = Mock(image='fixture')

        def verify(command, tree, log, *args, **kwargs):
            log.write_text('2 passed in 0.1s\n')
            return 'passed', 0

        docker.run_check.side_effect = verify
        with patch('orchestrator_audit.DockerIsolation',
                   return_value=docker), \
                patch('orchestrator_mcp.Reviewer.run') as reviewer:
            result = await self.execute(auto_review=True,
                                        persistent_review=True,
                                        expected_tests=['test_new'])
        self.assertEqual(result['candidate']['audit'], 'local')
        self.assertFalse(result['requires_review'])
        reviewer.assert_not_called()

    async def test_missing_tests_stop_application(self):
        self.count = 1
        result = await self.execute(auto_review=True, apply=True,
                                    expected_tests=['test_new'])
        self.assertIn('count', result['reason'])
        self.assertEqual(self.file.read_bytes(), self.old)

    async def test_accept_without_writing(self):
        result = await self.execute(auto_review=True,
                                    expected_tests=['test_new'])
        self.assertEqual(result['status'], 'accepted', result)
        self.assertFalse(result['requires_review'])
        self.assertEqual(self.file.read_bytes(), self.old)
        self.assertTrue(read_object(self.run / 'review.json')['automatic'])

    async def test_prepare_combined_review_from_archive(self):
        result = await self.execute()
        path = self.run / 'report.json'
        write_json(path, dict(read_object(path), goal='Add test_new',
                              acceptance=['Check value']))
        server = create_server(self.config, self.config.parent / 'jobs')
        args = dict(task_id=result['task_id'], expected_tests=['test_new'],
                    patch_sha256=result['patch_sha256'])
        async with Client(server) as client:
            req = (await client.call_tool('prepare_test_review', args)).data
            self.assertIn('assert value() == 1', req['prompt'])
            self.assertNotIn('return 1', req['prompt'])
            self.assertEqual(req['schema'], {'test_new': 'string'})
            with self.assertRaises(ToolError):
                await client.call_tool('run_test_review',
                                       dict(args, authorized=False))
            with patch('orchestrator_mcp.Reviewer.run') as review:
                review.return_value = {'answer': {'test_new': ''}}
                response = await client.call_tool(
                    'run_test_review', dict(args, authorized=True),
                )
                self.assertEqual(response.data['replacements'], {})
                review.assert_called_once()
            status = await client.call_tool('get_review_session',
                                            {'repo': 'fixture'})
            self.assertFalse(status.data['active'])
            with self.assertRaises(ToolError):
                await client.call_tool('reset_review_session',
                                       {'repo': 'fixture', 'confirm': False})
            with self.assertRaises(ToolError):
                await client.call_tool('prepare_test_review',
                                       dict(args, patch_sha256='wrong'))
        self.assertFalse((self.run / 'applied.json').exists())

    async def test_lint_blocks_undefined_name(self):
        self.new = self.new.replace(b'value() == 1', b'missing == 1')
        result = await self.execute(auto_review=True, apply=True,
                                    expected_tests=['test_new'])
        self.assertTrue(result['requires_review'])
        self.assertIn('ruff', result['reason'].lower())
        self.assertEqual(self.file.read_bytes(), self.old)

    async def test_commit_only_authorized_test(self):
        other = self.repo / 'other.txt'
        other.write_bytes(b'staged')
        self.git('add', other.name)
        other.write_bytes(b'local')
        result = await self.execute(auto_review=True, apply=True, commit=True,
                                    expected_tests=['test_new'])
        self.assertEqual(result['status'], 'committed', result)
        self.assertEqual(result['commit'], self.git('rev-parse', 'HEAD'))
        self.assertEqual(self.git('diff', '--name-only', self.base, 'HEAD'),
                         self.file.name)
        self.assertEqual(self.git('show', ':other.txt'), 'staged')
        self.assertEqual(other.read_bytes(), b'local')

    async def test_policy_blocks_commit(self):
        self.entry['auto_review']['commit'] = False
        result = await self.execute(auto_review=True, apply=True, commit=True,
                                    expected_tests=['test_new'])
        self.assertIn('not authorized', result['reason'])
        self.assertEqual(self.file.read_bytes(), self.old)

    def test_guard_rejects_weakening_and_unexpected_calls(self):
        for edit in ('assert True', 'assert open("file") == 1',
                     'assert value() == 1  # noqa', 'import os'):
            with self.assertRaises(ValueError):
                added_tests('', f'def test_a():\n    {edit}',
                            ['test_a'], {'value'})
        with self.assertRaises(ValueError):
            added_tests('def test_old(): pass', self.new.decode(),
                        ['test_new'], {'value'})
