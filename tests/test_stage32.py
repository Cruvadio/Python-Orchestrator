"""Local Git, synthetic task receipts and fabricated usage streams only."""

from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastmcp import Client

from benchmarks.stage32 import compare, forecast, main
from orchestrator import check_digest, read_object
from orchestrator_mcp import create_server, write_json
from orchestrator_summary import payload_size
from orchestrator_usage import Reader
from test_stage29 import SeriesFixture, git
from test_stage31 import event


class CheckpointTest(SeriesFixture):
    def setUp(self):
        super().setUp()
        self.note = dict(goal='Fix rounding', acceptance=['Two decimal places'],
                         constraints=['Local only'], decisions=['Preserve zero'],
                         assumptions=['Input is decimal'], questions=['Negative amounts?'],
                         next_step='Check boundary inputs')
        self.spec = dict(repo='demo', task_id='rounding', task_class='small_fix',
                         files=['a.py'], summary=self.note, checks=['unit'])
        self.root_cp = self.root / 'jobs-checkpoints'

    def tearDown(self):
        # This fixture deliberately changes Git state inside its temporary repo.
        self.cli.assert_not_called()
        self.worker.assert_not_called()

    async def call(self, name, args):
        async with Client(create_server(self.config, self.jobs)) as client:
            return (await client.call_tool(name, args)).data

    async def save(self, **kw):
        return await self.call('save_checkpoint', dict(self.spec, **kw))

    async def resume(self, saved, **kw):
        args = dict(repo='demo', checkpoint_id=saved['checkpoint_id'])
        return await self.call('resume_checkpoint', dict(args, **kw))

    async def test_round_trip_new_client_versions_and_no_execution(self):
        with patch('orchestrator_series.launch', side_effect=AssertionError), \
                patch('orchestrator_mcp.start_worker', side_effect=AssertionError):
            first = await self.save()
            second = await self.save(previous_id=first['checkpoint_id'],
                                     summary=dict(self.note, next_step='Run unit'))
            result = await self.resume(first)
            self.assertEqual(result['summary'], self.note)
            self.assertEqual(result['base_ref'], self.head)
            self.assertEqual(result['missing_checks'], ['unit'])
            self.assertEqual(result['status'], 'current')
            self.assertEqual(result['recommendation']['choice'], 'user')
            self.assertFalse(result['authorized'])
            latest = await self.resume(second)
            self.assertEqual(latest['previous_id'], first['checkpoint_id'])
            self.assertEqual(latest['summary']['next_step'], 'Run unit')
            self.assertEqual(git(self.repo, 'status', '--porcelain'), b'')
            self.assertEqual(len(list(self.root_cp.glob('*.json'))), 2)
            for path in self.root_cp.glob('*.json'):
                text = path.read_text(encoding='utf-8')
                for marker in ('authorized', 'x = 0', str(self.repo), 'unit.py'):
                    self.assertNotIn(marker, text)

    async def test_index_workspace_and_head(self):
        saved = await self.save()
        path = self.repo / 'a.py'
        original = path.read_bytes()
        path.write_bytes(b'x = 2\n')
        self.assertIn('files_changed', (await self.resume(saved))['stale'])
        git(self.repo, 'add', 'a.py')
        path.write_bytes(original)
        self.assertEqual((await self.resume(saved))['stale'], ['index_changed'])
        git(self.repo, '-c', 'user.name=Test', '-c', 'commit.gpgsign=false',
            '-c', 'user.email=test@example.invalid', 'commit', '-m', 'new')
        result = await self.resume(saved)
        self.assertIn('head_changed', result['stale'])
        self.assertTrue(result['recheck_required'])
        self.assertEqual(result['artifacts'], {})

    async def test_context_is_bounded_selected_and_revalidated(self):
        source = self.repo / 'a.py'
        source.write_text(''.join(f'def pick{i}(item="PRIVATE"):\n    return item\n'
                                  for i in range(60)), encoding='utf-8')
        saved = await self.save()
        spec = dict(repo='demo', checkpoint_id=saved['checkpoint_id'], limit_tokens=256)
        page = await self.call('get_project_context', spec)
        self.assertLessEqual(payload_size(page), 256 * 3)
        self.assertIsNotNone(page['next_offset'])
        self.assertNotIn('PRIVATE', json.dumps(page))
        self.assertNotIn('PRIVATE', next(self.root_cp.glob('*.json')).read_text())
        result = await self.call('get_project_context',
                                 dict(spec, symbols=['pick45', 'absent']))
        self.assertEqual(result['missing_symbols'], ['absent'])
        self.assertEqual(result['items'][0]['line'], 91)
        self.assertEqual(len(result['items']), 1)
        self.assertEqual((await self.call('get_project_context',
                                          dict(spec, files=['b.py'])))['status'], 'unavailable')
        source.write_bytes(b'x = 42\n')
        self.assertEqual((await self.call('get_project_context',
                                          dict(spec, offset=page['next_offset'])))['items'], [])

    async def test_revocation_remap_and_tampered_checkpoint_hide_notes(self):
        saved = await self.save()
        self.assertNotIn('summary', await self.resume(saved, repo='other'))
        self.entry['worker_files'] = ['b.py']
        self.entry['index_files'] = ['a.py']
        write_json(self.config, self.settings)
        self.assertNotIn('summary', await self.resume(saved))
        self.entry['worker_files'] = ['a.py']
        self.entry['path'] = str(self.root / 'different')
        write_json(self.config, self.settings)
        self.assertNotIn('summary', await self.resume(saved))
        self.entry['path'] = str(self.repo)
        write_json(self.config, self.settings)
        file, = self.root_cp.glob('*.json')
        write_json(file, dict(read_object(file), task_id='replaced'))
        self.assertEqual((await self.resume(saved))['status'], 'unavailable')

    async def test_rejects_sensitive_or_out_of_scope_input(self):
        async with self.client:
            for update in (dict(summary=dict(self.note, goal='api_key=FAKE')),
                           dict(summary=dict(self.note, questions=['someone@example.org'])),
                           dict(summary=dict(self.note, authorized=True)),
                           dict(files=['../outside']), dict(files=['.env']),
                           dict(checks=['unregistered']), dict(previous_id='../other')):
                result = await self.client.call_tool('save_checkpoint', dict(self.spec, **update),
                                                     raise_on_error=False)
                self.assertTrue(result.is_error)
        self.assertFalse(self.root_cp.exists())

    async def test_verify_patch_receipt_and_check_versions(self):
        folder = self.root / '.orchestrator/runs/orchestrator-0123456789ab'
        folder.mkdir(parents=True)
        archive = folder / 'changes.patch'
        archive.write_bytes(b'LOCAL_PATCH')
        report = dict(id=folder.name, repo='demo', base_commit=self.head,
                      repository_path=str(self.repo), worker_files=['a.py'],
                      check_names=['unit'], check_digest=check_digest(self.entry, ['unit']),
                      patch=str(archive), patch_sha256=sha256(archive.read_bytes()).hexdigest(),
                      attempts=[dict(checks=[dict(name='unit', status='passed', log='PRIVATE')])])
        write_json(folder / 'report.json', report)
        saved = await self.save(run_ids=[folder.name])
        result = await self.resume(saved)
        self.assertEqual(result['missing_checks'], [])
        self.assertEqual(result['artifacts']['runs'][0]['patch_sha256'], report['patch_sha256'])
        self.assertNotIn('PRIVATE', json.dumps(result))
        self.assertNotIn('LOCAL_PATCH', next(self.root_cp.glob('*.json')).read_text())
        archive.write_bytes(b'changed')
        stale = await self.resume(saved)
        self.assertEqual(stale['missing_checks'], ['unit'])
        self.assertEqual(stale['artifacts'], {})
        self.entry['container_checks']['unit'].append('--strict')
        write_json(self.config, self.settings)
        self.assertIn('checks_changed', (await self.resume(saved))['stale'])
        self.entry['container_checks'].clear()
        write_json(self.config, self.settings)
        self.assertNotIn('summary', await self.resume(saved))

    async def test_queued_series_is_not_resubmitted(self):
        runner = await self.queue()
        with patch('orchestrator_series.launch', side_effect=AssertionError):
            saved = await self.save(files=list(self.files), series_id=runner.key)
            result = await self.resume(saved)
            self.assertEqual(result['operation']['id'], runner.key)
            self.assertEqual(result['operation']['tool'], 'get_series_result')
            self.assertEqual(result['operation']['status'], 'queued')
            self.assertEqual(result['missing_checks'], ['unit'])

    async def test_workflow_receipt_and_changed_result(self):
        with patch('orchestrator_series.launch'):
            queued = await self.call('run_workflow', dict(repo='demo', name='unit',
                                                          request_id='check', wait_seconds=0))
        key = queued['workflow_id']
        path = self.root / 'jobs-series' / key / 'status.json'
        state = dict(read_object(path), status='completed',
                     checks=[dict(name='unit', status='passed', output='PRIVATE')])
        write_json(path, state)
        saved = await self.save(workflow_id=key)
        current = await self.resume(saved)
        self.assertEqual(current['missing_checks'], [])
        self.assertNotIn('PRIVATE', json.dumps(current))
        state['checks'][0]['status'] = 'failed'
        write_json(path, state)
        result = await self.resume(saved)
        self.assertIn('artifacts_changed', result['stale'])
        self.assertEqual(result['missing_checks'], ['unit'])
        self.assertEqual(result['operation']['id'], key)

    async def test_preflight_suggestion_matches_resume_and_never_grants_rights(self):
        args = dict(repo='demo', task_class='small_fix', pause_seconds=3800,
                    long_history=True, model='local-test')
        self.assertEqual((await self.call('recommend_checkpoint', args))['choice'], 'user')
        group = dict(repo='demo', task_class='small_fix', pause='hour_plus',
                     long_history=True, model='local-test', choice='resume', pairs=3,
                     median_pct=25, control_credits=4, transfer_credits=3)
        write_json(self.root / 'jobs-checkpoints.comparisons.json',
                   dict(version=32, measured=True, groups=[group]))
        advice = await self.call('recommend_checkpoint', args)
        self.assertEqual(advice['saving_pct'], 25)
        saved = await self.save()
        del args['task_class']
        result = await self.resume(saved, **args)
        self.assertEqual(result['recommendation'], advice)
        self.assertFalse(result['authorized'])


class CompletedSeriesTest(SeriesFixture):
    def fake_job(self, argv, **kwargs):
        process = super().fake_job(argv, **kwargs)
        job = Path(argv[-1])
        path = Path(read_object(job / 'status.json')['report_path'])
        write_json(path, dict(read_object(path), repository_path=str(self.repo),
                              base_commit=read_object(job / 'task.json')['base_ref'],
                              check_digest=check_digest(self.entry, ['unit'])))
        return process

    async def test_completed_series_and_missing_patch(self):
        state = await self.execute()
        args = dict(repo='demo', task_id='all', files=list(self.files), checks=['unit'],
                    series_id=state['id'], summary=dict(goal='Fix all', acceptance=['Pass'],
                                                         next_step='Inspect patch'))
        async with self.client:
            saved = (await self.client.call_tool('save_checkpoint', args)).data
            ref = dict(repo='demo', checkpoint_id=saved['checkpoint_id'])
            result = (await self.client.call_tool('resume_checkpoint', ref)).data
            self.assertEqual(result['missing_checks'], [])
            self.assertEqual(len(result['artifacts']['operation']['graphs']), 3)
            graph_id = state['graphs']['a']['graph_id']
            path = self.root / 'jobs-graphs' / graph_id / 'decision.json'
            original = read_object(path)
            write_json(path, dict(original, requires_review=True))
            revoked = (await self.client.call_tool('resume_checkpoint', ref)).data
            self.assertEqual(revoked['status'], 'stale')
            self.assertEqual(revoked['artifacts'], {})
            context = (await self.client.call_tool('get_project_context', ref)).data
            self.assertEqual(context['status'], 'stale')
            self.assertEqual(context['items'], [])
            write_json(path, original)
            next((self.root / '.orchestrator/runs').glob('*/changes.patch')).unlink()
            stale = (await self.client.call_tool('resume_checkpoint', ref)).data
            self.assertEqual(stale['status'], 'stale')
            self.assertEqual(stale['artifacts'], {})
            self.assertEqual(self.worker.call_count, 3)


class ComparisonTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.sessions = self.root / 'sessions'
        self.sessions.mkdir()
        self.report = self.root / 'report.json'

    def trace(self, steps, offset=0, source='vscode', pause=1):
        thread = str(uuid4())
        rows = [event(0, 'session_meta', id=thread, source=source, cwd='demo')]
        refs = []
        total = dict(input_tokens=0, cached_input_tokens=0, output_tokens=0)
        for i, (phase, tokens, cache) in enumerate(steps):
            key = str(uuid4())
            usage = dict(input_tokens=tokens, cached_input_tokens=cache, output_tokens=1000)
            total = {k: v + usage[k] for k, v in total.items()}
            t = offset + 5*i
            rows.extend([
                event(t, 'task_started', turn_id=key),
                event(t+1, 'turn_context', turn_id=key, model='local-test'),
                event(t+2, 'token_usage_record', thread_id=thread, turn_id=key,
                      response_id=str(uuid4()), usage=usage),
                event(t+3, 'token_count', info=dict(total_token_usage=total,
                                                    last_token_usage=usage)),
                event(t+4, 'task_complete', turn_id=key),
            ])
            if phase != 'prior':
                for row in rows[-5:]:
                    when = datetime.fromisoformat(row['timestamp'].replace('Z', '+00:00'))
                    row['timestamp'] = (when + timedelta(seconds=pause-1)).isoformat()
            if phase != 'prior':
                refs.append(dict(phase=phase, thread_id=thread, turn_id=key))
        (self.sessions / f'rollout-{thread}.jsonl').write_text(
            ''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        return refs

    def pair(self, pause=3600):
        before = ('prior', 100000, 0)
        history = self.trace([before, ('work', 100000, 90000 if pause < 300 else 0)],
                             pause=pause)
        prepare = self.trace([before, ('save', 3000, 0)])
        fresh = self.trace([('verify', 24000, 0), ('reread', 4000, 0),
                            ('work', 9000, 0)], offset=10, pause=pause)
        state = dict(accepted=True, state_sha256='1'*64, decisions_sha256='2'*64,
                     result_sha256='3'*64)
        return {'repo': 'demo', 'task_class': 'small_fix', 'pause_seconds': pause,
                'long_history': True, 'continue': dict(state, turns=history),
                'resume': dict(state, turns=prepare + fresh)}

    def suggest(self, seconds):
        return forecast(self.report, 'demo', 'small_fix', seconds, 'local-test', True, False)

    def test_simulated_replay_cli_keeps_both_directions_separate(self):
        pairs = [self.pair(60), self.pair(3600)]
        path = self.root / 'pairs.json'
        write_json(path, pairs)
        with patch('sys.argv', ['stage32', '--sessions', str(self.sessions), '--pairs',
                                str(path), '--output', str(self.report)]), \
                patch('subprocess.Popen', side_effect=AssertionError), \
                patch('socket.socket.connect', side_effect=AssertionError):
            main()
        result = read_object(self.report)
        self.assertEqual(result, compare(Reader.load(self.sessions), pairs))
        self.assertEqual(self.suggest(60)['choice'], 'user')
        short, long = result['groups']
        self.assertEqual(short['choice'], 'continue')
        self.assertEqual(short['control_credits'], .975)
        self.assertEqual(long['choice'], 'resume')
        self.assertAlmostEqual(long['saving_pct'], 42.857143)
        self.assertEqual(long['control_credits'], 5.25)
        self.assertEqual(long['transfer_credits'], 3)
        row = result['pairs'][1]
        self.assertEqual(row['transfer']['pause_seconds'], 3600)
        self.assertEqual(row['control']['pause_seconds'], 3600)
        self.assertEqual(row['transfer']['first_response']['input_tokens'], 24000)
        self.assertTrue(row['first_new_within_target'])
        self.assertEqual(row['transfer']['phases']['save'], .4)
        self.assertNotIn(pairs[0]['resume']['turns'][0]['thread_id'], json.dumps(result))
        # Imitate a trusted local measurement file only inside the fixture.
        write_json(self.report, dict(result, measured=True))
        self.assertEqual(self.suggest(299)['choice'], 'continue')
        self.assertEqual(self.suggest(300)['choice'], 'user')
        self.assertEqual(self.suggest(3599)['choice'], 'user')
        self.assertEqual(self.suggest(3600)['choice'], 'resume')
        for args in [('other', 'small_fix', 3600, 'local-test', True, False),
                     ('demo', 'small_fix', 3600, 'other', True, False),
                     ('demo', 'small_fix', 3600, 'local-test', True, True)]:
            self.assertEqual(forecast(self.report, *args)['choice'], 'user')

    def test_synthetic_observations_cannot_be_promoted(self):
        pair = self.pair()
        for path in self.sessions.glob('*.jsonl'):
            path.write_text(path.read_text(encoding='utf-8').replace(
                'local-test', 'synthetic-codex'), encoding='utf-8')
        result = compare(Reader.load(self.sessions), [pair], measured=True)
        self.assertFalse(result['measured'])
        write_json(self.report, dict(result, measured=True))
        advice = forecast(self.report, 'demo', 'small_fix', 3600,
                          'synthetic-codex', True, False)
        self.assertEqual(advice['choice'], 'user')

    def test_refuse_incomplete_unequal_or_repeated_pairs(self):
        pair = self.pair()
        for field in ('state_sha256', 'decisions_sha256', 'result_sha256', 'accepted'):
            bad = deepcopy(pair)
            bad['resume'][field] = False if field == 'accepted' else '0'*64
            result = compare(Reader.load(self.sessions), [bad])
            self.assertIsNone(result['pairs'][0]['saving_pct'])
            self.assertEqual(result['groups'][0]['choice'], 'user')
        for i in range(4):
            bad = deepcopy(pair)
            bad['resume']['turns'].pop(i)
            result = compare(Reader.load(self.sessions), [bad])
            self.assertIsNone(result['pairs'][0]['saving_pct'])
        with self.assertRaises(ValueError):
            compare(Reader.load(self.sessions), [pair, pair])

    def test_cli_charged_once_and_service_separate(self):
        pair = self.pair()
        pair['resume']['turns'] += self.trace([('review', 5000, 0)], source='cli')
        pair['resume']['turns'] += self.trace([('review', 5000, 0)],
                                             source={'subagent': {'other': 'guardian_review'}})
        report = compare(Reader.load(self.sessions), [pair])
        row = report['pairs'][0]['transfer']
        self.assertEqual(row['cli_credits'], .5)
        self.assertEqual(row['system_credits'], .5)
        self.assertEqual(row['credits'], 3.5)
        pair['continue']['turns'] += self.trace([('review', 5000, 0)], source='cli')
        report = compare(Reader.load(self.sessions), [pair])
        self.assertIsNone(report['pairs'][0]['saving_pct'])
