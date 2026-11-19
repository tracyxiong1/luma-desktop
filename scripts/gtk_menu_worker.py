#!/usr/bin/env python3
"""Read one verified GTK Wayland window's Gio menu and actions."""
import json
import re
import sys

from gi.repository import Gio, GLib


MAX_ITEMS = 32
MAX_MODELS = 32
MAX_DEPTH = 5


class Menu:
    def __init__(self, connection, endpoint):
        self.connection = connection
        self.bus = endpoint['bus']
        self.root = Gio.DBusMenuModel.get(connection, self.bus, endpoint['menu'])
        self.groups = {}
        self.models = {}
        self.loop = GLib.MainLoop()
        self.update = 0
        self.revision = 0
        self.actions = []
        for scope, key in (('app', 'application_actions'), ('win', 'window_actions')):
            if path := endpoint.get(key):
                group = Gio.DBusActionGroup.get(connection, self.bus, path)
                for signal in ('action-added', 'action-removed', 'action-enabled-changed', 'action-state-changed'):
                    group.connect(signal, self.schedule)
                self.groups[scope] = group
                group.list_actions()

    def schedule(self, *_):
        if not self.update:
            self.update = GLib.idle_add(self.refresh)

    def walk(self, model, parents, depth, seen, rows, actions):
        if depth >= MAX_DEPTH or model in seen or len(seen) >= MAX_MODELS:
            return
        seen.add(model)
        if model not in self.models:
            self.models[model] = model.connect('items-changed', self.schedule)
        for index in range(min(MAX_ITEMS, model.get_n_items())):
            if len(rows) == MAX_ITEMS:
                break
            label_value = model.get_item_attribute_value(index, 'label', GLib.VariantType.new('s'))
            label = re.sub(r'_(.)', r'\1', label_value.get_string()).strip()[:160] if label_value else ''
            for key in ('section', 'submenu'):
                if link := model.get_item_link(index, key):
                    self.walk(link, (*parents, label) if label else parents, depth+1, seen, rows, actions)
            action = model.get_item_attribute_value(index, 'action', GLib.VariantType.new('s'))
            if not action or not label or len(rows) == MAX_ITEMS:
                continue
            scope, _, name = action.get_string().partition('.')
            group = self.groups.get(scope)
            if group is None or not name:
                continue
            target = model.get_item_attribute_value(index, 'target', None)
            enabled = self.available(group, name, target)
            rows.append(dict(label=' › '.join((*parents, label))[:240], enabled=enabled))
            actions.append((group, name, target))

    @staticmethod
    def available(group, name, target):
        if not group.has_action(name) or not group.get_action_enabled(name):
            return False
        expected = group.get_action_parameter_type(name)
        return (expected is None and target is None
                or expected is not None and target is not None and target.is_of_type(expected))

    def refresh(self):
        self.update = 0
        rows, actions, seen = [], [], set()
        self.walk(self.root, (), 0, seen, rows, actions)
        for model in self.models.keys() - seen:
            model.disconnect(self.models.pop(model))
        self.actions = actions
        self.revision += 1
        print(json.dumps(dict(revision=str(self.revision), rows=rows)), flush=True)
        return GLib.SOURCE_REMOVE

    def read(self, stream, condition):
        if condition & (GLib.IO_HUP | GLib.IO_ERR):
            self.loop.quit()
            return GLib.SOURCE_REMOVE
        line = stream.readline(4097)
        if not line or len(line) > 4096:
            self.loop.quit()
            return GLib.SOURCE_REMOVE
        request = json.loads(line)
        index = request['index']
        if request['revision'] == str(self.revision) and type(index) is int and 0 <= index < len(self.actions):
            group, name, target = self.actions[index]
            if self.available(group, name, target):
                group.activate_action(name, target)
        return GLib.SOURCE_CONTINUE

    def run(self):
        Gio.bus_watch_name_on_connection(self.connection, self.bus, Gio.BusNameWatcherFlags.NONE,
                                         None, lambda *_: self.loop.quit())
        GLib.io_add_watch(sys.stdin, GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self.read)
        self.schedule()
        self.loop.run()


def main():
    endpoint = json.loads(sys.argv[1])
    connection = Gio.bus_get_sync(Gio.BusType.SESSION)
    pid = connection.call_sync(
        'org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'GetConnectionUnixProcessID',
        GLib.Variant('(s)', (endpoint['bus'],)), GLib.VariantType.new('(u)'), Gio.DBusCallFlags.NONE, 1000, None)
    if pid.unpack()[0] != endpoint['pid']:
        return 2
    Menu(connection, endpoint).run()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
