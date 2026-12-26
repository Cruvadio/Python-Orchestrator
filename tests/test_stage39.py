"""Synthetic session streams, operation receipts and a hidden local Tk panel."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import tkinter as tk
import unittest
from unittest.mock import patch

from benchmarks import stage39
from benchmarks.stage28 import stamp
from orchestrator_usage import Reader
from orchestrator_usage_gui import UsagePanel, summary

if __package__:
    from . import test_stage31 as fixture
else:
    import test_stage31 as fixture


CHAT, TURN, SID = fixture.CHAT, fixture.TURN, fixture.SID
START, END, SECRET = fixture.START, fixture.END, fixture.SECRET
SPLIT = '2026-12-23T00:00:09Z'
STOP = '2026-12-23T00:00:18Z'


class PeriodTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.sessions = self.root / 'sessions'
        self.sessions.mkdir()
        self.jobs = self.root / 'jobs'
        for target in ('socket.socket.connect', 'subprocess.Popen'):
            guard = patch(target, side_effect=AssertionError)
            guard.start()
            self.addCleanup(guard.stop)

    def save(self, data, thread=CHAT):
        path = self.sessions / f'rollout-test-{thread}.jsonl'
        path.write_text(''.join(json.dumps(x) + '\n' for x in data), encoding='utf-8')
        return path

    def compare(self, start=SPLIT, end=STOP, **kwargs):
        return stage39.compare(Reader.load(self.sessions), start, end, jobs=self.jobs, **kwargs)

    def check_totals(self, result, **filters):
        for key in ('A', 'B'):
            part = result[key]
            reference = Reader.load(self.sessions).report(part['start'], part['end'],
                                                          jobs=self.jobs, **filters)
            for field in ('totals', 'by_model', 'by_kind', 'complete', 'issues'):
                self.assertEqual(part['report'][field], reference[field])
            self.assertAlmostEqual(sum(part['costs'].values()), reference['totals']['credits'])
            self.assertEqual(sum(r['responses'] for r in reference['turns']), part['responses'])

    def test_calendar_boundaries_week_month_and_offset(self):
        data = fixture.log()
        for row in data:
            t = stamp(row['timestamp']) - stamp(SPLIT)
            row['timestamp'] = (stamp('2024-02-29T21:00:00Z') + t).isoformat()
        self.save(data)
        for period in ('day', 'month'):
            result = self.compare('2024-03-01T22:00:00+03:00', None, period=period)
            self.check_totals(result)
            a, b = result['A'], result['B']
            self.assertEqual(a['end'], b['start'])
            self.assertEqual(b['start'], '2024-03-01T00:00:00+03:00')
            self.assertEqual(a['seconds'], 86400 * (29 if period == 'month' else 1))
            self.assertEqual(b['seconds'], 86400 * (31 if period == 'month' else 1))
            self.assertEqual([a['responses'], b['responses']], [1, 1])
            self.assertIsNone(a['cohort']['per_turn'])
            self.assertEqual(b['cohort']['per_turn'], .093)
        week = self.compare(START, None, period='week')
        self.assertEqual(week['B']['start'], '2026-12-21T00:00:00+00:00')
        for end in (START, END[:-1], END[:-1] + '+01:00'):
            with self.assertRaises(ValueError):
                self.compare(START, end)

    def test_duplicates_model_switch_gap_and_partial_filter(self):
        data = fixture.log()
        data[6:6] = data[4:6]
        self.save(data)
        result = self.compare()
        self.check_totals(result)
        self.assertEqual(result, self.compare())
        self.assertEqual(result['A']['responses'], 1)
        self.assertEqual(result['B']['responses'], 1)
        self.assertEqual(result['B']['cohort']['finished'], 1)
        partial = self.compare(model='other')
        self.check_totals(partial, model='other')
        self.assertIsNone(partial['B']['cohort']['per_turn'])
        self.assertEqual(partial['B']['cohort']['endings'], 1)
        data[-2] = fixture.count(4, 10)
        self.save(data)
        damaged = self.compare()
        self.check_totals(damaged)
        self.assertFalse(damaged['B']['report']['complete'])
        self.assertIsNone(damaged['B']['cohort']['per_turn'])
        self.assertIn('counter_gap', damaged['A']['report']['turns'][0]['issues'])

    def test_empty_zero_base_and_decline_are_not_evidence(self):
        self.assertEqual(self.compare()['observed'], {'delta': 0, 'percent': None})
        self.save(fixture.log())
        result = self.compare(START, END)
        self.assertEqual(result['observed'], {'delta': .093, 'percent': None})
        decline = self.compare(END, None, period='day')
        self.assertEqual(decline['observed'], {'delta': -.093, 'percent': -100})
        self.assertFalse(decline['experiment']['confirmed'])
        self.assertIsNone(decline['B']['cohort']['per_task'])
        self.assertEqual(decline['removed'], [SECRET])
        fake = self.root / 'protocol.json'
        fixture.write(fake, {'version': 34, 'decision': {'confirmed': True}})
        with self.assertRaises((ValueError, KeyError)):
            self.compare(protocol=self.root)

    def test_project_mix_ranking_and_exclusion(self):
        self.save(fixture.log())
        other = fixture.log(fixture.CHILD)
        other[0]['payload']['cwd'] = str(stage39.ROOT / 'tests')
        for row in other:
            row['timestamp'] = row['timestamp'].replace('12-23', '12-24')
        self.save(other, fixture.CHILD)
        both = self.compare(END, None, period='day')
        self.assertEqual(both['added'], [str(stage39.ROOT / 'tests')])
        self.assertEqual(both['removed'], [SECRET])
        self.assertEqual(both['observed']['delta'], 0)
        clean = self.compare(END, None, period='day', exclude_orchestrator=True)
        self.check_totals(clean, exclude=[fixture.CHILD])
        self.assertFalse(clean['B']['projects'])
        self.assertEqual(clean['A']['chats'][0]['name'], CHAT)
        self.assertNotIn(str(stage39.ROOT), json.dumps(stage39.anonymous(both)))

    def test_overlapping_signals_do_not_add_credits(self):
        data = fixture.log()
        for i in (3, 8):
            data[i] = fixture.event(i, 'response_item', type='custom_tool_call', name='exec',
                                    input='tools.exec_command({cmd:"rg '+SECRET+'"});'
                                          'tools.write_stdin({});tools.get_series_result({compact:false});'
                                          'tools.get_check_diagnostics({});tools.resume_checkpoint({})')
        data[9]['payload']['usage'] = fixture.usage(125)
        data[10] = fixture.count(126, 10, 125)
        self.save(data)
        result = self.compare()
        b = result['B']
        self.assertEqual(set(b['signals']), set(stage39.SIGNALS) | {'unique'})
        for value in b['signals'].values():
            self.assertEqual(value, dict(responses=1, credits=b['report']['totals']['credits']))
        self.assertEqual(result['scenario']['credits'], b['report']['totals']['credits']/2)
        self.assertEqual(len(result['hints']), len(stage39.SIGNALS))
        self.assertTrue(all(h['action'] and h['check'] for h in result['hints']))
        self.assertNotIn(SECRET, json.dumps(stage39.anonymous(result)))
        self.assertNotIn('tools.', summary(result))

    def receipt(self, n, second, tool='get_series_result', **kwargs):
        start = stamp(START).timestamp() + second
        cid = str(n)*32
        fixture.write(self.root / 'jobs-usage' / (cid + '.json'),
                      dict(id=cid, started=start, ended=start+1, text_bytes=20,
                           tool=tool, **kwargs))
        return cid

    def series(self, sid=SID, n=1, accepted=True, rub=1.5):
        start = stamp(START).timestamp()
        gid = str(n)*32
        costs = dict(completed=int(accepted), graphs=[dict(graph_id=gid, accepted=accepted)],
                     worker_runs=2, worker_attempts=3, cost_incomplete=False,
                     proxy_rub=rub, cli_credits=0, review_turns=0)
        state = dict(id=sid, kind='series', created=start, status='completed' if accepted else 'failed',
                     graphs={'one': dict(graph_id=gid, tasks=[gid+'1', gid+'2'])},
                     events=[dict(at=start, event='started'), dict(at=start+12, event='finished')],
                     costs=costs)
        path = self.root / 'jobs-series' / sid / 'status.json'
        fixture.write(path, state)
        return path, state

    def test_call_coverage_old_receipts_and_cross_window_links(self):
        self.save(fixture.log())
        self.series()
        one = self.receipt(1, 3, input_bytes=21, detail=False)
        two = self.receipt(2, 9, 'get_check_diagnostics', input_bytes=31, detail=True)
        self.receipt(3, 10, SECRET)
        self.receipt(4, 11, 'resume_checkpoint', thread=CHAT, turn=TURN, input_bytes=5, detail=False)
        bindings = [dict(thread_id=CHAT, turn_id=TURN, series_id=SID, call_ids=[one, two])]
        result = self.compare(bindings=bindings)
        self.check_totals(result, bindings=bindings)
        self.assertTrue(result['A']['report']['complete'])
        self.assertEqual(result['A']['mcp']['polls'], 1)
        b = result['B']['mcp']
        self.assertEqual((b['turns_with_calls'], b['linked'], b['calls'], b['unbound']), (1, 2, 3, 1))
        self.assertEqual((b['text_bytes'], b['input_bytes'], b['input_known']), (60, 36, 2))
        self.assertEqual((b['details'], b['detail_known']), (1, 2))
        self.assertEqual(b['by_tool'], {'get_check_diagnostics': 1, 'other': 1, 'resume_checkpoint': 1})
        self.assertNotIn(SECRET, json.dumps(stage39.anonymous(result)))
        self.assertIn('2/3', summary(result))

    def test_finished_series_once_includes_rejected_work(self):
        self.save(fixture.log())
        self.save(fixture.log(fixture.CHILD), fixture.CHILD)
        path, state = self.series()
        sid = 'f'*32
        self.series(sid, 2, False, 2.5)
        links = [dict(thread_id=t, turn_id=TURN, series_id=s) for t, s in
                 [(CHAT, SID), (fixture.CHILD, sid)]]
        unlinked = self.compare()['B']['cohort']
        self.assertIsNone(unlinked['per_task'])
        self.assertEqual(unlinked['rub'], 4)
        result = self.compare(bindings=links)
        self.assertIsNone(result['A']['cohort']['rub'])
        b = result['B']['cohort']
        self.assertEqual((b['rub_per_task'], b['verified'], b['accepted']), (4, 2, 1))
        self.assertEqual(b['per_task'], .186)
        self.assertEqual(b['series'][0]['attempts'], 3)
        self.assertNotIn(SID, json.dumps(stage39.anonymous(result)))
        state['costs']['completed'] = 2
        fixture.write(path, state)
        self.assertIsNone(self.compare(bindings=links)['B']['cohort']['per_task'])

    def test_cli_and_export_use_shared_aliases_and_same_numbers(self):
        self.save(fixture.log())
        dest = self.root / 'result.json'
        args = ['stage39', '--sessions', str(self.sessions), '--jobs', str(self.jobs),
                '--start', SPLIT, '--end', STOP, '--output', str(dest),
                '--project', SECRET, '--thread', CHAT, '--exclude', fixture.CHILD]
        with patch('sys.argv', args):
            stage39.main()
        raw = dest.read_text(encoding='utf-8')
        result = json.loads(raw)
        self.assertEqual(result, stage39.anonymous(self.compare(
            project=SECRET, thread=CHAT, exclude=[fixture.CHILD])))
        for marker in (SECRET, CHAT, TURN, fixture.CHILD, 'write_stdin', str(self.root), '-r1'):
            self.assertNotIn(marker, raw)
        a, b = (result[k]['report']['turns'][0] for k in ('A', 'B'))
        for field in ('project', 'thread', 'turn'):
            self.assertEqual(a[field], b[field])
        self.assertEqual(result['filters']['project'], b['project'])
        self.assertEqual(result['B']['projects'][0]['name'], b['project'])

    def test_bad_links_affect_only_their_own_series(self):
        self.save(fixture.log())
        self.series()
        other = 'e'*32
        self.series(other, 2)
        bindings = [dict(thread_id=CHAT, turn_id=TURN, series_id=SID),
                    dict(thread_id=fixture.CHILD, turn_id=TURN, series_id=other)]
        result = self.compare(bindings=bindings)['B']['cohort']
        self.assertEqual(result['verified'], 1)
        self.assertEqual(result['per_task'], .093)
        self.assertIn('missing_bound_turn', result['series'][1]['issues'])
        self.save(fixture.log(fixture.CHILD), fixture.CHILD)
        bindings[1]['call_ids'] = ['a'*32]
        result = self.compare(bindings=bindings)['B']['cohort']
        self.assertEqual(result['verified'], 1)
        self.assertIn('missing_mcp_receipt', result['series'][1]['issues'])

    def test_shared_worker_cost_cannot_be_charged_twice(self):
        self.save(fixture.log())
        self.save(fixture.log(fixture.CHILD), fixture.CHILD)
        self.series()
        other = 'f'*32
        path, state = self.series(other, 2)
        state['graphs']['one']['tasks'][0] = '1'*33
        fixture.write(path, state)
        bindings = [dict(thread_id=CHAT, turn_id=TURN, series_id=SID),
                    dict(thread_id=fixture.CHILD, turn_id=TURN, series_id=other)]
        cohort = self.compare(bindings=bindings)['B']['cohort']
        self.assertIsNone(cohort['rub'])
        self.assertEqual(cohort['verified'], 0)
        self.assertTrue(all('shared_worker_task' in row['issues'] for row in cohort['series']))

    def test_cli_receipt_is_control_only_and_missing_link_blocks_unit_cost(self):
        self.save(fixture.log())
        self.save(fixture.log(fixture.CHILD, 'exec'), fixture.CHILD)
        path, state = self.series()
        state['costs'].update(review_turns=1, cli_credits=.093)
        fixture.write(path, state)
        fixture.write(self.root / 'jobs-graphs' / ('1'*32) / 'review-usage' /
                      (fixture.RID + '.json'), fixture.usage(2))
        links = [dict(thread_id=CHAT, turn_id=TURN, series_id=SID)]
        missing = self.compare(START, END, bindings=links)['B']['cohort']
        self.assertIn('unverified_cli', missing['series'][0]['issues'])
        self.assertIsNone(missing['per_task'])
        links.append(dict(thread_id=fixture.CHILD, turn_id=TURN,
                          series_id=SID, review_id=fixture.RID))
        result = self.compare(START, END, bindings=links)
        self.assertEqual(result['B']['cohort']['per_task'], .186)
        self.assertEqual(result['B']['report']['totals']['credits'], .186)
        self.assertIsNone(result['changes']['cohort']['per_task']['delta'])
        self.assertIsNone(self.compare(START, END, bindings=links, kind='chat')['B']['cohort']['per_task'])

    def test_protocol_replays_source_and_ignores_claimed_confirmation(self):
        fixture.write(self.root / 'protocol.json', dict(
            version=34, source='simulation', pairs=[], mechanisms={},
            plan=dict(model=SECRET), decision=dict(confirmed=True)))
        result = self.compare(protocol=self.root)
        trial = stage39.anonymous(result)['experiment']
        self.assertEqual(trial['status'], 'simulation')
        self.assertFalse(trial['confirmed'])
        self.assertEqual(trial['protocol'], 'protocol-1')
        self.assertNotIn(SECRET, json.dumps(trial))

    def test_hidden_panel_slow_request_and_drilldown(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        self.addCleanup(root.destroy)
        self.save(fixture.log())
        panel = UsagePanel(root, self.root / 'config')
        panel.pack(fill='both', expand=True)
        panel.sessions, panel.jobs = self.sessions, self.jobs
        panel.start.set(START)
        panel.end.set(END)
        started, release, done = Event(), Event(), Event()
        compare = stage39.compare

        def delayed(*args, **kwargs):
            if kwargs['start'] == START:
                started.set()
                release.wait(5)
                done.set()
            return compare(*args, **kwargs)

        def until(predicate):
            limit = monotonic() + 5
            while not predicate() and monotonic() < limit:
                root.update()
                sleep(.01)
            self.assertTrue(predicate())

        with patch('orchestrator_usage_gui.compare', side_effect=delayed):
            panel.refresh()
            until(started.is_set)
            panel.start.set(SPLIT)
            panel.end.set(STOP)
            panel.refresh()
            until(lambda: not panel.pending)
            self.assertFalse(done.is_set())
            release.set()
            until(done.is_set)
        self.assertEqual(panel.report, self.compare())
        panel.drill()
        self.assertEqual(panel.group.current(), 2)
        self.assertIn(TURN, panel.info.get('1.0', 'end'))
        self.assertIn('0.0465', panel.overview.get('1.0', 'end'))
        panel.start.set('invalid')
        panel.refresh()
        until(lambda: not panel.pending)
        self.assertEqual(panel.report, self.compare())
        self.assertIn('Ошибка', panel.status.get())
