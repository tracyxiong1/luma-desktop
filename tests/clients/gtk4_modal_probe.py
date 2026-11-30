"""Drive public GTK 4 modal and transient APIs while recording actual entry input."""
import json
import os
from pathlib import Path
import sys

import gi

gi.require_version('Gtk', '4.0')
from gi.repository import GLib, Gtk


class ModalProbe(Gtk.Application):
    def __init__(self):
        super().__init__(application_id='org.luma.Gtk4ModalProbe')
        self.path = Path(os.environ['LUMA_GTK4_MODAL_STATE'])
        self.windows = {}
        self.entries = {}
        self.sequence = 0

    def do_activate(self):
        self.open('Parent')
        self.open('Other')
        if os.environ.get('LUMA_GTK4_MODAL_EARLY') == '1':
            self.open('Dialog', parent='Parent')
        GLib.io_add_watch(sys.stdin, GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP, self.command)
        self.record()

    def open(self, name, parent=None):
        dialog = name == 'Dialog'
        window = Gtk.ApplicationWindow(application=self, title='GTK 4 Modal ' + name,
                                       default_width=294 if dialog else 500,
                                       default_height=170 if dialog else 290)
        entry = Gtk.Entry(margin_start=18, margin_top=14, width_chars=18,
                          halign=Gtk.Align.START, valign=Gtk.Align.START)
        window.set_child(entry)
        window.set_focus(entry)
        self.windows[name] = window
        self.entries[name] = entry
        entry.connect('changed', self.record)
        if dialog:
            window.set_transient_for(self.windows[parent])
            window.set_modal(True)
        window.present()

    def command(self, _source, _condition):
        line = sys.stdin.readline()
        if not line:
            self.quit()
            return False
        request = json.loads(line)
        action = request['action']
        name = request.get('window', 'Dialog')
        if action == 'open':
            self.open('Dialog', parent=request['parent'])
        elif action == 'parent':
            self.windows[name].set_transient_for(self.windows.get(request['parent']))
        elif action == 'modal':
            self.windows[name].set_modal(request['enabled'])
        elif action == 'show':
            self.windows[name].present()
        elif action == 'hide':
            self.windows[name].set_visible(False)
        elif action == 'close':
            window = self.windows.pop('Dialog')
            self.entries.pop('Dialog')
            window.destroy()
        else:
            raise ValueError(action)
        self.sequence = request['sequence']
        self.record()
        return True

    def record(self, *_):
        dialog = self.windows.get('Dialog')
        parent = dialog.get_transient_for() if dialog else None
        state = {
            'sequence': self.sequence,
            'gtk_version': [Gtk.get_major_version(), Gtk.get_minor_version(), Gtk.get_micro_version()],
            'text': {name: entry.get_text() for name, entry in self.entries.items()},
            'dialog_parent': next((name for name, window in self.windows.items() if window is parent), None),
            'modal': dialog.get_modal() if dialog else False,
        }
        pending = self.path.with_suffix('.pending')
        pending.write_text(json.dumps(state))
        pending.replace(self.path)


if __name__ == '__main__':
    raise SystemExit(ModalProbe().run(None))
