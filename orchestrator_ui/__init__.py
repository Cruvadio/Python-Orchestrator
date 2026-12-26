"""Shared Tk theme and navigation for the desktop client."""
import tkinter as tk
from pathlib import Path
from tkinter import font, ttk

ASSETS = Path(__file__).parent
INK = '#202940'
MUTED = '#596780'
RAIL = '#181e36'
PAGE = '#f1f3fa'
LINE = '#d7ddea'
ACCENT = '#5946df'
WHITE = '#ffffff'
BOLD = ('Segoe UI', 10, 'bold')


def sprites(root, name):
    sheet = tk.PhotoImage(master=root, file=ASSETS / name)
    images = []
    for y in range(0, sheet.height(), 20):
        icon = tk.PhotoImage(master=root, width=20, height=20)
        icon.tk.call(str(icon), 'copy', str(sheet), '-from', 0, y, 20, y + 20)
        images.append(icon)
    return images


def install_theme(root):
    style = ttk.Style(root)
    style.theme_use('clam')
    for name in ('TkDefaultFont', 'TkTextFont', 'TkHeadingFont', 'TkMenuFont'):
        font.nametofont(name).configure(family='Segoe UI', size=10)
    font.nametofont('TkFixedFont').configure(family='Consolas', size=10)
    root.configure(background=PAGE)
    for kind in ('Text', 'Listbox'):
        root.option_add(f'*{kind}.font', 'TkDefaultFont')
        for key, value in {
            'background': '#fafbff', 'foreground': INK, 'borderWidth': 0,
            'highlightThickness': 1, 'highlightBackground': LINE,
            'highlightColor': ACCENT, 'selectBackground': '#dad6ff',
            'selectForeground': INK, 'insertBackground': INK,
        }.items():
            root.option_add(f'*{kind}.{key}', value)
    root.option_add('*TCombobox*Listbox.background', WHITE)
    root.option_add('*TCombobox*Listbox.highlightThickness', 0)
    root.option_add('*Text.padX', 10)
    root.option_add('*Text.padY', 8)

    root.mark = tk.PhotoImage(master=root, file=ASSETS / 'mark40.png')
    root.iconphoto(True, root.mark)
    root.icons = sprites(root, 'controls.png')

    style.configure('.', background=WHITE, foreground=INK, font='TkDefaultFont',
                    bordercolor=LINE, lightcolor=WHITE, darkcolor=WHITE,
                    focuscolor=ACCENT, troughcolor=PAGE, selectbackground='#e6e3ff',
                    selectforeground=INK)
    style.configure('Page.TFrame', background=PAGE)
    style.configure('Rail.TFrame', background=RAIL)
    style.configure('Rail.TLabel', background=RAIL, foreground=WHITE, font=BOLD)
    style.configure('Title.TLabel', background=PAGE, font=('Segoe UI', 19, 'bold'))
    style.configure('Heading.TLabel', font=('Segoe UI', 12, 'bold'))
    style.configure('Muted.TLabel', foreground=MUTED)
    style.configure('Border.TFrame', background=LINE)
    style.configure('TLabelframe', relief='solid', borderwidth=1)
    style.configure('TLabelframe.Label', font=BOLD, foreground=MUTED)
    style.configure('TButton', padding=(12, 7), anchor='center', relief='flat',
                    background=PAGE, borderwidth=0, focuscolor=ACCENT)
    tiles = root.tiles = sprites(root, 'buttons.png')
    for name, normal, states in (
        ('TButton', 7, [('disabled', 10), ('pressed', 9), ('active', 8)]),
        ('Link.TButton', 11, [('disabled', 11), ('active', 7)]),
        ('Danger.TButton', 11, [('disabled', 11), ('active', 7)]),
        ('Primary.TButton', 0, [('disabled', 3), ('pressed', 2), ('active', 1)]),
        ('Nav.TButton', 4, [('selected', 5), ('active', 6)]),
    ):
        element = name + '.surface'
        style.element_create(element, 'image', tiles[normal],
                             *((state, tiles[i]) for state, i in states), border=7, padding=0)
        style.layout(name, [(element, {'sticky': 'nswe', 'children': [
            ('Button.padding', {'sticky': 'nswe', 'children': [
                ('Button.focus', {'sticky': 'nswe', 'children': [
                    ('Button.label', {'sticky': 'nswe'}),
                ]}),
            ]}),
        ]})])
    style.map('TButton', foreground=[('disabled', '#8993aa')])
    style.configure('Primary.TButton', foreground=WHITE,
                    focuscolor=WHITE, font=BOLD, padding=(18, 9))
    style.map('Primary.TButton', foreground=[('disabled', WHITE)])
    style.configure('Link.TButton', foreground=ACCENT, background=WHITE, padding=(6, 5))
    style.configure('Danger.TButton', foreground='#b53c52', background=WHITE, padding=(6, 5))
    style.configure('Nav.TButton', anchor='w', background=RAIL, foreground='#d3d9ee',
                    focuscolor='#a9a2ff', padding=(12, 12))
    style.map('Nav.TButton', foreground=[('selected', WHITE), ('active', WHITE)])
    style.element_create('Check.indicator', 'image', root.icons[7],
                         ('selected', root.icons[8]), width=26, sticky='w')
    style.layout('TCheckbutton', [
        ('Check.indicator', {'side': 'left'}),
        ('Checkbutton.focus', {'sticky': 'nswe', 'children': [
            ('Checkbutton.label', {'sticky': 'nswe'}),
        ]}),
    ])
    style.map('TCheckbutton', background=[('active', WHITE)],
              foreground=[('active', ACCENT)])
    style.configure('Check.TCheckbutton', wraplength=225)
    for name in ('TCombobox', 'TEntry'):
        style.configure(name, padding=(8, 7), arrowsize=14, arrowcolor=MUTED,
                        fieldbackground='#fafbff', insertcolor=INK)
        style.map(name, fieldbackground=[('disabled', PAGE), ('readonly', '#fafbff')],
                  background=[('readonly', '#fafbff'), ('active', PAGE)],
                  foreground=[('disabled', MUTED), ('readonly', INK)],
                  bordercolor=[('focus', ACCENT), ('active', '#a8b0d7')],
                  lightcolor=[('focus', WHITE)], darkcolor=[('focus', WHITE)])
    style.configure('TNotebook', borderwidth=0, tabmargins=0)
    style.configure('TNotebook.Tab', padding=(12, 8), background=PAGE, expand=0)
    style.map('TNotebook.Tab', background=[('selected', '#e9e6ff')],
              foreground=[('selected', ACCENT)], expand=[('selected', 0)])
    style.layout('Pages.TNotebook.Tab', [])
    style.configure('Pages.TNotebook', background=PAGE, borderwidth=0)
    style.configure('Treeview', rowheight=font.nametofont('TkDefaultFont').metrics(
        'linespace') + 15, background=WHITE, fieldbackground=WHITE)
    style.configure('Treeview.Heading', background=PAGE, foreground=MUTED, font=BOLD,
                    padding=(6, 8), relief='flat')
    style.map('Treeview', background=[('selected', '#e7e5ff')],
              foreground=[('selected', '#312397')])
    for axis in ('Vertical', 'Horizontal'):
        name = f'{axis}.TScrollbar'
        style.layout(name, [(f'{axis}.Scrollbar.trough', {'sticky': 'nswe', 'children': [
            (f'{axis}.Scrollbar.thumb', {'sticky': 'nswe'}),
        ]})])
        style.configure(name, gripcount=0, arrowsize=10, background='#ccd3e5',
                        troughcolor='#fafbff', bordercolor='#fafbff', relief='flat')
        style.map(name, background=[('active', '#a5b0cd')])


def check_list(parent, row):
    canvas = tk.Canvas(parent, width=1, height=48, background=WHITE,
                       highlightthickness=0, yscrollincrement=8)
    canvas.grid(row=row, column=0, columnspan=2, sticky='nsew')
    scroll = ttk.Scrollbar(parent, orient='vertical', command=canvas.yview)
    scroll.grid(row=row, column=1, sticky='nse')
    canvas.configure(yscrollcommand=scroll.set)
    body = ttk.Frame(canvas)
    canvas.create_window(0, 0, anchor='nw', window=body)

    def resize(_event):
        bounds = canvas.bbox('all')
        canvas.configure(scrollregion=bounds)
        if bounds[3] > canvas.winfo_height():
            scroll.grid()
        else:
            scroll.grid_remove()

    def wheel(event):
        if event.widget in (body, canvas) or getattr(event.widget, 'master', None) == body:
            canvas.yview_scroll(-int(event.delta / 40), 'units')

    def reveal(event):
        if getattr(event.widget, 'master', None) != body:
            return
        top = event.widget.winfo_y()
        bottom = top + event.widget.winfo_height()
        if top < canvas.canvasy(0):
            canvas.yview_moveto(top / body.winfo_height())
        elif bottom > canvas.canvasy(canvas.winfo_height()):
            canvas.yview_moveto((bottom - canvas.winfo_height()) / body.winfo_height())

    body.bind('<Configure>', resize)
    canvas.bind('<Configure>', resize)
    parent.winfo_toplevel().bind('<MouseWheel>', wheel, add='+')
    parent.winfo_toplevel().bind('<FocusIn>', reveal, add='+')
    return body


class Workspace(ttk.Notebook):
    """Retain Notebook selection events, including programmatic page changes."""
    def __init__(self, root):
        install_theme(root)
        root.title('Python Orchestrator')
        width = min(1280, root.winfo_screenwidth() - 36)
        height = min(850, root.winfo_screenheight() - 90)
        root.geometry(f'{width}x{height}')
        root.minsize(min(1080, width), min(660, height))
        root.columnconfigure(1, weight=1)
        root.rowconfigure(1, weight=1)
        self.rail = ttk.Frame(root, style='Rail.TFrame', padding=(12, 24))
        self.rail.grid(row=0, column=0, rowspan=2, sticky='ns')
        ttk.Label(self.rail, style='Rail.TLabel', image=root.mark, compound='left',
                  text='   Python\n   Orchestrator').pack(anchor='w', padx=10, pady=(0, 30))
        self.heading = ttk.Label(root, style='Title.TLabel')
        self.heading.grid(row=0, column=1, sticky='w', padx=26, pady=(18, 16))
        super().__init__(root, style='Pages.TNotebook', takefocus=False)
        self.grid(row=1, column=1, sticky='nsew', padx=24, pady=(0, 24))
        self.buttons = {}
        self.bind('<<NotebookTabChanged>>', self.update_nav)

    def navigate(self, pages):
        for index, (page, title) in enumerate(pages):
            self.add(page, text=title)
            if index in (3, 5):
                tk.Frame(self.rail, bg='#333b59', height=1).pack(fill='x', padx=10, pady=14)
            button = ttk.Button(self.rail, style='Nav.TButton', text='   ' + title,
                                image=self.master.icons[index], compound='left',
                                cursor='hand2', command=lambda p=page: self.select(p))
            button.pack(fill='x', pady=2)
            self.buttons[str(page)] = button
        self.select(0)
        self.update_nav()

    def update_nav(self, _event=None):
        current = self.select()
        self.heading.configure(text=self.tab(current, 'text'))
        for page, button in self.buttons.items():
            button.state(['selected' if page == current else '!selected'])
