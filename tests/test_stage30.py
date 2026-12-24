"""Offline acceptance of compact MCP receipts and their full drill-down."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from benchmarks.stage30 import compare
from orchestrator_mcp import write_json
from orchestrator_series import operation
from orchestrator_summary import (
    graph_findings, payload_size, response, SUMMARY_LIMIT,
)

import unittest
from unittest.mock import patch

if __package__:
    from .test_stage29 import SeriesFixture
else:
    from test_stage29 import SeriesFixture


def fixture(count=10):
    key = 'f' * 32
    graphs = {}
    events = []
    for i in range(count):
        name = f'graph-{i}'
        digest = sha256(name.encode()).hexdigest()
        graph_id = digest[:32]
        graphs[name] = dict(
            graph_id=graph_id, status='accepted', patch_sha256=digest,
            tasks=[digest[32:]], checks={'проверка': 'passed'},
            model='flash', base_ref='a' * 40,
        )
        events.extend([
            dict(event='graph_created', graph_id=graph_id, name=name),
            dict(event='verdict', graph_id=graph_id,
                 patch_sha256=digest, status='accepted'),
        ])
    return dict(
        id=key, series_id=key, kind='series', repo='Пример',
        base_ref='a' * 40, elapsed_seconds=17.2, status='completed',
        graphs=graphs, events=events,
        costs=dict(completed=count, worker_runs=count, proxy_rub=count * 2,
                   review_turns=1, cli_credits=.45, cost_incomplete=False),
    )


class ReceiptsTest(unittest.TestCase):
    def test_summary_is_read_only_and_has_every_patch_for_ten_graphs(self):
        state = fixture()
        saved = deepcopy(state)
        result = response(state)
        self.assertEqual(state, saved)
        self.assertEqual(result['accepted'], 10)
        self.assertEqual(result['checks'], {'passed': 10})
        self.assertEqual(result['costs'], {
            k: v for k, v in state['costs'].items() if k != 'completed'
        })
        self.assertEqual(result['hidden'], dict(graphs=0, events=20, checks=0))
        self.assertLessEqual(payload_size(result), SUMMARY_LIMIT)
        self.assertEqual(len(result['graphs']), 10)
        comparison = compare(state)
        self.assertLess(comparison['compact_bytes'], comparison['full_bytes'])
        self.assertIsNone(comparison['compact'])
        self.assertIsNone(comparison['full'])

    def test_paging_is_bound_to_snapshot_and_preserves_every_record(self):
        state = fixture(32)
        state['events'].append(dict(event='подробно', message='я' * 3000))
        result = response(state)
        self.assertGreater(result['hidden']['graphs'], 0)
        self.assertEqual(result['hidden']['graphs'] + len(result['graphs']), 32)
        self.assertEqual(result['hidden']['events'], 65)
        self.assertFalse(result['over_limit'])
        self.assertLessEqual(payload_size(result), SUMMARY_LIMIT)
        cursor = result['cursor']
        pages = []
        while cursor:
            page = response(state, cursor=cursor)
            if not page.get('oversized_record'):
                self.assertLessEqual(payload_size(page), SUMMARY_LIMIT)
            pages.extend(page['details'])
            cursor = page['next_cursor']
        self.assertEqual({p['graph']: p['result'] for p in pages if 'graph' in p},
                         state['graphs'])
        self.assertEqual([p['event'] for p in pages if 'event' in p],
                         state['events'])
        for wrong in ('invalid', result['cursor'] + '9000'):
            with self.assertRaises(ValueError):
                response(state, cursor=wrong)
        state['graphs']['graph-1']['status'] = 'rework'
        with self.assertRaises(ValueError):
            response(state, cursor=result['cursor'])

    def test_blocker_wins_over_optional_graphs_and_stays_intact(self):
        state = fixture(32)
        state['status'] = 'incomplete'
        graph = state['graphs']['graph-31']
        graph.update(status='rework', checks={'критичная': 'failed'})
        message = 'Нельзя применять. Проверить границы. ' * 120
        graph['findings'] = graph_findings(dict(
            review=dict(answer={'group-1': message, 'group-2': 'PASS'}),
            worker_log='raw private log', prompt='private prompt',
        ))
        result = response(state)
        self.assertTrue(result['over_limit'])
        self.assertGreater(payload_size(result), SUMMARY_LIMIT)
        self.assertNotIn('private', str(result))
        self.assertEqual(result['hidden']['graphs'], 32)
        warning = result['blockers'][-1]
        self.assertEqual(warning['graph_id'], graph['graph_id'])
        self.assertEqual(warning['findings']['review'], {'group-1': message})
        self.assertEqual(warning['checks'], graph['checks'])
        self.assertEqual(warning['action'], 'correct_and_recheck')

    def test_worker_failure_preserves_diagnostics_without_output(self):
        state = fixture(1)
        state['status'] = 'incomplete'
        node = dict(id='step-1', task_id='f' * 32, state='failed',
                    outcome='worker_failed', issues=[dict(error='KeyError')],
                    checks={'unit': 'failed'}, output_tail='private')
        graph = state['graphs']['graph-0']
        graph.update(status='incomplete', findings=graph_findings(
            dict(nodes=[node])))
        result = response(state)
        failed = result['blockers'][-1]['findings']['nodes'][0]
        self.assertEqual(failed['issues'], node['issues'])
        self.assertEqual(failed['checks'], node['checks'])
        self.assertNotIn('private', str(result))

    def test_exact_utf8_boundary_and_no_partial_emoji(self):
        state = fixture(1)
        graph = state['graphs']['graph-0']
        graph.update(status='blocked', reason='я😀')
        state['status'] = 'incomplete'
        graph['reason'] += 'x' * 5000
        extra = payload_size(response(state)) - SUMMARY_LIMIT
        # JSON false has one more byte than true.
        graph['reason'] = graph['reason'][:-(extra + 1)]
        at_limit = response(state)
        self.assertEqual(payload_size(at_limit), SUMMARY_LIMIT)
        self.assertFalse(at_limit['over_limit'])
        graph['reason'] += 'Я'
        self.assertTrue(response(state)['over_limit'])

    def test_failed_checks_and_exit_codes_survive_workflow_compaction(self):
        state = fixture(0)
        state.update(kind='workflow', status='failed', total=102)
        state['checks'] = [
            dict(name=f'проверка-{n}', status='passed', exit_code=0,
                 log=f'check-{n}.log', output_tail='private')
            for n in range(100)
        ] + [dict(name='last', status='failed', exit_code=42)]
        result = response(state)
        self.assertEqual(result['skipped'], 1)
        self.assertEqual(result['checks'], dict(passed=100, failed=1))
        self.assertEqual(result['blockers'][-1]['exit_code'], 42)
        self.assertGreater(result['hidden']['checks'], 0)
        self.assertNotIn('private', str(result))
        self.assertLessEqual(payload_size(result), SUMMARY_LIMIT)

    def test_next_input_is_measured_independently_of_details_and_review(self):
        thread = str(uuid4())
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'log.jsonl'
            rows = [
                dict(type='token_usage_record', payload=dict(
                    thread_id=thread, response_id=key,
                    usage=dict(input_tokens=n, cached_input_tokens=20,
                               output_tokens=5)))
                for key, n in [('summary', 100), ('details', 90),
                               ('review', 80), ('control', 200)]
            ]
            path.write_text(''.join(json.dumps(r) + '\n'
                                    for r in rows + rows[:1]))
            with patch('benchmarks.stage30.session_file', return_value=path):
                data = compare(
                    fixture(), compact_thread=thread, full_thread=thread,
                    compact_ids=['summary', 'details', 'review'],
                    full_ids=['control'])
                self.assertEqual(data['compact']['next_input_tokens'], 100)
                self.assertEqual(data['compact']['tokens']['input_tokens'], 270)
                self.assertEqual(data['full']['next_input_tokens'], 200)
                for bad in [['missing'], ['review', 'details'], ['review'] * 2]:
                    with self.assertRaises(ValueError):
                        compare(fixture(), compact_thread=thread,
                                compact_ids=bad)


class Stage30Test(SeriesFixture):
    files = tuple(f'{s}.py' for s in 'abcdefghij')

    async def test_full_response_at_submission_counts_as_detail(self):
        self.request.update(compact=False)
        await self.queue()
        async with self.client:
            usage = (await self.client.call_tool('get_context_usage', {})).data
        self.assertEqual(usage['totals']['detail_reads'], 1)

    async def test_ten_graphs_one_submission_and_one_fetch_then_full_review(self):
        self.request['limits'].update(budget_rub=500, max_worker_runs=10,
                                      max_cli_calls=10, max_parallel=5)
        runner = await self.queue()
        await runner.run()
        state = operation(self.jobs, runner.key)
        self.assertEqual(state['status'], 'completed', state)
        args = dict(series_id=runner.key)
        async with self.client:
            call = self.client.call_tool
            receipt = await call('get_series_result', args)
            short = receipt.data
            self.assertEqual(short['accepted'], 10)
            self.assertEqual(len(short['graphs']), 10)
            size = len(receipt.content[0].text.encode())
            self.assertLessEqual(size, SUMMARY_LIMIT)
            self.assertEqual(size, payload_size(short))
            usage = (await call('get_context_usage')).data
            self.assertEqual(usage['totals']['calls'], 2)
            self.assertEqual(usage['totals']['interventions'], 0)
            full = await call('get_series_result', dict(args, compact=False))
            self.assertEqual(full.data, state)
            self.assertGreater(len(full.content[0].text.encode()), size)
            detail = await call('get_series_result',
                                dict(args, cursor=short['cursor']))
            self.assertTrue(detail.data['details'])
            ref = short['graphs']['a']
            diff_args = dict(graph_id=ref['graph_id'],
                             patch_sha256=ref['patch_sha256'])
            chunks = []
            with patch('orchestrator_context.PAGE', 50):
                while True:
                    page = (await call('get_task_graph_diff', diff_args)).data
                    chunks.append(page['diff'])
                    if page['next_offset'] is None:
                        break
                    diff_args['offset'] = page['next_offset']
            self.assertGreater(len(chunks), 1)
            self.assertEqual(sha256(''.join(chunks).encode()).hexdigest(),
                             ref['patch_sha256'])
            meter = (await call('get_context_usage')).data['totals']
            self.assertEqual(meter['detail_reads'], len(chunks) + 2)
            self.assertEqual(meter['calls'], len(chunks) + 4)
            self.assertGreater(meter['text_bytes'], usage['totals']['text_bytes'])
            wrong = await call('get_task_graph_diff',
                               dict(diff_args, patch_sha256='0' * 64),
                               raise_on_error=False)
            self.assertTrue(wrong.is_error)
            self.entry['worker_files'] = []
            write_json(self.config, self.settings)
            denied = await call('get_task_graph_diff', diff_args,
                                raise_on_error=False)
            self.assertTrue(denied.is_error)
            denied = await call('get_series_result', dict(args, compact=False),
                                raise_on_error=False)
            self.assertTrue(denied.is_error)
        self.assertEqual(self.worker.call_count, 10)
        self.assertEqual(self.cli.call_count, 10)

    async def test_over_limit_review_and_intervention_meter(self):
        self.request['items'] = self.request['items'][:1]
        message = 'Отклонено ' * 500

        def reject(*args, **kwargs):
            result = self.fake_cli(*args, **kwargs)
            result['answer']['group-1'] = message
            return result

        self.cli.side_effect = reject
        result = await self.execute()
        args = dict(series_id=result['id'])
        async with self.client:
            call = self.client.call_tool
            short = (await call('get_series_result', args)).data
            self.assertTrue(short['over_limit'])
            issue = short['blockers'][-1]
            self.assertEqual(issue['findings']['review']['group-1'], message)
            self.assertEqual(issue['graph_id'], result['graphs']['a']['graph_id'])
            self.assertEqual(issue['status'], 'needs_review')
            self.assertEqual(issue['action'], 'review_nodes')
            before = (await call('get_context_usage')).data
            self.assertEqual(before['totals']['over_limit'], 1)
            await call('cancel_series', args)
            after = (await call('get_context_usage')).data
            self.assertEqual(after['totals']['interventions'], 1)
