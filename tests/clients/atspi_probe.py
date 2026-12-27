#!/usr/bin/env python3
"""AT-SPI client for an explicitly supplied private session bus, using real D-Bus.

The parent sends one JSON request per stdin line. Object discovery combines the
application tree with actual accessibility events: native Qt Popup.Window roots
are intentionally absent from QAccessibleApplication::GetChildren().
"""
import argparse
import ctypes
import json
from pathlib import Path
import sys

import gi
gi.require_version('Gio', '2.0')
from gi.repository import Gio, GLib


def state_names():
    class Value(ctypes.Structure):
        _fields_ = [('value', ctypes.c_int), ('name', ctypes.c_char_p), ('nick', ctypes.c_char_p)]
    class Enum(ctypes.Structure):
        _fields_ = [('type', ctypes.c_size_t), ('minimum', ctypes.c_int), ('maximum', ctypes.c_int),
                    ('count', ctypes.c_uint), ('values', ctypes.POINTER(Value))]
    atspi, gobject = ctypes.CDLL('libatspi.so.0'), ctypes.CDLL('libgobject-2.0.so.0')
    atspi.atspi_state_type_get_type.restype = ctypes.c_size_t
    gobject.g_type_class_ref.argtypes = [ctypes.c_size_t]
    gobject.g_type_class_ref.restype = ctypes.POINTER(Enum)
    info = gobject.g_type_class_ref(atspi.atspi_state_type_get_type()).contents
    return {value.value: value.nick.decode() for value in info.values[:info.count]}


class Probe:
    def __init__(self, session_address, pid, event_log):
        flags = Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
        session = Gio.DBusConnection.new_for_address_sync(session_address, flags, None, None)
        address = session.call_sync('org.a11y.Bus', '/org/a11y/bus', 'org.a11y.Bus', 'GetAddress',
                                    None, None, Gio.DBusCallFlags.NONE, 5000, None).unpack()[0]
        session.close_sync(None)
        self.bus = Gio.DBusConnection.new_for_address_sync(address, flags, None, None)
        self.pid, self.service = pid, None
        self.events, self.paths = [], set()
        self.sequence = 0
        self.snapshot_after = None
        self.event_log = event_log
        self.states = state_names()
        self.key_listener = None
        for kind in ('Object', 'Window', 'Focus'):
            self.bus.signal_subscribe(None, 'org.a11y.atspi.Event.'+kind, None, None, None,
                                      Gio.DBusSignalFlags.NONE, self.event, None)
            self.call('org.a11y.atspi.Registry', '/org/a11y/atspi/registry', 'org.a11y.atspi.Registry',
                      'RegisterEvent', '(sass)', (kind+':', [], ''))

    def call(self, service, path, interface, method, signature=None, arguments=()):
        params = GLib.Variant(signature, tuple(arguments)) if signature else None
        return self.bus.call_sync(service, path, interface, method, params, None,
                                  Gio.DBusCallFlags.NONE, 3000, None).unpack()

    def event(self, connection, sender, path, interface, member, params, user_data):
        self.sequence += 1
        event = dict(sequence=self.sequence, sender=sender, path=path, interface=interface,
                     member=member, args=params.unpack())
        self.events.append(event)
        self.events = self.events[-4096:]
        if self.service == sender and path.startswith('/org/a11y/atspi/accessible/'):
            self.paths.add(path)
        with self.event_log.open('a') as output:
            output.write(json.dumps(event, ensure_ascii=False)+'\n')

    def consume_key(self, text, delay_ms):
        if self.key_listener is not None or len(text) != 1:
            raise ValueError('Expected one inactive test key')
        registry = 'org.a11y.atspi.Registry'
        path = '/org/luma/verification/key_listener'
        interface = 'org.a11y.atspi.DeviceEventController'
        controller = '/org/a11y/atspi/registry/deviceeventcontroller'
        definition = (0, ord(text), text, 0)
        observed = []
        node = Gio.DBusNodeInfo.new_for_xml('''
<node><interface name="org.a11y.atspi.DeviceEventListener"><method name="NotifyEvent">
  <arg type="(uiuuisb)" direction="in"/><arg type="b" direction="out"/>
</method></interface></node>''')

        def notify(connection, sender, object_path, name, method, parameters, invocation):
            event, = parameters.unpack()
            consumed = event[5] == text
            if consumed:
                observed.append(event[0])

            def reply():
                invocation.return_value(GLib.Variant('(b)', (consumed,)))
                return GLib.SOURCE_REMOVE

            if consumed and event[0] == 0 and delay_ms:
                GLib.timeout_add(delay_ms, reply)
            else:
                reply()

        handle = self.bus.register_object(path, node.interfaces[0], notify, None, None)
        try:
            self.call(registry, controller, interface, 'RegisterKeystrokeListener',
                      '(oa(iisi)uu(bbb))', (path, [definition], 0, 3, (True, True, False)))
            # The 2.46 registry returns false even after inserting the listener.
            listeners, = self.call(registry, controller, interface, 'GetKeystrokeListeners')
            if not any(row[:2] == (self.bus.get_unique_name(), path) for row in listeners):
                raise RuntimeError('AT-SPI registry did not retain the test key listener')
        except BaseException:
            self.bus.unregister_object(handle)
            raise
        self.key_listener = (handle, path, definition, observed)
        return True

    def stop_consuming_key(self):
        handle, path, definition, observed = self.key_listener
        try:
            self.call('org.a11y.atspi.Registry', '/org/a11y/atspi/registry/deviceeventcontroller',
                      'org.a11y.atspi.DeviceEventController', 'DeregisterKeystrokeListener',
                      '(oa(iisi)uu)', (path, [definition], 0, 3))
        finally:
            self.bus.unregister_object(handle)
            self.key_listener = None
        return observed

    def locate(self):
        children = self.call('org.a11y.atspi.Registry', '/org/a11y/atspi/accessible/root',
                             'org.a11y.atspi.Accessible', 'GetChildren')[0]
        for service, path in children:
            pid = self.call('org.freedesktop.DBus', '/org/freedesktop/DBus',
                            'org.freedesktop.DBus', 'GetConnectionUnixProcessID', '(s)', [service])[0]
            if pid == self.pid:
                self.service = service
                self.paths.update(e['path'] for e in self.events if e['sender'] == service
                                  and e['path'].startswith('/org/a11y/atspi/accessible/'))
                return dict(service=service, path=path, pid=pid, state_names=self.states)
        return None

    def node(self, path):
        interface = 'org.a11y.atspi.Accessible'
        value = dict(service=self.service, path=path)
        try:
            for name in ('Name', 'Description', 'Parent'):
                # Qt's virtual adaptor implements Get, but not GetAll.
                value[name.lower()] = self.call(self.service, path, 'org.freedesktop.DBus.Properties',
                                                'Get', '(ss)', [interface, name])[0]
            value['role'] = self.call(self.service, path, interface, 'GetRoleName')[0]
            bits = self.call(self.service, path, interface, 'GetState')[0]
            mask = bits[0] | (bits[1] << 32)
            value['states'] = [name for bit, name in self.states.items() if mask & (1 << bit)]
            value['interfaces'] = self.call(self.service, path, interface, 'GetInterfaces')[0]
            value['children'] = self.call(self.service, path, interface, 'GetChildren')[0]
            if 'org.a11y.atspi.Action' in value['interfaces']:
                value['actions'] = self.call(self.service, path, 'org.a11y.atspi.Action', 'GetActions')[0]
            if 'org.a11y.atspi.Text' in value['interfaces']:
                value['text'] = self.call(self.service, path, 'org.a11y.atspi.Text', 'GetText', '(ii)', [0, -1])[0]
            if 'org.a11y.atspi.Value' in value['interfaces']:
                value['value'] = {name: self.call(self.service, path,
                    'org.freedesktop.DBus.Properties', 'Get', '(ss)',
                    ['org.a11y.atspi.Value', name])[0]
                    for name in ('CurrentValue', 'MinimumValue', 'MaximumValue', 'MinimumIncrement')}
            if 'org.a11y.atspi.Component' in value['interfaces']:
                value['rect'] = self.call(self.service, path, 'org.a11y.atspi.Component',
                                          'GetExtents', '(u)', [0])[0]
        except GLib.Error as error:
            value['error'] = str(error)
        return value

    def snapshot(self):
        if not self.service and not self.locate():
            return []
        queue = ['/org/a11y/atspi/accessible/root', *sorted(self.paths)]
        nodes, seen = [], set()
        while queue and len(seen) < 512:
            path = queue.pop(0)
            if path in seen or path.endswith('/null'):
                continue
            seen.add(path)
            node = self.node(path)
            nodes.append(node)
            queue.extend(child for service, child in node.get('children', []) if service == self.service)
        # Destroyed delegates are remembered in the raw event log, not polled
        # forever. Future Object/Focus events can introduce replacement paths.
        self.paths.difference_update(n['path'] for n in nodes if n.get('error'))
        return nodes

    def dispatch(self, request):
        command = request['command']
        if command == 'retarget':
            self.pid = request['pid']
            self.service = None
            self.snapshot_after = None
            self.paths.clear()
            return self.locate()
        if command == 'locate':
            return self.locate()
        if command == 'snapshot':
            # Preserve the event boundary without adding a round trip before each snapshot.
            self.snapshot_after = self.sequence
            return self.snapshot()
        if command == 'snapshot_after':
            return self.snapshot_after
        if command == 'focus_candidate':
            # The event identifies a path to query, never its current state.
            # Only inspect the currently registered application after retarget.
            for event in reversed(self.events):
                if (self.service and event['sender'] == self.service
                        and event['member'] == 'StateChanged' and tuple(event['args'][:2]) == ('focused', 1)
                        and event['path'] in self.paths):
                    return self.node(event['path'])
            return None
        if command == 'node':
            return self.node(request['path'])
        if command == 'events':
            return [e for e in self.events if e['sequence'] > request.get('after', 0)]
        if command == 'registered_event_types':
            registered = self.call('org.a11y.atspi.Registry', '/org/a11y/atspi/registry',
                                   'org.a11y.atspi.Registry', 'GetRegisteredEvents')[0]
            return sorted({event_type for _, event_type in registered})
        if command == 'subscribe_announcements':
            self.call('org.a11y.atspi.Registry', '/org/a11y/atspi/registry',
                      'org.a11y.atspi.Registry', 'RegisterEvent', '(sass)', ('Object:Announcement:', [], ''))
            return True
        if command == 'consume_key':
            return self.consume_key(request['text'], request.get('delay_ms', 0))
        if command == 'stop_consuming_key':
            return self.stop_consuming_key()
        if command in ('press', 'action'):
            path = request['path']
            name = 'press' if command == 'press' else request['name'].casefold()
            actions = self.call(self.service, path, 'org.a11y.atspi.Action', 'GetActions')[0]
            index = next((i for i, action in enumerate(actions) if action[0].casefold() == name), None)
            if index is None:
                raise ValueError(f'Accessible object exposes no {name} action')
            return self.call(self.service, path, 'org.a11y.atspi.Action', 'DoAction', '(i)', [index])[0]
        if command == 'set_value':
            return self.call(self.service, request['path'], 'org.freedesktop.DBus.Properties',
                'Set', '(ssv)', ['org.a11y.atspi.Value', 'CurrentValue',
                                GLib.Variant('d', float(request['value']))])
        if command == 'set_text':
            return self.call(self.service, request['path'], 'org.a11y.atspi.EditableText',
                             'SetTextContents', '(s)', [request['text']])[0]
        if command == 'focus':
            return self.call(self.service, request['path'], 'org.a11y.atspi.Component', 'GrabFocus')[0]
        raise ValueError('Unknown probe request')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--session-bus', required=True)
    parser.add_argument('--shell-pid', type=int, required=True)
    parser.add_argument('--event-log', type=Path, required=True)
    args = parser.parse_args()
    probe = Probe(args.session_bus, args.shell_pid, args.event_log)
    loop = GLib.MainLoop()

    def request(channel, conditions):
        line = sys.stdin.readline()
        if not line:
            loop.quit()
            return False
        value = {}
        try:
            value = json.loads(line)
            reply = dict(id=value['id'], result=probe.dispatch(value))
        except Exception as error:
            reply = dict(id=value.get('id'), error=str(error))
        print(json.dumps(reply, ensure_ascii=False), flush=True)
        return True

    GLib.io_add_watch(sys.stdin, GLib.IO_IN | GLib.IO_HUP, request)
    loop.run()
    probe.bus.close_sync(None)


if __name__ == '__main__':
    main()
