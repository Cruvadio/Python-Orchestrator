"""Read-only local usage panel. No session access until explicitly requested."""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from benchmarks.stage39 import PERIODS, SIGNALS, change, compare, intervals, write_report
from orchestrator_usage import KINDS, Reader


PAGE = 100
LABELS = {'project': 'Проект', 'thread': 'Чат', 'model': 'Модель', 'kind': 'Источник'}


def number(n):
    if n is None:
        return '—'
    return f'{n:.8f}'.rstrip('0').rstrip('.') if isinstance(n, float) else str(n)


def summary(result):
    a, b = result['A'], result['B']
    lines = []
    filters = result['filters']
    active = [f'{label} = {filters[k]}' for k, label in LABELS.items() if filters[k]]
    if result['exclude_orchestrator']:
        active.append('без разработки оркестратора')
    if filters['exclude']:
        active.append('исключены чаты ' + ', '.join(filters['exclude']))
    lines.append('Фильтры · ' + (' · '.join(active) or 'все данные'))
    lines.append('Расчётные кредиты по времени ответа · Δ = B − A · плюс означает рост')
    lines.append('Показатель\tA\tB\tΔ\tΔ %')

    def metric(label, getter):
        x, y = getter(a), getter(b)
        diff = change(x, y)
        pct = diff['percent']
        lines.append('\t'.join([label, number(x), number(y), number(diff['delta']),
                                '—' if pct is None else f'{pct:+.2f}%']))

    def share(label, getter):
        lines.append(label + ''.join(f'\t{x}/{y}' for x, y in (getter(a), getter(b))))

    metric('Всего, кр.', lambda p: p['report']['totals']['credits'])
    for key, token, label in [('new', 'new_input_tokens', 'Новый вход'),
                              ('cached', 'cached_input_tokens', 'Кэш'),
                              ('output', 'output_tokens', 'Выход')]:
        metric(label + ', кр.', lambda p, k=key: p['costs'][k])
        metric(label + ', токены', lambda p, k=token: p['report']['totals'][k])
    metric('Ответы с ID', lambda p: p['responses'])
    metric('Дельты без ID', lambda p: p['deltas'])
    metric('Проекты', lambda p: len(p['projects']))
    metric('Чаты', lambda p: len(p['chats']))
    metric('Ходы за период', lambda p: len(p['report']['turns']))
    for label, key in [('Новые проекты', 'added'), ('Вышли из выборки', 'removed')]:
        if result[key]:
            lines.append(label + ' · ' + ', '.join(result[key]))
    lines.append('\nПо времени окончания · расходы целиком, включая повторы и отказы')
    share('Сверено завершений', lambda p: (p['cohort']['finished'], p['cohort']['endings']))
    share('Связано серий', lambda p: (p['cohort']['verified'], len(p['cohort']['series'])))
    share('Серии с суммой API', lambda p: (p['cohort']['rub_known'], len(p['cohort']['series'])))
    for key, label in [('turn_credits', 'Кредиты завершений'), ('per_turn', 'Кредиты / ход'),
                       ('accepted', 'Принято заданий'), ('task_credits', 'Кредиты связ. серий'),
                       ('per_task', 'Кредиты / задание'), ('rub', 'API, известно ₽'),
                       ('rub_per_task', 'API ₽ / задание')]:
        metric(label, lambda p, k=key: p['cohort'][k])
    lines.append('\nMCP · по времени вызова, только зарегистрированные квитанции')
    if not result['receipts']:
        lines.append('Источник квитанций не задан.')
    share('Ходы с MCP', lambda p: (p['mcp']['turns_with_calls'], len(p['report']['turns'])))
    for key, label in [('linked', 'Связано вызовов'), ('input_known', 'Известны аргументы'),
                       ('detail_known', 'Известна детализация')]:
        share(label, lambda p, k=key: (p['mcp'][k], p['mcp']['calls']))
    for key, label in [('calls', 'Вызовы'), ('unbound', 'Без привязки'), ('failed', 'Ошибки'),
                       ('polls', 'Опросы'), ('details', 'Детальные запросы'),
                       ('input_bytes', 'Аргументы, байты'), ('text_bytes', 'Ответы, байты')]:
        metric(label, lambda p, k=key: p['mcp'][k])
    for tool in sorted(a['mcp']['by_tool'].keys() | b['mcp']['by_tool'].keys()):
        metric(tool, lambda p, k=tool: p['mcp']['by_tool'].get(k, 0))
    lines.append('\nПризнаки ответов с ID · оценки пересекаются, складывать их нельзя')
    for key, label in [*((k, v[0]) for k, v in SIGNALS.items()), ('unique', 'Без повторного счёта')]:
        metric(label, lambda p, k=key: p['signals'][k]['responses'])
        metric('    кредиты', lambda p, k=key: p['signals'][k]['credits'])
    lines.append('\nЧто проверить в периоде B · наблюдения по косвенным признакам')
    for hint in result['hints']:
        label = SIGNALS[hint['signal']][0]
        lines.append(f"{label} · {hint['responses']}/{b['responses']} ответов · "
                     f"{number(hint['credits'])} кр. {hint['action']}. {hint['check']}.")
    if not result['hints']:
        lines.append('Нет ответов с выбранными признаками.')
    s = result['scenario']
    lines.append(f"Сценарий · если убрать половину расхода повторных опросов без иных изменений, "
                 f"оценка составит {number(s['credits'])} кр. на {s['responses']} ответах.")
    trial = result['experiment']
    lines.append('Сравнение периодов само по себе не подтверждает экономию.')
    if trial['status'] == 'absent':
        lines.append('Парный опыт · протокол не выбран.')
    else:
        status = {'confirmed': 'подтверждено', 'simulation': 'имитация',
                  'preliminary': 'предварительно'}[trial['status']]
        lines.append(f"Отдельный парный опыт · {status} · orders × 10 · {trial['model']}")
        lines.append(trial['protocol'])
        if trial.get('evidence_valid') is False:
            lines.append('Сверка этапа 40 не пройдена. Подробности доступны в отчёте replay.')
        if trial['ten']:
            lines.append(f"Пар {trial['ten']['pairs']} · экономия {trial['ten']['saving_pct']:.2f}%")
    for key in ('A', 'B'):
        p = result[key]
        lines.append(f'\n{key} · модели, предупреждения и завершённые серии')
        for model, values in p['report']['by_model'].items():
            lines.append(f"{model} · {number(values['credits'])} кр.")
        for issue in p['report']['issues']:
            lines.append(f"{issue['start']} — {issue['end']} · {issue['reason']}")
        for op in p['cohort']['series']:
            lines.append(f"{op['id']} · {', '.join(op['issues']) or 'сверено'} · "
                         f"попыток {op['attempts']} · API {number(op['rub'])} ₽ · "
                         f"ожидание {op['wait']} с · CLI {op['reviews']} ({op['review_credits']} кр.)")
    return '\n'.join(lines)


def display(widget, text):
    widget.configure(state='normal')
    widget.delete('1.0', 'end')
    widget.insert('1.0', text)
    widget.configure(state='disabled')


def scrollable(parent, widget):
    parent.rowconfigure(0, weight=1)
    parent.columnconfigure(0, weight=1)
    widget.grid(row=0, column=0, sticky='nsew')
    for axis, side in [('y', 'vertical'), ('x', 'horizontal')]:
        scroll = ttk.Scrollbar(parent, orient=side, command=getattr(widget, axis + 'view'))
        scroll.grid(row=int(axis == 'x'), column=int(axis == 'y'), sticky='nsew')
        widget.configure(**{axis + 'scrollcommand': scroll.set})


class UsagePanel(ttk.Frame):
    def __init__(self, parent, config):
        super().__init__(parent, padding=8)
        self.jobs = config.parent / '.orchestrator/mcp-jobs'
        self.sessions = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'sessions'
        self.bindings = self.protocol = self.report = None
        self.pending = False
        now = datetime.now().astimezone().replace(microsecond=0)
        self.start = tk.StringVar(value=(now - timedelta(days=7)).isoformat())
        self.end = tk.StringVar(value=now.isoformat())
        self.exclude = tk.StringVar()
        self.skip = tk.BooleanVar()
        bar = ttk.Frame(self)
        bar.pack(fill='x')
        self.period = ttk.Combobox(bar, values=list(PERIODS.values()), width=10, state='readonly')
        self.period.current(0)
        self.period.pack(side='left')
        for label, variable in [('С', self.start), ('До (искл.)', self.end)]:
            ttk.Label(bar, text=label).pack(side='left', padx=4)
            entry = ttk.Entry(bar, textvariable=variable, width=23)
            entry.pack(side='left', fill='x', expand=True)
        self.period.bind('<<ComboboxSelected>>', lambda _: entry.configure(
            state='disabled' if self.period.current() else 'normal'))
        ttk.Button(bar, text='Сравнить', command=self.refresh).pack(side='left', padx=4)
        self.save = ttk.Button(bar, text='Экспорт JSON', state='disabled', command=self.download)
        self.save.pack(side='left')
        fields = ttk.Frame(self)
        fields.pack(fill='x', pady=6)
        self.filters = {}
        for col, (name, label) in enumerate(LABELS.items()):
            fields.columnconfigure(col, weight=1)
            ttk.Label(fields, text=label).grid(row=0, column=col, sticky='w')
            box = ttk.Combobox(fields, width=15, values=[''])
            box.grid(row=1, column=col, sticky='ew', padx=2)
            self.filters[name] = box
        extra = ttk.Frame(self)
        extra.pack(fill='x')
        ttk.Label(extra, text='Без чатов (ID через запятую)').pack(side='left')
        ttk.Entry(extra, textvariable=self.exclude, width=12).pack(side='left', expand=True, fill='x')
        ttk.Checkbutton(extra, text='Без разработки оркестратора', variable=self.skip).pack(side='left')
        self.link_button = ttk.Button(extra, text='Связи JSON…', command=self.select_bindings)
        self.link_button.pack(side='left')
        self.trial = ttk.Button(extra, text='Протокол 34…', command=self.select_protocol)
        self.trial.pack(side='left')
        ttk.Button(extra, text='Автономность…', command=self.missions).pack(side='left')
        self.status = tk.StringVar(value='Нажмите «Сравнить» для чтения локальных журналов Codex.')
        ttk.Label(self, textvariable=self.status, wraplength=760).pack(fill='x', pady=4)
        self.dates = tk.StringVar()
        ttk.Label(self, textvariable=self.dates).pack(fill='x')
        tabs = ttk.Notebook(self)
        tabs.pack(fill='both', expand=True)
        overview, ranks = ttk.Frame(tabs), ttk.Frame(tabs)
        tabs.add(overview, text='Сравнение и рекомендации')
        tabs.add(ranks, text='Рейтинги и объяснение')
        self.overview = tk.Text(overview, height=10, width=50, state='disabled', wrap='word',
                                tabs=('205p', '305p', '405p', '505p'))
        scrollable(overview, self.overview)
        controls = ttk.Frame(ranks)
        controls.pack(fill='x')
        self.which = ttk.Combobox(controls, values=['A', 'B'], width=3, state='readonly')
        self.which.current(1)
        self.group = ttk.Combobox(controls, values=['Проекты', 'Чаты', 'Ходы'], width=10, state='readonly')
        self.group.current(0)
        for box in (self.which, self.group):
            box.pack(side='left')
            box.bind('<<ComboboxSelected>>', self.rank)
        ttk.Button(controls, text='Ходы выборки', command=self.drill).pack(side='left')
        for step, label in [(-1, 'Назад'), (1, 'Далее')]:
            ttk.Button(controls, text=label, command=lambda d=step: self.page(d)).pack(side='left')
        self.position = tk.StringVar()
        ttk.Label(controls, textvariable=self.position).pack(side='left')
        table = ttk.Frame(ranks)
        table.pack(fill='both', expand=True)
        columns = [('Кредиты', 100), ('Ответы', 65), ('Ходы', 60), ('Новый вход', 96), ('Кэш', 75),
                   ('Выход', 75), ('Проект / чат / ход', 420)]
        self.tree = ttk.Treeview(table, columns=[k for k, _ in columns], show='headings',
                                 height=7, selectmode='browse')
        for label, width in columns:
            self.tree.heading(label, text=label)
            self.tree.column(label, width=width, stretch=False)
        scrollable(table, self.tree)
        self.tree.bind('<<TreeviewSelect>>', self.details)
        self.tree.bind('<Double-1>', self.drill)
        self.info = tk.Text(ranks, height=7, width=50, wrap='word', state='disabled')
        self.info.pack(fill='x', pady=6)

    def missions(self):
        from orchestrator_outcomes import replay, view
        name = filedialog.askopenfilename(parent=self, filetypes=[('JSON', '*.json')])
        if not name:
            return
        try:
            report = replay(json.loads(Path(name).read_text(encoding='utf8')))
            text = view(report)
        except (ValueError, KeyError, TypeError, OSError, AttributeError) as exc:
            messagebox.showerror('Некорректный журнал', str(exc), parent=self)
            return
        window = tk.Toplevel(self)
        window.title('Автономность и стоимость поручений')
        body = tk.Text(window, width=104, height=28, wrap='word')
        scrollable(window, body)
        display(body, text)

    def select_protocol(self):
        name = None if self.protocol else filedialog.askdirectory(parent=self)
        self.protocol = Path(name) if name else None
        self.trial.configure(text='Убрать протокол' if name else 'Протокол 34…')

    def select_bindings(self):
        name = None if self.bindings else filedialog.askopenfilename(parent=self, filetypes=[('JSON', '*.json')])
        self.bindings = Path(name) if name else None
        self.link_button.configure(text='Убрать связи' if name else 'Связи JSON…')

    def refresh(self):
        self.status.set('Читаю локальные журналы…')
        options = dict(period=list(PERIODS)[self.period.current()], start=self.start.get(),
                       end=self.end.get(), exclude_orchestrator=self.skip.get(),
                       exclude=[s.strip() for s in self.exclude.get().split(',')],
                       protocol=self.protocol, jobs=self.jobs,
                       **{key: box.get() for key, box in self.filters.items()})
        # A late worker can only write to its own discarded queue.
        self.queue = Queue()
        bindings, sessions, queue = self.bindings, self.sessions, self.queue

        def load():
            try:
                intervals(options['period'], options['start'], options['end'])
                links = json.loads(bindings.read_bytes()) if bindings else []
                reader = Reader.load(sessions)
                result = compare(reader, bindings=links, **options)
                turns = reader.turns.values()
                choices = dict(kind=KINDS, project=sorted({t.project for t in turns}),
                               thread=sorted({t.thread for t in turns}),
                               model=sorted({m for t in turns for m in t.models}))
                queue.put((result, choices, summary(result)))
            except Exception:
                queue.put((None, None, None))

        Thread(target=load, daemon=True).start()
        if not self.pending:
            self.after(80, self.receive)
        self.pending = True

    def receive(self):
        try:
            report, choices, content = self.queue.get_nowait()
        except Empty:
            self.after(80, self.receive)
            return
        self.pending = False
        if report is None:
            self.status.set('Ошибка. Проверьте сессии, JSON, протокол и смещение UTC.'
                            + (' Показан предыдущий расчёт.' if self.report else ''))
            return
        self.report = report
        for key, box in self.filters.items():
            box.configure(values=['', *choices[key]])
        self.save.configure(state='normal')
        self.status.set('A — предыдущий период. B — выбранный. Правая граница исключена.')
        dates = []
        for key in ('A', 'B'):
            part = report[key]
            state = 'неполные данные' if not part['report']['complete'] else (
                'сверено' if part['report']['turns'] else 'нет записей')
            dates.append(f"{key}   {part['start']} — {part['end']} · {part['seconds']/3600:g} ч · {state}")
        self.dates.set('\n'.join(dates))
        display(self.overview, content)
        self.rank()

    def rank(self, event=None):
        if not self.report:
            return
        side = self.report[self.which.get()]
        self.rows = (side['projects'], side['chats'], side['report']['turns'])[self.group.current()]
        self.offset = 0
        self.page(0)

    def drill(self, event=None):
        if not self.report or not self.tree.selection() or self.group.current() == 2:
            return
        name = self.rows[int(self.tree.selection()[0])]['name']
        field = ('project', 'thread')[self.group.current()]
        self.rows = [r for r in self.report[self.which.get()]['report']['turns'] if r[field] == name]
        self.group.current(2)
        self.offset = 0
        self.page(0)

    def page(self, step):
        if not self.report:
            return
        if 0 <= self.offset + PAGE * step < len(self.rows):
            self.offset += PAGE * step
        self.tree.delete(*self.tree.get_children())
        end = min(len(self.rows), self.offset + PAGE)
        self.position.set(f'  {self.offset+1}–{end} / {len(self.rows)}' if end else '  Нет данных')
        for i in range(self.offset, end):
            row = self.rows[i]
            self.tree.insert('', 'end', iid=str(i), values=(
                number(row['credits']), row['responses'], row.get('turns', 1), row['new_input_tokens'],
                row['cached_input_tokens'], row['output_tokens'], row.get('name') or row.get('turn')))
        if end:
            self.tree.selection_set(str(self.offset))
        self.details()

    def details(self, event=None):
        if not self.tree.selection():
            display(self.info, '')
            return
        r = self.rows[int(self.tree.selection()[0])]
        if 'name' in r:
            display(self.info, r['name'] + '\nДвойной щелчок откроет ходы этой группы.')
            return
        tags = ', '.join(f'{SIGNALS[k][0]} × {v}' for k, v in r['signals'].items())
        display(self.info, '\n'.join([
            f"{r['project']} · {r['thread']} · {r['turn']}",
            f"{r['start']} — {r['end']} · {r['method']} · " + (', '.join(r['issues']) or 'без расхождений'),
            (f"{r['kind']} · {', '.join(r['models'])} · MCP {r['calls']} · "
             f"{r['phase']} ({r['evidence']}) · серия {r['series'] or '—'}"),
            tags, 'Выбрана часть хода.' if r['partial_selection'] else '',
        ]))

    def download(self):
        name = filedialog.asksaveasfilename(parent=self, defaultextension='.json',
                                            filetypes=[('JSON', '*.json')])
        if name:
            try:
                write_report(self.report, name)
            except OSError:
                messagebox.showerror('Расходы Codex', 'Не удалось сохранить файл.', parent=self)
