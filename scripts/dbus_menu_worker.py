#!/usr/bin/env python3
"""Read and invoke a verified per-window com.canonical.dbusmenu export."""
import json
import os
import re
import sys

from gi.repository import Gio, GLib

from gtk_menu_worker import verified_exporter


INTERFACE = 'com.canonical.dbusmenu'
REGISTRAR_INTERFACE = 'com.canonical.AppMenu.Registrar'
REGISTRAR_PATH = '/com/canonical/AppMenu/Registrar'
PROPERTIES = ('label', 'type', 'enabled', 'visible', 'children-display', 'toggle-type', 'toggle-state', 'shortcut')
SHORTCUT_MODIFIERS = {'Control': 'Ctrl', 'Alt': 'Alt', 'Shift': 'Shift', 'Super': 'Super', 'Num': 'Num'}
SHORTCUT_KEYS = {'plus': '+', 'minus': '-'}
MAX_DEPTH = 5
MAX_ROWS = 96
MAX_LAYOUT = 128 * 1024
PREPARATION_TIMEOUT_MS = 3000


def shortcut_label(sequence):
    if not isinstance(sequence, list) or not 1 <= len(sequence) <= 4:
        return ''
    steps = []
    for step in sequence:
        if not isinstance(step, list) or not 1 <= len(step) <= len(SHORTCUT_MODIFIERS) + 1:
            return ''
        if not all(isinstance(token, str) for token in step):
            return ''
        *modifiers, key = step
        if len(key) > 32 or not key.isprintable() or not key.strip():
            return ''
        if any(modifier not in SHORTCUT_MODIFIERS for modifier in modifiers):
            return ''
        steps.append('+'.join([*(SHORTCUT_MODIFIERS[modifier] for modifier in modifiers),
                               SHORTCUT_KEYS.get(key, key)]))
    return ', '.join(steps)


def read_rows(children, commands, submenus, seen, depth=0, parent_enabled=True):
    rows = []
    if depth >= MAX_DEPTH:
        return rows
    divider = False
    for identity, attributes, children in children:
        if len(seen) >= MAX_ROWS:
            break
        if identity <= 0 or identity in seen:
            continue
        seen.add(identity)
        if attributes.get('visible') is False:
            continue
        if attributes.get('type') == 'separator':
            divider = bool(rows)
            continue
        label = attributes.get('label', '')
        if not isinstance(label, str) or not label.strip():
            continue
        # Some native menus append a display-only accelerator after a tab.
        label, _, hint = label.partition('\t')
        if not label.strip():
            continue
        label = re.sub(r'_(.)', r'\1', label).strip()[:160]
        enabled = parent_enabled and attributes.get('enabled') is not False
        # Keep separator geometry on the following item, never a focus target.
        group = {'divider_before': True} if divider else {}
        divider = False
        if children or attributes.get('children-display') == 'submenu':
            if enabled:
                submenus.add(identity)
            rows.append(dict(**group, kind='submenu', label=label, menu_id=identity, enabled=enabled,
                             children=read_rows(children, commands, submenus, seen, depth+1, enabled)))
            continue
        row = dict(**group, kind='action', label=label, enabled=enabled, action=identity)
        if shortcut := shortcut_label(attributes.get('shortcut')):
            row['shortcut'] = shortcut
        elif hint and len(hint) <= 48 and hint.isprintable():
            row['shortcut'] = hint.strip()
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
        self.open_menus = set()
        self.commands, self.submenus = set(), set()
        self.layout_signals = []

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
            self.open_menus.intersection_update(submenus)
            self.layout, self.commands, self.submenus = layout, commands, submenus
        if changed or preparation:
            message = dict(revision=str(self.revision), structure=str(self.structure), rows=layout[1])
            if preparation:
                message['preparation'] = preparation
            print(json.dumps(message), flush=True)

    def refresh(self):
        self.update = 0
        try:
            snapshot = self.read_layout()
            if self.is_current():
                self.publish(*snapshot)
        except (GLib.Error, ValueError, TypeError):
            self.failed()
        return GLib.SOURCE_REMOVE

    def is_current(self):
        return True

    def failed(self):
        self.loop.quit()

    def prepare(self, token, identity, current):
        if self.layout is None:
            return
        snapshot = self.layout, self.commands, self.submenus
        accepted = False
        if current and identity in self.submenus:
            try:
                self.call('AboutToShow', '(i)', (identity,), '(b)', timeout=PREPARATION_TIMEOUT_MS)
                if identity:
                    self.open_menus.add(identity)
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
        if self.is_current():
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
            if not self.endpoint or not self.is_current():
                return GLib.SOURCE_CONTINUE
            if request.get('dismiss'):
                # Match successful AboutToShow calls even if actions changed
                # revision. Never block the next opening on a close reply.
                for menu_id in self.open_menus:
                    self.connection.call(self.endpoint['bus'], self.endpoint['menu'], INTERFACE, 'Event',
                                         GLib.Variant('(isvu)', (menu_id, 'closed', GLib.Variant('i', 0), 0)),
                                         None, Gio.DBusCallFlags.NO_AUTO_START, 1000, None, None)
                self.open_menus.clear()
            elif token := request.get('prepare'):
                self.prepare(token, identity, current)
            elif current and identity in self.commands:
                snapshot = self.read_layout()
                if not self.is_current():
                    return GLib.SOURCE_CONTINUE
                if self.layout == snapshot[0] and identity in snapshot[1]:
                    self.call('Event', '(isvu)', (identity, 'clicked', GLib.Variant('i', 0), 0), '()')
                self.publish(*snapshot)
        except (GLib.Error, ValueError, TypeError):
            self.failed()
        return GLib.SOURCE_CONTINUE

    def track_layout(self):
        self.layout_signals = [
            self.connection.signal_subscribe(self.endpoint['bus'], INTERFACE, signal, self.endpoint['menu'],
                                             None, Gio.DBusSignalFlags.NONE, self.schedule)
            for signal in ('LayoutUpdated', 'ItemsPropertiesUpdated')
        ]
        self.schedule()

    def run(self):
        Gio.bus_watch_name_on_connection(self.connection, self.endpoint['bus'], Gio.BusNameWatcherFlags.NONE,
                                         None, lambda *_: self.loop.quit())
        self.track_layout()
        self.run_loop()

    def run_loop(self):
        with os.fdopen(sys.stdin.fileno(), 'rb', buffering=0, closefd=False) as commands:
            GLib.io_add_watch(commands, GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self.input)
            self.loop.run()


class RegisteredExport(Export):
    """Discover and revalidate a registration for one Core-bound X11 window."""
    def __init__(self, bus, window):
        super().__init__(bus, None)
        self.window = window
        self.registration = None
        self.rescan = 0

    def lookup(self):
        try:
            reply = self.connection.call_sync(
                self.window['registrar'], REGISTRAR_PATH, REGISTRAR_INTERFACE, 'GetRegistration',
                GLib.Variant('(u)', (self.window['x11_id'],)), GLib.VariantType.new('(tso)'),
                Gio.DBusCallFlags.NO_AUTO_START, 1000, None)
            revision, bus, menu = reply.unpack()
            return (revision, bus, menu) if revision else None
        except GLib.Error:
            return None

    def is_current(self):
        if self.registration == self.lookup():
            return True
        self.schedule_registration()
        return False

    def failed(self):
        if self.layout is not None:
            self.publish((0, []), set(), set())
            self.layout = None

    def schedule_registration(self):
        if not self.rescan:
            self.rescan = GLib.idle_add(self.refresh_registration)

    def registration_changed(self, _connection, _sender, _path, _interface, _signal, args, *_):
        if args.unpack()[0] == self.window['x11_id']:
            self.schedule_registration()

    def refresh_registration(self):
        self.rescan = 0
        registration = self.lookup()
        if registration == self.registration:
            return GLib.SOURCE_REMOVE
        if self.update:
            GLib.source_remove(self.update)
            self.update = 0
        for subscription in self.layout_signals:
            self.connection.signal_unsubscribe(subscription)
        self.layout_signals = []
        self.failed()
        self.endpoint, self.registration = None, registration
        if registration:
            _, bus, menu = registration
            endpoint = dict(self.window, bus=bus, menu=menu)
            try:
                if verified_exporter(self.connection, endpoint):
                    self.endpoint = endpoint
                    self.track_layout()
            except GLib.Error:
                pass
        return GLib.SOURCE_REMOVE

    def run(self):
        registrar = self.window['registrar']
        Gio.bus_watch_name_on_connection(self.connection, registrar, Gio.BusNameWatcherFlags.NONE,
                                         None, lambda *_: self.loop.quit())
        for signal in ('WindowRegistered', 'WindowUnregistered'):
            self.connection.signal_subscribe(registrar, REGISTRAR_INTERFACE, signal, REGISTRAR_PATH,
                                             None, Gio.DBusSignalFlags.NONE, self.registration_changed)
        self.schedule_registration()
        self.run_loop()


def main():
    endpoint = json.loads(sys.argv[1])
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    if 'registrar' in endpoint:
        RegisteredExport(bus, endpoint).run()
    elif verified_exporter(bus, endpoint):
        Export(bus, endpoint).run()
    else:
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
