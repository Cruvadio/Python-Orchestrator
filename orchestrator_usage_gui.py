"""Read-only local usage panel. No session access until explicitly requested."""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from orchestrator_usage import KINDS, Reader, window, write_report


class UsagePanel(ttk.Frame):
    def __init__(self, parent, config):
        super().__init__(parent, padding=8)
        self.jobs = config.parent / '.orchestrator/mcp-jobs'
        self.sessions = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'sessions'
        self.bindings = None
        self.report = None
        self.queue = Queue()
        now = datetime.now().astimezone().replace(microsecond=0)
        self.start = tk.StringVar(value=(now - timedelta(days=7)).isoformat())
        self.end = tk.StringVar(value=now.isoformat())
        self.exclude = tk.StringVar()
        bar = ttk.Frame(self)
        bar.pack(fill='x')
        for label, variable in [('С', self.start), ('До, исключая', self.end)]:
            ttk.Label(bar, text=label).pack(side='left', padx=4)
            ttk.Entry(bar, textvariable=variable, width=28).pack(side='left', fill='x', expand=True)
        self.reload = ttk.Button(bar, text='Рассчитать', command=self.refresh)
        self.reload.pack(side='left', padx=4)
        self.save = ttk.Button(bar, text='Экспорт JSON', state='disabled', command=self.download)
        self.save.pack(side='left')
        fields = ttk.Frame(self)
        fields.pack(fill='x', pady=6)
        self.filters = {}
        for col, (name, label) in enumerate((
                ('project', 'Проект'), ('thread', 'Чат'), ('model', 'Модель'), ('kind', 'Источник'))):
            fields.columnconfigure(col, weight=1)
            ttk.Label(fields, text=label).grid(row=0, column=col, sticky='w')
            box = ttk.Combobox(fields, width=15, values=[''])
            box.grid(row=1, column=col, sticky='ew', padx=2)
            self.filters[name] = box
        extra = ttk.Frame(self)
        extra.pack(fill='x')
        ttk.Label(extra, text='Исключить ID чатов через запятую').pack(side='left')
        ttk.Entry(extra, textvariable=self.exclude).pack(side='left', expand=True, fill='x', padx=6)
        self.link_button = ttk.Button(extra, text='Связи из JSON…', command=self.select_bindings)
        self.link_button.pack(side='left')
        self.status = tk.StringVar(value='Нажмите «Рассчитать» для чтения локальных журналов Codex.')
        ttk.Label(self, textvariable=self.status, wraplength=760).pack(fill='x', pady=8)
        table = ttk.Frame(self)
        table.pack(fill='both', expand=True)
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        columns = [('Кредиты', 80), ('Новый вход', 88), ('Кэш', 75), ('Выход', 70),
                   ('Повторы', 68), ('Сек.', 60), ('Сверка', 115), ('Тип', 65),
                   ('Модель', 110), ('Ход', 260), ('Чат', 260), ('Проект', 230)]
        self.tree = ttk.Treeview(table, columns=[k for k, _ in columns], show='headings',
                                 height=7, selectmode='browse')
        for label, width in columns:
            self.tree.heading(label, text=label)
            self.tree.column(label, width=width, stretch=False)
        self.tree.grid(row=0, column=0, sticky='nsew')
        for axis, side in [('y', 'vertical'), ('x', 'horizontal')]:
            scroll = ttk.Scrollbar(table, orient=side, command=getattr(self.tree, axis + 'view'))
            scroll.grid(row=int(axis == 'x'), column=int(axis == 'y'), sticky='nsew')
            self.tree.configure(**{axis + 'scrollcommand': scroll.set})
        self.tree.bind('<<TreeviewSelect>>', self.details)
        self.info = tk.Text(self, height=10, width=50, wrap='word', state='disabled')
        self.info.pack(fill='both', pady=6)

    def select_bindings(self):
        if self.bindings:
            self.bindings = None
            self.link_button.configure(text='Связи из JSON…')
        else:
            name = filedialog.askopenfilename(parent=self, filetypes=[('JSON', '*.json')])
            if name:
                self.bindings = Path(name)
                self.link_button.configure(text='Убрать связи')

    def refresh(self):
        self.reload.configure(state='disabled')
        self.save.configure(state='disabled')
        self.status.set('Читаю локальные журналы…')
        start, end = self.start.get(), self.end.get()
        excluded = [s.strip() for s in self.exclude.get().split(',')]
        filters = {key: box.get() for key, box in self.filters.items()}
        bindings = self.bindings

        def load():
            try:
                window(start, end)
                links = json.loads(bindings.read_bytes()) if bindings else []
                reader = Reader.load(self.sessions)
                result = reader.report(start, end, jobs=self.jobs, bindings=links,
                                       exclude=excluded, **filters)
                turns = reader.turns.values()
                choices = dict(kind=KINDS, project=sorted({t.project for t in turns}),
                               thread=sorted({t.thread for t in turns}),
                               model=sorted({m for t in turns for m in t.models}))
                self.queue.put((result, choices))
            except Exception:
                self.queue.put((None, None))

        Thread(target=load, daemon=True).start()
        self.after(80, self.receive)

    def receive(self):
        try:
            self.report, choices = self.queue.get_nowait()
        except Empty:
            self.after(80, self.receive)
            return
        self.reload.configure(state='normal')
        self.tree.delete(*self.tree.get_children())
        if self.report is None:
            self.status.set('Ошибка чтения. Проверьте каталог сессий, JSON и даты с часовым поясом.')
            self.show('')
            return
        for key, box in self.filters.items():
            box.configure(values=['', *choices[key]])
        self.save.configure(state='normal')
        report = self.report
        totals = report['totals']
        ops = report['operations']['summary']
        status = 'Сверено' if report['complete'] else 'НЕПОЛНЫЕ ДАННЫЕ'
        self.status.set(
            f"{status} · {len(report['turns'])} ходов · {totals['credits']:.5f} расч. кредитов · "
            f"новый вход {totals['new_input_tokens']} · кэш {totals['cached_input_tokens']} · "
            f"выход {totals['output_tokens']}\nMCP {ops['calls']} (без хода {ops['unbound_calls']}) · "
            f"попыток {ops['attempts']} · ревью CLI {ops['review_turns']} "
            f"({ops['review_credits']:.5f} кр. отдельно) · без серии {ops['unbound_credits']:.5f} кр.")
        for i, row in enumerate(report['turns']):
            seconds = row['duration_seconds']
            self.tree.insert('', 'end', iid=str(i), values=(
                f"{row['credits']:.6f}", row['new_input_tokens'], row['cached_input_tokens'],
                row['output_tokens'], row['repeated_polls'], '-' if seconds is None else round(seconds, 1),
                'Неполно' if row['issues'] else 'Дельты' if row['method'] == 'deltas' else 'Сверено',
                row['kind'], ', '.join(row['models']), row['turn'], row['thread'], row['project']))
        if report['turns']:
            self.tree.selection_set('0')
        self.details()

    def details(self, event=None):
        if not self.report:
            return
        lines = []
        if self.tree.selection():
            row = self.report['turns'][int(self.tree.selection()[0])]
            lines.extend([
                f"{row['project']} · {row['thread']} · {row['turn']}",
                f"{row['start']} — {row['end']} · {row['method']} · "
                + (', '.join(row['issues']) or 'без расхождений'),
                f"Ответов {row['responses']} · опросов по признакам {row['polling']} · "
                f"MCP {row['calls']} · {row['phase']} ({row['evidence']}) · серия {row['series'] or '—'}",
            ])
            if row['partial_selection']:
                lines.append('Выбрана часть хода. Длительность и сверка относятся ко всему ходу.')
        lines.extend(f"{i['start']} — {i['end']} · {i['reason']}" for i in self.report['issues'])
        for item in self.report['operations']['series']:
            lines.append(f"{item['kind']} {item['id']} · попыток {item['attempts']} · "
                         f"API {item['proxy_rub']} ₽ · ожидание {item['measured_wait_seconds']} с · "
                         f"оценка фаз, с {item['inferred_seconds']}")
        self.show('\n'.join(lines))

    def show(self, text):
        self.info.configure(state='normal')
        self.info.delete('1.0', 'end')
        self.info.insert('1.0', text)
        self.info.configure(state='disabled')

    def download(self):
        name = filedialog.asksaveasfilename(parent=self, defaultextension='.json',
                                            filetypes=[('JSON', '*.json')])
        if name:
            try:
                write_report(self.report, name)
            except OSError:
                messagebox.showerror('Расходы Codex', 'Не удалось сохранить файл.', parent=self)
