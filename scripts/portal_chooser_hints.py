"""Pair original chooser input with authenticated backend calls on Luma's private bus."""
import asyncio
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import os
import re
import stat

from dbus_next import Message, MessageType
from dbus_next.aio import MessageBus

from application_content import current_identity

OBJECT = '/org/freedesktop/portal/desktop'
FRONTEND = 'org.freedesktop.portal.Desktop'
PUBLIC = 'org.freedesktop.portal.FileChooser'
BACKEND = 'org.freedesktop.impl.portal.FileChooser'
OPEN_URI = 'org.freedesktop.portal.OpenURI'
APP_CHOOSER = 'org.freedesktop.impl.portal.AppChooser'
METHODS = ('OpenFile', 'SaveFile', 'SaveFiles')
URI_METHODS = {'OpenFile': 'sha{sv}', 'OpenDirectory': 'sha{sv}', 'OpenURI': 'ssa{sv}'}
HINTS = ('current_folder', 'current_file')
TOKEN = re.compile(r'[a-zA-Z0-9_]{1,255}')
MAX_PENDING = 64
RETENTION = 5


class OpenFileSource:
    def __init__(self, fd, identity):
        self.fd = fd
        self.identity = identity
        self.timer = asyncio.get_running_loop().call_later(RETENTION, self.close)

    def take(self):
        self.timer.cancel()
        fd, self.fd = self.fd, None
        return (fd, self.identity) if fd is not None else None

    def close(self):
        if source := self.take():
            os.close(source[0])


@dataclass
class Observation:
    hints: dict | None = None
    source: OpenFileSource | None = None
    default_uri: bytes | None = None
    default_file: bool = False

    def close(self):
        if self.source:
            self.source.close()


def original_file_source(message):
    if message.member != 'OpenFile' or message.body[1] != 0 or len(message.unix_fds) != 1:
        return None
    fd = os.open(f'/proc/self/fd/{message.unix_fds[0]}', os.O_PATH | os.O_CLOEXEC)
    try:
        identity = current_identity(os.fstat(fd))
        if stat.S_ISREG(identity[2]):
            result = OpenFileSource(fd, identity)
            fd = None
            return result
    finally:
        if fd is not None:
            os.close(fd)
    return None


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
            monitor = await asyncio.wait_for(MessageBus(bus_address=address, negotiate_unix_fd=True).connect(), 2)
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
        rules.extend(f"type='method_call',path='{OBJECT}',interface='{OPEN_URI}',member='{method}'"
                     for method in URI_METHODS)
        rules.append(f"type='method_call',path='{OBJECT}',interface='{APP_CHOOSER}',member='ChooseApplication',"
                     f"sender='{FRONTEND}',destination='{backend_bus.unique_name}'")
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
        try:
            if (message.message_type == MessageType.SIGNAL and message.sender == 'org.freedesktop.DBus'
                    and message.interface == 'org.freedesktop.DBus' and message.member == 'NameOwnerChanged'
                    and message.signature == 'sss' and message.body[0] == FRONTEND):
                self.frontend_owner = message.body[2]
                self.clear()
            if message.message_type != MessageType.METHOD_CALL:
                return False
            if message.path == OBJECT:
                self.receive_call(message)
            # The monitor has no authority to reply to calls it observes.
            return True
        finally:
            for fd in message.unix_fds:
                os.close(fd)

    def receive_call(self, message):
        now = asyncio.get_running_loop().time()
        self.originals = {key: value for key, value in self.originals.items() if value[0] > now}
        self.observations = {key: value for key, value in self.observations.items() if value[0] > now}
        if message.destination and message.destination in (FRONTEND, self.frontend_owner):
            if message.interface == PUBLIC and message.member in METHODS and message.signature == 'ssa{sv}':
                self.remember_original(message, message.member, now)
            elif message.interface == OPEN_URI and URI_METHODS.get(message.member) == message.signature:
                self.remember_original(message, OPEN_URI, now)
        elif message.destination == self.backend_name and message.sender == self.frontend_owner:
            if message.interface == BACKEND and message.member in METHODS and message.signature == 'osssa{sv}':
                self.remember_backend(message, message.member, now)
            elif (message.interface == APP_CHOOSER and message.member == 'ChooseApplication'
                  and message.signature == 'ossasa{sv}'):
                self.remember_backend(message, OPEN_URI, now)

    def remember_original(self, message, operation, now):
        options = message.body[-1]
        token = options.get('handle_token')
        if not message.sender or not token or token.signature != 's' or not TOKEN.fullmatch(token.value):
            return
        path = f"{OBJECT}/request/{message.sender[1:].replace('.', '_')}/{token.value}"
        key = operation, path
        if key in self.originals:
            # More than one call claimed the same request identity. Use the
            # frontend's normal result for this ambiguous observation.
            self.originals[key][2].close()
            self.originals[key] = now + RETENTION, '', Observation()
            return
        if len(self.originals) >= MAX_PENDING:
            return
        if operation == OPEN_URI:
            # Bind the caller's request for default handling to this exact URI.
            # Missing, ambiguous and malformed observations keep the chooser.
            ask = options.get('ask')
            use_default = ask is None or (ask.signature == 'b' and ask.value is False)
            if message.member == 'OpenURI':
                digest = hashlib.sha256(message.body[1].encode()).digest() if use_default else None
                self.originals[key] = now + RETENTION, message.destination, Observation(default_uri=digest)
                return
            try:
                source = original_file_source(message)
            except OSError:
                source = None
            self.originals[key] = now + RETENTION, message.destination, Observation(source=source, default_file=use_default)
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
        self.originals[key] = now + RETENTION, message.destination, Observation(hints=hints)

    def remember_backend(self, message, operation, now):
        key = message.sender, message.serial
        _, destination, observed = self.originals.pop((operation, message.body[0]), (0, '', Observation()))
        if destination not in (FRONTEND, message.sender):
            observed.close()
            observed = Observation()
        elif observed.source and message.body[1]:
            # Keep the descriptor only as proof for the caller's existing
            # document grant. It cannot request a silent host launch.
            observed.default_file = False
        if waiter := self.waiters.get(key):
            if not waiter.done():
                waiter.set_result(observed)
            else:
                observed.close()
        elif len(self.observations) < MAX_PENDING:
            self.observations[key] = now + RETENTION, observed
        else:
            observed.close()

    async def take(self, message):
        return (await self.take_observation(message)).hints or {}

    async def take_file(self, message):
        observed = await self.take_observation(message)
        return (observed.source.take() if observed.source else None), observed.default_file

    async def default_requested(self, message, uri):
        observed = await self.take_observation(message)
        return observed.default_uri == hashlib.sha256(uri.encode()).digest()

    async def take_observation(self, message):
        key = message.sender, message.serial
        loop = asyncio.get_running_loop()
        expiry, observed = self.observations.pop(key, (0, Observation()))
        if expiry > loop.time():
            return observed
        observed.close()
        if not self.monitor.connected:
            return Observation()
        self.waiters[key] = future = loop.create_future()
        try:
            return await asyncio.wait_for(future, .15)
        except TimeoutError:
            return Observation()
        finally:
            self.waiters.pop(key)

    def clear(self):
        for _, _, observed in self.originals.values():
            observed.close()
        for _, observed in self.observations.values():
            observed.close()
        self.originals.clear()
        self.observations.clear()

    async def close(self):
        self.clear()
        self.monitor.disconnect()
        with suppress(EOFError, OSError):
            await self.monitor.wait_for_disconnect()
