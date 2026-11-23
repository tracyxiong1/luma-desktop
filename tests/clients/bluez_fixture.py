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
AGENT = 'org.bluez.Agent1'
AGENT_MANAGER = 'org.bluez.AgentManager1'


def variants(properties):
    return {key: Variant(*item) for key, item in properties.items()}


async def serve(address, snapshot, observations):
    bus = await MessageBus(bus_address=address).connect()
    responses = set()
    clients = set()
    agents = {}
    pairs = {}

    def observe(event, value, **fields):
        with observations.open('a') as stream:
            stream.write(json.dumps(dict(event=event, tag=value['tag'], **fields)) + '\n')

    async def do_pair(message, current):
        mode = current.get('pair')
        agent_path = agents[message.sender]

        async def ask(member, signature, body, source=bus):
            return await source.call(Message(destination=message.sender, path=agent_path, interface=AGENT,
                                             member=member, signature=signature, body=body))

        if mode == 'confirm':
            wrong_target = await ask('RequestConfirmation', 'ou', [message.path + '_other', 991913])
            impostor = await MessageBus(bus_address=address).connect()
            try:
                wrong_sender = await ask('RequestConfirmation', 'ou', [message.path, 991914], impostor)
            finally:
                impostor.disconnect()
            assert wrong_target.error_name == wrong_sender.error_name == 'org.bluez.Error.Rejected'
            observe('pair-unrelated-rejected', current, sender=message.sender, path=message.path)
        prompts = {
            'confirm': ('RequestConfirmation', 'ou', [4731], []),
            'timeout': ('RequestConfirmation', 'ou', [4731], []),
            'authorize': ('RequestAuthorization', 'o', [], []),
            'pin': ('RequestPinCode', 'o', [], ['A74x']),
            'passkey': ('RequestPasskey', 'o', [], [4731]),
            'display-pin': ('DisplayPinCode', 'os', ['004731'], []),
            'display-passkey': ('DisplayPasskey', 'ouq', [4731, 3], []),
        }
        if mode in prompts:
            action, signature, fields, expected = prompts[mode]
            reply = await ask(action, signature, [message.path, *fields])
            accepted = reply.message_type == MessageType.METHOD_RETURN and reply.body == expected
            observe('pair-prompt', current, action=action, accepted=accepted, path=message.path, sender=message.sender)
            if not accepted:
                bus.send(Message.new_error(message, 'org.bluez.Error.AuthenticationCanceled', 'Fixture pairing canceled'))
                return
            if mode.startswith('display-'):
                while not snapshot.with_suffix('.pair-release').exists():
                    await asyncio.sleep(.02)
        if mode != 'ack':
            latest = json.loads(snapshot.read_text())
            device = latest['objects'][message.path][DEVICE]
            device['Paired'] = ['b', True]
            updated = snapshot.with_suffix('.paired')
            updated.write_text(json.dumps(latest))
            updated.replace(snapshot)
        bus.send(Message.new_method_return(message))

    def receive(message):
        if message.message_type == MessageType.SIGNAL and message.interface == DBUS and message.member == 'NameOwnerChanged':
            name, _, owner = message.body
            if not owner:
                current = json.loads(snapshot.read_text())
                for sender, path in tuple(clients):
                    if sender == name:
                        clients.remove((sender, path))
                        observe('scan-disconnected', current, path=path, sender=sender)
                if agents.pop(name, None):
                    observe('pair-disconnected', current, sender=name)
                for key in tuple(pairs):
                    if key[0] == name:
                        pairs.pop(key).cancel()
            return None
        if (message.message_type == MessageType.METHOD_CALL
                and ((message.interface == DEVICE and message.member in ('Connect', 'Disconnect'))
                     or (message.interface == ADAPTER and message.member == 'RemoveDevice'))):
            current = json.loads(snapshot.read_text())
            removing = message.member == 'RemoveDevice'
            expected_signature = 'o' if removing else ''
            if message.signature != expected_signature:
                return Message.new_error(message, 'org.bluez.Error.InvalidArguments', 'Invalid fixture signature')
            path = message.body[0] if removing else message.path
            target = current['objects'].get(path, {}).get(DEVICE)
            if (not target or target.get('Paired') != ['b', True]
                    or (removing and target.get('Adapter') != ['o', message.path])):
                return Message.new_error(message, 'org.bluez.Error.InvalidArguments', 'Unknown paired fixture device')
            observe('manage', current, method=message.member, path=path, sender=message.sender,
                    destination_path=message.path)
            if current.get('manage') == 'deny':
                return Message.new_error(message, 'org.bluez.Error.NotAuthorized', 'Fixture refuses the operation')
            if current.get('manage') == 'ack':
                return Message.new_method_return(message)

            def apply():
                latest = json.loads(snapshot.read_text())
                if removing:
                    del latest['objects'][path]
                else:
                    latest['objects'][path][DEVICE]['Connected'] = ['b', message.member == 'Connect']
                temporary = snapshot.with_suffix('.managed')
                temporary.write_text(json.dumps(latest))
                temporary.replace(snapshot)
                return Message.new_method_return(message)

            if current.get('manage') == 'hold':
                async def answer_management():
                    while not snapshot.with_suffix('.manage-release').exists():
                        await asyncio.sleep(.02)
                    bus.send(apply())
                    observe('manage-replied', current, method=message.member, path=path, sender=message.sender)

                task = asyncio.create_task(answer_management())
                responses.add(task)
                task.add_done_callback(responses.discard)
                return True
            return apply()
        if message.message_type == MessageType.METHOD_CALL and message.interface == AGENT_MANAGER:
            current = json.loads(snapshot.read_text())
            if message.member == 'RegisterAgent' and message.signature == 'os' and message.body[1] == 'KeyboardDisplay':
                agents[message.sender] = message.body[0]
                observe('pair-register', current, sender=message.sender)
                return Message.new_method_return(message)
            if message.member == 'UnregisterAgent' and agents.get(message.sender) == message.body[0]:
                del agents[message.sender]
                observe('pair-unregister', current, sender=message.sender)
                return Message.new_method_return(message)
            observe('pair-unexpected-agent-method', current, method=message.member)
            return Message.new_error(message, 'org.bluez.Error.NotAuthorized', 'No default agent in fixture')
        if (message.message_type == MessageType.METHOD_CALL and message.interface == DEVICE
                and message.member in ('Pair', 'CancelPairing')):
            current = json.loads(snapshot.read_text())
            key = (message.sender, message.path)
            if message.member == 'CancelPairing':
                observe('pair-cancel', current, path=message.path, sender=message.sender)
                task = pairs.pop(key, None)
                if task:
                    task.cancel()
                return Message.new_method_return(message)
            if message.sender not in agents or DEVICE not in current['objects'].get(message.path, {}):
                return Message.new_error(message, 'org.bluez.Error.NotAuthorized', 'Missing owned agent or device')
            observe('pair-start', current, path=message.path, sender=message.sender)
            task = asyncio.create_task(do_pair(message, current))
            pairs[key] = task
            task.add_done_callback(lambda _: pairs.pop(key, None))
            return True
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
