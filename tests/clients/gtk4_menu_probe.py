"""Export window and application actions from a real GTK 4 Wayland window."""
import gi

gi.require_version('Gtk', '4.0')
from gi.repository import Gio, GLib, Gtk


class MenuProbe(Gtk.Application):
    def __init__(self):
        super().__init__(application_id='org.luma.Gtk4MenuProbe')

    def do_startup(self):
        Gtk.Application.do_startup(self)
        self.layout = Gio.SimpleAction.new_stateful('layout', GLib.VariantType.new('s'), GLib.Variant('s', 'wide'))
        self.layout.connect('notify::state', self.update_title)
        self.add_action(self.layout)
        view, tools, menu = Gio.Menu(), Gio.Menu(), Gio.Menu()
        view.append('Show grid', 'win.grid')
        view.append('Wide layout', 'app.layout::wide')
        view.append('Compact layout', 'app.layout::compact')
        tools.append_submenu('View', view)
        menu.append_submenu('Tools', tools)
        self.set_menubar(menu)

    def do_activate(self):
        if self.get_active_window():
            self.get_active_window().present()
            return
        self.window = Gtk.ApplicationWindow(application=self, default_width=520, default_height=320,
                                            show_menubar=True)
        self.grid = Gio.SimpleAction.new_stateful('grid', None, GLib.Variant('b', False))
        self.grid.connect('notify::state', self.update_title)
        self.window.add_action(self.grid)
        self.window.set_child(Gtk.Label(label='GTK 4 application menu'))
        self.update_title()
        self.window.present()

    def update_title(self, *_):
        grid = 'on' if self.grid.get_state().get_boolean() else 'off'
        self.window.set_title(f'GTK 4 menu · grid {grid} · {self.layout.get_state().get_string()}')


if __name__ == '__main__':
    raise SystemExit(MenuProbe().run(None))
