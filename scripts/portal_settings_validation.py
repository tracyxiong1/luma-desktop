"""Observe the real session frontend as a regular D-Bus Settings client."""
import asyncio
import sys

from portal_runtime import verify

sys.path.insert(0, str(verify()))
from dbus_next import Message, MessageType
from dbus_next.aio import MessageBus

DESTINATION = 'org.freedesktop.portal.Desktop'
INTERFACE = 'org.freedesktop.portal.Settings'
NAMESPACE = 'org.freedesktop.appearance'
OBJECT = '/org/freedesktop/portal/desktop'


class SettingsClient:
    def __init__(self, address):
        self.loop = asyncio.new_event_loop()
        async def connect():
            return await asyncio.wait_for(MessageBus(bus_address=address).connect(), 5)

        self.bus = self.loop.run_until_complete(connect())
        self.changes = []
        self.bus.add_message_handler(self.signal)
        self.call('AddMatch', 's',
                  [f"type='signal',sender='{DESTINATION}',interface='{INTERFACE}',"
                   f"member='SettingChanged',path='{OBJECT}'"],
                  'org.freedesktop.DBus', 'org.freedesktop.DBus', '/org/freedesktop/DBus')

    def signal(self, message):
        if (message.message_type == MessageType.SIGNAL and message.path == OBJECT and
                message.interface == INTERFACE and message.member == 'SettingChanged'):
            namespace, key, value = message.body
            self.changes.append(dict(namespace=namespace, key=key, signature=value.signature, value=value.value))

    def call(self, member, signature='', body=None, interface=INTERFACE, destination=DESTINATION,
             path=OBJECT, expected_error=None):
        request = Message(destination=destination, path=path, interface=interface, member=member,
                          signature=signature, body=body or [])
        reply = self.loop.run_until_complete(asyncio.wait_for(self.bus.call(request), 5))
        if expected_error:
            assert reply.message_type == MessageType.ERROR and reply.error_name == expected_error, reply.body
        else:
            assert reply.message_type == MessageType.METHOD_RETURN, (reply.error_name, reply.body)
        return reply

    def read_all(self, selectors):
        reply = self.call('ReadAll', 'as', [selectors])
        assert reply.signature == 'a{sa{sv}}'
        return {namespace: {key: (value.signature, value.value) for key, value in values.items()}
                for namespace, values in reply.body[0].items()}

    def version_and_filters(self):
        props = 'org.freedesktop.DBus.Properties'
        version = self.call('Get', 'ss', [INTERFACE, 'version'], interface=props).body[0]
        assert version.signature == 'u' and version.value in (1, 2), version
        initial = self.read_all([NAMESPACE])
        assert initial.keys() == {NAMESPACE}
        assert initial[NAMESPACE]['button-placement'] == (
            '(asas)', [['close', 'minimize', 'maximize'], []])
        assert initial == self.read_all(['org.freedesktop.*'])
        wm = 'org.gnome.desktop.wm.preferences'
        layout = {wm: {'button-layout': ('s', 'close,minimize,maximize:')}}
        assert self.read_all([wm]) == layout == self.read_all(['org.gnome.*'])
        assert self.read_all([]) == self.read_all(['']) == {**initial, **layout}
        assert not self.read_all(['org.invalid.*', 'org.freedesktop', 'org.*.appearance'])
        for key, (signature, value) in initial[NAMESPACE].items():
            reply = self.call('Read', 'ss', [NAMESPACE, key])
            assert reply.signature == 'v'
            setting = reply.body[0]
            assert setting.signature == 'v'
            setting = setting.value
            assert (setting.signature, setting.value) == (signature, value)
            if version.value == 2:
                plain = self.call('ReadOne', 'ss', [NAMESPACE, key])
                assert plain.signature == 'v'
                assert (plain.body[0].signature, plain.body[0].value) == (signature, value)
        missing = 'org.freedesktop.portal.Error.NotFound'
        methods = ('Read', 'ReadOne') if version.value == 2 else ('Read',)
        for method in methods:
            self.call(method, 'ss', [NAMESPACE, 'no-such-key'], expected_error=missing)
            self.call(method, 'ss', ['org.invalid', 'color-scheme'], expected_error=missing)
        return version.value, initial[NAMESPACE]

    def snapshot(self, scheme, accent, contrast, motion):
        expected = {
            'color-scheme': ('u', 1 if scheme == 'dark' else 2),
            'accent-color': ('(ddd)', [channel / 255 for channel in bytes.fromhex(accent[1:])]),
            'contrast': ('u', int(contrast)),
            'reduced-motion': ('u', int(motion)),
            'button-placement': ('(asas)', [['close', 'minimize', 'maximize'], []]),
        }
        values = self.read_all([NAMESPACE])
        return expected if values == {NAMESPACE: expected} else None

    def expected_changes(self, mark, previous, current):
        expected = {
            key: dict(namespace=NAMESPACE, key=key, signature=signature, value=value)
            for key, (signature, value) in current.items() if current[key] != previous[key]
        }
        self.read_all([NAMESPACE])
        observed = self.changes[mark:]
        if len(observed) < len(expected):
            return None
        assert len(observed) == len(expected) and {entry['key']: entry for entry in observed} == expected, observed
        return {'signals': observed}

    def close(self):
        self.bus.disconnect()
        self.loop.run_until_complete(self.bus.wait_for_disconnect())
        self.loop.close()
