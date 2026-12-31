"""Exercise the terminal's actual window logic without GTK, a display or a child process."""
import os
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, NonCallableMock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'


def emit(widget, signal):
    callback, = [callback for (name, callback), _ in widget.connect.call_args_list if name == signal]
    callback(widget)


class TerminalLanguageTests(unittest.TestCase):
    def setUp(self):
        self.gi = MagicMock()
        self.gi.Gtk.Window = NonCallableMock
        with patch.dict(sys.modules, {'gi': Mock(), 'gi.repository': self.gi}), \
                patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
            script = runpy.run_path(str(SCRIPTS / 'luma-terminal.py'))
        self.terminal = script['TerminalWindow'].__init__.__globals__

    def test_shell_without_login_environment(self):
        args = SimpleNamespace(title='Terminal', app_id=self.terminal['APP_ID'])
        app = self.terminal['TerminalApplication']
        lookup = self.gi.Vte.get_user_shell
        with patch.dict(os.environ, SHELL='/bin/custom-shell'):
            self.assertEqual(app({}, args, []).shell, ['/bin/custom-shell'])
            lookup.assert_not_called()
            del os.environ['SHELL']
            lookup.return_value = '/bin/bash'
            self.assertEqual(app({}, args, []).shell, ['/bin/bash'])
            lookup.return_value = None
            self.assertEqual(app({}, args, []).shell, ['/bin/sh'])

    def test_system_language_and_explicit_overrides(self):
        label = self.terminal['window_label']
        self.gi.GLib.get_language_names.return_value = ['zh_CN.UTF-8']
        self.assertEqual(label('New Tab', 'system'), '新建标签页')
        self.assertEqual(label('New Tab', 'en'), 'New Tab')
        self.gi.GLib.get_language_names.return_value = ['en_US.UTF-8']
        self.assertEqual(label('New Tab', 'system'), 'New Tab')
        self.assertEqual(label('New Tab', 'zh-CN'), '新建标签页')

    def test_interactive_window_tabs_and_confirmation(self):
        gtk = self.gi.Gtk
        buttons = {'+': Mock(), '×': Mock()}
        gtk.Button.side_effect = lambda label=None, **kw: buttons.get(label, Mock())
        shell = self.gi.Vte.Terminal.return_value
        shell.spawn_sync.return_value = True, 123
        shell.get_window_title.return_value = None
        shell.get_pty.return_value = None
        tabs = gtk.Notebook.return_value
        tabs.append_page.return_value = 0
        tabs.get_nth_page.return_value = shell
        tabs.get_n_pages.return_value = 1
        dialog = gtk.MessageDialog.return_value
        cancel, close = Mock(), Mock()
        dialog.add_button.side_effect = [cancel, close]
        preference = Mock(return_value=self.terminal['Preferences'](language='zh-CN'))
        self.terminal.update(read_preference=preference, preference_path=Mock(), configure=lambda *_: (80, 24),
                             install_layout_menu=Mock(), TitlebarBlur=Mock())
        args = SimpleNamespace(title='Terminal', app_id=self.terminal['APP_ID'])
        app = self.terminal['TerminalApplication']({'colors': {'background': '000000'}}, args, [])
        self.assertTrue(app.open_window(app.shell, None))
        window, = app.windows
        buttons['+'].get_accessible().set_name.assert_called_with('新建标签页')
        buttons['×'].get_accessible().set_name.assert_called_with('关闭标签页 1')
        caption = gtk.Label.return_value
        caption.set_text.assert_called_with('终端 1')
        self.assertTrue(window.close_requested())
        dialog.set_property.assert_called_with('text', '关闭此终端？')
        dialog.format_secondary_text.assert_called_with('关闭将终止正在运行的进程。')
        cancel.set_label.assert_called_with('取消')
        close.set_label.assert_called_with('关闭')

        preference.return_value = self.terminal['Preferences'](language='en')
        emit(window.theme_monitor, 'changed')
        buttons['+'].get_accessible().set_name.assert_called_with('New Tab')
        buttons['×'].get_accessible().set_name.assert_called_with('Close Tab 1')
        caption.set_text.assert_called_with('Shell 1')
        dialog.set_property.assert_called_with('text', 'Close this terminal?')
        cancel.set_label.assert_called_with('Cancel')
        close.set_label.assert_called_with('Close')

        emit(dialog, 'destroy')
        dialog.set_property.reset_mock()
        shell.get_window_title.return_value = '  build\nlogs  '
        window.set_language('zh-CN')
        caption.set_text.assert_called_with('1 · build logs')
        dialog.set_property.assert_not_called()
