"""Export window and application actions from a real GTK 4 window."""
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
        grid = Gio.Menu()
        grid_item = Gio.MenuItem.new('Show grid', 'grid')
        grid_item.set_attribute_value('accel', GLib.Variant('s', '<Primary><Shift>m'))
        grid.append_item(grid_item)
        grid_section = Gio.MenuItem.new_section(None, grid)
        grid_section.set_attribute_value('action-namespace', GLib.Variant('s', 'win'))
        view.append_item(grid_section)
        layout = Gio.Menu()
        layout.append('Wide layout', 'layout::wide')
        layout.append('Compact layout', 'layout::compact')
        layout_section = Gio.MenuItem.new_section(None, layout)
        layout_section.set_attribute_value('action-namespace', GLib.Variant('s', 'app'))
        view.append_item(layout_section)
        for label, action, condition in (
            ('Enable-only action', 'win.gated', 'action-disabled'),
            ('Registered-only action', 'win.optional', 'action-missing'),
        ):
            item = Gio.MenuItem.new(label, action)
            item.set_attribute_value('hidden-when', GLib.Variant('s', condition))
            view.append_item(item)
        tools.append_submenu('View', view)
        menu.append_submenu('Tools', tools)
        commands, items = Gio.Menu(), Gio.Menu()
        invalid_hint = Gio.MenuItem.new('Unavailable first', 'win.disabled-command')
        invalid_hint.set_attribute_value('accel', GLib.Variant('s', '<Unrecognized>m'))
        commands.append_item(invalid_hint)
        for index in range(1, 17):
            if index == 2:
                items.append('Unavailable between commands', 'win.disabled-command')
            items.append(f'Command {index:02}', f'win.command-{index:02}::{index:02}')
        commands.append_section('Commands list', items)
        commands.append('Unavailable last', 'win.disabled-command')
        menu.append_submenu('Commands', commands)
        self.shared_menu = Gio.Menu()
        self.shared_menu.append('Original shared command', 'shared')
        for label, scope, condition in (('Application tools', 'app', ''),
                                        ('Window tools', 'win', 'action-disabled'),
                                        ('Restricted tools', 'win', 'action-missing')):
            alias = Gio.MenuItem.new_submenu(label, self.shared_menu)
            alias.set_attribute_value('action-namespace', GLib.Variant('s', scope))
            if condition:
                alias.set_action_and_target_value('win.shared-menu-access', None)
                alias.set_attribute_value('hidden-when', GLib.Variant('s', condition))
            menu.append_item(alias)
        self.add_shared_actions(self, 'application')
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
        self.gated_count = 0
        self.gated = Gio.SimpleAction.new('gated', None)
        self.gated.set_enabled(False)
        self.gated.connect('activate', self.gated_activated)
        self.window.add_action(self.gated)
        self.optional = Gio.SimpleAction.new('optional', None)
        self.optional.set_enabled(False)
        visibility = Gio.SimpleAction.new('visibility', GLib.VariantType.new('b'))
        visibility.connect('activate', self.set_visibility)
        self.window.add_action(visibility)
        disabled = Gio.SimpleAction.new('disabled-command', None)
        disabled.set_enabled(False)
        self.window.add_action(disabled)
        self.commands = {}
        for index in range(1, 17):
            name = f'{index:02}'
            command = Gio.SimpleAction.new(f'command-{name}', GLib.VariantType.new('s'))
            command.connect('activate', self.run_command)
            self.window.add_action(command)
            self.commands[name] = command
        updates = Gio.SimpleAction.new('command-enabled', GLib.VariantType.new('(sb)'))
        updates.connect('activate', self.update_enabled)
        self.window.add_action(updates)
        self.add_shared_actions(self.window, 'window')
        self.shared_access = Gio.SimpleAction.new('shared-menu-access', None)
        self.shared_access.set_enabled(False)
        self.window.add_action(self.shared_access)
        replace = Gio.SimpleAction.new('replace-shared-menu', None)
        replace.connect('activate', self.replace_shared_menu)
        self.window.add_action(replace)
        self.window.set_child(Gtk.Label(label='GTK 4 application menu'))
        self.update_title()
        self.window.present()

    def update_title(self, *_):
        grid = 'on' if self.grid.get_state().get_boolean() else 'off'
        self.window.set_title(f'GTK 4 menu · grid {grid} · {self.layout.get_state().get_string()}')

    def gated_activated(self, *_):
        self.gated_count += 1
        self.window.set_title(f'GTK 4 optional action · {self.gated_count}')

    def set_visibility(self, _action, value):
        self.gated.set_enabled(value.get_boolean())
        self.shared_access.set_enabled(value.get_boolean())
        if value.get_boolean():
            self.window.add_action(self.optional)
        else:
            self.window.remove_action('optional')

    def run_command(self, _action, target):
        self.window.set_title('GTK 4 command ' + target.get_string())

    def add_shared_actions(self, group, scope):
        for name in ('shared', 'shared-replacement'):
            action = Gio.SimpleAction.new(name, None)
            action.connect('activate', self.run_shared, scope)
            group.add_action(action)

    def run_shared(self, action, _target, scope):
        self.window.set_title(f'GTK 4 {scope} {action.get_name()}')

    def replace_shared_menu(self, *_):
        self.shared_menu.remove_all()
        self.shared_menu.append('New shared command', 'shared-replacement')

    def update_enabled(self, _action, parameters):
        name, enabled = parameters.unpack()
        targets = self.commands.values() if name == 'all' else (self.commands[name],)
        for command in targets:
            command.set_enabled(enabled)


if __name__ == '__main__':
    raise SystemExit(MenuProbe().run(None))
