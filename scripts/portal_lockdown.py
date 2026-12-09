"""Publish the compositor's lock state to the original portal frontend."""
import asyncio
import json
from pathlib import Path

from dbus_next import Message, Variant


INTERFACE = 'org.freedesktop.impl.portal.Lockdown'
HANDLERS = 'disable-application-handlers'
PROPERTIES = 'org.freedesktop.DBus.Properties'
XML = f'<interface name="{INTERFACE}"><property name="{HANDLERS}" type="b" access="read"/></interface>'


class Lockdown:
    def __init__(self, runtime, bus, path):
        self.runtime = Path(runtime)
        self.bus = bus
        self.path = path
        self.disabled = True
        self.ready = asyncio.Event()

    def properties_reply(self, message):
        value = Variant('b', self.disabled)
        if message.member == 'GetAll' and message.signature == 's':
            return Message.new_method_return(message, 'a{sv}', [{HANDLERS: value}])
        if len(message.body) > 1 and message.body[:2] == [INTERFACE, HANDLERS]:
            if message.member == 'Get' and message.signature == 'ss':
                return Message.new_method_return(message, 'v', [value])
            if message.member == 'Set' and message.signature == 'ssv':
                return Message.new_error(message, 'org.freedesktop.DBus.Error.PropertyReadOnly',
                                         'The compositor owns the application-handler policy')
        return None

    def set_disabled(self, disabled):
        if self.disabled != disabled:
            self.disabled = disabled
            self.bus.send(Message.new_signal(self.path, PROPERTIES, 'PropertiesChanged', 'sa{sv}as',
                                             [INTERFACE, {HANDLERS: Variant('b', disabled)}, []]))

    async def watch(self):
        while True:
            try:
                await self.watch_core()
            except (EOFError, OSError, ValueError):
                self.set_disabled(True)
                await asyncio.sleep(.25)

    async def watch_core(self):
        writer = None
        try:
            async with asyncio.timeout(3):
                reader, writer = await asyncio.open_unix_connection(self.runtime/'control.sock', limit=8192)

                async def receive():
                    line = await reader.readline()
                    if not line:
                        raise EOFError('Core lock state disconnected')
                    message = json.loads(line)
                    if not isinstance(message, dict):
                        raise ValueError('Invalid Core lock state message')
                    return message

                async def request(sequence, command, **fields):
                    writer.write(json.dumps(dict(id=sequence, command=command, **fields)).encode()+b'\n')
                    await writer.drain()
                    reply = await receive()
                    if reply.get('event') != 'reply' or reply.get('id') != sequence or reply.get('status') != 'accepted':
                        raise ValueError('Core did not accept the lock subscription')
                    return reply

                hello = await request(1, 'hello', version=1, token=(self.runtime/'control.token').read_text())
                epoch = hello.get('epoch')
                if not isinstance(epoch, str):
                    raise ValueError('Invalid Core lock state epoch')
                notice = await request(2, 'subscribe_session_lock', epoch=epoch)
            while True:
                if notice.get('epoch') != epoch or type(notice.get('locked')) is not bool:
                    raise ValueError('Invalid Core lock state')
                self.set_disabled(notice['locked'])
                self.ready.set()
                notice = await receive()
                if notice.get('event') != 'session_lock':
                    raise ValueError('Unexpected Core lock state event')
        finally:
            if writer:
                writer.close()
