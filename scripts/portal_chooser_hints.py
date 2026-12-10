"""Pair original FileChooser hints with their authenticated backend calls."""
import asyncio
from contextlib import suppress
import os
import re

from dbus_next import Message, MessageType
from dbus_next.aio import MessageBus


OBJECT = '/org/freedesktop/portal/desktop'
FRONTEND = 'org.freedesktop.portal.Desktop'
PUBLIC = 'org.freedesktop.portal.FileChooser'
BACKEND = 'org.freedesktop.impl.portal.FileChooser'
METHODS = ('OpenFile', 'SaveFile', 'SaveFiles')
HINTS = ('current_folder', 'current_file')
TOKEN = re.compile(r'[a-zA-Z0-9_]{1,255}')
MAX_PENDING = 64
RETENTION = 5


class ChooserHints:
    def __init__(self, monitor, backend_name):
        self.monitor = monitor
        self.backend_name = backend_name
        self.frontend_owner = None
        self.originals = {}
        self.observations = {}
        self.waiters = {}

    @classmethod
    async def connect(cls, address, backend_bus):
        try:
            monitor = await asyncio.wait_for(MessageBus(bus_address=address).connect(), 2)
        except (EOFError, OSError, TimeoutError):
            return None
        observer = cls(monitor, backend_bus.unique_name)
        monitor.add_message_handler(observer.receive)
        rules = ["type='signal',sender='org.freedesktop.DBus',interface='org.freedesktop.DBus',"
                 f"member='NameOwnerChanged',arg0='{FRONTEND}'"]
        for method in METHODS:
            path = f"type='method_call',path='{OBJECT}',member='{method}'"
            rules.append(f"{path},interface='{PUBLIC}'")
            rules.append(f"{path},interface='{BACKEND}',sender='{FRONTEND}',destination='{backend_bus.unique_name}'")
        try:
            reply = await asyncio.wait_for(monitor.call(Message(destination='org.freedesktop.DBus',
                path='/org/freedesktop/DBus', interface='org.freedesktop.DBus.Monitoring',
                member='BecomeMonitor', signature='asu', body=[rules, 0])), 2)
            if reply.message_type == MessageType.METHOD_RETURN:
                owner = await asyncio.wait_for(backend_bus.call(Message(destination='org.freedesktop.DBus',
                    path='/org/freedesktop/DBus', interface='org.freedesktop.DBus',
                    member='GetNameOwner', signature='s', body=[FRONTEND])), 2)
                if observer.frontend_owner is None and owner.message_type == MessageType.METHOD_RETURN:
                    observer.frontend_owner = owner.body[0]
                return observer
        except (EOFError, OSError, TimeoutError):
            pass
        monitor.disconnect()
        return None

    def receive(self, message):
        if (message.message_type == MessageType.SIGNAL and message.sender == 'org.freedesktop.DBus'
                and message.interface == 'org.freedesktop.DBus' and message.member == 'NameOwnerChanged'
                and message.signature == 'sss' and message.body[0] == FRONTEND):
            self.frontend_owner = message.body[2]
            self.originals.clear()
            self.observations.clear()
        if message.message_type != MessageType.METHOD_CALL:
            return False
        # The monitor has no authority to reply to calls it observes.
        if message.path == OBJECT and message.member in METHODS:
            now = asyncio.get_running_loop().time()
            self.originals = {key: value for key, value in self.originals.items() if value[0] > now}
            self.observations = {key: value for key, value in self.observations.items() if value[0] > now}
            if (message.interface == PUBLIC and message.signature == 'ssa{sv}'
                    and message.destination and message.destination in (FRONTEND, self.frontend_owner)):
                self.remember_original(message, now)
            elif (message.interface == BACKEND and message.signature == 'osssa{sv}'
                  and message.destination == self.backend_name and message.sender == self.frontend_owner):
                self.remember_backend(message, now)
        return True

    def remember_original(self, message, now):
        options = message.body[-1]
        token = options.get('handle_token')
        if not message.sender or not token or token.signature != 's' or not TOKEN.fullmatch(token.value):
            return
        path = f"{OBJECT}/request/{message.sender[1:].replace('.', '_')}/{token.value}"
        key = message.member, path
        if key in self.originals:
            # More than one call claimed the same request identity. Use the
            # frontend's normal result for this ambiguous observation.
            self.originals[key] = now + RETENTION, '', {}
            return
        if len(self.originals) >= MAX_PENDING:
            return
        hints = {}
        for field in HINTS:
            value = options.get(field)
            if value is None or value.signature != 'ay':
                continue
            raw = bytes(value.value)
            hints[field] = (os.fsdecode(raw[:-1]) if 1 < len(raw) <= 4097 and raw.startswith(b'/')
                            and raw.endswith(b'\0') and b'\0' not in raw[:-1] else None)
        # Keep only path hints, never the application title or other options.
        self.originals[key] = now + RETENTION, message.destination, hints

    def remember_backend(self, message, now):
        key = message.sender, message.serial
        _, destination, hints = self.originals.pop((message.member, message.body[0]), (0, '', {}))
        if destination not in (FRONTEND, message.sender):
            hints = {}
        if waiter := self.waiters.get(key):
            if not waiter.done():
                waiter.set_result(hints)
        elif len(self.observations) < MAX_PENDING:
            self.observations[key] = now + RETENTION, hints

    async def take(self, message):
        key = message.sender, message.serial
        loop = asyncio.get_running_loop()
        expiry, hints = self.observations.pop(key, (0, {}))
        if expiry > loop.time():
            return hints
        if not self.monitor.connected:
            return {}
        self.waiters[key] = future = loop.create_future()
        try:
            return await asyncio.wait_for(future, .15)
        except TimeoutError:
            return {}
        finally:
            self.waiters.pop(key)

    async def close(self):
        self.monitor.disconnect()
        with suppress(EOFError, OSError):
            await self.monitor.wait_for_disconnect()
