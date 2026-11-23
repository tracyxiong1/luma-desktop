"""Scriptable NetworkManager D-Bus radio on a private verification bus."""
import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'scripts'))
from portal_runtime import verify

sys.path.insert(0, str(verify()))
from dbus_next import Message, MessageFlag, MessageType, RequestNameReply, Variant
from dbus_next.aio import MessageBus

SERVICE = 'org.freedesktop.NetworkManager'
MANAGER = '/org/freedesktop/NetworkManager'
PROPERTIES = 'org.freedesktop.DBus.Properties'
ACTIVE = f'{MANAGER}/ActiveConnection/1'


async def serve(address, config, events):
    bus = await MessageBus(bus_address=address).connect()

    def state():
        return json.loads(config.read_text())

    def record(**event):
        with events.open('a') as stream:
            stream.write(json.dumps(event)+'\n')
            stream.flush()

    def property_value(message, interface, key, model):
        if message.path == MANAGER and interface == SERVICE:
            values = {
                'State': ('u', 70),
                'NetworkingEnabled': ('b', True),
                'Connectivity': ('u', 4),
                'ConnectivityCheckEnabled': ('b', True),
                'PrimaryConnection': ('o', ACTIVE),
                'RadioFlags': ('u', model['flags']),
                'WirelessEnabled': ('b', model['enabled']),
                'WirelessHardwareEnabled': ('b', model['hardware']),
            }
        elif message.path == ACTIVE and interface == f'{SERVICE}.Connection.Active':
            values = {'State': ('u', 2), 'Id': ('s', 'Luma Wired'), 'Type': ('s', '802-3-ethernet')}
        else:
            values = {}
        if key not in values:
            return Message.new_error(message, f'{PROPERTIES.rsplit(".", 1)[0]}.Error.UnknownProperty', key)
        return Message.new_method_return(message, 'v', [Variant(*values[key])])

    def receive(message):
        if message.message_type != MessageType.METHOD_CALL or message.interface != PROPERTIES:
            return None
        model = state()
        if message.member == 'Get' and message.signature == 'ss':
            interface, key = message.body
            if message.path == MANAGER and key == 'WirelessEnabled':
                record(operation='read', tag=model['tag'])
                if model['hold']:
                    return True
            return property_value(message, interface, key, model)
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
    await bus.wait_for_disconnect()


if __name__ == '__main__':
    address, config, events = sys.argv[1:]
    asyncio.run(serve(address, Path(config), Path(events)))
