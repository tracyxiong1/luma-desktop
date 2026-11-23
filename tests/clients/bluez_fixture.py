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


async def serve(address, snapshot, observations):
    bus = await MessageBus(bus_address=address).connect()
    responses = set()

    def observe(event, value, **fields):
        with observations.open('a') as stream:
            stream.write(json.dumps(dict(event=event, tag=value['tag'], **fields)) + '\n')

    def receive(message):
        if (message.message_type == MessageType.METHOD_CALL and message.member == 'Set'
                and message.interface == 'org.freedesktop.DBus.Properties'):
            current = json.loads(snapshot.read_text())
            target = current['objects'].get(message.path, {}).get('org.bluez.Adapter1')
            if (target is None or message.signature != 'ssv'
                    or message.body[:2] != ['org.bluez.Adapter1', 'Powered'] or message.body[2].signature != 'b'):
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
                or message.interface != 'org.freedesktop.DBus.ObjectManager'
                or message.member != 'GetManagedObjects'):
            return None
        current = json.loads(snapshot.read_text())
        observe('requested', current)
        objects = {path: {interface: {key: Variant(*item) for key, item in properties.items()}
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

    bus.add_message_handler(receive)
    reply = await bus.request_name('org.bluez', NameFlag.ALLOW_REPLACEMENT | NameFlag.REPLACE_EXISTING)
    assert reply == RequestNameReply.PRIMARY_OWNER
    snapshot.with_suffix('.ready').touch()
    await bus.wait_for_disconnect()


if __name__ == '__main__':
    asyncio.run(serve(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])))
