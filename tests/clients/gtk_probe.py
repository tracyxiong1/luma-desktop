"""Real GTK 3 client fixture: entry, transient dialog and a popup menu."""
import json
import os
from pathlib import Path
import sys

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GdkPixbuf, Gtk, Gio, GLib


class Probe(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="org.luma.GtkProbe", flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.connect("activate", self.activate_probe)
        self.dialog = None
        self.preedit = ''

    def activate_probe(self, _app):
        self.title = os.environ.get("LUMA_GTK_TITLE", "Luma GTK Probe")
        self.window = Gtk.ApplicationWindow(application=self, title=self.title)
        self.window.set_default_size(540, 360)
        header = Gtk.HeaderBar(title=self.title, show_close_button=True)
        self.window.set_titlebar(header)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16, margin=24)
        self.window.add(box)
        box.pack_start(Gtk.Label(label="GTK 3 · " + os.environ.get("GDK_BACKEND", ""), xalign=0), False, False, 0)
        self.entry = Gtk.Entry(placeholder_text="Type here")
        self.entry.connect("changed", self.record)
        self.entry.connect('preedit-changed', self.preedit_changed)
        box.pack_start(self.entry, False, False, 0)
        if os.environ.get('LUMA_GTK_SECOND_ENTRY') == '1':
            self.second_entry = Gtk.Entry(placeholder_text='Second input')
            self.second_entry.connect('changed', self.record)
            box.pack_start(self.second_entry, False, False, 0)
        self.dialog_button = Gtk.Button(label="Open dialog")
        self.dialog_button.connect("clicked", self.open_dialog)
        box.pack_start(self.dialog_button, False, False, 0)
        self.combo = Gtk.ComboBoxText()
        for text in ["First", "Second", "Third"]:
            self.combo.append_text(text)
        self.combo.set_active(0)
        self.combo.connect("changed", self.record)
        box.pack_start(self.combo, False, False, 0)
        if os.environ.get('LUMA_GTK_IMAGE_CLIPBOARD') == '1':
            self.image = Gtk.Image()
            self.pasted_image = None
            self.image_pastes = 0
            box.pack_start(self.image, False, False, 0)
            self.window.connect('key-press-event', self.image_clipboard_key)
        self.window.show_all()
        GLib.timeout_add(100, self.record_geometry)

    def image_clipboard_key(self, window, event):
        if not (event.state & Gdk.ModifierType.CONTROL_MASK):
            return False
        key = Gdk.keyval_to_lower(event.keyval)
        clipboard = Gtk.Clipboard.get_for_display(window.get_display(), Gdk.SELECTION_CLIPBOARD)
        if key == Gdk.KEY_v:
            clipboard.request_image(self.paste_image)
            return True
        if key == Gdk.KEY_c and self.pasted_image is not None:
            clipboard.set_image(self.pasted_image)
            return True
        return False

    def paste_image(self, _clipboard, pixbuf):
        if pixbuf is None:
            return
        self.pasted_image = pixbuf
        destination = Path(os.environ['LUMA_GTK_STATE_LOG']).with_suffix('.png')
        temporary = destination.with_suffix('.tmp')
        pixbuf.savev(str(temporary), 'png', [], [])
        temporary.replace(destination)
        width, height = pixbuf.get_width(), pixbuf.get_height()
        scale = min(220 / width, 105 / height, 1)
        self.image.set_from_pixbuf(pixbuf.scale_simple(max(1, round(width*scale)), max(1, round(height*scale)),
                                                      GdkPixbuf.InterpType.BILINEAR))
        self.image_pastes += 1
        self.record()

    def open_dialog(self, _button):
        self.dialog = Gtk.Dialog(title=self.title + " Dialog", transient_for=self.window, modal=True)
        self.dialog.add_button("Close", Gtk.ResponseType.CLOSE)
        self.dialog_entry = Gtk.Entry(placeholder_text="Dialog input")
        self.dialog_entry.connect("changed", self.record)
        self.dialog.get_content_area().add(self.dialog_entry)
        self.dialog.connect("response", self.close_dialog)
        self.dialog.show_all()
        self.dialog_entry.grab_focus()
        self.record()

    def close_dialog(self, *_):
        self.dialog.destroy()
        self.dialog = None
        self.record()

    def record(self, *_):
        data = {"text": self.entry.get_text(), "preedit": self.preedit, "selection": self.combo.get_active_text(),
                "dialog_open": self.dialog is not None,
                "dialog_text": self.dialog_entry.get_text() if self.dialog else ""}
        if hasattr(self, 'second_entry'):
            data['second_text'] = self.second_entry.get_text()
        if hasattr(self, 'image'):
            data['image_pastes'] = self.image_pastes
        destination = Path(os.environ["LUMA_GTK_STATE_LOG"])
        temporary = destination.with_suffix(".tmp")
        temporary.write_text(json.dumps(data))
        temporary.replace(destination)

    def preedit_changed(self, _entry, text):
        self.preedit = text
        self.record()

    def record_geometry(self):
        data = {}
        widgets = [("entry", self.entry), ("dialog_button", self.dialog_button), ("combo", self.combo)]
        if hasattr(self, 'second_entry'):
            widgets.append(('second_entry', self.second_entry))
        for name, widget in widgets:
            point = widget.translate_coordinates(self.window, 0, 0)
            allocation = widget.get_allocation()
            data[name] = [point[0], point[1], allocation.width, allocation.height]
        Path(os.environ["LUMA_GTK_GEOMETRY_LOG"]).write_text(json.dumps(data))
        self.record()
        return False


if __name__ == '__main__':
    sys.exit(Probe().run(sys.argv))
