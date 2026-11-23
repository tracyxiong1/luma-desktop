"""Serve controllable BlueZ wire-format snapshots on a private test bus."""
import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'scripts'))
from portal_runtime import verify

sys.path.insert(0, str(verify()))
from dbus_next import Message, MessageType, NameFlag, RequestNameReply, Variant
from dbus_next.aio import MessageBus

ADAPTER = 'org.bluez.Adapter1'
DEVICE = 'org.bluez.Device1'
DBUS = 'org.freedesktop.DBus'
PROPERTIES = DBUS + '.Properties'
MANAGER = DBUS + '.ObjectManager'


def variants(properties):
    return {key: Variant(*item) for key, item in properties.items()}


async def serve(address, snapshot, observations):
    bus = await MessageBus(bus_address=address).connect()
    responses = set()
    clients = set()

    def observe(event, value, **fields):
        with observations.open('a') as stream:
            stream.write(json.dumps(dict(event=event, tag=value['tag'], **fields)) + '\n')

    def receive(message):
        if message.message_type == MessageType.SIGNAL and message.interface == DBUS and message.member == 'NameOwnerChanged':
            name, _, owner = message.body
            if not owner:
                current = json.loads(snapshot.read_text())
                for sender, path in tuple(clients):
                    if sender == name:
                        clients.remove((sender, path))
                        observe('scan-disconnected', current, path=path, sender=sender)
            return None
        if (message.message_type == MessageType.METHOD_CALL and message.interface == ADAPTER
                and message.member == 'SetDiscoveryFilter'):
            current = json.loads(snapshot.read_text())
            assert message.signature == 'a{sv}' and message.body[0]['Transport'] == Variant('s', 'auto')
            observe('scan-filter', current, path=message.path, sender=message.sender)
            if current.get('scan') == 'filter-unsupported':
                return Message.new_error(message, 'org.bluez.Error.NotSupported', 'Fixture has no discovery filter')
            return Message.new_method_return(message)
        if (message.message_type == MessageType.METHOD_CALL and message.interface == ADAPTER
                and message.member in ('StartDiscovery', 'StopDiscovery')):
            current = json.loads(snapshot.read_text())
            client = (message.sender, message.path)
            target = current['objects'].get(message.path, {}).get(ADAPTER)
            if message.member == 'StartDiscovery':
                observe('scan-start', current, path=message.path, sender=message.sender)
                if target is None or target.get('Powered') != ['b', True]:
                    return Message.new_error(message, 'org.bluez.Error.NotReady', 'Adapter is off')
                if current.get('scan') == 'deny':
                    return Message.new_error(message, 'org.bluez.Error.NotAuthorized', 'Fixture refuses the scan')
                clients.add(client)
                if current.get('scan') == 'hold-start':
                    async def answer_start():
                        while not snapshot.with_suffix('.start-release').exists():
                            await asyncio.sleep(.01)
                        bus.send(Message.new_method_return(message))
                        observe('scan-start-replied', current, path=message.path, sender=message.sender)

                    task = asyncio.create_task(answer_start())
                    responses.add(task)
                    task.add_done_callback(responses.discard)
                    return True
            else:
                observe('scan-stop', current, path=message.path, sender=message.sender, owned=client in clients)
                if client not in clients:
                    return Message.new_error(message, 'org.bluez.Error.Failed', 'Sender does not own the scan')
                clients.remove(client)
            return Message.new_method_return(message)
        if (message.message_type == MessageType.METHOD_CALL and message.member == 'Set'
                and message.interface == PROPERTIES):
            current = json.loads(snapshot.read_text())
            target = current['objects'].get(message.path, {}).get(ADAPTER)
            if (target is None or message.signature != 'ssv'
                    or message.body[:2] != [ADAPTER, 'Powered'] or message.body[2].signature != 'b'):
                return Message.new_error(message, 'org.freedesktop.DBus.Error.InvalidArgs', 'Unexpected power operation')
            enabled = message.body[2].value
            observe('set', current, path=message.path, enabled=enabled)
            if current.get('power') == 'deny':
                return Message.new_error(message, 'org.bluez.Error.NotAuthorized', 'Fixture refuses this operation')
            if current.get('power') != 'ack':
                target['Powered'] = ['b', enabled]
                replacement = snapshot.with_suffix('.updated')
                replacement.write_text(json.dumps(current))
                replacement.replace(snapshot)
            return Message.new_method_return(message)
        if (message.message_type != MessageType.METHOD_CALL or message.path != '/'
                or message.interface != MANAGER
                or message.member != 'GetManagedObjects'):
            return None
        current = json.loads(snapshot.read_text())
        observe('requested', current)
        objects = {path: {interface: variants(properties)
                          for interface, properties in interfaces.items()}
                   for path, interfaces in current['objects'].items()}
        reply = (Message.new_method_return(message, 's', ['wrong signature']) if current.get('invalid')
                 else Message.new_method_return(message, 'a{oa{sa{sv}}}', [objects]))

        async def answer():
            if current.get('hold'):
                while not snapshot.with_suffix('.release').exists():
                    await asyncio.sleep(.01)
            bus.send(reply)
            observe('sent', current)

        task = asyncio.create_task(answer())
        responses.add(task)
        task.add_done_callback(responses.discard)
        return True

    async def changes(previous):
        while True:
            await asyncio.sleep(.03)
            current = json.loads(snapshot.read_text())['objects']
            for path, interfaces in current.items():
                device = interfaces.get(DEVICE)
                if device is None:
                    continue
                old = previous.get(path, {}).get(DEVICE)
                if old is None:
                    bus.send(Message.new_signal('/', MANAGER, 'InterfacesAdded', 'oa{sa{sv}}',
                                                [path, {DEVICE: variants(device)}]))
                elif device != old:
                    changed = {name: value for name, value in device.items() if old.get(name) != value}
                    bus.send(Message.new_signal(path, PROPERTIES, 'PropertiesChanged', 'sa{sv}as',
                                                [DEVICE, variants(changed), list(old.keys()-device.keys())]))
            for path, interfaces in previous.items():
                if DEVICE in interfaces and DEVICE not in current.get(path, {}):
                    bus.send(Message.new_signal('/', MANAGER, 'InterfacesRemoved', 'oas', [path, [DEVICE]]))
            previous = current

    bus.add_message_handler(receive)
    match = await bus.call(Message(destination=DBUS, path='/org/freedesktop/DBus', interface=DBUS,
                                   member='AddMatch', signature='s',
                                   body=[f"type='signal',sender='{DBUS}',member='NameOwnerChanged'"]))
    assert match.message_type == MessageType.METHOD_RETURN
    reply = await bus.request_name('org.bluez', NameFlag.ALLOW_REPLACEMENT | NameFlag.REPLACE_EXISTING)
    assert reply == RequestNameReply.PRIMARY_OWNER
    task = asyncio.create_task(changes(json.loads(snapshot.read_text())['objects']))
    snapshot.with_suffix('.ready').touch()
    try:
        await bus.wait_for_disconnect()
    finally:
        task.cancel()


async def background_scan(address, path, ready):
    bus = await MessageBus(bus_address=address).connect()
    reply = await bus.call(Message(destination='org.bluez', path=path, interface=ADAPTER, member='StartDiscovery'))
    assert reply.message_type == MessageType.METHOD_RETURN
    ready.write_text(bus.unique_name)
    await bus.wait_for_disconnect()


if __name__ == '__main__':
    if sys.argv[1] == '--background-scan':
        asyncio.run(background_scan(sys.argv[2], sys.argv[3], Path(sys.argv[4])))
    else:
        asyncio.run(serve(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])))
