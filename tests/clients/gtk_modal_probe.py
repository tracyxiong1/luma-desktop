#!/usr/bin/env python3
"""GTK fixture with explicit test-only modal/lifecycle commands on stdin."""
import json
import sys

from gtk_probe import Probe, GLib, Gtk


class ModalProbe(Probe):
    def __init__(self):
        super().__init__()
        self.sequence = 0
        GLib.io_add_watch(sys.stdin, GLib.IO_IN | GLib.IO_HUP, self.command)

    def command(self, _source, _condition):
        line = sys.stdin.readline()
        if not line:
            self.quit()
            return False
        request = json.loads(line)
        if request['op'] == 'modal':
            self.dialog.set_modal(request['enabled'])
        elif request['op'] == 'parent':
            self.dialog.set_transient_for(self.window if request['enabled'] else None)
        elif request['op'] == 'prepare_parent':
            self.independent = Gtk.ApplicationWindow(application=self, title='Luma GTK Independent')
            self.independent.set_default_size(300, 220)
            if request.get('nested'):
                self.nested_group = Gtk.WindowGroup()
                self.nested_group.add_window(self.window)
                self.independent.set_transient_for(self.window)
                self.independent.set_modal(True)
            if request.get('layout') == 'maximize':
                self.independent.maximize()
            elif request.get('layout') == 'fullscreen':
                self.independent.fullscreen()
            self.independent.show_all()
        elif request['op'] == 'replace_parent':
            self.dialog.set_transient_for(self.independent)
        elif request['op'] == 'close_independent':
            self.independent.destroy()
        elif request['op'] == 'hide_independent':
            self.independent.hide()
        elif request['op'] == 'unrealize_independent':
            self.independent.unrealize()
        elif request['op'] == 'hide':
            self.dialog.hide()
        elif request['op'] == 'show':
            self.dialog.show_all()
        elif request['op'] == 'close':
            self.close_dialog()
        elif request['op'] == 'geometry':
            self.record_geometry()
        elif request['op'] == 'open':
            self.open_dialog(None, parent=self.independent if request.get('nested') else None)
        elif request['op'] == 'hide_parent':
            self.window.hide()
        elif request['op'] == 'show_parent':
            self.window.show_all()
        elif request['op'] == 'deiconify':
            self.window.deiconify()
        elif request['op'] == 'layout':
            {'maximize': self.window.maximize, 'unmaximize': self.window.unmaximize,
             'fullscreen': self.window.fullscreen, 'unfullscreen': self.window.unfullscreen}[request['mode']]()
        elif request['op'] == 'minimize':
            self.window.iconify()
        else:
            raise ValueError(request)
        self.sequence = request['sequence']
        self.record()
        return True

    def recorded_state(self):
        data = super().recorded_state()
        data.update(sequence=self.sequence, modal=self.dialog.get_modal() if self.dialog else False,
                    dialog_visible=self.dialog.is_visible() if self.dialog else False,
                    dialog_transient_parent=self.dialog.get_transient_for() is not None if self.dialog else False)
        return data


raise SystemExit(ModalProbe().run(sys.argv))
