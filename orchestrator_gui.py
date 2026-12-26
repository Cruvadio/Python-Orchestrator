import argparse
import asyncio
import json
import os
import subprocess
import sys
import tkinter as tk
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from tkinter import filedialog, font, messagebox, ttk

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from orchestrator import (
    PROVIDERS,
    automation,
    budget_available,
    check_field,
    config_path,
    configured_models,
    configured_repositories,
    proxyapi_keyring,
    read_object,
    register_repository,
    remove_repository,
    repository_files,
    run_environment,
    save_automation,
    save_models,
    save_worker_files,
    strings,
)
from orchestrator_ui import BOLD, Workspace, check_list
from orchestrator_usage_gui import UsagePanel


def parse_checks(text):
    checks = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        name, separator, command = line.partition('=')
        name = name.strip()
        if not separator or not name:
            raise ValueError('Укажи название проверки и команду через =.')
        if name in checks:
            raise ValueError(f'Проверка «{name}» указана дважды.')
        try:
            checks[name] = strings(json.loads(command), name)
        except ValueError as error:
            raise ValueError(
                f'Команда «{name}» должна быть JSON-массивом строк.',
            ) from error
    if not checks:
        raise ValueError('Добавь хотя бы одну проверку.')
    return checks


@asynccontextmanager
async def connect_mcp(config_path):
    executable = Path(sys.executable)
    if executable.name.lower() == 'pythonw.exe':
        executable = executable.with_name('python.exe')
    names = read_object(config_path).get('provider_env_vars',
                                        ['DEEPSEEK_API_KEY'])
    env = run_environment()
    env.update({name: os.environ[name] for name in names
                if name.endswith('_API_KEY') and name in os.environ})
    params = StdioServerParameters(
        command=str(executable),
        args=['-m', 'orchestrator_mcp', '--config', str(config_path),
              '--allow-file-selection'],
        env=env,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            async def call(tool, **arguments):
                result = await session.call_tool(tool, arguments)
                if result.isError:
                    detail = next(
                        (part.text for part in result.content
                         if part.type == 'text'),
                        'Инструмент MCP вернул ошибку.',
                    )
                    raise ValueError(detail)
                return result.structuredContent

            yield call


async def task_details(call, task_id):
    result = await call('get_task_result', task_id=task_id)
    if 'report' not in result:
        return result, ''
    offset = 0
    pages = []
    while offset is not None:
        patch = await call('get_task_diff', task_id=task_id, offset=offset)
        pages.append(patch.get('diff') or '')
        offset = patch.get('next_offset')
    return result, ''.join(pages)


async def run_submission(config_path, task, events, stop):
    async with connect_mcp(config_path) as call:
        if task.get('routing'):
            decision = await call(
                'route_task', repo=task['repo'], files=task['files'],
                checks=task['checks'], **task['routing'],
            )
            if not decision['delegate']:
                raise ValueError(decision['reason'])
            task.update(model=decision['model'], routing=decision['routing'])
            events.put(('route', decision))
        if stop.is_set():
            events.put(('stopped_before_submit', None))
            return
        submitted = await call('submit_task', source='gui', **task)
        task_id = submitted['task_id']
        events.put(('job', task_id))
        previous = None
        requested = False
        while True:
            if stop.is_set() and not requested:
                await call('cancel_task', task_id=task_id)
                requested = True
            status = await call('get_task_status', task_id=task_id)
            if status['state'] not in ('queued', 'running'):
                break
            if status != previous:
                events.put(('progress', status))
                previous = status
            await asyncio.sleep(0.35)
        events.put(('result', await task_details(call, task_id)))


REVIEW_LABELS = {
    'accepted': 'Принято', 'rework': 'На доработку', 'pending': 'Ждёт решения',
}


def report_text(result):
    if 'report' not in result:
        state = status_text(result)
        reason = result.get('error')
        return f'{state}\n{reason}' if reason else state
    report = result['report']
    elapsed = report['elapsed_seconds']
    parts = [f'{report["status"]}  ·  {elapsed:g} с',
             f'Модель  {report["model"]}', f'Отчёт  {result["report_path"]}']
    if report.get('worker_files'):
        parts.append('Файлы модели  ' + ', '.join(report['worker_files']))
    if report.get('route'):
        parts.append('Выбор модели  ' + report['route']['reason'])
    if report['status'] == 'ready_for_review':
        label = REVIEW_LABELS.get(report.get('review'), 'Ждёт решения')
        parts.append('Решение по патчу  ' + label)
        if report.get('review_reason'):
            parts.append('Замечания  ' + report['review_reason'])
    if report.get('applied'):
        parts.append('Патч применён в локальном репозитории')
    if report.get('pro_review'):
        advice = report['pro_review']
        label = 'Нет замечаний' if advice.get('accepted') else 'Есть замечания'
        if advice['status'] != 'complete':
            label = 'Нет заключения'
        parts.append('Предварительное ревью Pro  ' + label)
        if advice.get('findings'):
            parts.append(advice['findings'])
        if advice.get('cost_rub') is not None:
            parts.append(f"В том числе Pro  {advice['cost_rub']:.4f} ₽")
    if report.get('cleaned'):
        parts.append('Временная рабочая копия удалена')
    if 'cost_rub' in report:
        parts.append(f"ProxyAPI  {report['cost_rub']:.4f} ₽")
        if report.get('cost_incomplete'):
            parts.append('Стоимость неполная. Учтены известные списания.')
    if report.get('isolation') == 'docker':
        parts.append('Среда исполнения  Docker')
    if report.get('stages'):
        labels = stage_labels(report['model'])
        stages = ' → '.join(labels[stage] for stage in report['stages']
                           if stage in labels)
        parts.append('Этапы  ' + stages)
    if report['patch']:
        parts.append(f'Патч  {report["patch"]}')
    for problem in ('error', 'diff_error'):
        if report.get(problem):
            parts.append(report[problem])
    sections = []
    baseline = report.get('baseline')
    if baseline:
        sections.append((f'Базовый прогон  ·  {baseline["status"]}',
                         baseline['checks']))
    for number, attempt in enumerate(report['attempts'], start=1):
        model = attempt.get('model', report['model'])
        heading = f'Попытка {number}  ·  {model}  ·  {attempt["worker"]}'
        sections.append((heading, attempt['checks']))
    quality = report.get('quality')
    if quality:
        parts.append(f"\nЛокальное ревью  ·  {quality['level']}")
        for issue in quality.get('issues', []):
            parts.append(f"{issue['file']}  ·  {issue['rule']}")
        for stage in ('probes', 'recheck'):
            for case in quality.get(stage, []):
                parts.append(f"{case['function']}  ·  {case['status']}  "
                             f"{case.get('error', '')}")
        if quality.get('repair'):
            state = ('принято' if quality['repair']['accepted']
                     else 'отклонено')
            parts.append(f'Локальное исправление  ·  {state}')
        if quality.get('checks'):
            sections.append(('После исправления', quality['checks']))
    for heading, checks in sections:
        parts.append(f'\n{heading}')
        for check in checks:
            parts.append(f'{check["name"]}  ·  {check["status"]}')
            parts.append(check.get('output_tail', '').strip())
    return '\n'.join(parts)


def status_text(item):
    status = item.get('outcome') or item.get('state')
    if item.get('state') == 'running' and item.get('phase'):
        return stage_labels().get(item['phase'], 'В работе')
    return {
        'queued': 'В очереди', 'running': 'В работе',
        'ready_for_review': 'Готово к ревью',
        'checks_failed': 'Тесты упали', 'check_error': 'Ошибка проверки',
        'failed': 'Ошибка запуска', 'no_changes': 'Без изменений',
        'cancelled': 'Отменено',
        'baseline_failed': 'Исходные тесты упали',
        'baseline_error': 'Ошибка базового прогона',
    }.get(status, status or '')


def stage_labels(model=''):
    worker = 'Flash' if 'flash' in model.lower() else 'Модель'
    if model.startswith('ollama/'):
        worker = 'Ollama'
    return {
        'preparing': 'Подготовка', 'baseline': 'Базовые тесты',
        'worker': worker, 'checks': 'Итоговые проверки',
        'retry': 'Повторная попытка', 'retry_checks': 'Повторные проверки',
        'quality': 'Локальное ревью', 'saving': 'Сохранение',
    }


def scroll_text(parent, **options):
    frame = ttk.Frame(parent)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    field = tk.Text(frame, **options)
    field.grid(row=0, column=0, sticky='nsew')
    scroll = ttk.Scrollbar(frame, orient='vertical', command=field.yview)
    scroll.grid(row=0, column=1, sticky='ns')

    def update_scroll(first, last):
        scroll.set(first, last)
        if float(first) <= 0 and float(last) >= 1:
            scroll.grid_remove()
        else:
            scroll.grid()

    field.configure(yscrollcommand=update_scroll)
    if options.get('wrap') == 'none':
        horizontal = ttk.Scrollbar(frame, orient='horizontal',
                                   command=field.xview)
        horizontal.grid(row=1, column=0, sticky='ew')
        field.configure(xscrollcommand=horizontal.set)
    return frame, field


class FileSelectionDialog:
    def __init__(self, parent, base, available, selected, apply_selection):
        self.available = available
        self.selected = {file: None for file in selected if file in available}
        self.apply_selection = apply_selection
        dialog = self.dialog = tk.Toplevel(parent)
        dialog.title('Файлы для модели')
        dialog.transient(parent)
        dialog.minsize(720, 390)
        dialog.grab_set()
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(0, weight=1)
        body = ttk.Frame(dialog, padding=14)
        body.grid(sticky='nsew')
        body.columnconfigure((0, 2), weight=1)
        body.rowconfigure(3, weight=1)
        ttk.Label(body, text=f'Git-коммит  {base[:12]}').grid(
            row=0, column=0, columnspan=3, sticky='w', pady=(0, 6),
        )
        self.query = tk.StringVar()
        search = ttk.Entry(body, textvariable=self.query)
        search.grid(row=1, column=0, sticky='ew', pady=(0, 6))
        ttk.Label(body, text='Фильтр по пути').grid(row=1, column=1, padx=8)
        for column, title, name in (
            (0, 'Файлы в коммите', 'source'),
            (2, 'Выбрано для модели', 'chosen'),
        ):
            ttk.Label(body, text=title).grid(row=2, column=column, sticky='w')
            panel = ttk.Frame(body)
            panel.grid(row=3, column=column, sticky='nsew')
            panel.columnconfigure(0, weight=1)
            panel.rowconfigure(0, weight=1)
            field = tk.Listbox(panel, selectmode='extended',
                               exportselection=False, height=11)
            field.grid(row=0, column=0, sticky='nsew')
            scroll = ttk.Scrollbar(panel, orient='vertical',
                                   command=field.yview)
            scroll.grid(row=0, column=1, sticky='ns')
            field.configure(yscrollcommand=scroll.set)
            setattr(self, name, field)
        moves = ttk.Frame(body)
        moves.grid(row=3, column=1, padx=8)
        ttk.Button(moves, text='Добавить →', command=self.add).pack(pady=3)
        ttk.Button(moves, text='← Убрать', command=self.remove).pack(pady=3)
        buttons = ttk.Frame(body)
        buttons.grid(row=4, column=0, columnspan=3, sticky='ew', pady=(10, 0))
        ttk.Button(buttons, text='По настройкам репозитория',
                   command=lambda: self.finish(None)).pack(side='left')
        self.save = ttk.Button(
            buttons, text='Применить', style='Primary.TButton',
            command=lambda: self.finish(list(self.selected)),
        )
        self.save.pack(side='right')
        ttk.Button(buttons, text='Отмена', command=dialog.destroy).pack(
            side='right', padx=8,
        )
        dialog.bind('<Escape>', lambda _event: dialog.destroy())
        self.query.trace_add('write', lambda *_: self.refresh_source())
        self.refresh()
        search.focus_set()

    def refresh_source(self):
        query = self.query.get().strip().casefold()
        self.source.delete(0, 'end')
        self.source.insert('end', *(
            file for file in self.available if file not in self.selected
            and query in file.casefold()
        ))

    def refresh(self):
        self.refresh_source()
        self.chosen.delete(0, 'end')
        if self.selected:
            self.chosen.insert('end', *self.selected)
        self.save.configure(state='normal' if self.selected else 'disabled')

    def add(self):
        for index in self.source.curselection():
            self.selected[self.source.get(index)] = None
        self.refresh()

    def remove(self):
        for index in self.chosen.curselection():
            self.selected.pop(self.chosen.get(index))
        self.refresh()

    def finish(self, files):
        self.apply_selection(files)
        self.dialog.destroy()


class StatisticsPanel(ttk.Frame):
    periods = {'Всё время': None, '24 часа': 1, '7 дней': 7, '30 дней': 30}

    def __init__(self, parent, app):
        super().__init__(parent, padding=12)
        self.app = app
        self.request = 0
        self.columnconfigure((0, 1, 2), weight=1, uniform='metrics')
        self.rowconfigure(2, weight=1)
        filters = ttk.Frame(self)
        filters.grid(row=0, column=0, columnspan=3, sticky='ew')
        filters.columnconfigure(0, weight=1)
        self.repo = ttk.Combobox(filters, state='readonly',
                                 values=['Все репозитории', *app.repositories])
        self.repo.current(0)
        self.repo.grid(row=0, column=0, sticky='ew')
        self.period = ttk.Combobox(filters, state='readonly', width=12,
                                   values=list(self.periods))
        self.period.current(0)
        self.period.grid(row=0, column=1, padx=8)
        for box in (self.repo, self.period):
            box.bind('<<ComboboxSelected>>', self.refresh)
        self.automatic = tk.BooleanVar()
        ttk.Checkbutton(filters, text='Только автоматические',
                        variable=self.automatic, command=self.refresh).grid(
            row=0, column=2, padx=8,
        )
        ttk.Button(filters, text='Обновить', command=self.refresh).grid(
            row=0, column=3,
        )
        self.metrics = []
        for index, title in enumerate((
            'Расход ProxyAPI', 'Готово к ревью', 'Экономия Codex',
        )):
            card = ttk.LabelFrame(self, text=title, padding=8)
            card.grid(row=1, column=index, sticky='ew', padx=3, pady=10)
            value = ttk.Label(card, text='—', font=app.title_font)
            value.pack(anchor='w')
            self.metrics.append(value)
        pane, self.details = scroll_text(
            self, state='disabled', wrap='word', height=9,
            font='TkDefaultFont', padx=10, pady=8,
        )
        pane.grid(row=2, column=0, columnspan=3, sticky='nsew')
        parent.bind('<<NotebookTabChanged>>', self.on_tab, add='+')

    def on_tab(self, event):
        if event.widget.select() == str(self):
            self.refresh()

    def refresh(self, event=None):
        self.request += 1
        request = self.request
        args = {'automatic_only': self.automatic.get()}
        if self.repo.current() > 0:
            args['repo'] = self.repo.get()
        days = self.periods[self.period.get()]
        if days:
            args['days'] = days
        for value in self.metrics:
            value.configure(text='—')
        self.app.replace(self.details, 'Загрузка статистики…')

        async def fetch():
            async with connect_mcp(self.app.config_path) as call:
                data = await call('get_statistics', **args)
            self.app.events.put(('statistics', (request, data)))

        self.app.background(fetch(), 'statistics_error', request)

    def render(self, data):
        repos = sorted(set(self.app.repositories) | set(data['repositories']))
        self.repo.configure(values=['Все репозитории', *repos])
        cost = data['cost_rub']
        savings = data['codex_savings_percent']
        success = data['success_percent']
        for value in self.metrics:
            value.configure(text='—')
        if cost is not None:
            self.metrics[0].configure(text=f'{cost:.2f} ₽')
        if success is not None:
            self.metrics[1].configure(text=f'{success:.1f} %')
        if savings is not None:
            self.metrics[2].configure(text=f'{savings:.1f} %')
        lines = [
            f"Сумма по {data['priced']} из {data['proxy_runs']} запусков "
            f"ProxyAPI · неполных сумм {data['partial']}",
            f"Готово к ревью {data['ready']} из {data['completed']} "
            f"завершённых задач · с первой попытки {data['first_pass']}",
            f"Автоматических {data['automatic']} · попыток {data['attempts']} "
            f"· смен модели {data['switches']}",
            f"Принято вручную {data['accepted']} · возвращено на доработку "
            f"{data['rework']} · ждут решения "
            f"{data['ready'] - data['accepted'] - data['rework']}",
            f"В работе {data['active']} · до запуска модели завершились "
            f"{data['before_worker']} · без отчёта {data['no_report']}",
        ]
        if data['median_seconds'] is not None:
            lines.append(f"Медиана времени {data['median_seconds']:.1f} с")
        lines.extend(['', 'Парные замеры Codex'])
        if data['paired_samples']:
            lines.append(
                f"Пар задач {data['paired_samples']} · эквивалент кредитов "
                "по токенам GPT-6.2 Sol с учётом кэша. "
                "Доля недельного лимита недоступна."
            )
            for name, label in (('codex', 'Codex'),
                                ('delegated', 'С делегированием')):
                arm = data['aggregates'][name]
                credits = arm['credits_per_accepted']
                amount = '—' if credits is None else f'{credits:.3f}'
                lines.append(f"{label} · {amount} на принятую задачу "
                             f"· принято на авторевью {arm['accepted']}")
        else:
            lines.append('Нет сопоставимых пар для расчёта экономии.')
        if data['excluded_pairs']:
            lines.append(f"Исключено неполных пар {data['excluded_pairs']}")
        for key, title in (('model_attempts', 'Попытки по моделям'),
                           ('task_types', 'Типы автоматических задач'),
                           ('outcomes', 'Результаты запусков')):
            if data[key]:
                lines.extend(['', title])
                for name, count in sorted(data[key].items()):
                    if key == 'outcomes':
                        name = status_text({'state': name})
                    lines.append(f'{name}  ·  {count}')
        self.app.replace(self.details, '\n'.join(lines))


class AutomationPanel(ttk.Frame):
    models = {'flash': 'Flash', 'pro': 'Pro', 'codex': 'Codex',
              'auto': 'Auto'}

    def __init__(self, parent, path):
        super().__init__(parent, padding=14)
        self.path = path
        self.columnconfigure(1, weight=1)
        self.columnconfigure(3, weight=1)
        self.scope = ttk.Combobox(self, state='readonly')
        self.scope.grid(row=0, column=1, columnspan=2, sticky='ew')
        ttk.Label(self, text='Правила для').grid(row=0, column=0, sticky='w')
        self.scope.bind('<<ComboboxSelected>>', self.load)
        self.reset = ttk.Button(self, text='Вернуть общие правила',
                                command=lambda: self.save(reset=True))
        self.reset.grid(row=0, column=3, sticky='e')
        self.values = {}
        for key, label, column in (
            ('enabled', 'Автоматическое делегирование', 0),
            ('escalate', 'Последняя попытка Flash → Pro', 2),
        ):
            flag = tk.BooleanVar()
            self.values[key] = flag
            ttk.Checkbutton(self, text=label, variable=flag).grid(
                row=1, column=column, columnspan=2, sticky='w', pady=10,
            )
        for key, label, row, column in (
            ('simple', 'Простые задачи', 2, 0),
            ('medium', 'Средние задачи', 2, 2),
            ('simple_files', 'Файлов в простой задаче', 3, 0),
            ('medium_files', 'Файлов в средней задаче', 3, 2),
            ('attempts', 'Попыток всего (1–3)', 4, 0),
            ('rub_per_usd', 'Расчётный курс, ₽ за $', 4, 2),
            ('monthly_usd', 'Бюджет на месяц, $', 5, 0),
            ('task_usd', 'Бюджет на задачу, $', 5, 2),
        ):
            ttk.Label(self, text=label).grid(
                row=row, column=column, sticky='w', padx=(0, 8),
            )
            value = tk.StringVar()
            self.values[key] = value
            if key in ('simple', 'medium'):
                field = ttk.Combobox(self, textvariable=value, width=11,
                                     values=list(self.models.values()),
                                     state='readonly')
            else:
                field = ttk.Entry(self, textvariable=value, width=12)
            field.grid(row=row, column=column + 1, sticky='ew',
                       padx=(0, 16), pady=4)
            if key == 'rub_per_usd':
                self.rate = field
        ttk.Label(
            self, wraplength=720, justify='left',
            text='Сложные и рискованные задачи остаются у Codex. '
                 'Обязательны Docker, проверки и ревью Codex. '
                 'Секреты передавать запрещено.\n'
                 'Лимиты действуют для автоматических задач. Курс задаётся '
                 'вручную. Последний запрос может превысить остаток.',
        ).grid(row=6, column=0, columnspan=4, sticky='w', pady=10)
        ttk.Button(self, text='Сохранить правила', style='Primary.TButton', command=self.save).grid(
            row=7, column=0, sticky='w',
        )
        ttk.Button(self, text='Обновить', command=self.load).grid(
            row=7, column=1, sticky='w',
        )
        self.message = ttk.Label(self, wraplength=720)
        self.message.grid(row=8, column=0, columnspan=4, sticky='w', pady=8)
        self.load()

    def load(self, event=None):
        config = read_object(self.path)
        repos = configured_repositories(config)
        alias = self.scope.get() if self.scope.current() > 0 else None
        self.scope.configure(values=['Все репозитории', *repos])
        self.alias = alias if alias in repos else None
        if self.alias is None:
            self.scope.current(0)
        else:
            self.scope.current(list(repos).index(alias) + 1)
        target = config if self.alias is None else repos[self.alias]
        self.expected = target.get('automation', {})
        self.common = automation(config)
        rules = automation(config, target) if self.alias else self.common
        for key, value in rules.items():
            self.values[key].set(self.models.get(value, value))
        self.rate.configure(state='disabled' if self.alias else 'normal')
        self.reset.configure(state='normal' if self.alias else 'disabled')
        message = 'Общие правила ограничивают все репозитории.'
        if self.alias:
            ledger = self.path.with_suffix('.budget.json')
            records = read_object(ledger) if ledger.exists() else {}
            amount = budget_available(records, config, self.alias)
            message = f'Доступно на следующую задачу до {amount:.2f} ₽.'
            if not self.common['enabled'] or not rules['enabled']:
                message = 'Делегирование выключено.'
            elif not target.get('isolation'):
                message = 'Для автоматического делегирования нужен Docker.'
        self.message.configure(text=message)

    def save(self, reset=False):
        changes = {}
        try:
            if not reset:
                for key, field in self.values.items():
                    value = field.get()
                    if key in ('simple', 'medium'):
                        value = value.lower()
                    elif key in ('simple_files', 'medium_files', 'attempts'):
                        value = int(value)
                    elif key in ('monthly_usd', 'task_usd', 'rub_per_usd'):
                        value = float(value.replace(',', '.'))
                    if not self.alias or value != self.common[key]:
                        changes[key] = value
            save_automation(self.path, self.alias, self.expected, changes)
            self.load()
            self.message.configure(
                text='Сохранено. ' + self.message.cget('text'),
            )
        except (ValueError, OSError) as error:
            self.message.configure(text=str(error))


def series_rows(jobs):
    """Read the most recent local receipts. Never advance an operation."""
    from orchestrator_series import operation, series_root

    rows = []
    for path in series_root(jobs).glob('*/status.json'):
        try:
            item = operation(jobs, path.parent.name)
            graphs = item['graphs']
            costs = item['costs']
            if item['kind'] == 'series':
                done = sum(g['status'] == 'accepted' for g in graphs.values())
                progress = f'{done}/{len(graphs)} принято'
            else:
                checks = item.get('checks', [])
                progress = f'Проверок завершено: {len(checks)}'
            last = (item['events'] or [{}])[-1].get('event', '')
            if (path.parent / 'cancel.requested').exists() and (
                    item['status'] in ('queued', 'running')):
                last = 'Запрошена отмена'
            rub = costs.get('proxy_rub', '—')
            if costs.get('cost_incomplete'):
                rub = f'{rub} (неполно)'
            rows.append((item['created'], item['id'], (
                datetime.fromtimestamp(item['created']).strftime('%d.%m %H:%M'),
                item['repo'], item['status'], progress, rub, last,
            )))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(rows, reverse=True)[:100]


class SeriesPanel(ttk.Frame):
    def __init__(self, parent, config):
        super().__init__(parent, padding=8)
        self.jobs = config.parent / '.orchestrator/mcp-jobs'
        fields = [('Начало', 100), ('Репозиторий', 125), ('Статус', 125),
                  ('Результат', 165), ('API, ₽', 85), ('Событие', 135)]
        self.tree = ttk.Treeview(self, columns=[k for k, _ in fields],
                                 show='headings', selectmode='browse')
        for key, width in fields:
            self.tree.heading(key, text=key)
            self.tree.column(key, width=width)
        scroll = ttk.Scrollbar(self, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.detail = ttk.Entry(self, state='readonly')
        self.detail.pack(side='bottom', fill='x', pady=(6, 0))
        scroll.pack(side='right', fill='y')
        self.tree.pack(fill='both', expand=True)
        self.tree.bind('<<TreeviewSelect>>', self.show_id)
        self.pending = Queue()
        self.loading = False
        self.after(500, self.refresh)

    def show_id(self, _event=None):
        selection = self.tree.selection()
        self.detail.configure(state='normal')
        self.detail.delete(0, 'end')
        self.detail.insert(0, selection[0] if selection else '')
        self.detail.configure(state='readonly')

    def refresh(self):
        if not self.pending.empty():
            rows = self.pending.get_nowait()
            self.loading = False
            stale = set(self.tree.get_children())
            for index, (_, key, values) in enumerate(rows):
                if key in stale:
                    self.tree.item(key, values=values)
                    self.tree.move(key, '', index)
                    stale.remove(key)
                else:
                    self.tree.insert('', index, iid=key, values=values)
            if stale:
                self.tree.delete(*stale)
        if self.winfo_viewable() and not self.loading:
            self.loading = True
            Thread(target=self.load, daemon=True).start()
        self.after(1000, self.refresh)

    def load(self):
        try:
            self.pending.put(series_rows(self.jobs))
        except OSError:
            self.pending.put([])


class OrchestratorWindow:
    def __init__(self, root, config_path):
        self.root = root
        self.config_path = config_path
        config = read_object(config_path)
        self.repositories = configured_repositories(config)
        self.models = configured_models(config)
        self.events = Queue()
        self.history_items = {}
        self.history_offset = None
        self.history_request = 0
        self.detail_request = 0
        self.selected_task = None
        self.stop_requested = Event()
        self.active_model = ''
        self.active_baseline = False
        self.chosen_files = None
        self.chosen_ref = None
        tabs = self.pages = Workspace(root)
        self.title_font = font.nametofont('TkDefaultFont').copy()
        self.title_font.configure(size=18, weight='bold')
        manual = self.task_form(tabs)
        settings = ttk.Frame(tabs, padding=16)
        settings.columnconfigure(1, weight=1)
        ttk.Label(settings, text='Модель по умолчанию').grid(
            row=0, column=0, sticky='w',
        )
        self.default_model = ttk.Combobox(
            settings, values=self.models, state='readonly',
        )
        self.default_model.current(0)
        self.default_model.grid(row=0, column=1, sticky='ew', padx=8)
        self.default_model.bind('<<ComboboxSelected>>', self.change_model)
        ttk.Button(settings, text='Убрать из списка',
                   command=self.remove_model).grid(row=0, column=2)
        ttk.Label(settings, text='Провайдер и ID модели').grid(
            row=1, column=0, sticky='w',
        )
        editor = ttk.Frame(settings)
        editor.grid(row=1, column=1, sticky='ew', padx=8, pady=10)
        self.provider = ttk.Combobox(
            editor, values=[*PROVIDERS, 'ollama'], state='readonly', width=14,
        )
        self.provider.pack(side='left')
        self.provider.bind('<<ComboboxSelected>>', self.change_provider)
        self.identifier = ttk.Entry(editor)
        self.identifier.pack(side='left', fill='x', expand=True, padx=(6, 0))
        ttk.Button(settings, text='Добавить модель',
                   command=self.add_model).grid(row=1, column=2)
        ttk.Label(settings, text='Ключ провайдера').grid(
            row=2, column=0, sticky='w',
        )
        self.key = ttk.Entry(settings, show='•')
        self.key.grid(row=2, column=1, sticky='ew', padx=8)
        self.key_status = ttk.Label(settings)
        self.key_status.grid(row=3, column=1, sticky='w', padx=8, pady=5)
        self.change_model()
        self.mcp_baseline = tk.BooleanVar(
            value=config.get('mcp_baseline', False),
        )
        ttk.Checkbutton(
            settings, variable=self.mcp_baseline,
            text='Перед задачами из Codex запускать базовые проверки',
        ).grid(row=4, column=1, sticky='w', padx=8, pady=8)
        ttk.Button(settings, text='Сохранить настройки', style='Primary.TButton',
                   command=self.save_settings).grid(
            row=5, column=1, sticky='w', padx=8, pady=8,
        )
        self.saved = ttk.Label(settings, wraplength=670)
        self.saved.grid(row=6, column=0, columnspan=3, sticky='w', pady=6)
        ttk.Label(
            settings, wraplength=670,
            text='Docker поддерживает ProxyAPI. Для запуска через OpenCode '
                 'на компьютере укажи ID из его профиля. '
                 'Codex читает сохранённые настройки при отправке задачи.',
        ).grid(row=7, column=0, columnspan=3, sticky='w', pady=8)

        results_area = ttk.Panedwindow(tabs, orient='horizontal')
        self.automation = AutomationPanel(tabs, self.config_path)
        self.statistics = StatisticsPanel(tabs, self)
        tabs.navigate((
            (manual, 'Новая задача'),
            (results_area, 'История и результаты'),
            (SeriesPanel(tabs, self.config_path), 'Серии и проверки'),
            (self.statistics, 'Статистика'),
            (UsagePanel(tabs, self.config_path), 'Расходы Codex'),
            (self.automation, 'Автоматизация'),
            (settings, 'Настройки Codex'),
        ))
        history = ttk.Frame(results_area, padding=8)
        history.columnconfigure(0, weight=1)
        history.rowconfigure(0, weight=1)
        results_area.add(history, weight=2)
        self.history = ttk.Treeview(
            history, columns=('date', 'task', 'state'), show='headings',
            selectmode='browse', height=7,
        )
        for column, heading, width in (
            ('date', 'Дата', 90), ('task', 'Задача', 180),
            ('state', 'Статус', 110),
        ):
            self.history.heading(column, text=heading)
            self.history.column(column, width=width, minwidth=60,
                                stretch=column == 'task')
        self.history.grid(row=0, column=0, sticky='nsew')
        history_scroll = ttk.Scrollbar(history, orient='vertical',
                                      command=self.history.yview)
        history_scroll.grid(row=0, column=1, sticky='ns')
        self.history.configure(yscrollcommand=history_scroll.set)
        self.history.bind('<<TreeviewSelect>>', self.select_history_task)
        history_actions = ttk.Frame(history)
        history_actions.grid(row=1, column=0, sticky='ew', pady=(5, 0))
        ttk.Button(history_actions, text='Обновить', command=self.load_history
                   ).pack(side='left')
        self.more_history = ttk.Button(
            history_actions, text='Ещё', state='disabled',
            command=lambda: self.load_history(self.history_offset),
        )
        self.more_history.pack(side='left', padx=4)
        self.history_status = ttk.Label(history_actions, style='Muted.TLabel', wraplength=135)
        self.history_status.pack(side='left', padx=6)
        self.review_actions = ttk.Frame(history)
        self.review_actions.grid(row=2, column=0, columnspan=2, sticky='w')
        for decision, label in (('accepted', 'Принять'),
                                ('rework', 'На доработку'),
                                ('pending', 'Сбросить')):
            ttk.Button(self.review_actions, text=label,
                       command=lambda d=decision: self.review(d)).pack(
                side='left', padx=2, pady=4,
            )
        self.review_actions.grid_remove()

        self.results = ttk.Notebook(results_area)
        results_area.add(self.results, weight=3)
        tabs = (('Тесты и отчёт', 'output'), ('Итоговый diff', 'diff'))
        for label, name in tabs:
            pane, field = scroll_text(
                self.results, state='disabled', wrap='none', height=8, width=48,
                font='TkFixedFont', padx=8, pady=8,
            )
            self.results.add(pane, text=label)
            setattr(self, name, field)
        self.replace(self.output, 'Выберите задачу в истории, чтобы открыть отчёт.')
        root.after(100, self.handle_events)
        root.after_idle(self.load_history)

    def task_form(self, parent):
        manual = ttk.Frame(parent, style='Page.TFrame')
        manual.rowconfigure(0, weight=1)
        manual.columnconfigure(0, weight=1)
        editor = ttk.Frame(manual, padding=20)
        editor.grid(row=0, column=0, sticky='nsew', padx=(0, 16))
        editor.columnconfigure(0, weight=1)
        editor.rowconfigure(1, weight=3)
        editor.rowconfigure(3, weight=2)
        for row, title, name in (
            (0, 'Что изменить', 'goal'), (2, 'Критерии приёмки', 'acceptance'),
        ):
            header = ttk.Frame(editor)
            header.grid(row=row, column=0, sticky='ew', pady=(0 if row == 0 else 16, 8))
            ttk.Label(header, text=title, style='Heading.TLabel').pack(side='left')
            if name == 'acceptance':
                ttk.Label(header, text='По одному на строку',
                          style='Muted.TLabel').pack(side='right')
            box, field = scroll_text(editor, height=2, width=20, wrap='word',
                                     font='TkDefaultFont', padx=12, pady=10,
                                     undo=True, spacing3=3)
            box.grid(row=row + 1, column=0, sticky='nsew')
            setattr(self, name, field)

        model = ttk.Frame(editor)
        model.grid(row=4, column=0, sticky='ew', pady=(16, 0))
        model.columnconfigure(1, weight=1)
        ttk.Label(model, text='Режим', font=BOLD).grid(row=0, column=0, sticky='w')
        self.mode = ttk.Combobox(
            model, values=['Вручную', 'Авто', 'Только локально'],
            state='readonly', width=16,
        )
        self.mode.current(0)
        self.mode.grid(row=1, column=0, padx=(0, 12), pady=(6, 0))
        self.mode.bind('<<ComboboxSelected>>', self.change_mode)
        ttk.Label(model, text='Модель задачи', font=BOLD).grid(row=0, column=1, sticky='w')
        self.model = ttk.Combobox(model, values=self.models, state='readonly', width=15)
        self.model.current(0)
        self.model.grid(row=1, column=1, sticky='ew', pady=(6, 0))

        self.routing = ttk.Frame(editor)
        self.routing.grid(row=5, column=0, sticky='ew', pady=(10, 0))
        self.routing.columnconfigure(0, weight=1)
        self.task_kind = ttk.Combobox(
            self.routing, state='readonly', width=13, values=[
                'unit_test', 'crud', 'null_handling', 'sql', 'small_fix',
                'refactor', 'traceback_fix', 'integration', 'other',
            ],
        )
        self.task_kind.set('Тип задачи')
        self.task_kind.grid(row=0, column=0, sticky='ew')
        self.risk = ttk.Combobox(self.routing, state='readonly', width=10,
                                 values=['low', 'medium', 'high'])
        self.risk.grid(row=0, column=1, padx=8)
        self.risk.set('Риск')
        self.complexity = ttk.Combobox(
            self.routing, state='readonly', width=12,
            values=['auto', 'small', 'medium', 'large'],
        )
        self.complexity.grid(row=0, column=2)
        self.complexity.set('Сложность')
        self.route_label = ttk.Label(self.routing, style='Muted.TLabel', wraplength=420)
        self.route_label.grid(row=1, column=0, columnspan=3, sticky='w', pady=(6, 0))
        self.routing.grid_remove()

        panel = ttk.Frame(manual, padding=(18, 20))
        panel.grid(row=0, column=1, sticky='nsew')
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(7, weight=1)
        ttk.Label(panel, text='Репозиторий', style='Heading.TLabel').grid(
            row=0, column=0, sticky='w',
        )
        repo_actions = ttk.Frame(panel)
        repo_actions.grid(row=0, column=1, sticky='e')
        ttk.Button(repo_actions, text='+ Добавить', style='Link.TButton',
                   command=self.repository_dialog).pack(side='right')
        self.repo = ttk.Combobox(panel, state='readonly', width=32,
                                 values=list(self.repositories))
        if self.repositories:
            self.repo.current(0)
        self.repo.grid(row=1, column=0, columnspan=2, sticky='ew', pady=(8, 2))
        self.repo.bind('<<ComboboxSelected>>', self.refresh_checks)
        self.edit_repo = ttk.Button(panel, text='Редактировать', style='Link.TButton',
                                    command=self.edit_repository)
        self.edit_repo.grid(row=2, column=0, sticky='w')
        self.delete_repo = ttk.Button(panel, text='Удалить', style='Danger.TButton',
                                      command=self.delete_repository)
        self.delete_repo.grid(row=2, column=1, sticky='e')
        ref = ttk.Frame(panel)
        ref.grid(row=3, column=0, columnspan=2, sticky='ew', pady=(12, 0))
        ttk.Label(ref, text='Git ref', font=BOLD).pack(side='left', padx=(0, 12))
        self.base_ref = tk.StringVar(value='HEAD')
        self.base = ttk.Entry(ref, width=12, textvariable=self.base_ref)
        self.base.pack(side='left', fill='x', expand=True)
        for row in (4, 9):
            ttk.Frame(panel, height=1, style='Border.TFrame').grid(
                row=row, column=0, columnspan=2, sticky='ew', pady=16,
            )
        ttk.Label(panel, text='Проверки', style='Heading.TLabel').grid(
            row=5, column=0, columnspan=2, sticky='w', pady=(0, 6),
        )
        self.checks_frame = check_list(panel, row=7)
        self.baseline = tk.BooleanVar(value=True)
        self.required_baseline = tk.BooleanVar(value=True)
        self.baseline_box = ttk.Checkbutton(
            panel, variable=self.baseline, text='Сначала проверить исходный коммит',
        )
        self.baseline_box.grid(row=8, column=0, columnspan=2, sticky='w', pady=(6, 0))
        ttk.Label(panel, text='Файлы модели', style='Heading.TLabel').grid(
            row=10, column=0, columnspan=2, sticky='w',
        )
        self.file_summary = ttk.Label(panel, style='Muted.TLabel')
        self.file_summary.grid(row=11, column=0, columnspan=2, sticky='w', pady=(4, 10))
        self.choose_files = ttk.Button(panel, text='Выбрать файлы…', command=self.select_files)
        self.choose_files.grid(row=12, column=0, sticky='w')
        ttk.Button(panel, text='Сохранить для Codex', style='Link.TButton',
                   command=self.save_scope).grid(row=12, column=1, sticky='e')
        self.base_ref.trace_add('write', lambda *_: self.reset_files())
        self.refresh_checks()

        action = ttk.Frame(manual, padding=(20, 14))
        action.grid(row=1, column=0, columnspan=2, sticky='ew', pady=(16, 0))
        action.columnconfigure(0, weight=1)
        self.status = ttk.Label(action, text='Готово к запуску', font=BOLD, wraplength=475)
        self.status.grid(row=0, column=0, sticky='w')
        self.progress = ttk.Label(action, style='Muted.TLabel', wraplength=485)
        self.progress.grid(row=1, column=0, sticky='w')
        self.progress.grid_remove()
        self.cancel = ttk.Button(action, text='Отменить', state='disabled',
                                 command=self.cancel_run)
        self.cancel.grid(row=0, column=1, rowspan=2, padx=12)
        self.submit = ttk.Button(action, text='▶   Запустить задачу',
                                 style='Primary.TButton', command=self.start)
        self.submit.grid(row=0, column=2, rowspan=2)
        return manual

    def select_repository(self, repositories, name):
        self.repositories = repositories
        self.automation.load()
        self.repo.configure(values=list(repositories))
        self.repo.set(name if name in repositories else
                      next(iter(repositories), ''))
        self.refresh_checks()

    def selected_repository(self):
        name = self.repo.get()
        try:
            config = read_object(self.config_path)
            repositories = configured_repositories(config)
        except (OSError, ValueError) as error:
            messagebox.showerror('Репозиторий', str(error), parent=self.root)
            return None
        if name not in repositories:
            self.select_repository(repositories, name)
            return None
        return name, repositories[name]

    def edit_repository(self):
        selected = self.selected_repository()
        if selected is not None:
            self.repository_dialog(*selected)

    def delete_repository(self):
        selected = self.selected_repository()
        if selected is None:
            return
        name, entry = selected
        if not messagebox.askyesno(
            'Удалить репозиторий',
            f'Убрать «{name}» из списка? Папка и файлы останутся на диске.',
            parent=self.root,
        ):
            return
        try:
            repositories = remove_repository(self.config_path, name,
                                             expected=entry)
        except (OSError, ValueError) as error:
            messagebox.showerror('Репозиторий', str(error), parent=self.root)
            return
        self.select_repository(repositories, '')

    def repository_dialog(self, original_alias=None, entry=None):
        dialog = tk.Toplevel(self.root)
        title = ('Добавить репозиторий' if original_alias is None
                 else 'Редактировать репозиторий')
        dialog.title(title)
        dialog.transient(self.root)
        dialog.minsize(630, 300)
        dialog.grab_set()
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(0, weight=1)
        body = ttk.Frame(dialog, padding=16)
        body.grid(sticky='nsew')
        body.columnconfigure(1, weight=1)
        body.rowconfigure(3, weight=1)

        ttk.Label(body, text='Папка').grid(row=0, column=0, sticky='w')
        directory = ttk.Entry(body)
        directory.grid(row=0, column=1, sticky='ew', padx=8)
        ttk.Label(body, text='Имя в оркестраторе').grid(row=1, column=0,
                                                       sticky='w', pady=8)
        alias = ttk.Entry(body)
        alias.grid(row=1, column=1, columnspan=2, sticky='ew', padx=(8, 0))

        def browse():
            path = filedialog.askdirectory(parent=dialog)
            if path:
                directory.delete(0, 'end')
                directory.insert(0, path)
                if not alias.get().strip():
                    alias.insert(0, Path(path).name)

        ttk.Button(body, text='Обзор…', command=browse).grid(row=0, column=2)
        field = check_field(entry or {})
        isolated = field == 'container_checks'
        label = 'Проверки в Docker' if isolated else 'Проверки'
        ttk.Label(body, text=label).grid(row=2, column=0, sticky='w')
        hint = 'Одна строка на проверку · имя = [команда, аргументы]'
        ttk.Label(body, text=hint).grid(row=2, column=1, columnspan=2,
                                        sticky='w', padx=8)
        box, checks = scroll_text(body, height=5, wrap='word',
                                  font='TkFixedFont', padx=5, pady=4)
        box.grid(row=3, column=0, columnspan=3, sticky='nsew', pady=6)
        if entry is not None:
            directory.insert(0, str(config_path(
                entry['path'], self.config_path.parent, 'Папка',
            )))
            alias.insert(0, original_alias)
            checks.insert('1.0', '\n'.join(
                f'{name} = {json.dumps(command, ensure_ascii=False)}'
                for name, command in entry.get(field, {}).items()
            ))

        def insert_example():
            executable = Path(sys.executable)
            if executable.name.lower() == 'pythonw.exe':
                executable = executable.with_name('python.exe')
            command = [
                'python' if isolated else executable.as_posix(),
                '-m', 'unittest', 'discover', '-v',
            ]
            if checks.get('1.0', 'end').strip():
                checks.insert('end', '\n')
            checks.insert('end', 'unit = ' + json.dumps(command))

        def save():
            try:
                name, repositories = register_repository(
                    self.config_path, alias.get(), directory.get(),
                    parse_checks(checks.get('1.0', 'end')),
                    original_alias=original_alias, expected=entry,
                )
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                messagebox.showerror('Репозиторий', str(error), parent=dialog)
                return
            self.select_repository(repositories, name)
            dialog.destroy()

        actions = ttk.Frame(body)
        actions.grid(row=4, column=0, columnspan=3, sticky='ew')
        ttk.Button(actions, text='Пример unittest', command=insert_example
                   ).pack(side='left')
        save_label = 'Добавить' if original_alias is None else 'Сохранить'
        ttk.Button(actions, text=save_label, style='Primary.TButton', command=save).pack(side='right')
        ttk.Button(actions, text='Отмена', command=dialog.destroy
                   ).pack(side='right', padx=8)
        dialog.bind('<Escape>', lambda _event: dialog.destroy())
        directory.focus_set()

    def save_scope(self):
        alias = self.repo.get()
        if not self.chosen_files or not alias:
            self.status.configure(text='Сначала выбери файлы для репозитория.')
            return
        try:
            repositories = save_worker_files(
                self.config_path, alias, self.repositories[alias],
                self.chosen_files,
            )
        except (OSError, ValueError) as error:
            self.status.configure(text=str(error))
            return
        self.select_repository(repositories, alias)
        self.status.configure(text=f'Файлы для Codex сохранены · {alias}')

    def status_message(self, message):
        self.saved.configure(text=message)
        self.pages.select(self.saved.master)

    def change_model(self, _event=None):
        provider, _, identifier = self.default_model.get().partition('/')
        self.provider.set(provider)
        self.change_provider()
        self.identifier.insert(0, identifier)

    def change_provider(self, _event=None):
        self.identifier.delete(0, 'end')
        self.key.delete(0, 'end')
        self.refresh_key_status()

    def add_model(self):
        identifier = self.identifier.get().strip()
        if not identifier or any(char.isspace() for char in identifier):
            self.status_message('Укажи ID модели без пробелов.')
            return
        model = self.provider.get() + '/' + identifier
        values = list(self.default_model['values'])
        if model not in values:
            self.default_model.configure(values=[*values, model])
        self.default_model.set(model)
        self.status_message('Нажми «Сохранить настройки» для применения.')

    def remove_model(self):
        values = list(self.default_model['values'])
        if len(values) == 1:
            self.status_message('В списке нужна хотя бы одна модель.')
            return
        values.remove(self.default_model.get())
        self.default_model.configure(values=values)
        self.default_model.current(0)
        self.change_model()
        self.status_message('Нажми «Сохранить настройки» для применения.')

    def refresh_key_status(self):
        provider = self.provider.get()
        if provider == 'ollama':
            self.key_status.configure(text='Ollama · ключ не нужен')
            return
        if provider not in PROVIDERS:
            self.key_status.configure(text='Ключ задаётся в OpenCode')
            return
        name, service = PROVIDERS[provider]
        try:
            config = read_object(self.config_path)
            if (os.environ.get(name)
                    and provider not in config.get('vault_providers', [])):
                label = 'Используется ключ из окружения'
            else:
                vault = proxyapi_keyring()
                saved = vault.get_credential(service, name)
                label = ('Ключ сохранён в Windows' if saved
                         else 'Ключ ещё не сохранён')
        except Exception:
            label = 'Хранилище Windows недоступно'
        self.key_status.configure(text=label)

    def save_settings(self):
        default = self.default_model.get()
        provider = self.provider.get()
        if default != provider + '/' + self.identifier.get().strip():
            self.status_message('Сначала добавь модель в список.')
            return
        key = self.key.get().strip()
        models = [default] + [item for item in self.default_model['values']
                              if item != default]
        try:
            if key:
                if provider not in PROVIDERS:
                    raise ValueError('Ключ задаётся в OpenCode.')
                name, service = PROVIDERS[provider]
                proxyapi_keyring().set_password(service, name, key)
            save_models(self.config_path, self.models, models,
                        self.mcp_baseline.get(), provider if key else None)
        except (OSError, ValueError) as error:
            self.status_message(str(error))
            return
        except Exception:
            self.status_message('Не удалось сохранить ключ в Windows.')
            return
        self.models = models
        self.model.configure(values=models)
        self.model.current(0)
        self.key.delete(0, 'end')
        self.refresh_key_status()
        self.status_message(f'Настройки сохранены. Модель Codex · {default}')

    def refresh_checks(self, _event=None):
        for widget in self.checks_frame.winfo_children():
            widget.destroy()
        self.checks = {}
        selected = self.repositories.get(self.repo.get())
        state = 'normal' if selected is not None else 'disabled'
        self.edit_repo.configure(state=state)
        self.delete_repo.configure(state=state)
        self.choose_files.configure(state=state)
        self.reset_files()
        names = selected.get(check_field(selected), {}) if selected else {}
        self.checks_frame.master.yview_moveto(0)
        if not names:
            hint = ('Добавьте репозиторий для запуска.' if selected is None else
                    'У репозитория нет проверок. Добавьте их через «Редактировать».')
            ttk.Label(self.checks_frame, text=hint, style='Muted.TLabel',
                      wraplength=230).grid(sticky='w')
        for index, name in enumerate(names):
            value = tk.BooleanVar(value=True)
            self.checks[name] = value
            ttk.Checkbutton(self.checks_frame, text=name, variable=value,
                            style='Check.TCheckbutton').grid(
                row=index, column=0, sticky='w', pady=2,
            )

    def reset_files(self):
        self.chosen_files = None
        self.chosen_ref = None
        selected = self.repositories.get(self.repo.get(), {})
        defaults = selected.get('worker_files')
        label = 'По настройкам репозитория'
        if defaults:
            label += f' ({len(defaults)})'
        self.file_summary.configure(text=label)

    def select_files(self):
        selection = self.selected_repository()
        if selection is None:
            return
        _, repository = selection
        ref = self.base_ref.get().strip()
        if not ref:
            self.status.configure(text='Укажи Git ref')
            return
        try:
            path = config_path(repository['path'], self.config_path.parent,
                               'Папка репозитория')
            base, files = repository_files(path, self.chosen_ref or ref)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            messagebox.showerror('Файлы модели', str(error), parent=self.root)
            return
        if not files:
            self.status.configure(text='В этом коммите нет доступных файлов')
            return

        def apply_selection(chosen):
            if chosen is None:
                self.reset_files()
                return
            self.chosen_files = chosen
            self.chosen_ref = base
            label = f'Выбрано {len(chosen)} · {base[:8]}'
            self.file_summary.configure(text=label)

        initial = self.chosen_files or repository.get('worker_files') or []
        FileSelectionDialog(self.root, base, files, initial, apply_selection)

    def change_mode(self, _event=None):
        manual = self.mode.current() == 0
        self.model.configure(state='readonly' if manual else 'disabled')
        if manual:
            self.routing.grid_remove()
            self.baseline_box.configure(state='normal', variable=self.baseline)
        else:
            self.routing.grid()
            self.baseline_box.configure(state='disabled', variable=self.required_baseline)
        self.route_label.configure(text=(
            'Только для задач с известным решением. ' +
            ('Доступны только локальные модели.' if self.mode.current() == 2 else
             'Облачные модели доступны по правилам репозитория.')
        ))

    def start(self):
        task = {
            'repo': self.repo.get(), 'base_ref': self.base.get().strip(),
            'model': self.model.get(),
            'goal': self.goal.get('1.0', 'end').strip(),
            'acceptance': [line.strip() for line in
                           self.acceptance.get('1.0', 'end').splitlines()
                           if line.strip()],
            'checks': [name for name, value in self.checks.items()
                       if value.get()],
        }
        if not all(task.values()):
            self.status.configure(text='Заполни задачу и выбери проверки')
            return
        task['baseline'] = self.baseline.get()
        if self.chosen_files:
            task.update(files=self.chosen_files, base_ref=self.chosen_ref)
        if self.mode.current() != 0:
            if any(field.current() < 0 for field in (
                    self.task_kind, self.risk, self.complexity)):
                self.status.configure(text='Выбери тип, риск и сложность')
                return
            entry = self.repositories[task['repo']]
            task.setdefault('files', entry.get('worker_files') or [])
            task['routing'] = dict(
                task_type=self.task_kind.get(),
                complexity=self.complexity.get(),
                risk=self.risk.get(), has_tests=True,
                requires_investigation=False,
                local_only=self.mode.current() == 2,
            )
            task['baseline'] = True
        self.submit.configure(state='disabled')
        self.stop_requested = Event()
        self.active_model = task['model']
        self.active_baseline = task['baseline']
        self.cancel.configure(state='normal')
        self.status.configure(text='Подключение к оркестратору…')
        self.render_progress([])
        self.selected_task = None
        self.review_actions.grid_remove()
        self.detail_request += 1
        self.history.selection_remove(self.history.selection())
        self.replace(self.output, '')
        self.replace(self.diff, '')
        self.results.select(0)
        self.background(
            run_submission(
                self.config_path, task, self.events, self.stop_requested,
            ),
            'error',
        )

    def cancel_run(self):
        self.stop_requested.set()
        self.cancel.configure(state='disabled')
        self.status.configure(text='Отменяем задачу…')

    def render_progress(self, stages, outcome=None):
        labels = stage_labels(self.active_model)
        planned = ['worker', 'checks', 'retry', 'retry_checks']
        if 'quality' in stages:
            planned.append('quality')
        if self.active_baseline:
            planned.insert(0, 'baseline')
        current = stages[-1] if stages else None
        last_step = next((stage for stage in reversed(stages)
                          if stage in planned), None)
        parts = []
        for stage in planned:
            if outcome == 'cancelled' and stage == last_step:
                marker = '■'
            elif (stage == last_step and
                  outcome not in (None, 'ready_for_review', 'no_changes')):
                marker = '×'
            elif stage == current and outcome is None:
                marker = '●'
            elif stage in stages:
                marker = '✓'
            else:
                marker = '○'
            parts.append(f'{marker} {labels[stage]}')
        self.progress.grid()
        self.progress.configure(text='   '.join(parts))

    def background(self, coroutine, error_event, token=None):
        def run():
            try:
                asyncio.run(coroutine)
            except Exception as error:
                self.events.put((error_event, (token, str(error))))

        Thread(target=run, daemon=True).start()

    def load_history(self, offset=0):
        if offset is None:
            return
        self.history_request += 1
        request = self.history_request
        self.history_status.configure(text='Загрузка…')
        self.more_history.configure(state='disabled')

        async def load():
            async with connect_mcp(self.config_path) as call:
                page = await call('list_tasks', offset=offset)
            self.events.put(('history', (request, offset, page)))

        self.background(load(), 'history_error', request)

    def render_history(self, offset, page):
        if offset == 0:
            self.history.delete(*self.history.get_children())
            self.history_items.clear()
        for item in page['tasks']:
            task_id = item['task_id']
            if task_id in self.history_items:
                continue
            self.history_items[task_id] = item
            when = datetime.fromtimestamp(item['created_at'])
            source = item['source'].upper()
            label = ' '.join((item['goal'] or task_id).split())
            values = (
                when.strftime('%d.%m %H:%M'),
                f'{source} · {item["repo"]} · {label}',
                status_text(item),
            )
            self.history.insert('', 'end', iid=task_id, values=values)
        self.history_offset = page['next_offset']
        state = 'normal' if self.history_offset is not None else 'disabled'
        self.more_history.configure(state=state)
        label = f'Показано: {len(self.history_items)}'
        self.history_status.configure(text=label if self.history_items else
                                      'Запусков пока нет')
        if self.selected_task in self.history_items and offset == 0:
            self.history.selection_set(self.selected_task)
            self.history.see(self.selected_task)

    def select_history_task(self, _event=None):
        self.review_actions.grid_remove()
        selected = self.history.selection()
        if not selected:
            return
        task_id = selected[0]
        self.selected_task = task_id
        self.detail_request += 1
        request = self.detail_request
        self.replace(self.output, 'Загрузка отчёта…')
        self.replace(self.diff, '')

        async def load():
            async with connect_mcp(self.config_path) as call:
                details = await task_details(call, task_id)
            self.events.put(('details', (request, details)))

        self.background(load(), 'detail_error', request)

    def review(self, decision):
        task_id = self.selected_task
        if not task_id:
            return
        self.review_actions.grid_remove()
        self.detail_request += 1
        request = self.detail_request

        async def save():
            async with connect_mcp(self.config_path) as call:
                await call('record_review', task_id=task_id, decision=decision)
                details = await task_details(call, task_id)
            self.events.put(('details', (request, details)))

        self.background(save(), 'detail_error', request)

    def show_details(self, result, diff):
        self.review_actions.grid_remove()
        if result.get('report', {}).get('status') == 'ready_for_review':
            self.review_actions.grid()
        item = self.history_items.get(result['task_id'], {})
        title = item.get('goal') or result.get('report', {}).get('goal', '')
        output = report_text(result)
        if title:
            output = f'{title}\n\n{output}'
        self.replace(self.output, output)
        self.replace(self.diff, diff)

    @staticmethod
    def replace(field, body):
        field.configure(state='normal')
        field.delete('1.0', 'end')
        field.insert('1.0', body)
        field.configure(state='disabled')

    def handle_events(self):
        try:
            while True:
                event, value = self.events.get_nowait()
                if event in ('statistics', 'statistics_error'):
                    request, data = value
                    if request == self.statistics.request:
                        if event == 'statistics':
                            self.statistics.render(data)
                        else:
                            self.replace(self.statistics.details, data)
                elif event == 'route':
                    self.active_model = value['model']
                    self.route_label.configure(
                        text=f"{self.active_model} · {value['reason']}")
                elif event == 'job':
                    if not self.stop_requested.is_set():
                        self.status.configure(text=f'В очереди  ·  {value}')
                    if self.selected_task is None:
                        self.selected_task = value
                    self.load_history()
                elif event == 'progress':
                    phase = value.get('phase')
                    self.render_progress(value.get('stages', []))
                    if phase == 'saving':
                        self.cancel.configure(state='disabled')
                        label = 'Сохраняем результаты…'
                    elif value.get('cancel_requested'):
                        label = 'Отменяем задачу…'
                    else:
                        label = stage_labels(self.active_model).get(
                            phase, 'В очереди',
                        )
                    label = f'{label}  ·  {value["task_id"]}'
                    self.status.configure(text=label)
                elif event == 'error':
                    _, error = value
                    self.status.configure(text='Запуск завершился ошибкой')
                    self.replace(self.output, error)
                    self.submit.configure(state='normal')
                    self.cancel.configure(state='disabled')
                elif event == 'stopped_before_submit':
                    self.status.configure(text='Отменено до запуска задачи')
                    self.submit.configure(state='normal')
                    self.cancel.configure(state='disabled')
                elif event == 'result':
                    result, diff = value
                    report = result.get('report', {})
                    self.render_progress(report.get('stages', []),
                                         report.get('status', 'failed'))
                    status = report.get('status')
                    if status == 'cancelled':
                        status = 'Отменено'
                    status = status or status_text(result)
                    label = f'{status}  ·  {result["task_id"]}'
                    self.status.configure(text=label)
                    if result['task_id'] == self.selected_task:
                        self.detail_request += 1
                        self.show_details(result, diff)
                    self.submit.configure(state='normal')
                    self.cancel.configure(state='disabled')
                    self.load_history()
                elif event == 'history':
                    request, offset, page = value
                    if request == self.history_request:
                        self.render_history(offset, page)
                elif event == 'history_error':
                    request, error = value
                    if request == self.history_request:
                        self.history_status.configure(text=error)
                elif event == 'details':
                    request, details = value
                    if request == self.detail_request:
                        self.show_details(*details)
                elif event == 'detail_error':
                    request, error = value
                    if request == self.detail_request:
                        self.replace(self.output, error)
        except Empty:
            self.root.after(100, self.handle_events)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='orchestrator-gui')
    parser.add_argument(
        '--config', type=Path, default=Path('orchestrator.json'),
    )
    parser.add_argument('--opencode-profile', type=Path)
    args = parser.parse_args(argv)
    if args.opencode_profile:
        profile = args.opencode_profile.resolve()
        for kind in ('CONFIG', 'DATA', 'CACHE', 'STATE'):
            name = f'XDG_{kind}_HOME'
            os.environ[name] = str(profile / name)
    root = tk.Tk()
    try:
        OrchestratorWindow(root, args.config.resolve())
    except (OSError, ValueError, KeyError, tk.TclError) as error:
        root.withdraw()
        messagebox.showerror('Python Orchestrator', str(error), parent=root)
        root.destroy()
        return 2
    root.mainloop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
