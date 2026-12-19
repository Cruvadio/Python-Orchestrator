"""Compare separate and shared independent audits on identical candidates."""

import argparse
import asyncio
from hashlib import sha256
from pathlib import Path

from fastmcp import Client

from benchmarks import stage105 as previous
from benchmarks.run import save
from benchmarks.stage61 import BASE, CODEX, CONFIG, ROOT
from benchmarks.stage78 import flash_batch
from benchmarks.summarize import codex_credits
from orchestrator import read_object
from orchestrator_mcp import create_server


OUT = ROOT / 'benchmark-getbi-excel-stage115'


async def clarify(i):
    root = OUT / str(i) / 'delegated'
    result = read_object(root / 'execute.json')
    candidate = result['candidate']
    if candidate['status'] != 'failed':
        raise ValueError('Expected failed checks')
    server = create_server(CONFIG, CONFIG.parent / '.orchestrator/mcp-jobs',
                           review_root=OUT / 'sessions')
    async with Client(server) as client:
        response = await client.call_tool('verify_test_review', dict(
            task_id=result['task_id'], patch_sha256=result['patch_sha256'],
            expected_tests=candidate['tests'], authorized=True,
            failed_digest=candidate['digest'],
            feedback="Previously verified API: plan['labels'] contains "
            "normalized labels. Do not guess other keys or use introspection.",
        ))
    save(root / 'before-feedback.json', result)
    result['candidate'] = response.data
    save(root / 'execute.json', result)
    print(response.data['status'], response.data['audit'])


async def audits(grouped):
    server = create_server(CONFIG, CONFIG.parent / '.orchestrator/mcp-jobs',
                           review_root=OUT / 'sessions')
    candidates = {}
    async with Client(server) as client:
        for i, cases in enumerate(previous.PACKETS, 1):
            root = OUT / str(i) / 'delegated'
            result = read_object(root / 'execute.json')
            task = result['task_id']
            names = [c['test'] for c in cases]
            verified = result.get('candidate')
            if not verified:
                verified = (await client.call_tool('verify_test_review', dict(
                    task_id=task, patch_sha256=result['patch_sha256'],
                    expected_tests=names, authorized=True, review_retries=2,
                ))).data
                result['candidate'] = verified
                save(root / 'execute.json', result)
            if (verified['tests'] != names or verified['audit'] != 'batch'
                    or verified['status'] != 'passed'):
                raise ValueError(f'Inspect packet {i} before auditing')
            candidates[task] = verified['digest']
            if not grouped:
                review = await client.call_tool('audit_test_batch', dict(
                    candidates={task: verified['digest']}, authorized=True,
                ))
                save(root / 'audit.json', review.data)
                print(i, review.data['accepted'], flush=True)
        if grouped:
            review = await client.call_tool('audit_test_batch', dict(
                candidates=candidates, authorized=True,
            ))
            save(OUT / 'audit.json', review.data)
            print(review.data['accepted'])


def audit_cost(record):
    data = Path(record['patch']).read_bytes()
    if sha256(data).hexdigest() != record['digest']:
        raise ValueError('Audited patch changed')
    return codex_credits(record['usage'])


def compare():
    _, docker = previous.environment()
    batch = read_object(OUT / 'audit.json')
    shared = audit_cost(batch)
    control = work = single = rub = 0
    counts = dict(control=0, separate=0, grouped=len(batch['accepted']))
    rows = []
    candidates = {}
    for i, cases in enumerate(previous.PACKETS, 1):
        root = OUT / str(i)
        run = read_object(root / 'codex/measurement.json')
        audit = read_object(root / 'codex/audit.json')
        result = read_object(root / 'delegated/execute.json')
        candidate = result['candidate']
        separate = read_object(root / 'delegated/audit.json')
        state = read_object(root / 'delegated/run.json')
        report = read_object(Path(state['report_path']))
        task = report['id']
        candidates[task] = candidate['digest']
        patch = (root / 'codex/changes.patch').read_bytes()
        if (result.get('cost_incomplete', True)
                or report['base_commit'] != BASE
                or report['isolation_image'] != docker.image
                or run['image'] != docker.image
                or sha256(patch).hexdigest() != audit['digest']
                or separate['candidates'] != {task: candidate['digest']}
                or separate['digest'] != candidate['digest']
                or candidate['source_digest'] != result['patch_sha256']
                or candidate['tests'] != [c['test'] for c in cases]):
            raise ValueError('Comparison inputs changed')
        control += run['credits'] + audit['credits']
        counts['control'] += audit['accepted']
        counts['separate'] += len(separate['accepted'])
        rub += result['cost_rub']
        single += audit_cost(separate)
        work += sum(codex_credits(t['usage']) for t in candidate['turns'])
        rows.append(dict(packet=i, control=control, reviewer=work,
                         turns=len(candidate['turns']),
                         clarified='previous_digest' in candidate,
                         separate_audit=single, flash_rub=rub))
    if batch['candidates'] != candidates or len(candidates) != len(rows):
        raise ValueError('Different candidates in grouped review')
    (OUT / 'changes.patch').write_bytes(Path(batch['patch']).read_bytes())
    totals = dict(control=control, separate=work + single,
                  grouped=work + shared)
    savings = {k: 100 * (1 - cost * counts['control'] / (control * counts[k]))
               if counts[k] and counts['control'] else None
               for k, cost in totals.items()}
    result = dict(base=BASE, image=docker.image, model=CODEX, totals=totals,
                  credits_saved_by_batching=single - shared,
                  grouped_audit=shared, accepted=counts, flash_rub=rub,
                  savings_percent=savings, cumulative=rows)
    save(OUT / 'summary.json', result)
    print(result)


async def main(arm):
    previous.OUT = OUT
    if arm in ('prepare', 'codex', 'control_audit'):
        await previous.run(arm)
        return
    if arm in ('separate', 'grouped'):
        return await audits(arm == 'grouped')
    if arm.startswith('clarify-'):
        return await clarify(int(arm.split('-')[1]))
    if arm == 'compare':
        return compare()
    if arm == 'flash':
        for i, cases in enumerate(previous.PACKETS, 1):
            root = OUT / str(i)
            print('Starting packet', i, flush=True)
            result, *_ = await flash_batch(root, cases,
                                           review_root=OUT / 'sessions')
            print(result.get('candidate', {}).get('status'),
                  result.get('reason'), flush=True)
        return
    raise ValueError('Unknown arm')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('arm')
    asyncio.run(main(parser.parse_args().arm))
