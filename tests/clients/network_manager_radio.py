"""Scriptable NetworkManager D-Bus radio on a private verification bus."""
import asyncio
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'scripts'))
from portal_runtime import verify

sys.path.insert(0, str(verify()))
from dbus_next import Message, MessageFlag, MessageType, RequestNameReply, Variant
from dbus_next.aio import MessageBus

SERVICE = 'org.freedesktop.NetworkManager'
MANAGER = '/org/freedesktop/NetworkManager'
PROPERTIES = 'org.freedesktop.DBus.Properties'
ACTIVE = f'{MANAGER}/ActiveConnection/1'
DEVICE = f'{SERVICE}.Device'
WIRELESS = f'{DEVICE}.Wireless'
ACCESS_POINT = f'{SERVICE}.AccessPoint'
SETTINGS = f'{SERVICE}.Settings.Connection'
SETTINGS_MANAGER = f'{SERVICE}.Settings'
SETTINGS_PATH = f'{MANAGER}/Settings'
WIFI_ACTIVE = f'{MANAGER}/ActiveConnection/42'
JOINED_PROFILE = f'{MANAGER}/Settings/42'


async def serve(address, config, events):
    bus = await MessageBus(bus_address=address).connect()

    def state():
        return json.loads(config.read_text())

    def record(**event):
        with events.open('a') as stream:
            stream.write(json.dumps(dict(event, monotonic_ns=time.monotonic_ns()))+'\n')
            stream.flush()

    def values(path, interface, model):
        devices, points = model.get('devices', {}), model.get('points', {})
        activations = dict(model.get('other_activations', {}))
        if model.get('activation'):
            activations[WIFI_ACTIVE] = model['activation']
        if path == MANAGER and interface == SERVICE:
            return {
                'State': ('u', 70),
                'NetworkingEnabled': ('b', True),
                'Connectivity': ('u', 4),
                'ConnectivityCheckEnabled': ('b', True),
                'PrimaryConnection': ('o', ACTIVE),
                'PrimaryConnectionType': ('s', model.get('primary_type', '802-3-ethernet')),
                'RadioFlags': ('u', model['flags']),
                'WirelessEnabled': ('b', model['enabled']),
                'WirelessHardwareEnabled': ('b', model['hardware']),
                'Devices': ('ao', list(devices)),
                'ActiveConnections': ('ao', [ACTIVE, *activations]),
            }
        if path == ACTIVE and interface == f'{SERVICE}.Connection.Active':
            kind = model.get('primary_type', '802-3-ethernet')
            name = 'Studio <Lab>' if kind == '802-11-wireless' else 'Luma Wired'
            return {'State': ('u', 2), 'Id': ('s', name), 'Type': ('s', kind),
                    'Devices': ('ao', [p for p, d in devices.items() if d['type'] == 2 and d['state'] == 100])}
        if path in activations and interface == f'{SERVICE}.Connection.Active':
            active = activations[path]
            return {'State': ('u', active['state']), 'Connection': ('o', active['profile']),
                    'Type': ('s', active.get('type', '802-11-wireless')),
                    'Uuid': ('s', active['uuid']), 'Devices': ('ao', active.get('devices', [active['device']]))}
        if path in devices and interface == DEVICE:
            dev = devices[path]
            return {'DeviceType': ('u', dev['type']), 'Interface': ('s', dev['name']),
                    'Udi': ('s', dev['udi']), 'State': ('u', dev['state']), 'Managed': ('b', dev['managed']),
                    'AvailableConnections': ('ao', dev.get('profiles', [])),
                    'ActiveConnection': ('o', dev.get('active_connection', '/'))}
        if path in devices and interface == WIRELESS:
            dev = devices[path]
            return {'ActiveAccessPoint': ('o', dev['active']), 'AccessPoints': ('ao', dev['points']),
                    'LastScan': ('x', dev['last'])}
        if path in points and interface == ACCESS_POINT:
            point = points[path]
            return {'Ssid': ('ay', bytes(point['ssid'])), 'Strength': ('y', point['strength']),
                    'Flags': ('u', point['privacy']), 'WpaFlags': ('u', point.get('wpa', 0)), 'RsnFlags': ('u', point['rsn']),
                    'Mode': ('u', 2), 'HwAddress': ('s', point.get('bssid', ''))}
        return {}

    def receive(message):
        if message.message_type != MessageType.METHOD_CALL:
            return None
        model = state()
        profiles = model.get('profiles', {})
        if (message.path == SETTINGS_PATH and message.interface == SETTINGS_MANAGER
                and message.member == 'ListConnections' and not message.signature):
            record(operation='profiles', tag=model['tag'])
            if model.get('list_mode') == 'deny':
                return Message.new_error(message, 'org.freedesktop.DBus.Error.AccessDenied', 'settings denied')
            return Message.new_method_return(message, 'ao', [list(profiles)])
        if message.interface == SETTINGS and message.member == 'Delete' and not message.signature:
            record(operation='delete', path=message.path, tag=model['tag'],
                   interactive=bool(message.flags & MessageFlag.ALLOW_INTERACTIVE_AUTHORIZATION))
            if model.get('delete_mode') == 'deny':
                return Message.new_error(message, f'{SERVICE}.PermissionDenied', 'delete denied')
            if model.get('delete_mode') == 'hold':
                return True
            if message.path not in profiles:
                return Message.new_error(message, 'org.freedesktop.DBus.Error.UnknownObject', 'profile missing')
            return Message.new_method_return(message)
        if message.interface == SETTINGS and message.member == 'GetSecrets':
            record(operation='secrets', path=message.path, tag=model['tag'])
            return Message.new_error(message, 'org.freedesktop.DBus.Error.AccessDenied', 'secrets unavailable')
        if message.interface == SETTINGS and message.member == 'GetSettings' and message.path in profiles:
            record(operation='settings', path=message.path, tag=model['tag'])
            saved = profiles[message.path]
            settings = {'connection': {key: Variant('s', saved[key]) for key in ('id', 'uuid', 'type')},
                        '802-11-wireless': {'ssid': Variant('ay', bytes(saved['ssid']))}}
            if saved.get('interface'):
                settings['connection']['interface-name'] = Variant('s', saved['interface'])
            if saved.get('hidden'):
                settings['802-11-wireless']['hidden'] = Variant('b', True)
            if saved['bssid']:
                settings['802-11-wireless']['bssid'] = Variant('ay', bytes(saved['bssid']))
            if saved['security']:
                settings['802-11-wireless-security'] = {'key-mgmt': Variant('s', saved['security'])}
                if saved.get('protocols'):
                    settings['802-11-wireless-security']['proto'] = Variant('as', saved['protocols'])
            return Message.new_method_return(message, 'a{sa{sv}}', [settings])
        if (message.path == MANAGER and message.interface == SERVICE and message.member == 'ActivateConnection'
                and message.signature == 'ooo'):
            record(operation='activate', profile=message.body[0], device=message.body[1], ap=message.body[2],
                   tag=model['tag'], interactive=bool(message.flags & MessageFlag.ALLOW_INTERACTIVE_AUTHORIZATION))
            if model.get('activate_mode') == 'deny':
                return Message.new_error(message, f'{SERVICE}.PermissionDenied', 'activation denied')
            if model.get('activate_mode') == 'hold':
                return True
            return Message.new_method_return(message, 'o', [WIFI_ACTIVE])
        if (message.path == MANAGER and message.interface == SERVICE
                and message.member == 'AddAndActivateConnection2' and message.signature == 'a{sa{sv}}ooa{sv}'):
            settings, device, point, options = message.body
            connection = settings['connection']
            wireless = settings['802-11-wireless']
            security = settings.get('802-11-wireless-security', {})
            enterprise = settings.get('802-1x', {})
            password = enterprise.get('password') if enterprise else security.get('psk')
            hidden = wireless.get('hidden')
            facts = {}
            if enterprise:
                facts = dict(eap=enterprise['eap'].value, phase2=enterprise['phase2-auth'].value,
                             server=enterprise['domain-match'].value,
                             identity_matches=enterprise['identity'].value == model.get('expected_identity'),
                             ca_cert_matches=enterprise['ca-cert'].value == bytes(model.get('expected_ca', [])),
                             personal_secret_present='psk' in security)
            record(operation='join', device=device, ap=point, tag=model['tag'],
                   ssid=list(wireless['ssid'].value), uuid=connection['uuid'].value,
                   hidden=hidden is not None and hidden.signature == 'b' and hidden.value,
                   autoconnect=connection['autoconnect'].value, persist=options['persist'].value,
                   mode=security['key-mgmt'].value if security else 'open',
                   proto=security['proto'].value if security else [],
                   password_present=password is not None,
                   password_matches=(password.value if password is not None else '') == model.get('expected_password', ''),
                   interactive=bool(message.flags & MessageFlag.ALLOW_INTERACTIVE_AUTHORIZATION), **facts)
            if model.get('activate_mode') == 'deny':
                return Message.new_error(message, f'{SERVICE}.PermissionDenied', 'activation denied')
            return Message.new_method_return(message, 'ooa{sv}', [JOINED_PROFILE, WIFI_ACTIVE, {}])
        if (message.path == MANAGER and message.interface == SERVICE
                and message.member == 'DeactivateConnection' and message.signature == 'o'):
            record(operation='deactivate', active=message.body[0], tag=model['tag'],
                   interactive=bool(message.flags & MessageFlag.ALLOW_INTERACTIVE_AUTHORIZATION))
            if model.get('deactivate_mode') == 'deny':
                return Message.new_error(message, f'{SERVICE}.PermissionDenied', 'deactivation denied')
            if model.get('deactivate_mode') == 'hold':
                return True
            if model.get('deactivate_mode') == 'malformed':
                return Message.new_method_return(message, 'b', [True])
            return Message.new_method_return(message)
        if (message.interface == WIRELESS and message.member == 'RequestScan'
                and message.path in model.get('devices', {}) and message.signature == 'a{sv}'
                and message.body == [{}]):
            record(operation='scan', path=message.path, tag=model['tag'],
                   interactive=bool(message.flags & MessageFlag.ALLOW_INTERACTIVE_AUTHORIZATION))
            if model.get('scan') == 'deny':
                return Message.new_error(message, f'{SERVICE}.PermissionDenied', 'scan denied')
            if model.get('scan') == 'hold':
                return True
            return Message.new_method_return(message)
        if message.interface != PROPERTIES:
            return None
        if message.member == 'GetAll' and message.signature == 's':
            if message.body[0] == SETTINGS and message.path in profiles:
                saved = profiles[message.path]
                result = {'Flags': Variant('u', saved.get('flags', 0)),
                          'Filename': Variant('s', saved.get('filename', ''))}
                return Message.new_method_return(message, 'a{sv}', [result])
            if message.body[0] == f'{SERVICE}.Connection.Active' and message.path == WIFI_ACTIVE:
                record(operation='active-read', tag=model['tag'])
            if message.path == MANAGER and message.body[0] == SERVICE:
                record(operation='inventory', tag=model['tag'])
            result = {key: Variant(*prop) for key, prop in values(message.path, message.body[0], model).items()}
            return Message.new_method_return(message, 'a{sv}', [result])
        if message.member == 'Get' and message.signature == 'ss':
            interface, key = message.body
            if key == 'LastScan' and interface == WIRELESS:
                record(operation='last-scan', tag=model['tag'])
            if message.path == MANAGER and key == 'WirelessEnabled':
                record(operation='read', tag=model['tag'])
                if model['hold']:
                    return True
            prop = values(message.path, interface, model).get(key)
            if prop is None:
                return Message.new_error(message, 'org.freedesktop.DBus.Error.UnknownProperty', key)
            return Message.new_method_return(message, 'v', [Variant(*prop)])
        if (message.member == 'Set' and message.path == MANAGER and message.signature == 'ssv'
                and message.body[:2] == [SERVICE, 'WirelessEnabled']
                and message.body[2].signature == 'b'):
            desired = message.body[2].value
            record(operation='set', enabled=desired, tag=model['tag'],
                   interactive=bool(message.flags & MessageFlag.ALLOW_INTERACTIVE_AUTHORIZATION))
            if model['mode'] == 'deny':
                return Message.new_error(message, f'{SERVICE}.PermissionDenied', 'Wi-Fi authorization denied')
            if model['mode'] == 'apply':
                model['enabled'] = desired
                temporary = config.with_suffix('.tmp-service')
                temporary.write_text(json.dumps(model))
                temporary.replace(config)
            return Message.new_method_return(message)
        return Message.new_error(message, 'org.freedesktop.DBus.Error.InvalidArgs',
                                 'Expected NetworkManager property access')

    bus.add_message_handler(receive)
    assert await bus.request_name(SERVICE) == RequestNameReply.PRIMARY_OWNER
    record(operation='ready', owner=bus.unique_name)
    async def signal_changes():
        strengths = {}
        while True:
            for path, point in state().get('points', {}).items():
                value = point['strength']
                if strengths.setdefault(path, value) != value:
                    strengths[path] = value
                    await bus.send(Message.new_signal(path, PROPERTIES, 'PropertiesChanged',
                        'sa{sv}as', [ACCESS_POINT, {'Strength': Variant('y', value)}, []]))
            await asyncio.sleep(0.1)

    if state().get('primary_type') == '802-11-wireless':
        await asyncio.gather(bus.wait_for_disconnect(), signal_changes())
    else:
        await bus.wait_for_disconnect()


if __name__ == '__main__':
    address, config, events = sys.argv[1:]
    asyncio.run(serve(address, Path(config), Path(events)))
