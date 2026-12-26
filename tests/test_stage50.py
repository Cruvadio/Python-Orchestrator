"""Exercise the exact paid driver with mocked transport boundaries and synthetic receipts."""

import json
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from benchmarks import stage50 as trial
from benchmarks import stage50_live as live
from benchmarks.stage47 import compare as packets
from benchmarks.stage49 import manifest, verify
from benchmarks.stage49_cases import KINDS, catalogue
from benchmarks.stage49_direct import respond
from orchestrator import read_object
from orchestrator_sessions import atomic


class Trial(TestCase):
    def test_real_stop_is_replayable_without_inference(self):
        from benchmarks import stage50_audit

        data = read_object(Path(stage50_audit.__file__).with_name('stage50-pilot.json'))
        report = stage50_audit.replay(data)
        self.assertEqual(report['control']['accepted'], 2)
        self.assertEqual(report['control']['known_credits'], 3.95885)
        self.assertFalse(report['advance'])
        self.assertIsNone(report['experiment'])
        self.assertIsNone(report['saving'])
        data['tasks']['pilot-roman']['final']['review'] = True
        with self.assertRaises(ValueError):
            stage50_audit.replay(data)

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.lock = manifest()
        atomic(self.root / 'manifest.json', self.lock)
        self.pair = self.lock['pairs'][0]

    def test_population_and_frozen_scope(self):
        ids = []
        for pair in self.lock['pairs'][1:]:
            self.assertEqual(len(pair['ids']), 10)
            ids.extend(pair['ids'])
            self.assertEqual({self.lock['tasks'][k]['kind'] for k in pair['ids']}, set(KINDS))
        self.assertEqual(len(set(ids)), 30)
        self.assertFalse(set(ids) & set(self.pair['ids'] + self.lock['development']))
        for field in ('checks', 'base', 'acceptance'):
            changed = deepcopy(self.lock)
            changed['tasks']['leap'][field] = 'changed'
            with self.assertRaises(ValueError):
                verify(changed)
        for case in catalogue()[2:]:
            self.assertNotEqual(case.correct, respond(case.key, case.files))
            self.assertFalse(case.scope({**case.files, **case.correct, 'visible.py': 'pass'}))
            self.assertFalse(case.scope({**case.files, **case.correct, 'log.txt': 'leak'}))

    def test_archive_review_warnings_preserved(self):
        rows = {
            'a': {'requirements': ['q', 'q'], 'diff': 'foo', 'findings': [['broad_exception', 4]]}
        }
        full, short, _ = packets(rows)
        for answer in (full, short):
            self.assertIn('broad_exception', answer)
            self.assertIn('foo', answer)

    def test_duplicate_fields_and_wrong_model_rejected(self):
        with self.assertRaises(ValueError):
            json.loads('{"x":1,"x":2}', object_pairs_hook=live.unique)
        with patch.object(live, 'HTTPSConnection') as conn, self.assertRaises(ValueError):
            live.complete(b'{"model":"other"}', 1)
        conn.assert_not_called()

    def test_threshold_deadline_and_abandoned_owner(self):
        with patch.object(live.chat, 'balance', return_value=200):
            driver = live.Driver(self.root, self.pair, 'D', 30, 30)
            with self.assertRaisesRegex(ValueError, 'threshold'):
                driver.guard()
            driver.deadline = 0
            with self.assertRaisesRegex(ValueError, 'Expired'):
                driver.guard()
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            live.next_side(self.root)

    def pilot(self):
        cases = {c.key: c for c in catalogue()}
        balance = 300.0

        def app(folder, phase, request, timeout):
            key = folder.name
            raw = json.dumps(request)
            for forbidden in (
                'wrong',
                'calibration',
                'test_solution.py',
                'hidden',
                'trial-50',
                'pilot-wrap',
                'pilot-depth',
                'pilot-roman',
            ):
                self.assertNotIn(forbidden, raw)
            answer = respond(key, cases[key].files) if phase == 'direct' else {'verdict': 'PASS'}
            usage = {
                'inputTokens': 1000,
                'cachedInputTokens': 0,
                'outputTokens': 200,
                'reasoningOutputTokens': 0,
            }
            return {
                'answer': json.dumps(answer),
                'thread': uuid4().hex,
                'model': live.MODEL,
                'turn': uuid4().hex,
                'effort': 'medium',
                'events': [{'total': usage, 'last': usage}],
            }

        def flash(body, timeout):
            nonlocal balance
            self.assertNotIn(b'control', body)
            payload = json.loads(json.loads(body)['messages'][1]['content'])
            case = next(c for c in cases.values() if c.result == payload['result'])
            balance -= 0.01
            return trial.fixture(case)(body)

        def review(folder, stage, prompt, schema, model, **opts):
            self.assertEqual(opts['reviewer'], 'graph')
            self.assertTrue(folder.is_dir())
            return (
                dict.fromkeys(schema, 'PASS'),
                {'input_tokens': 200, 'cached_input_tokens': 0, 'output_tokens': 30},
                1,
            )

        sides = {}
        with (
            patch.object(live.chat, 'balance', side_effect=lambda: balance),
            patch.object(live, 'app_turn', app),
            patch.object(live, 'complete', flash),
            patch.object(live, 'codex', review),
            patch.object(trial, 'check', return_value=True),
            patch.object(trial, 'accept', return_value=True),
            patch.object(trial.DockerChecks, '__call__', return_value={'visible': 'passed'}),
        ):
            for side in 'DE':
                p, s, prior, total = live.next_side(self.root)
                self.assertEqual(s, side)
                driver = live.Driver(self.root, p, s, prior, total)
                result = driver.run()
                self.assertFalse(result['failures'], result['failures'])
                sides[s] = read_object(driver.folder / 'side.json')
        return sides

    def test_driver_roundtrip_rejected_gates_and_incomplete_costs(self):
        sides = self.pilot()
        self.assertEqual(live.next_side(self.root)[0]['id'], 'main-1')
        result = trial.compare(self.pair, sides, self.lock)
        self.assertFalse(result['failures'])
        self.assertFalse(trial.decision([result])['met'])
        self.assertGreater(result['saving'], 0)
        for field in [
            'mechanisms',
            'acceptance',
            'missing_usage',
            'wrong_model',
            'session',
            'order',
            'wrong_sha',
            'cost',
            'missing_task',
        ]:
            altered = deepcopy(sides)
            side = altered['E']
            t = side['tasks']['pilot-wrap']
            call = next(r for r in side['receipts'] if r['kind'] == 'flash')
            if field == 'mechanisms':
                side['mechanisms'] = False
            if field == 'acceptance':
                t['final']['accepted'] = False
            if field == 'missing_usage':
                call['rub'] = None
            if field == 'wrong_model':
                call['model'] = 'other'
            if field == 'session':
                side['threads'].pop()
            if field == 'order':
                side['start'] = altered['D']['start']
            if field == 'wrong_sha':
                t['versions'][-1]['sha'] = 'other'
            if field == 'cost':
                call['rub'] = '12'
            if field == 'missing_task':
                t['end'] = None
            blocked = trial.compare(self.pair, altered, self.lock)
            self.assertTrue(blocked['failures'], field)
            self.assertIsNone(blocked['saving'])
        sides['E']['tasks']['pilot-wrap']['history'].append({'type': 'hint', 'author': 'codex'})
        atomic(self.root / 'pilot' / 'E' / 'side.json', sides['E'])
        with self.assertRaisesRegex(ValueError, 'failed'):
            live.next_side(self.root)

    def test_thresholds_weighted_and_median(self):
        def pair(d, e):
            rows = {
                'assigned': 10,
                'started': 10,
                'finished': 10,
                'accepted': 10,
                'autonomous': 8,
                'flash': 9,
                'codex': 1,
                'rewrite': 0,
            }
            return {
                'failures': [],
                'saving': 100 * (1 - e / d),
                'sides': {s: {'totals': dict(rows, known_credits=v)} for s, v in zip('DE', [d, e])},
            }

        ok = [pair(1, 1)] + [pair(10, 6) for _ in range(3)]
        self.assertTrue(trial.decision(ok)['met'])
        for bad in [
            [pair(1, 0.7), pair(1, 0.7), pair(9, 1)],
            [pair(1, 0.1), pair(1, 0.1), pair(10, 10)],
        ]:
            self.assertFalse(trial.decision([ok[0], *bad])['met'])
        ok[-1]['failures'] = ['missing_usage']
        self.assertIsNone(trial.decision(ok)['weighted'])
