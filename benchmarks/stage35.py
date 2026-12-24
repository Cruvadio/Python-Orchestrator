"""Build, freeze and evaluate advisory forecasts from stage 34 receipts."""

import argparse
import json
from pathlib import Path
import re

from benchmarks import stage34
from benchmarks.stage28 import tokens
from orchestrator import check_digest, read_object
from orchestrator_forecast import digest, directory, validation
from orchestrator_router import cli_route
from orchestrator_usage import totals


PHASES = {
    'startup': ('plan', 'submit', 'prepare', 'save'),
    'review': ('review', 'verify'),
    'repair': ('repair', 'retry'),
    'fallback': ('fallback',),
    'reload': ('reload', 'reread', 'resume'),
    'support': ('work', 'final', 'wait', 'poll'),
}


def save(path, data):
    text = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as stream:
        stream.write(text + '\n')


def measure(side, initial_tasks=0):
    phases = dict.fromkeys(PHASES, 0)
    responses = []
    for turn in side['turns']:
        if turn['kind'] == 'review':
            continue  # automatic system check
        phase = next((name for name, labels in PHASES.items()
                      if turn['phase'] in labels), None)
        if not phase:
            raise ValueError('Unclassified accounting phase')
        phases[phase] += turn['usage']['credits']
        responses.extend(r['usage'] for r in turn['responses'])
    usage = totals(responses)
    if usage['credits'] != side['credits']:
        raise ValueError('Unreconciled CLI or chat usage')
    attempts = side.get('worker_attempts', [])
    retries = len(attempts) - initial_tasks
    if retries < 0:
        raise ValueError('Missing worker attempts')
    fallback = next((t for t in side['turns'] if t['phase'] == 'fallback'), None)
    reason = (fallback or {}).get('fallback_reason')
    if reason not in ('worker_failed', 'review_rejected', 'timeout',
                      'budget', 'manual_intervention'):
        reason = 'returned_to_codex' if fallback else None
    return dict(
        credits=side['credits'], main=side['main']['credits'],
        cli=side['cli_credits'], responses=len(responses),
        cached_tokens=usage['cached_input_tokens'],
        new_tokens=usage['new_input_tokens'], retries=retries,
        phases={k: round(v, 8) for k, v in phases.items()},
        fallback=bool(fallback), fallback_reason=reason,
        **{k: side[k] for k in (*stage34.LIMITS, 'polls', 'summary_bytes',
                               'api_source')},
    )


def local_sample(path, row, operation, limits):
    """Optional operator-attested model-free replay with the identical diff."""
    if not operation or not path.exists():
        return None
    data = read_object(path)
    patches = {k: v['patch_sha256']
               for k, v in row['direct']['results'].items()}
    if (data['operation'] != operation or data['patches'] != patches
            or data['independent_tests'] is not True
            or data['no_regressions'] is not True
            or data['complete_history'] is not True):
        return None
    for field in ('seconds', 'manual_minutes', 'interventions'):
        if not stage34.amount(data[field]) or data[field] > limits[field]:
            return None
    # Count the managing chat, even if the operation itself needs no model.
    responses = data['responses']
    if (not isinstance(responses, dict) or not responses
            or not all(isinstance(k, str) and k.strip() for k in responses)):
        return None
    usage = totals(tokens(v) for v in responses.values())
    if not usage['credits']:
        return None
    phases = dict.fromkeys(PHASES, 0)
    phases['support'] = usage['credits']
    return dict(credits=usage['credits'], main=usage['credits'], cli=0,
                responses=len(responses), cached_tokens=usage['cached_input_tokens'],
                new_tokens=usage['new_input_tokens'], retries=0, phases=phases,
                fallback=False, seconds=data['seconds'], local_seconds=0,
                manual_minutes=data['manual_minutes'], polls=0, summary_bytes=0,
                interventions=data['interventions'], api_rub=0, api_source='none')


def check_scope(folder, row, task, decision, entry):
    checks = task['checks']
    config = read_object(folder / 'config.json')
    original = config['repositories'][task['repo']]
    expected_checks = check_digest(entry, checks)
    if check_digest(original, checks) != expected_checks:
        raise ValueError('Check policy changed')
    routing = decision['routing']
    initial_tasks = 0
    for result in row['experiment']['results'].values():
        key = result['graph_id']
        if not stage34.ID.fullmatch(key):
            raise ValueError('Invalid graph ID')
        graph = read_object(folder / 'jobs-graphs' / key / 'graph.json')
        options = graph['options']
        groups = graph['groups']
        initial_tasks += len(groups)
        if (graph['repo'] != task['repo'] or options['checks'] != checks
                or options['digest'] != expected_checks
                or options['model'] != decision['model']
                or options['risk'] != routing['risk']
                or options['flash_only'] != routing['flash_only']
                or routing['pro_review']
                or bool(options['allow_pro_on_repeat']) != bool(decision['retry_model'])
                or len({f for g in groups for f in g['files']}) != len(set(task['files']))
                or any(g['task_type'] != routing['task_type'] for g in groups)):
            raise ValueError('Different graph class, checks, risk or worker')
    return initial_tasks


def observations(root, task, decision, entry):
    """Recompute every pair from its ledger. Never trust a saved verdict."""
    report = stage34.evaluate(root)
    plan = report['plan']
    options = entry['forecast']
    if any(plan[k] != options[k] for k in ('model', 'reasoning')):
        raise ValueError('Chat model or effort changed')
    size = decision['routing']['batch_size']
    rows = []
    identities = set()
    for pair in report['pairs']:
        if pair['count'] != size:
            continue
        folder = root / pair['id']
        initial_tasks = check_scope(folder, pair, task, decision, entry)
        for route in stage34.ROUTES:
            for t in pair[route]['turns']:
                identities.add(digest(t['thread_id']))
        row = dict(id=pair['id'], issues=pair['issues'],
                   exceeded=pair['exceeded'], saving_pct=pair['saving_pct'],
                   accepted=dict(direct=len(pair['direct']['passed']),
                                 delegate=len(pair['experiment']['passed'])))
        if not row['issues']:
            row.update(
                direct=measure(pair['direct']),
                delegate=measure(pair['experiment'], initial_tasks),
                local=local_sample(folder / 'local.json', pair,
                                   options.get('local_operation'), plan['limits']),
            )
        rows.append(row)
    if not rows:
        raise ValueError('No pairs for this batch size')
    verdict = report['decision']
    comparable = verdict['pilot_passed'] and not set(verdict['reasons']) & {
        'incomplete_series', 'order_not_alternating', 'limits_exceeded',
    }
    return dict(class_id=decision['forecast']['class_id'], size=size,
                source='simulation' if verdict['status'] == 'simulation' else 'measured',
                confirmed=verdict['confirmed'] and size == 10,
                comparable=comparable, tasks=plan['tasks_sha256'],
                policy=digest({k: plan[k] for k in (
                    'tests_sha256', 'permissions_sha256', 'tools_sha256',
                    'config_sha256', 'output_format', 'limits')}),
                threads=sorted(identities), rows=rows)


def score(forecast, row):
    choice = forecast['recommendation']
    issues = row['issues'] + row['exceeded']
    actual = row.get(choice)
    if not actual:
        issues = [*issues, 'missing_actual']
    errors = {k: round(row[k]['credits'] - forecast[k]['credits'], 8)
              for k in ('direct', 'delegate', 'local')
              if k in forecast and row.get(k)}
    saving = None
    fallback = None
    if actual:
        saving = round(100 * (1 - actual['credits'] / row['direct']['credits']), 6)
        if actual['api_rub'] > forecast['available_rub']:
            issues = [*issues, 'budget']
        if actual['fallback']:
            fallback = actual.get('fallback_reason') or 'returned_to_codex'
    if issues:
        fallback = issues[0]
    elif not fallback and choice != 'direct' and saving <= 0:
        fallback = 'no_saving'
    return dict(pair=row['id'], choice=choice, actual=row,
                predicted=forecast[choice]['credits'], errors=errors,
                error=errors.get(choice), saving_pct=saving,
                negative=saving is not None and saving < 0,
                regression=bool(fallback), fallback_reason=fallback)


def run(config, task, *, train=None, check=None, forecast_id=None):
    config = config.resolve()
    settings = read_object(config)
    decision = cli_route(settings, config, task)
    preview = decision['forecast']
    if not preview.get('class_id'):
        raise ValueError(preview['reason'])
    folder = directory(config, preview['class_id'])
    entry = settings['repositories'][task['repo']]
    if train:
        profile = observations(train, task, decision, entry)
        save(folder / 'profile.json', profile)
        preview = cli_route(settings, config, task)['forecast']
    if check is None:
        if preview.get('forecast_id'):
            path = folder / 'predictions' / (preview['forecast_id'] + '.json')
            if not path.exists():
                save(path, preview)
        return preview
    if not re.fullmatch('[a-f0-9]{64}', forecast_id or ''):
        raise ValueError('Specify the frozen forecast ID')
    forecast = read_object(folder / 'predictions' / (forecast_id + '.json'))
    if (forecast.pop('forecast_id') != forecast_id or digest(forecast) != forecast_id
            or forecast['class_id'] != preview['class_id']
            or not forecast['recommendation']):
        raise ValueError('Invalid forecast')
    profile = read_object(folder / 'profile.json')
    actual = observations(check, task, decision, entry)
    if any(profile[k] != actual[k] for k in ('source', 'policy', 'class_id')):
        raise ValueError('Different source or measurement policy')
    prior = [profile] + [read_object(p) for p in (folder / 'results').glob('*.json')]
    if any(r['tasks'] == actual['tasks']
           or set(r['threads']).intersection(actual['threads']) for r in prior):
        raise ValueError('Reused tasks or sessions')
    results = [score(forecast, row) for row in actual['rows']]
    if not actual['comparable']:
        for row in results:
            row.update(regression=True, fallback_reason=row['fallback_reason']
                       or 'invalid_series')
    record = dict(class_id=actual['class_id'], forecast_id=forecast_id,
                  tasks=actual['tasks'], threads=actual['threads'],
                  results=results, summary=validation(results))
    save(folder / 'results' / (actual['tasks'] + '.json'), record)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--task', required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--train', type=Path)
    mode.add_argument('--check', type=Path)
    parser.add_argument('--forecast-id')
    args = parser.parse_args()
    result = run(args.config, read_object(args.task), train=args.train,
                 check=args.check, forecast_id=args.forecast_id)
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))


if __name__ == '__main__':
    main()
