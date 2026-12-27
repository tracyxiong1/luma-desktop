"""Real GTK 3 client fixture: entry, transient dialog and a popup menu."""
import json
import os
from pathlib import Path
import sys
import time

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GdkPixbuf, Gtk, Gio, GLib


class Probe(Gtk.Application):
    def __init__(self):
        self.menu_fixture = os.environ.get('LUMA_GTK_MENU_FIXTURE') == '1'
        flags = Gio.ApplicationFlags.FLAGS_NONE if self.menu_fixture else Gio.ApplicationFlags.NON_UNIQUE
        super().__init__(application_id="org.luma.GtkProbe", flags=flags)
        self.connect("activate", self.activate_probe)
        self.dialog = None
        self.preedit = ''

    def activate_probe(self, _app):
        self.title = os.environ.get("LUMA_GTK_TITLE", "Luma GTK Probe")
        if self.menu_fixture:
            tools = Gio.Menu()
            item = Gio.MenuItem.new('Apply Sample', None)
            item.set_action_and_target_value('win.apply', GLib.Variant('s', 'sample-target'))
            tools.append_item(item)
            advanced = Gio.Menu()
            advanced.append('Finish Sample', 'win.finish')
            tools.append_submenu('Advanced', advanced)
            menu = Gio.Menu()
            root = Gio.MenuItem.new_submenu('Tools', tools)
            root.set_detailed_action('win.tools')
            menu.append_item(root)
            self.set_menubar(menu)
        self.window = Gtk.ApplicationWindow(application=self, title=self.title)
        if self.menu_fixture:
            finish = Gio.SimpleAction.new('finish', None)
            finish.set_enabled(False)
            finish_count = 0
            def finish_sample(*_):
                nonlocal finish_count
                finish_count += 1
                self.window.set_title(f'GTK menu finished {finish_count}')
            finish.connect('activate', finish_sample)
            apply = Gio.SimpleAction.new('apply', GLib.VariantType.new('s'))
            def apply_sample(_action, parameter):
                self.window.set_title('GTK menu applied '+parameter.get_string())
                finish.set_enabled(True)
            apply.connect('activate', apply_sample)
            self.window.add_action(apply)
            self.window.add_action(finish)
            tools_action = Gio.SimpleAction.new('tools', None)
            self.window.add_action(tools_action)
            toggle = Gio.SimpleAction.new('toggle-tools', None)
            toggle.connect('activate', lambda *_: tools_action.set_enabled(not tools_action.get_enabled()))
            self.window.add_action(toggle)
            revise = Gio.SimpleAction.new('revise-menu', None)
            def revise_menu(*_):
                advanced.remove(0)
                advanced.append('Replacement Sample', 'win.finish')
            revise.connect('activate', revise_menu)
            self.window.add_action(revise)
            show_menu = Gio.SimpleAction.new('show-menu', GLib.VariantType.new('b'))
            def show_menu_changed(_action, parameter):
                if parameter.get_boolean():
                    if not menu.get_n_items():
                        menu.append_item(root)
                else:
                    menu.remove_all()
            show_menu.connect('activate', show_menu_changed)
            self.window.add_action(show_menu)
        size = os.environ.get('LUMA_GTK_DEFAULT_SIZE', '540x360').split('x')
        self.window.set_default_size(*map(int, size))
        if minimum := os.environ.get('LUMA_GTK_MIN_SIZE'):
            geometry = Gdk.Geometry()
            geometry.min_width, geometry.min_height = map(int, minimum.split('x'))
            self.window.set_geometry_hints(None, geometry, Gdk.WindowHints.MIN_SIZE)
        header = Gtk.HeaderBar(title=self.title, show_close_button=True)
        self.window.set_titlebar(header)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16, margin=24)
        self.window.add(box)
        box.pack_start(Gtk.Label(label="GTK 3 · " + os.environ.get("GDK_BACKEND", ""), xalign=0), False, False, 0)
        self.entry = Gtk.Entry(placeholder_text="Type here")
        self.entry.connect("changed", self.record)
        self.entry.connect('preedit-changed', self.preedit_changed)
        box.pack_start(self.entry, False, False, 0)
        second_entry = os.environ.get('LUMA_GTK_SECOND_ENTRY')
        if second_entry in ('1', 'password'):
            self.second_entry = Gtk.Entry(placeholder_text='Second input')
            if second_entry == 'password':
                self.second_entry.set_visibility(False)
                self.second_entry.set_input_purpose(Gtk.InputPurpose.PASSWORD)
                self.entry.connect('notify::has-focus', self.record)
                self.second_entry.connect('notify::has-focus', self.record)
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
        if os.environ.get('LUMA_GTK_FILE_DRAG') or os.environ.get('LUMA_GTK_FILE_DRAG_PATH'):
            self.setup_file_drag(box)
            self.window.connect('size-allocate', lambda *_: GLib.idle_add(self.record_geometry))
        self.window.show_all()
        GLib.timeout_add(100, self.record_geometry)
        if os.environ.get('GDK_BACKEND') == 'x11' and (directory := os.environ.get('LUMA_X11_WINDOW_CONTROL')):
            sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
            from x11_test_client import window_control
            GLib.timeout_add(20, window_control(directory))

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

    def setup_file_drag(self, box):
        self.file_drops = 0
        self.file_drags_finished = 0
        self.file_drags_started = 0
        self.file_drag_reads = 0
        self.file_drag_accepted = False
        self.file_drop_active = False
        self.file_drop_ready = False
        self.file_drop_data = ''
        self.x11_status = ([] if os.environ.get('LUMA_GTK_X11_STATUS') == '1'
                           and os.environ.get('GDK_BACKEND') == 'x11' else None)
        targets = [Gtk.TargetEntry.new('text/uri-list', 0, 0)]
        for attribute, label in (('file_drag_source', 'Drag local files'), ('file_drop_target', 'Drop local files')):
            area = Gtk.EventBox()
            area.set_size_request(-1, 42)
            area.add(Gtk.Label(label=label))
            box.pack_start(area, False, False, 0)
            setattr(self, attribute, area)
        self.file_drag_source.drag_source_set(Gdk.ModifierType.BUTTON1_MASK, targets, Gdk.DragAction.COPY)
        if os.environ.get('LUMA_GTK_REPORT_FILE_PRESSES') == '1':
            self.file_drag_presses = 0
            self.file_drag_source.connect('event-after', self.file_source_event)
        self.file_drag_source.connect('drag-begin', self.start_file_drag)
        self.file_drag_source.connect('drag-data-get', self.send_files)
        self.file_drag_source.connect('drag-end', self.finish_file_drag)
        self.file_drop_target.drag_dest_set(Gtk.DestDefaults.ALL, targets, Gdk.DragAction.COPY)
        self.file_drop_target.connect('drag-motion', self.file_drag_motion)
        self.file_drop_target.connect('drag-leave', self.file_drag_leave)
        self.file_drop_target.connect('drag-data-received', self.receive_files)

    def file_source_event(self, _widget, event):
        if event.type == Gdk.EventType.BUTTON_PRESS and event.get_button() == (True, 1):
            self.file_drag_presses += 1
            self.record()

    def start_file_drag(self, _widget, context):
        path = os.environ.get('LUMA_GTK_FILE_DRAG_PATH')
        self.file_drag_payload = (Path(path).read_bytes() if path
                                  else os.environ['LUMA_GTK_FILE_DRAG'].encode('ascii'))
        self.file_drags_started += 1
        self.file_drag_accepted = False
        if os.environ.get('LUMA_GTK_REPORT_DRAG_ICON') == '1':
            gi.require_version('GdkX11', '3.0')
            from gi.repository import GdkX11

            icon = context.get_drag_window()
            self.file_drag_icon = icon.get_xid() if isinstance(icon, GdkX11.X11Window) else None
        context.connect('action-changed', self.file_drag_action_changed)
        self.record()

    def file_drag_action_changed(self, _context, action):
        self.file_drag_accepted = action == Gdk.DragAction.COPY
        self.record()

    def send_files(self, _widget, _context, selection, _info, _time):
        selection.set(selection.get_target(), 8, self.file_drag_payload)
        self.file_drag_reads += 1
        self.record()

    def finish_file_drag(self, *_):
        self.file_drag_accepted = False
        self.file_drags_finished += 1
        self.record()

    def file_drag_motion(self, widget, context, _x, _y, _time):
        self.file_drop_active = True
        if self.x11_status is not None:
            # Observe GTK's own action. Never request data or send drag_status.
            row = dict(motion_ns=time.monotonic_ns(), initial_copy=context.get_selected_action() == Gdk.DragAction.COPY)
            self.x11_status.append(row)
            del self.x11_status[:-32]

            def after_motion():
                if not self.file_drop_active or self.x11_status[-1] is not row:
                    return False
                _, left, top = widget.get_window().get_origin()
                widget.get_display().sync()
                # The round trip covers this client's requests, not XWM dispatch.
                if self.file_drop_active and self.x11_status[-1] is row:
                    action = context.get_selected_action()
                    row.update(sync_ns=time.monotonic_ns(), point=[left+_x, top+_y],
                               copy=action == Gdk.DragAction.COPY, action=int(action))
                    self.record()
                return False

            GLib.idle_add(after_motion)
        self.record()
        if self.file_drops and os.environ.get('LUMA_GTK_CHECK_ENTRY') == '1':
            # drag-motion runs before GTK's default handler. Let that
            # handler negotiate the action, then wait for the server to
            # process it before reporting readiness to the test driver.
            def negotiated():
                widget.get_display().sync()
                if self.file_drop_active and context.get_selected_action() == Gdk.DragAction.COPY:
                    self.file_drop_ready = True
                    self.record()
                return False

            GLib.idle_add(negotiated)
        return False

    def file_drag_leave(self, *_):
        if self.x11_status:
            self.x11_status[-1]['leave_ns'] = time.monotonic_ns()
        self.file_drop_ready = False
        self.file_drop_active = False
        self.record()

    def receive_files(self, _widget, _context, _x, _y, selection, _info, _time):
        payload = selection.get_data()
        if payload:
            self.file_drops += 1
            self.file_drop_data = bytes(payload).decode('ascii')
        self.record()

    def open_dialog(self, _button, *, parent=None):
        self.dialog = Gtk.Dialog(title=self.title + " Dialog",
                                 transient_for=self.window if parent is None else parent, modal=True)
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

    def recorded_state(self):
        data = {"text": self.entry.get_text(), "preedit": self.preedit, "selection": self.combo.get_active_text(),
                "dialog_open": self.dialog is not None,
                "dialog_text": self.dialog_entry.get_text() if self.dialog else ""}
        if hasattr(self, 'second_entry'):
            data['second_text'] = self.second_entry.get_text()
            if not self.second_entry.get_visibility():
                data['focused_entry'] = ('entry' if self.entry.has_focus() else
                                         'second_entry' if self.second_entry.has_focus() else None)
        if hasattr(self, 'image'):
            data['image_pastes'] = self.image_pastes
        if hasattr(self, 'file_drop_target'):
            data.update(file_drops=self.file_drops, file_drags_finished=self.file_drags_finished,
                        file_drags_started=self.file_drags_started,
                        file_drag_accepted=self.file_drag_accepted, file_drag_reads=self.file_drag_reads,
                        file_drop_active=self.file_drop_active, file_drop_ready=self.file_drop_ready,
                        file_drop_data=self.file_drop_data)
        if getattr(self, 'x11_status', None) is not None:
            data['x11_status'] = self.x11_status
        if hasattr(self, 'file_drag_presses'):
            data['file_drag_presses'] = self.file_drag_presses
        if hasattr(self, 'file_drag_icon'):
            data['file_drag_icon'] = self.file_drag_icon
        return data

    def record(self, *_):
        destination = Path(os.environ["LUMA_GTK_STATE_LOG"])
        temporary = destination.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.recorded_state()))
        temporary.replace(destination)

    def preedit_changed(self, _entry, text):
        self.preedit = text
        self.record()

    def record_geometry(self):
        data = {}
        if hasattr(self, 'file_drag_source'):
            data['window_size'] = list(self.window.get_size())
        widgets = [("entry", self.entry), ("dialog_button", self.dialog_button), ("combo", self.combo)]
        if hasattr(self, 'second_entry'):
            widgets.append(('second_entry', self.second_entry))
        if hasattr(self, 'file_drop_target'):
            widgets.extend([('file_drag_source', self.file_drag_source), ('file_drop_target', self.file_drop_target)])
        for name, widget in widgets:
            point = widget.translate_coordinates(self.window, 0, 0)
            allocation = widget.get_allocation()
            data[name] = [point[0], point[1], allocation.width, allocation.height]
        destination = Path(os.environ["LUMA_GTK_GEOMETRY_LOG"])
        temporary = destination.with_suffix('.tmp')
        temporary.write_text(json.dumps(data))
        temporary.replace(destination)
        self.record()
        return False


if __name__ == '__main__':
    sys.exit(Probe().run(sys.argv))
