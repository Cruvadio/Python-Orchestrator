"""Exercise the desktop UI with a disposable profile and no live services."""
import json
import tkinter as tk
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from orchestrator_gui import OrchestratorWindow, StatisticsPanel


class DesktopTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        self.root.withdraw()
        self.addCleanup(self.close_window)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        config = Path(temp.name) / 'orchestrator.json'
        config.write_text(json.dumps({'repositories': {
            'first': {'checks': {'unit': ['python'], 'lint': ['ruff']}},
            'second': {'isolation': 'docker', 'container_checks': {'docker': ['test']}},
        }}), encoding='utf-8')
        for cls, method in ((OrchestratorWindow, 'load_history'),
                            (OrchestratorWindow, 'refresh_key_status'),
                            (StatisticsPanel, 'refresh')):
            mock = patch.object(cls, method)
            self.addCleanup(mock.stop)
            mock.start()
        self.app = OrchestratorWindow(self.root, config)
        self.root.update()

    def close_window(self):
        # Child widgets remove their own Tcl commands during destroy().
        for callback in self.root.tk.call('after', 'info'):
            self.root.tk.call('after', 'cancel', callback)
        self.root.destroy()

    def test_sidebar_switches_pages_and_preserves_input(self):
        pages = self.app.pages
        self.assertEqual(pages.heading.cget('text'), 'Новая задача')
        self.assertEqual(len(pages.tabs()), 7)
        self.app.goal.insert('1.0', 'Проверить сборку')
        for page, button in pages.buttons.items():
            button.invoke()
            self.root.update()
            self.assertEqual(pages.select(), page)
            self.assertEqual(pages.heading.cget('text'), pages.tab(page, 'text'))
            self.assertEqual([key for key, btn in pages.buttons.items()
                              if btn.instate(['selected'])], [page])
        pages.select(0)
        self.root.update()
        self.assertEqual(self.app.goal.get('1.0', 'end-1c'), 'Проверить сборку')

    def test_routing_requires_baseline_and_restores_manual_choice(self):
        app = self.app
        app.baseline.set(False)
        for index in (1, 2):
            app.mode.current(index)
            app.change_mode()
            self.assertEqual(app.routing.winfo_manager(), 'grid')
            self.assertTrue(app.baseline_box.instate(['disabled', 'selected']))
            self.assertTrue(app.model.instate(['disabled']))
        app.mode.current(0)
        app.change_mode()
        self.assertFalse(app.routing.winfo_manager())
        self.assertTrue(app.baseline_box.instate(['!disabled', '!selected']))
        self.assertTrue(app.model.instate(['readonly', '!disabled']))

    def test_repository_resets_file_scope_and_checkboxes(self):
        app = self.app
        self.assertEqual(list(app.checks), ['unit', 'lint'])
        app.chosen_files = ['example.py']
        app.chosen_ref = 'base'
        app.repo.current(1)
        app.refresh_checks()
        self.assertIsNone(app.chosen_ref)
        self.assertIsNone(app.chosen_files)
        self.assertEqual(list(app.checks), ['docker'])
        self.assertTrue(app.checks['docker'].get())
        app.select_repository({}, '')
        self.assertTrue(app.choose_files.instate(['disabled']))
        self.assertFalse(app.checks)
        app.submit.invoke()
        self.assertIn('Заполни задачу', app.status.cget('text'))
