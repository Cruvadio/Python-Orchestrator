"""Shared, deterministic executor selection for CLI and MCP (including GUI)."""

from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import re
from types import SimpleNamespace

from orchestrator import (
    automation, budget_available, configured_models, configured_repositories,
    read_object, safe_worker_path,
)
from orchestrator_batch import estimate
from orchestrator_forecast import preview


def ollama_available(model, *, require_tools=True):
    """Probe only local weights. Workers require tools. Never pull a model."""
    name = model.removeprefix('ollama/')
    if not re.fullmatch(r'[A-Za-z0-9._/-]+:[A-Za-z0-9._-]+', name):
        return False
    if 'cloud' in name.lower():
        return False
    connection = HTTPConnection('127.0.0.1', 11434, timeout=2)
    try:
        connection.request('GET', '/api/tags')
        reply = connection.getresponse()
        if reply.status != 200:
            return False
        tags = json.loads(reply.read(1048576))['models']
        if not any(t.get('name') == name and not t.get('remote_host')
                   and not t.get('remote_model')
                   for t in tags):
            return False
        connection.request('POST', '/api/show', json.dumps({'model': name}),
                           {'Content-Type': 'application/json'})
        reply = connection.getresponse()
        data = json.loads(reply.read(1048576))
        return (reply.status == 200 and not data.get('remote_host')
                and not data.get('remote_model')
                and (not require_tools or 'tools' in data.get('capabilities', [])))
    except (ValueError, KeyError, TypeError, AttributeError,
            OSError, HTTPException):
        return False
    finally:
        connection.close()


def cloud_allowed(settings, entry):
    return all(c.get('allow_cloud', True) is True for c in (settings, entry))


def history(settings, path, repo, kind):
    """Last 20 checked attempts per model, including failures before retry."""
    if not path:
        return {}
    root = path.parent / Path(settings.get('runs_dir',
                                           '.orchestrator/runs')).expanduser()
    records = []
    for file in root.glob('orchestrator-*/report.json'):
        try:
            row = read_object(file)
            if (row['repo'] == repo
                    and row['route']['routing']['task_type'] == kind
                    and row['status'] != 'cancelled'):
                records.append((file.stat().st_mtime_ns, row))
        except (OSError, ValueError, TypeError, KeyError):
            continue
    results = {}
    for _, row in sorted(records, key=lambda pair: pair[0], reverse=True):
        for attempt in reversed(row.get('attempts') or []):
            if not isinstance(attempt, dict):
                continue
            model = attempt.get('model')
            if not isinstance(model, str):
                continue
            stats = results.setdefault(model, dict(samples=0, passed=0))
            if stats['samples'] >= 20:
                continue
            stats['samples'] += 1
            checks = attempt.get('checks')
            if (row['status'] not in ('no_changes', 'boundary_failed',
                                      'orchestrator_error')
                    and attempt.get('worker') == 'passed' and checks
                    and all(isinstance(c, dict) and c.get('status') == 'passed'
                            for c in checks)):
                stats['passed'] += 1
    return results


def reliable(stats):
    return stats['samples'] < 5 or stats['passed'] * 5 >= stats['samples'] * 3


def preview_route(settings, repo, assessment, files, checks, files_count=None,
                  config_path=None):
    decision = assess_route(settings, repo, assessment, files, checks,
                            files_count, config_path)
    forecast = preview(settings, config_path, repo, decision, files, checks)
    return dict(decision, forecast=forecast)


def cli_route(settings, path, task):
    fields = task.get('routing')
    if not isinstance(fields, dict):
        raise ValueError('Provide routing assessment')
    values = dict(batch_size=1, flash_only=False, pro_review=False,
                  local_only=False)
    required = {'task_type', 'risk', 'complexity', 'has_tests',
                'requires_investigation'}
    if (not required <= fields.keys()
            or fields.keys() - values.keys() - required):
        raise ValueError('Invalid routing assessment')
    values.update(fields)
    if (values['risk'] not in ('low', 'medium', 'high')
            or values['complexity'] not in ('small', 'medium', 'large', 'auto')
            or not isinstance(values['task_type'], str)
            or type(values['batch_size']) is not int
            or not 1 <= values['batch_size'] <= 10
            or any(type(values[k]) is not bool for k in (
                'has_tests', 'requires_investigation', 'flash_only',
                'pro_review', 'local_only'))):
        raise ValueError('Invalid routing assessment')
    assessment = SimpleNamespace(**values, model_dump=lambda: values)
    if not isinstance(task.get('repo'), str):
        raise ValueError('Provide a repository alias')
    for key in ('files', 'checks'):
        if (not isinstance(task.get(key), list) or not task[key]
                or not all(isinstance(item, str) for item in task[key])):
            raise ValueError(f'Provide explicit {key}')
    return preview_route(settings, task['repo'], assessment, task['files'],
                         task['checks'], config_path=path)


SIMPLE_TASKS = {'unit_test', 'crud', 'null_handling', 'sql', 'small_fix'}
MEDIUM_TASKS = {'refactor', 'traceback_fix', 'integration'}
SENSITIVE_PATH = re.compile(
    r'(^|[/_.-])(auth|authorization|permissions?|secrets?|credentials?|'
    r'passwords?|tokens?|id_rsa|id_ed25519|prod|production)([/_.-]|$)'
    r'|\.(pem|key|p12|pfx|kdbx)$', re.I,
)


def tier_model(settings, tier):
    for model in configured_models(settings):
        if re.fullmatch(
            rf'proxyapi/deepseek/deepseek-(?:v[0-9.]+-)?{tier}(?:-\d+)?',
            model, re.I,
        ):
            return model
    return None


def assess_route(settings, repo, assessment, files, checks, files_count=None,
                 config_path=None):
    def local(reason):
        return {'delegate': False, 'model': None, 'reason': reason,
                'max_attempts': 0}

    entry = configured_repositories(settings).get(repo)
    if not entry:
        return local('Репозиторий не зарегистрирован.')
    rules = automation(settings, entry)
    if not automation(settings)['enabled'] or not rules['enabled']:
        return local('Автоматическое делегирование выключено.')
    if (entry.get('isolation') or {}).get('backend') != 'docker':
        return local('Для автоматического делегирования нужен Docker.')
    if assessment.requires_investigation:
        return local('Сначала нужно исследовать причину проблемы.')
    if assessment.risk == 'high' or assessment.complexity == 'large':
        return local('Высокий риск или сложность требуют участия Codex.')
    kind = assessment.task_type
    if kind not in SIMPLE_TASKS | MEDIUM_TASKS:
        return local('Этот тип задачи остаётся у Codex.')
    available = entry.get('container_checks', {})
    selected = list(available) if checks is None else checks
    if not assessment.has_tests or not selected or any(
        not available.get(name) for name in selected
    ):
        return local('Нет подходящих зарегистрированных проверок.')
    allowed = entry.get('worker_files') or []
    scope = allowed if files is None else files
    if not scope or set(scope) - set(allowed):
        return local('Нужны явно разрешённые файлы репозитория.')
    if any(not safe_worker_path(f) or SENSITIVE_PATH.search(f) for f in scope):
        return local('Выбран чувствительный или недопустимый путь.')
    count = len(set(scope))
    if files_count is not None:
        if files_count < 1 or files_count > count:
            return local('Количество файлов выходит за разрешённые границы.')
        if files is not None and files_count != count:
            return local('Количество файлов расходится со списком.')
        count = files_count
    if count > rules['medium_files']:
        return local('Превышено ограничение на число файлов.')
    medium = (
        kind in MEDIUM_TASKS or assessment.complexity == 'medium'
        or assessment.risk == 'medium' or count > rules['simple_files']
    )
    tier = rules['medium' if medium else 'simple']
    if tier == 'codex':
        return local('По настройкам задачу выполняет Codex.')
    only = assessment.local_only or not cloud_allowed(settings, entry)
    routing = assessment.model_dump()
    if not routing.get('local_only'):
        routing.pop('local_only', None)
    if only and (assessment.flash_only or assessment.pro_review):
        return local('Облако запрещено для этого запуска.')
    adaptive = tier == 'auto'
    stats = (history(settings, config_path, repo, kind)
             if adaptive or only else {})
    if (only or adaptive) and not medium and not (
            assessment.flash_only or assessment.pro_review):
        candidates = [m for m in configured_models(settings)
                      if m.startswith('ollama/')]
        def score(m):
            record = stats.get(m, {})
            return ((record.get('passed', 0) + 1)
                    / (record.get('samples', 0) + 2))
        for candidate in sorted(candidates, key=score, reverse=True):
            record = stats.get(candidate, dict(samples=0, passed=0))
            if reliable(record) and ollama_available(candidate):
                return dict(delegate=True, model=candidate, retry_model=None,
                            max_attempts=rules['attempts'],
                            reason=f'Ollama · {kind} · локально',
                            estimate=dict(worker_rub=0, history=stats),
                            routing=routing)
    if only:
        return local('Нет подходящей локальной модели с инструментами.')
    if adaptive:
        tier = 'pro' if medium else 'flash'
    model = tier_model(settings, tier)
    if model in stats and not reliable(stats[model]):
        return local('Менее 60% успешных попыток. Требуется Codex.')
    if not model:
        return local(f'Модель {tier.title()} отсутствует в настройках.')
    if assessment.flash_only and (tier != 'flash' or assessment.pro_review):
        return local('Разрешена только Flash.')
    if assessment.pro_review and not tier_model(settings, 'pro'):
        return local('Для предварительного ревью не настроена Pro.')
    cost = {}
    if config_path:
        ledger = config_path.with_suffix('.budget.json')
        records = read_object(ledger) if ledger.exists() else {}
        available_rub = budget_available(records, settings, repo)
        if not available_rub:
            return local('Бюджет исчерпан или зарезервирован.')
        root = settings.get('runs_dir', '.orchestrator/runs')
        runs = config_path.parent / Path(root).expanduser()
        cost = estimate(runs, repo, model, kind, config_path,
                        assessment.batch_size)
        if adaptive:
            cost['history'] = stats
        saving = cost['codex_savings_percent']
        if cost['pairs'] >= 5 and saving is not None and saving <= 0:
            return dict(local('На сопоставимых задачах нет экономии Codex.'),
                        estimate=cost)
        projected = cost['worker_rub'] or 0
        if assessment.pro_review:
            projected += cost['pro_rub'] or 0
        if projected > available_rub:
            return dict(local('Прогноз расходов превышает доступный бюджет.'),
                        estimate=cost)
    retry = None
    if (rules['escalate'] and tier == 'flash' and rules['attempts'] > 1
            and not assessment.flash_only):
        retry = tier_model(settings, 'pro')
        if retry in stats and not reliable(stats[retry]):
            retry = None
    return {
        'delegate': True, 'model': model, 'max_attempts': rules['attempts'],
        'retry_model': retry, 'estimate': cost,
        'reason': (
            f'{tier.title()} · {kind}, файлов {count}, '
            f'сложность {assessment.complexity}, '
            f'риск {assessment.risk}, проверок {len(selected)}'
        ),
        'routing': routing,
    }
