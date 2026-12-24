"""Advisory cost forecasts. No model selection, budget reservation or execution."""

from hashlib import sha256
import json
from math import isfinite
from statistics import fmean

from orchestrator import automation, budget_available, check_digest, read_object


def digest(value):
    data = json.dumps(value, sort_keys=True, allow_nan=False).encode()
    return sha256(data).hexdigest()


def directory(config, class_id):
    return config.parent / '.orchestrator' / 'forecasts' / class_id


def context(settings, config, repo, decision, files, checks):
    """Match only equivalent policies, checks, models and task classes."""
    entry = settings['repositories'][repo]
    options = entry['forecast']
    if not all(isinstance(options.get(k), str) and options[k].strip()
               for k in ('model', 'reasoning', 'revision')):
        raise ValueError('Specify chat model, reasoning and revision')
    return digest(dict(
        version=35, config=config.name, repo=repo, path=entry['path'],
        forecast=options, worker=decision['model'],
        retry=decision['retry_model'], attempts=decision['max_attempts'],
        routing=decision['routing'], files=len(set(files)),
        checks=checks, commands=check_digest(entry, checks),
        allowed=entry['worker_files'], rules=automation(settings, entry),
        cloud=[s.get('allow_cloud', True) for s in (settings, entry)],
        models=settings.get('additional_models', []), model=settings.get('model'),
    ))


def mean(values):
    return round(fmean(values), 8)


def estimate(samples):
    """Keep whole-batch costs including failed attempts and fallback."""
    costs = [s['credits'] for s in samples]
    metrics = ('credits', 'main', 'cli', 'responses', 'cached_tokens',
               'new_tokens', 'retries', 'api_rub', 'seconds', 'local_seconds',
               'manual_minutes', 'interventions', 'polls', 'summary_bytes')
    values = {k: mean(s[k] for s in samples) for k in metrics}
    if not all(isfinite(x) and x >= 0 for x in values.values()):
        raise ValueError('Invalid measurements')
    return dict(**values, range=[min(costs), max(costs)],
                api_sources=sorted({s['api_source'] for s in samples}),
                peak_rub=max(s['api_rub'] for s in samples),
                phases={k: mean(s['phases'][k] for s in samples)
                        for k in samples[0]['phases']},
                fallback_rate=mean(s['fallback'] for s in samples),
                retry_rate=mean(s['retries'] > 0 for s in samples))


def diagnosis(direct, experiment):
    d, m, cli = direct['credits'], experiment['main'], experiment['cli']
    target = round(.6 * d - cli, 8)
    return dict(
        saving_pct=round(100 * (1 - experiment['credits'] / d), 6),
        break_even_main=round(d - cli, 8), target_main=target,
        action=('check_review_batch_and_retries' if cli > .6 * d
                else 'reduce_chat_calls_and_reloads' if m > target
                else 'within_target'),
    )


def unavailable(reason, **fields):
    return dict(mode='advisory', auto_select=False, recommendation=None,
                samples=0, reason=reason, **fields)


def predict(profile, available, outcomes):
    rows = profile['rows']
    count = len(rows)
    reasons = []
    accepted = {k: sum(row['accepted'][k] for row in rows)
                for k in ('direct', 'delegate')}
    checks = validation(outcomes)
    result = dict(mode='advisory', auto_select=False, samples=count,
                  class_id=profile['class_id'], source=profile['source'],
                  confirmed=False, accepted=accepted,
                  graphs=count * profile['size'], available_rub=available,
                  validation=checks, recommendation=None)
    if (not rows or any(row['issues'] for row in rows)
            or any(n != result['graphs'] for n in accepted.values())):
        return dict(result, reason='incomplete_comparison')
    for route in ('direct', 'delegate', 'local'):
        if all(r.get(route) for r in rows):
            result[route] = estimate([r[route] for r in rows])
    direct, delegated = result['direct'], result['delegate']
    result['diagnosis'] = diagnosis(direct, delegated)
    if count < 3:
        reasons.append('insufficient_pairs')
    if not profile['comparable']:
        reasons.append('invalid_series')
    if any(row['exceeded'] for row in rows):
        reasons.append('limits_exceeded')
    if checks['regressions']:
        reasons.append('validation_regression')
    if reasons:
        return dict(result, reason=reasons[0])
    result['confirmed'] = (profile['source'] == 'measured'
                           and profile['confirmed'] is True)
    candidates = {'direct': direct['credits']}
    if delegated['peak_rub'] <= available:
        candidates['delegate'] = delegated['credits']
    else:
        result['excluded'] = {'delegate': 'budget'}
    if 'local' in result:
        candidates['local'] = result['local']['credits']
    choice = min(candidates, key=candidates.get)
    result.update(recommendation=choice, reason='lowest_mean_credits',
                  saving_pct=round(100 * (1 - candidates[choice]
                                          / direct['credits']), 6))
    return result


def validation(outcomes):
    errors = [abs(r['error']) for r in outcomes if r['error'] is not None]
    return dict(pairs=len(outcomes), scored=len(errors),
                mae=mean(errors) if errors else None,
                negative=sum(r['negative'] for r in outcomes),
                regressions=sum(r['regression'] for r in outcomes),
                fallback_reasons=sorted({r['fallback_reason'] for r in outcomes
                                         if r['fallback_reason']}))


def preview(settings, config, repo, decision, files, checks):
    if not decision['delegate']:
        return unavailable('policy_blocked')
    if not files or not checks:
        return unavailable('explicit_scope_required')
    if config is None or 'forecast' not in settings['repositories'][repo]:
        return unavailable('no_profile')
    try:
        key = context(settings, config, repo, decision, files, checks)
        folder = directory(config, key)
        if not (folder / 'profile.json').exists():
            return unavailable('no_matching_history', class_id=key)
        profile = read_object(folder / 'profile.json')
        if profile['class_id'] != key:
            raise ValueError('Profile mismatch')
        ledger = config.with_suffix('.budget.json')
        available = budget_available(
            read_object(ledger) if ledger.exists() else {}, settings, repo,
        )
        outcomes = []
        for path in sorted((folder / 'results').glob('*.json')):
            record = read_object(path)
            if record['class_id'] != key:
                raise ValueError('Outcome mismatch')
            outcomes.extend(record['results'])
        result = predict(profile, float(available), outcomes)
        result['forecast_id'] = digest(result)
        return result
    except (OSError, ValueError, TypeError, KeyError, AttributeError,
            ArithmeticError, IndexError):
        return unavailable('invalid_history')
