#!/usr/bin/env python3
"""Read one verified GTK window's Gio menu and actions."""
from functools import cache
import json
import re
import sys

from gi.repository import Gio, GLib


MAX_ITEMS = 32
MAX_MODELS = 32
MAX_DEPTH = 5
STRING = GLib.VariantType.new('s')


def attribute(model, index, name):
    value = model.get_item_attribute_value(index, name, STRING)
    return value.get_string() if value is not None else ''


@cache
def accelerator_api():
    # GTK 4 can parse and label an accelerator without a display connection.
    try:
        import gi
        gi.require_version('Gtk', '4.0')
        from gi.repository import Gtk
    except (ImportError, ValueError):
        return None
    return Gtk


def shortcut_label(accelerator):
    if not accelerator or len(accelerator) > 128 or not accelerator.isprintable():
        return ''
    gtk = accelerator_api()
    if gtk is None:
        return ''
    valid, key, modifiers = gtk.accelerator_parse(accelerator)
    return gtk.accelerator_get_label(key, modifiers) if valid and key else ''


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
        self.structure = 0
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

    def structure_changed(self, *_):
        self.structure += 1
        self.schedule()

    def walk(self, model, path, seen, actions, namespace='', parent_enabled=True):
        rows = []
        if len(path) >= MAX_DEPTH or model in seen or len(seen) >= MAX_MODELS:
            return rows
        seen.add(model)
        if model not in self.models:
            self.models[model] = model.connect('items-changed', self.structure_changed)
        for index in range(min(MAX_ITEMS, model.get_n_items())):
            if len(actions) == MAX_ITEMS:
                break
            label = re.sub(r'_(.)', r'\1', attribute(model, index, 'label')).strip()[:160]
            item_path = (*path, index)
            section = model.get_item_link(index, 'section')
            submenu = model.get_item_link(index, 'submenu') if section is None else None
            if section is not None or submenu is not None:
                local_namespace = attribute(model, index, 'action-namespace')
                child_namespace = '.'.join(filter(None, (namespace, local_namespace)))
            if section is not None:
                children = self.walk(section, item_path, seen, actions, child_namespace, parent_enabled)
                if children:
                    if label:
                        rows.append(dict(kind='heading', label=label))
                    rows.extend(children)
                continue
            action = attribute(model, index, 'action')
            if submenu is None and (not action or not label):
                continue
            qualified = f'{namespace}.{action}' if namespace else action
            scope, _, name = qualified.partition('.')
            group = self.groups.get(scope)
            target = model.get_item_attribute_value(index, 'target', None)
            info = group.query_action(name) if group is not None and name else None
            valid = info is not None and self.matches_target(info, target)
            sensitive = valid and info.enabled
            hidden_when = attribute(model, index, 'hidden-when')
            if (hidden_when == 'action-missing' and not valid
                    or hidden_when == 'action-disabled' and not sensitive):
                continue
            enabled = parent_enabled and (not action or sensitive)
            if submenu is not None:
                children = self.walk(submenu, item_path, seen, actions, child_namespace, enabled)
                if children:
                    rows.append(dict(kind='submenu', label=label or 'Submenu', enabled=enabled, children=children))
                continue
            if info is None:
                continue
            row = dict(kind='action', label=label, enabled=enabled, action=len(actions))
            if shortcut := shortcut_label(attribute(model, index, 'accel')):
                row['shortcut'] = shortcut
            if valid and info.state is not None:
                if target is not None:
                    row.update(indicator='radio', checked=info.state.equal(target))
                elif info.state.get_type_string() == 'b':
                    row.update(indicator='check', checked=info.state.get_boolean())
            rows.append(row)
            actions.append((item_path, group, name, target, enabled))
        return rows

    @staticmethod
    def matches_target(info, target):
        found, _, expected, _, _, _ = info
        return found and (expected is None and target is None
                          or expected is not None and target is not None and target.is_of_type(expected))

    def refresh(self):
        self.update = 0
        actions, seen = [], set()
        rows = self.walk(self.root, (), seen, actions)
        for model in self.models.keys() - seen:
            model.disconnect(self.models.pop(model))
        if [entry[0] for entry in actions] != [entry[0] for entry in self.actions]:
            self.structure += 1
        self.actions = actions
        self.revision += 1
        print(json.dumps(dict(revision=str(self.revision), structure=str(self.structure), rows=rows)), flush=True)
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
        if (not self.update and request['revision'] == str(self.revision)
                and type(index) is int and 0 <= index < len(self.actions)):
            _, group, name, target, enabled = self.actions[index]
            info = group.query_action(name)
            if enabled and info.enabled and self.matches_target(info, target):
                group.activate_action(name, target)
        return GLib.SOURCE_CONTINUE

    def run(self):
        Gio.bus_watch_name_on_connection(self.connection, self.bus, Gio.BusNameWatcherFlags.NONE,
                                         None, lambda *_: self.loop.quit())
        GLib.io_add_watch(sys.stdin, GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self.read)
        self.schedule()
        self.loop.run()


def verified_exporter(connection, endpoint):
    pid = connection.call_sync(
        'org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'GetConnectionUnixProcessID',
        GLib.Variant('(s)', (endpoint['bus'],)), GLib.VariantType.new('(u)'), Gio.DBusCallFlags.NONE, 1000, None)
    if pid.unpack()[0] != endpoint['pid']:
        return False
    if 'start_ticks' in endpoint:
        # Only Core-bound X11 windows carry this additional identity proof.
        from x11_client_identity import X11IdentityError, process_start_ticks
        try:
            if process_start_ticks(endpoint['pid']) != endpoint['start_ticks']:
                return False
        except X11IdentityError:
            return False
    return True


def main():
    endpoint = json.loads(sys.argv[1])
    connection = Gio.bus_get_sync(Gio.BusType.SESSION)
    if not verified_exporter(connection, endpoint):
        return 2
    Menu(connection, endpoint).run()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
