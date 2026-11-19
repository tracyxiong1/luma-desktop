"""Private policy authority and contemporary profile interface for the GUI verifier."""
import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'scripts'))
from portal_runtime import verify

sys.path.insert(0, str(verify()))
from dbus_next import Message, MessageType, RequestNameReply, Variant
from dbus_next.aio import MessageBus

POLKIT = 'org.freedesktop.PolicyKit1'
AUTHORITY = f'{POLKIT}.Authority'
MODERN = 'org.freedesktop.UPower.PowerProfiles'
PROPERTIES = 'org.freedesktop.DBus.Properties'


async def serve(address, directory, service):
    bus = await MessageBus(bus_address=address).connect()
    mode = 'balanced'
    tasks = set()

    def receive(message):
        nonlocal mode
        if message.message_type != MessageType.METHOD_CALL:
            return None
        if service == POLKIT and message.path == '/org/freedesktop/PolicyKit1/Authority':
            if message.interface == PROPERTIES and message.member == 'GetAll':
                return Message.new_method_return(message, 'a{sv}', [{
                    'BackendName': Variant('s', 'Luma verification fixture'),
                    'BackendVersion': Variant('s', '1'),
                    'BackendFeatures': Variant('u', 0),
                }])
            if message.interface == AUTHORITY and message.member == 'CheckAuthorization':
                assert message.body[0][0] == 'system-bus-name'
                policy = (directory/'policy').read_text()
                with (directory/'authorization.jsonl').open('a') as stream:
                    stream.write(json.dumps(dict(action=message.body[1], policy=policy)) + '\n')

                async def answer():
                    if policy == 'hold':
                        while not (directory/'release').exists():
                            await asyncio.sleep(.02)
                    allowed = policy == 'allow' and message.body[1] == 'net.hadess.PowerProfiles.switch-profile'
                    await bus.send(Message.new_method_return(message, '(bba{ss})', [[allowed, False, {}]]))

                task = asyncio.create_task(answer())
                tasks.add(task)
                task.add_done_callback(tasks.discard)
                return True
        if (service == MODERN and message.path == '/org/freedesktop/UPower/PowerProfiles'
                and message.interface == PROPERTIES):
            if message.member == 'GetAll' and message.body == [MODERN]:
                return Message.new_method_return(message, 'a{sv}', [{
                    'ActiveProfile': Variant('s', mode),
                    'Profiles': Variant('aa{sv}', [{'Profile': Variant('s', offered)}
                                 for offered in ('power-saver', 'balanced', 'performance')]),
                    'PerformanceDegraded': Variant('s', 'high-operating-temperature' if mode == 'performance' else ''),
                }])
            if message.member == 'Set' and message.body[:2] == [MODERN, 'ActiveProfile']:
                mode = message.body[2].value
                (directory/'modern-mode').write_text(mode)
                return Message.new_method_return(message)
        return None

    bus.add_message_handler(receive)
    assert await bus.request_name(service) == RequestNameReply.PRIMARY_OWNER
    (directory/f'{service}.ready').touch()
    await bus.wait_for_disconnect()


if __name__ == '__main__':
    asyncio.run(serve(sys.argv[1], Path(sys.argv[2]), sys.argv[3]))
