"""Synthetic session streams only. No user sessions, checks or provider access."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from benchmarks.stage28 import measure, read_turns, stamp
from benchmarks.stage31 import main
from orchestrator_mcp import ContextMeter
from orchestrator_usage import Reader, export


START = '2026-12-23T00:00:00Z'
END = '2026-12-24T00:00:00Z'
CHAT = '11111111-1234-1234-1234-111111111111'
CHILD = CHAT[:-1] + '2'
TURN = '22222222-1234-1234-1234-111111111111'
SID = 'a' * 32
RID = 'b' * 32 + '-1'
SECRET = 'DO_NOT_EXPORT'


def usage(n=1):
    return dict(input_tokens=1000*n, cached_input_tokens=600*n,
                output_tokens=100*n, reasoning_output_tokens=20*n)


def event(second, kind, **data):
    if kind in ('task_started', 'task_complete', 'token_count', 'turn_aborted'):
        data['type'] = kind
        kind = 'event_msg'
    return dict(timestamp=f'2026-12-23T00:00:{second:02}Z', type=kind, payload=data)


def count(n, second, last=1):
    return event(second, 'token_count', info=dict(
        total_token_usage=usage(n), last_token_usage=usage(last)))


def log(thread=CHAT, origin='vscode', key=TURN, **meta):
    return [
        event(0, 'session_meta', id=thread, source=origin, cwd=SECRET, **meta),
        event(1, 'task_started', turn_id=key),
        event(2, 'turn_context', turn_id=key, model=SECRET),
        event(3, 'response_item', type='custom_tool_call', name='exec',
              input='await tools.write_stdin(' + SECRET + ')'),
        event(4, 'token_usage_record', thread_id=thread, turn_id=key,
              response_id=thread + '-r1', usage=usage()),
        count(1, 5),
        event(6, 'compacted', text=SECRET),
        event(7, 'turn_context', turn_id=key, model='other'),
        event(8, 'response_item', type='function_call', name='wait', arguments=SECRET),
        event(9, 'token_usage_record', thread_id=thread, turn_id=key,
              response_id=thread + '-r2', usage=usage()),
        count(2, 10),
        event(11, 'task_complete', turn_id=key),
    ]


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding='utf-8')


class UsageTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.sessions = self.root / 'sessions'
        self.sessions.mkdir()
        self.jobs = self.root / 'jobs'

    def save(self, data, thread=CHAT):
        path = self.sessions / f'rollout-test-{thread}.jsonl'
        path.write_text(''.join(json.dumps(x) + '\n' for x in data), encoding='utf-8')
        return path

    def read(self, **filters):
        with patch('subprocess.Popen', side_effect=AssertionError), \
                patch('socket.socket.connect', side_effect=AssertionError):
            return Reader.load(self.sessions).report(START, END, **filters)

    def test_control_duplicate_replay_model_switch_and_polling(self):
        data = log()
        data[6:6] = data[4:6]
        path = self.save(data)
        control = measure(read_turns(path), [TURN])
        report = self.read()
        self.assertEqual(self.read(), report)
        self.assertTrue(report['complete'])
        row, = report['turns']
        self.assertEqual(row['responses'], 2)
        self.assertEqual(row['new_input_tokens'], 800)
        self.assertEqual(row['compactions'], 1)
        self.assertEqual(row['repeated_polls'], 1)
        self.assertEqual(row['duration_seconds'], 10)
        for key, n in control['tokens'].items():
            self.assertEqual(n, row[key])
            self.assertEqual(n, row['control'][key])
        self.assertAlmostEqual(row['credits'], .093, places=8)
        self.assertLessEqual(abs(round(row['credits'], 2) - control['credits']), .01)
        self.assertEqual(report['totals'], report['by_kind']['chat'])

    def test_filters_time_and_exclusion(self):
        self.save(log())
        self.save(log(CHILD, 'exec'), CHILD)
        reader = Reader.load(self.sessions)
        for value in ('2026-12-23T00:00:00', END):
            with self.assertRaises(ValueError):
                reader.report(value, END)
        report = reader.report('2026-12-23T03:00:04+03:00', '2026-12-23T03:00:09+03:00',
                               exclude=[CHILD], project=SECRET, model=SECRET)
        self.assertEqual(report['totals']['input_tokens'], 1000)
        self.assertTrue(report['turns'][0]['partial_selection'])
        self.assertEqual(self.read(thread=CHILD), self.read(kind='cli'))
        self.assertEqual(self.read(project='elsewhere')['turns'], [])
        self.assertEqual(self.read(model='other')['totals']['input_tokens'], 2000)

    def test_parent_history_excluded_even_when_parent_not_selected(self):
        self.save(log())
        branch = log(CHILD, 'exec', 'new', forked_from_id=CHAT)
        branch[5], branch[10] = count(3, 5), count(4, 10)
        self.save([branch[0], *log()[1:], *branch[1:]], CHILD)
        self.assertEqual(self.read()['totals']['input_tokens'], 4000)
        self.assertEqual(self.read(thread=CHILD)['totals']['input_tokens'], 2000)
        self.assertEqual(self.read(kind='chat')['totals']['input_tokens'], 2000)

    def test_known_delta_only_and_unverified_baseline(self):
        data = [r for r in log() if r['type'] != 'token_usage_record']
        self.save(data)
        row, = self.read()['turns']
        self.assertEqual(row['method'], 'deltas')
        self.assertEqual(row['input_tokens'], 2000)
        data[0]['payload']['forked_from_id'] = CHILD
        self.save(data)
        row, = self.read()['turns']
        self.assertIn('unknown_base', row['issues'])
        self.assertEqual(row['input_tokens'], 0)

    def test_multiple_inherited_counter_only_turns_without_parent_file(self):
        data = [r for r in log(forked_from_id=CHILD) if r['type'] != 'token_usage_record']
        data.extend([event(12, 'task_started', turn_id='copied'), count(3, 13),
                     event(14, 'task_complete', turn_id='copied')])
        self.save(data)
        report = self.read()
        self.assertFalse(report['complete'])
        self.assertEqual(report['totals']['credits'], 0)
        self.assertTrue(all('unverified_branch' in r['issues'] for r in report['turns']))

    def test_unbound_answer_is_separate_and_prevents_double_charge(self):
        data = log()
        del data[4]['payload']['turn_id']
        self.save(data)
        report = self.read()
        self.assertFalse(report['complete'])
        self.assertEqual(report['totals']['input_tokens'], 2000)
        self.assertEqual(report['by_kind']['unknown']['input_tokens'], 1000)
        self.assertEqual(report['by_kind']['chat']['input_tokens'], 1000)

    def test_missing_receipts_and_explicit_turn_are_visible(self):
        self.save(log())
        links = [dict(thread_id=CHAT, turn_id=TURN, series_id=SID, call_ids=['4' * 32]),
                 dict(thread_id=CHAT, turn_id='absent', series_id=SID)]
        report = self.read(jobs=self.jobs, bindings=links)
        self.assertFalse(report['complete'])
        self.assertEqual({i['reason'] for i in report['issues']},
                         {'missing_bound_turn', 'missing_mcp_receipt', 'missing_series'})
        with self.assertRaises(ValueError):
            self.read(bindings=links + links)

    def test_gaps_reset_conflict_and_truncation(self):
        for fault, replacement in [
            ('counter_reset', count(0, 10)), ('counter_gap', count(4, 10)),
            ('invalid_counter', count(-1, 10)),
        ]:
            data = log()
            data[10] = replacement
            self.save(data)
            row, = self.read()['turns']
            self.assertIn(fault, row['issues'])
            self.assertIn('counter_mismatch', row['issues'])
            self.assertEqual(row['input_tokens'], 2000)
        data = log()[:-1]
        data[9]['payload']['response_id'] = CHAT + '-r1'
        path = self.save(data)
        with path.open('ab') as stream:
            stream.write(b'{"timestamp":')
        result = export(self.read())
        row, = result['turns']
        self.assertFalse(result['complete'])
        self.assertEqual(row['responses'], 1)
        self.assertTrue({'truncated_record', 'unfinished_turn', 'conflicting_response'}
                        <= set(row['issues']))
        self.assertLess(row['start'], row['end'])

    def test_sources_and_anonymous_cli(self):
        self.save(log(origin={'subagent': {'other': 'guardian_review'}}))
        self.save(log(CHILD, SECRET), CHILD)
        self.assertEqual(set(self.read()['by_kind']), {'review', 'unknown'})
        output = self.root / 'report.json'
        with patch('sys.argv', ['stage31', '--sessions', str(self.sessions),
                                '--start', START, '--end', END, '--output', str(output)]):
            main()
        text = output.read_text(encoding='utf-8')
        self.assertEqual(export(self.read()), json.loads(text))
        for value in (CHAT, TURN, SECRET, 'write_stdin', str(self.root)):
            self.assertNotIn(value, text)

    def series(self):
        now = stamp(START).timestamp()
        graphs = {}
        for n in ('c', 'd'):
            gid = n * 32
            graphs[n] = dict(graph_id=gid, tasks=[n + SECRET, n + 'retry'])
            write(self.root / 'jobs-graphs' / gid / 'review-usage' / (RID + '.json'),
                  usage(2))
        events = [dict(at=now+i, event=k) for i, k in enumerate((
            'started', 'workers_started', 'wave_finished', 'review_started',
            'repair_started', 'finished'))]
        events[2]['wait_seconds'] = .75
        write(self.root / 'jobs-series' / SID / 'status.json', dict(
            id=SID, kind='series', created=now, events=events, graphs=graphs,
            costs=dict(proxy_rub=1.5, review_turns=1, worker_runs=4),
            status='completed'))

    def test_explicit_links_shared_review_attempts_and_mcp(self):
        self.series()
        self.save(log(origin='exec'))
        meter = ContextMeter(self.jobs)
        request = SimpleNamespace(message=SimpleNamespace(
            name='run_series', arguments={'prompt': SECRET}))

        async def answer(context):
            return SimpleNamespace(content=[SimpleNamespace(text=SECRET)],
                                   structured_content=dict(series_id=SID, details=SECRET))

        with patch.dict('os.environ', CODEX_THREAD_ID=CHAT, CODEX_TURN_ID=''), \
                patch('orchestrator_mcp.time', return_value=stamp(START).timestamp()):
            asyncio.run(meter.on_call_tool(request, answer))
        receipt, = (self.root / 'jobs-usage').glob('*.json')
        self.assertNotIn(SECRET, receipt.read_text())
        unbound = self.read(jobs=self.jobs)
        self.assertIsNone(unbound['turns'][0]['series'])
        self.assertEqual(unbound['operations']['summary']['unbound_calls'], 1)
        links = [dict(thread_id=CHAT, turn_id=TURN, phase='review',
                      series_id=SID, call_ids=[receipt.stem], review_id=RID)]
        result = self.read(jobs=self.jobs, bindings=links)
        self.assertTrue(result['complete'])
        self.assertEqual(result['totals']['credits'], .093)
        ops = result['operations']
        self.assertEqual(ops['summary']['attempts'], 4)
        self.assertEqual(ops['summary']['review_turns'], 1)
        self.assertEqual(ops['summary']['review_credits'], .093)
        entry, = ops['series']
        self.assertEqual(entry['measured_wait_seconds'], .75)
        self.assertEqual(entry['inferred_seconds']['review'], 1)
        self.assertEqual(entry['phases']['review'], .093)
        self.assertEqual(entry['text_bytes'], len(SECRET))
        self.assertEqual(result['turns'][0]['calls'], 1)
        for marker in (SECRET, SID, RID, CHAT, TURN, receipt.stem):
            self.assertNotIn(marker, json.dumps(export(result)))
        links[0]['review_id'] = 'missing'
        self.assertFalse(self.read(jobs=self.jobs, bindings=links)['complete'])

    def test_distinguish_worker_attempts_and_verify_review_source(self):
        self.series()
        path = self.root / 'jobs-series' / SID / 'status.json'
        state = json.loads(path.read_bytes())
        state['costs'].update(worker_attempts=6, cli_credits=.093)
        write(path, state)
        self.save(log())
        result = self.read(jobs=self.jobs)
        self.assertTrue(result['complete'])
        self.assertEqual(result['operations']['summary']['attempts'], 6)
        links = [dict(thread_id=CHAT, turn_id=TURN, phase='review',
                      series_id=SID, review_id=RID)]
        result = self.read(jobs=self.jobs, bindings=links)
        self.assertIn('review_mismatch', result['turns'][0]['issues'])
        state['costs']['cli_credits'] = 0
        write(path, state)
        self.assertFalse(self.read(jobs=self.jobs)['complete'])

    def test_receipt_write_error_never_retries(self):
        meter = ContextMeter(self.jobs)
        request = SimpleNamespace(message=SimpleNamespace(name='get_task_result', arguments={}))
        called = []

        async def answer(context):
            called.append(context)
            return SimpleNamespace(content=[])

        with patch.object(Path, 'write_text', side_effect=OSError):
            asyncio.run(meter.on_call_tool(request, answer))
        self.assertEqual(called, [request])
