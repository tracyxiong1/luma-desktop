#!/usr/bin/env python3
"""Read and invoke a verified per-window com.canonical.dbusmenu export."""
import json
import os
import re
import sys

from gi.repository import Gio, GLib

from gtk_menu_worker import verified_exporter


INTERFACE = 'com.canonical.dbusmenu'
PROPERTIES = ('label', 'type', 'enabled', 'visible', 'children-display', 'toggle-type', 'toggle-state')
MAX_DEPTH = 5
MAX_ROWS = 96
MAX_LAYOUT = 128 * 1024
PREPARATION_TIMEOUT_MS = 3000


def read_rows(children, commands, submenus, seen, depth=0):
    rows = []
    if depth >= MAX_DEPTH:
        return rows
    for identity, attributes, children in children:
        if len(seen) >= MAX_ROWS:
            break
        if identity <= 0 or identity in seen:
            continue
        seen.add(identity)
        if attributes.get('visible') is False or attributes.get('type') == 'separator':
            continue
        label = attributes.get('label', '')
        if not isinstance(label, str) or not label.strip():
            continue
        label = re.sub(r'_(.)', r'\1', label).strip()[:160]
        if children or attributes.get('children-display') == 'submenu':
            if attributes.get('enabled') is False:
                continue
            submenus.add(identity)
            rows.append(dict(kind='submenu', label=label, menu_id=identity,
                             children=read_rows(children, commands, submenus, seen, depth+1)))
            continue
        enabled = attributes.get('enabled') is not False
        row = dict(kind='action', label=label, enabled=enabled, action=identity)
        indicator = {'checkmark': 'check', 'radio': 'radio'}.get(attributes.get('toggle-type'))
        if indicator:
            row.update(indicator=indicator, checked=attributes.get('toggle-state') == 1)
        if enabled:
            commands.add(identity)
        rows.append(row)
    return rows


def layout_shape(rows, prepared=None):
    return [(row['kind'], row['label'], row.get('action', row.get('menu_id')),
             None if prepared is not None and row.get('menu_id') == prepared
             else layout_shape(row.get('children', []), prepared)) for row in rows]


class Export:
    def __init__(self, bus, endpoint):
        self.connection, self.endpoint = bus, endpoint
        self.loop = GLib.MainLoop()
        self.update = 0
        self.revision = self.structure = 0
        self.layout = None
        self.commands, self.submenus = set(), set()

    def call(self, name, signature, args, result=None, *, timeout=1000):
        return self.connection.call_sync(self.endpoint['bus'], self.endpoint['menu'], INTERFACE, name,
                                         GLib.Variant(signature, args), GLib.VariantType.new(result) if result else None,
                                         Gio.DBusCallFlags.NO_AUTO_START, timeout, None)

    def read_layout(self):
        reply = self.call('GetLayout', '(iias)', (0, MAX_DEPTH, PROPERTIES), '(u(ia{sv}av))')
        if reply.get_size() > MAX_LAYOUT:
            raise ValueError('menu layout exceeds the worker limit')
        revision, root = reply.unpack()
        if root[0] != 0:
            raise ValueError('invalid menu root')
        commands, submenus = set(), {0}
        rows = read_rows(root[2], commands, submenus, set())
        return (revision, rows), commands, submenus

    def schedule(self, *_):
        if not self.update:
            self.update = GLib.idle_add(self.refresh)

    def publish(self, layout, commands, submenus, preparation=None):
        if self.layout is None or layout_shape(layout[1]) != layout_shape(self.layout[1]):
            self.structure += 1
        changed = layout != self.layout
        if changed:
            self.revision += 1
            self.layout, self.commands, self.submenus = layout, commands, submenus
        if changed or preparation:
            message = dict(revision=str(self.revision), structure=str(self.structure), rows=layout[1])
            if preparation:
                message['preparation'] = preparation
            print(json.dumps(message), flush=True)

    def refresh(self):
        self.update = 0
        try:
            self.publish(*self.read_layout())
        except (GLib.Error, ValueError, TypeError):
            self.loop.quit()
        return GLib.SOURCE_REMOVE

    def prepare(self, token, identity, current):
        if self.layout is None:
            return
        snapshot = self.layout, self.commands, self.submenus
        accepted = False
        if current and identity in self.submenus:
            try:
                self.call('AboutToShow', '(i)', (identity,), '(b)', timeout=PREPARATION_TIMEOUT_MS)
            except GLib.Error as error:
                if not error.matches(Gio.dbus_error_quark(), Gio.DBusError.UNKNOWN_METHOD):
                    raise
            snapshot = self.read_layout()
            # A preparation may update its descendants. Other structural
            # changes follow the usual popup withdrawal path.
            accepted = identity == 0 or (
                identity in snapshot[2]
                and layout_shape(self.layout[1], identity) == layout_shape(snapshot[0][1], identity)
            )
        self.publish(*snapshot, preparation=dict(token=token, menu_id=identity, accepted=accepted))

    def input(self, stream, condition):
        line = stream.readline(4097) if not condition & (GLib.IO_HUP | GLib.IO_ERR) else ''
        if not line or len(line) > 4096:
            self.loop.quit()
            return GLib.SOURCE_REMOVE
        request = json.loads(line)
        identity = request.get('index')
        current = not self.update and request.get('revision') == str(self.revision)
        try:
            if token := request.get('prepare'):
                self.prepare(token, identity, current)
            elif current and identity in self.commands:
                snapshot = self.read_layout()
                if self.layout == snapshot[0] and identity in snapshot[1]:
                    self.call('Event', '(isvu)', (identity, 'clicked', GLib.Variant('i', 0), 0), '()')
                self.publish(*snapshot)
        except (GLib.Error, ValueError, TypeError):
            self.loop.quit()
        return GLib.SOURCE_CONTINUE

    def run(self):
        Gio.bus_watch_name_on_connection(self.connection, self.endpoint['bus'], Gio.BusNameWatcherFlags.NONE,
                                         None, lambda *_: self.loop.quit())
        for signal in ('LayoutUpdated', 'ItemsPropertiesUpdated'):
            self.connection.signal_subscribe(self.endpoint['bus'], INTERFACE, signal, self.endpoint['menu'], None,
                                             Gio.DBusSignalFlags.NONE, self.schedule)
        with os.fdopen(sys.stdin.fileno(), 'rb', buffering=0, closefd=False) as commands:
            GLib.io_add_watch(commands, GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self.input)
            self.schedule()
            self.loop.run()


def main():
    endpoint = json.loads(sys.argv[1])
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    if not verified_exporter(bus, endpoint):
        return 2
    Export(bus, endpoint).run()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
