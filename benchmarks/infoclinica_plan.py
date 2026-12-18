"""Opt-in Infoclinica pilot. Default is local planning only."""

import argparse
import asyncio
from hashlib import sha256
from pathlib import Path

from fastmcp import Client

from benchmarks.run import MODEL, save
from orchestrator import read_object
from orchestrator_mcp import create_server


ROOT = Path(__file__).resolve().parents[1] / '.orchestrator'
OUT = ROOT / 'pilot-infoclinica-plan'
CONFIG = ROOT / 'deepseek-live/orchestrator.json'
BASE = '043c1d948d944b5673caceb8855a583cd1f8102c'
TARGET = 'tests/test_secondary_cache_source_rows.py'
GOAL = Path(__file__).with_name('infoclinica-plan.txt').read_text(
    encoding='utf-8',
).strip()
LOCAL = """
- Исследуй причину задержки обновления вторичного кэша.
- После ревью проверь тесты совместно с остальным набором."""


async def pilot(submit):
    OUT.mkdir(exist_ok=True)
    job = OUT / 'job.json'
    server = create_server(CONFIG, CONFIG.parent / '.orchestrator/mcp-jobs')
    async with Client(server) as client:
        async def call(name, **kwargs):
            return (await client.call_tool(name, kwargs)).data

        if not job.exists():
            scope = dict(repo='infoclinica-v2', files=[TARGET],
                         checks=['source-rows'])
            plan = await call(
                'decompose_task', **scope, goal=GOAL + LOCAL, base_ref=BASE,
                risk='low', requires_investigation=False, flash_only=True,
            )
            save(OUT / 'plan.json', plan)
            print(plan['counts'], flush=True)
            if plan['counts'] != dict(ready=1, local=1, blocked=1):
                raise ValueError('Check plan before launch')
            draft = plan['groups'][0]['submission']
            route = await call('route_task', **scope, **draft['routing'])
            if (not route['delegate'] or route['model'] != MODEL
                    or route['retry_model'] or draft['model'] != MODEL
                    or draft['routing']['pro_review']
                    or draft['base_ref'] != BASE or draft['files'] != [TARGET]
                    or draft['routing']['batch_size'] != 6
                    or any(line[2:] in draft['goal']
                           for line in LOCAL.strip().splitlines())):
                raise ValueError('Unexpected scope or model')
            if not submit:
                return
            (OUT / 'submitted').touch(exist_ok=False)
            save(job, await call('submit_task', **draft))
        args = {'task_id': read_object(job)['task_id']}
        print(args, flush=True)
        while True:
            state = await call('get_task_status', **args)
            if state['state'] == 'finished':
                break
            if state['state'] not in ('running', 'queued'):
                raise ValueError('Task failed')
            await asyncio.sleep(4)
        result = await call('get_task_result', **args, compact=True)
        save(OUT / 'result.json', result)
        save(OUT / 'review.json', await call('review_task', **args))
        offset, diff = 0, ''
        while offset is not None:
            page = await call('get_task_diff', **args, offset=offset)
            diff += page['diff'] or ''
            offset = page.get('next_offset')
        digest = sha256(diff.encode()).hexdigest()
        if digest != result['report']['patch_sha256']:
            raise ValueError('Patch checksum mismatch')
        (OUT / 'changes.patch').write_bytes(diff.encode())
        print(result['report']['status'], flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--submit', action='store_true')
    asyncio.run(pilot(parser.parse_args().submit))
