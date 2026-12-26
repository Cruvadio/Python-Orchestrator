"""Offline contract tests for the orders plans. No external processes."""

import io
import json
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest.mock import patch

from benchmarks import stage41 as bench
from benchmarks import stage41_flash as flash
from benchmarks import stage41_live as live
from benchmarks.stage41_rehearsal import AMOUNTS, compare
from orchestrator import read_object, task_charges
from orchestrator_quality import introduced


class DigitLimitTest(unittest.TestCase):
    def assert_warning(self, text):
        self.assertIn('digit_limit', {rule for rule, _ in introduced('', text)})

    def test_pilot_shape(self):
        self.assertEqual(introduced(bench.FILES['amounts.py'], AMOUNTS), [])
        for test in ('len(frac) <= 640', 'len(frac) < 3', 'len(frac) == 1'):
            self.assertEqual(introduced('', AMOUNTS.replace('len(frac) == 1', test)), [])

    def test_unsafe_branches_still_need_review(self):
        for test in (
            'len(frac) == 641',
            'len(frac) >= 1',
            'len(whole) == 1',
            'len(frac) != 0',
            'len(frac) <= limit',
            'len(frac) == 1 or force',
        ):
            with self.subTest(test=test):
                self.assert_warning(AMOUNTS.replace('len(frac) == 1', test))
        for replacement in (
            'frac = whole\n        total += int(frac)',
            'total += int(frac) + int(whole)',
            'total += int(frac)\n    else:\n        total += int(frac)',
            'total += (lambda: int(frac))()',
            'total += int(whole)',
            'total += int(frac)\n    total += int(frac)\n    if False:\n        pass',
        ):
            with self.subTest(replacement=replacement):
                self.assert_warning(
                    AMOUNTS.replace('total += int(frac) * 10', replacement).replace(
                        'elif len(frac)', 'if len(frac)'
                    )
                )

    def test_shadowed_len(self):
        for prefix in ('len = lambda _: 1', 'def len(x): return 1', 'from elsewhere import len'):
            self.assert_warning(prefix + '\n' + AMOUNTS)
        self.assert_warning(AMOUNTS.replace('cents(value)', 'cents(value, len)'))


class FlashPolicyTest(unittest.TestCase):
    def test_local_replay_keeps_completed_outputs(self):
        result = compare()
        self.assertEqual(result['source'], 'simulation')
        self.assertIsNone(result['saving_pct'])
        self.assertFalse(result['advance'])
        self.assertEqual(result['flash']['old_completed_outputs_above_limit'], 0)
        self.assertEqual(result['controller']['credits_after_first_in_old_chat'], 0.486535)
        self.assertEqual(result['flash']['historical_truncations'], 5)
        self.assertEqual(result['flash']['max_nonreasoning_both_pilots'], 386)
        self.assertEqual(result['flash']['max_rub_per_pilot'], '8.331264')
        self.assertEqual(result['controller']['v3_input_tokens'], 24911)
        self.assertEqual(result['controller']['v4_controller_responses'], 0)

    def test_reasoning_counter_is_not_assumed(self):
        for value in (None, False, '0', -1):
            self.assertEqual(flash.reasoning_status({'reasoning_tokens': value}, {}), 'unknown')
        self.assertEqual(flash.reasoning_status({}, {}), 'unknown')
        self.assertEqual(flash.reasoning_status({'reasoning_tokens': 0}, {}), 'zero')
        usage = {'completion_tokens_details': {'reasoning_tokens': 0}}
        self.assertEqual(flash.reasoning_status(usage, {}), 'zero')
        self.assertEqual(flash.reasoning_status(dict(usage, reasoning_tokens=4), {}), 'observed')
        self.assertEqual(
            flash.reasoning_status(usage, {'message': {'reasoning_content': 'private'}}),
            'observed',
        )

    def test_long_code_and_ignored_policy(self):
        request = flash.body('report.py', bench.FILES['report.py'])
        for output, reasoning, accepted in [
            (6000, 0, True),
            (8192, 0, True),
            (8193, 0, False),
            (5000, 1, False),
        ]:
            with (
                self.subTest(output=output, reasoning=reasoning),
                patch.object(flash, 'HTTPSConnection') as transport,
            ):
                reply = transport.return_value.getresponse.return_value
                reply.status = 200
                reply.read.return_value = json.dumps(
                    {
                        'usage': {
                            'cost_rub': 0.6,
                            'completion_tokens': output,
                            'completion_tokens_details': {'reasoning_tokens': reasoning},
                        },
                        'choices': [{'finish_reason': 'stop', 'message': {'content': 'x=1'}}],
                    }
                ).encode()
                log = io.StringIO()
                if accepted:
                    self.assertEqual(flash.complete(request, 'fixture', 5, log), 'x=1')
                else:
                    with self.assertRaises(ValueError):
                        flash.complete(request, 'fixture', 5, log)
                transport.return_value.request.assert_called_once()
                receipt = json.loads(log.getvalue().splitlines()[1])
                self.assertEqual(receipt['usage']['cost_rub'], 0.6)
                self.assertEqual(receipt['reasoning_status'], 'observed' if reasoning else 'zero')

    def test_unsupported_policy_never_retries(self):
        with patch.object(flash, 'HTTPSConnection') as transport:
            transport.return_value.getresponse.return_value.status = 400
            with self.assertRaises(ValueError):
                flash.complete(
                    flash.body('amounts.py', bench.FILES['amounts.py']), 'fixture', 5, io.StringIO()
                )
            transport.return_value.request.assert_called_once()

    def test_requests_are_focused_and_bounded(self):
        for fixture in (bench.FILES, bench.HOLDOUT):
            for name, source in fixture.items():
                request = json.loads(flash.body(name, source))
                self.assertEqual(request['model'], flash.FLASH.split('/', 1)[1])
                self.assertEqual(request['reasoning_effort'], 'none')
                self.assertEqual(request['max_tokens'], 8192)
                prompt = request['messages'][0]['content']
                self.assertIn(source, prompt)
                self.assertIn(name, prompt)
                self.assertTrue(all(f not in prompt for f in fixture if f != name))
        self.assertEqual(flash.MAX_RUB, Decimal('0.925696'))
        self.assertEqual(flash.max_price(2048), Decimal('0.311296'))

    def test_incomplete_answer_keeps_charge_without_retry(self):
        for reason, content in [('length', 'partial code'), ('stop', '  '), ('stop', None)]:
            with self.subTest(reason=reason, content=content), TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                path = root / 'order01' / 'amounts.py'
                path.parent.mkdir()
                source = bench.FILES[path.name]
                path.write_bytes(source.encode())
                with patch.object(flash, 'HTTPSConnection') as conn:
                    reply = conn.return_value.getresponse.return_value
                    reply.status = 200
                    reply.read.return_value = json.dumps(
                        {
                            'usage': {
                                'cost_rub': 0.21,
                                'completion_tokens': 2048,
                                'completion_tokens_details': {'reasoning_tokens': 2048},
                            },
                            'choices': [
                                {
                                    'finish_reason': reason,
                                    'message': {
                                        'content': content,
                                        'reasoning_content': 'must not be logged',
                                    },
                                }
                            ],
                        }
                    ).encode()
                    status, _ = flash.run(
                        root,
                        ['order01/amounts.py'],
                        flash.FLASH,
                        'stub',
                        root / 'worker-1.jsonl',
                        5,
                        lambda: False,
                        Decimal(3),
                    )
                    conn.return_value.request.assert_called_once()
                self.assertEqual(status, 'failed')
                self.assertEqual(path.read_bytes(), source.encode())
                self.assertEqual(task_charges(root), (Decimal('.21'), False, False))
                log = (root / 'worker-1-proxyapi.jsonl').read_text('utf8')
                self.assertNotIn('must not be logged', log)
                self.assertEqual(json.loads(log.splitlines()[1])['finish_reason'], reason)


def app_server_events():
    usage = {
        'inputTokens': 100,
        'cachedInputTokens': 0,
        'outputTokens': 10,
        'reasoningOutputTokens': 2,
    }
    identity = {'turnId': 'turn', 'threadId': 'chat'}
    return [
        {'id': 1, 'result': {}},
        {
            'id': 2,
            'result': {
                'model': live.MODEL,
                'reasoningEffort': 'medium',
                'thread': {'id': 'chat', 'turns': []},
            },
        },
        {'id': 3, 'result': {'turn': {'id': 'turn'}}},
        {
            'method': 'thread/tokenUsage/updated',
            'params': {
                **identity,
                'tokenUsage': {'total': usage, 'last': usage},
            },
        },
        {
            'method': 'item/completed',
            'params': {
                **identity,
                'item': {'type': 'agentMessage', 'text': '{"action":"run_series"}'},
            },
        },
        {
            'method': 'turn/completed',
            'params': {
                'threadId': 'chat',
                'turn': {'id': 'turn', 'status': 'completed'},
            },
        },
    ]


class ControllerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.log = self.root / 'chat.json'
        self.record = {'route': 'experiment', 'events': []}

    def simulate(self, messages):
        process = SimpleNamespace(stdin=io.BytesIO(), stdout=iter(map(json.dumps, messages)))
        live.run_turn(process, self.record, self.log, self.root)
        return [json.loads(line) for line in process.stdin.getvalue().splitlines()]

    async def test_pilot_cannot_be_repeated_by_direct_dispatch(self):
        with patch.object(live, 'balance', side_effect=AssertionError):
            with self.assertRaisesRegex(ValueError, 'already measured'):
                live.freeze()
            with self.assertRaisesRegex(ValueError, 'already measured'):
                await live.series(0, time() + 1800)
            with (
                patch.object(live, 'REPEAT', live.PAIR),
                self.assertRaisesRegex(ValueError, 'already measured'),
            ):
                live.chat('direct')

    async def test_one_turn_one_dispatch_no_feedback(self):
        sent = self.simulate(app_server_events())
        self.assertEqual(
            [x['method'] for x in sent], ['initialize', 'initialized', 'thread/start', 'turn/start']
        )
        self.assertEqual(sent[2]['params']['dynamicTools'], [])
        self.assertTrue(sent[2]['params']['isolatedDynamicTools'])
        self.assertEqual(sent[2]['params']['environments'], [])
        self.assertEqual(sent[2]['params']['config']['web_search'], 'disabled')
        self.assertEqual(sent[2]['params']['sandbox'], 'read-only')
        self.assertFalse(sent[2]['params']['allowProviderModelFallback'])
        self.assertLess(len(sent[3]['params']['input'][0]['text'].encode()), 192)
        self.assertIn('shell_tool', live.server_command())
        self.assertNotIn('def cents', str(sent))
        self.assertEqual(len(self.record['event_times']), 1)
        result = {
            'series_id': 'series',
            'status': 'incomplete',
            'accepted': 2,
            'total': 3,
            'blockers': [{'reason': 'needs_review'}],
            'costs': {'proxy_rub': 1},
        }
        with patch.object(live, 'series', return_value=result) as dispatch:
            limit = time() + 1800
            summary = await live.finish_series(self.record, 1, limit, self.log)
            self.assertEqual(summary, result)
            self.assertGreater(read_object(self.log)['summary_bytes'], 0)
            self.assertEqual(read_object(self.log)['model_summary_bytes'], 0)
            with self.assertRaises(ValueError):
                await live.finish_series(self.record, 1, limit, self.log)
            dispatch.assert_awaited_once_with(1.0075, limit)

    async def test_no_dispatch_on_interruption_bad_decision_or_exhaustion(self):
        self.simulate(app_server_events())
        with patch.object(live, 'series') as dispatch:
            for change in (
                {'status': 'failed'},
                {'answer': '{"action":"stop"}'},
                {'answer': '{}'},
                {'answer': '{"action":"run_series","retry":true}'},
                {'events': []},
            ):
                with self.assertRaises(ValueError):
                    await live.finish_series({**self.record, **change}, 1, time() + 60, self.log)
            with self.assertRaises(ValueError):
                await live.finish_series(self.record, 30, time() + 60, self.log)
            with self.assertRaises(ValueError):
                await live.finish_series(self.record, 0, time() - 1, self.log)
            dispatch.assert_not_awaited()

    def test_tool_request_rejected_without_reply(self):
        messages = app_server_events()
        messages.insert(-1, {'method': 'item/tool/call', 'id': 4})
        with self.assertRaises(ValueError):
            self.simulate(messages)
        saved = read_object(self.log)
        self.assertEqual(saved['status'], 'interrupted')
        self.assertEqual(len(saved['events']), 1)
        self.assertNotIn('submit', saved)
