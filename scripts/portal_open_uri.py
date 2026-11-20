"""Finish standard AppChooser requests and forward confirmed launches to the worker."""
import asyncio
from configparser import Error as ConfigError
import json
import os
from pathlib import Path
import secrets
import socket
import time

from dbus_next import Message, MessageType, Variant

from application_content import ContentIntent, entry_plan
from desktop_catalog import read_entry, resolve_entry_path

INTERFACE = 'org.freedesktop.impl.portal.AppChooser'
LAUNCH = 'org.luma.impl.portal.OpenURI'
XML = f'''<interface name="{INTERFACE}">
<method name="ChooseApplication"><arg type="o" direction="in"/><arg type="s" direction="in"/>
<arg type="s" direction="in"/><arg type="as" direction="in"/><arg type="a{{sv}}" direction="in"/>
<arg type="u" direction="out"/><arg type="a{{sv}}" direction="out"/></method>
<method name="UpdateChoices"><arg type="o" direction="in"/><arg type="as" direction="in"/></method>
</interface><interface name="{LAUNCH}">
<method name="Launch"><arg type="o" direction="in"/><arg type="s" direction="in"/>
<arg type="s" direction="in"/><arg type="b" direction="in"/><arg type="b" direction="out"/></method></interface>'''
ROOT = Path(__file__).resolve().parents[1]
MAX_CHOICES = 128


class OpenURI:
    def __init__(self, backend, fd, frontend):
        self.backend = backend
        self.frontend = frontend.resolve(strict=True)
        self.supervisor = os.getppid()
        self.channel = socket.socket(fileno=fd)
        self.channel.set_inheritable(False)
        self.channel.setblocking(False)
        self.lock = asyncio.Lock()
        self.approved = {}

    async def original_frontend(self, sender):
        reply = await self.backend.bus.call(Message(destination='org.freedesktop.DBus',
            path='/org/freedesktop/DBus', interface='org.freedesktop.DBus',
            member='GetConnectionUnixProcessID', signature='s', body=[sender]))
        if reply.message_type != MessageType.METHOD_RETURN:
            return False
        try:
            proc = Path('/proc', str(reply.body[0]))
            parent = int((proc/'stat').read_text().rsplit(') ', 1)[1].split()[1])
            return parent == self.supervisor and (proc/'exe').resolve(strict=True) == self.frontend
        except (OSError, ValueError, IndexError):
            return False

    def reap_approvals(self):
        now = time.monotonic()
        self.approved = {handle: grant for handle, grant in self.approved.items() if grant[0] > now}

    async def handle(self, message):
        if not await self.original_frontend(message.sender):
            return Message.new_error(message, 'org.freedesktop.DBus.Error.AccessDenied',
                                     'OpenURI requires the original session portal frontend.')
        if message.member == 'Launch':
            return Message.new_method_return(message, 'b', [await self.launch(*message.body)])
        if message.member == 'UpdateChoices':
            handle, choices = message.body
            value = self.backend.active.get(handle)
            if value and value['sender'] == message.sender and value.get('uri_choices') not in (None, choices):
                # A pending selection is tied to the choices originally painted.
                await self.backend.stop_request(value)
            return Message.new_method_return(message)
        return await self.choose(message)

    async def launch(self, handle, desktop_id, uri, chosen):
        self.reap_approvals()
        fingerprint = ''
        if chosen:
            grant = self.approved.pop(handle, None)
            if grant is None or grant[1:3] != (desktop_id, uri):
                return False
            fingerprint = grant[3]
        if self.backend.stopping or self.channel.fileno() < 0 or self.lock.locked():
            return False
        async with self.lock:
            loop = asyncio.get_running_loop()
            request = secrets.token_hex(16)
            packet = json.dumps([request, desktop_id, uri, fingerprint, time.monotonic_ns()+5_000_000_000]).encode()
            try:
                await asyncio.wait_for(loop.sock_sendall(self.channel, packet), 1)
                async with asyncio.timeout(6):
                    while True:
                        reply = await loop.sock_recv(self.channel, 34)
                        if len(reply) != 33:
                            raise OSError('Invalid portal launch reply')
                        if reply[:-1] == request.encode():
                            return reply[-1:] == b'1'
            except TimeoutError:
                return False
            except OSError:
                self.channel.close()
                return False

    async def choose(self, message):
        backend = self.backend
        handle, app_id, _, choices, options = message.body
        response, results = 2, {}
        if (backend.stopping or len(backend.active) >= 8
                or not handle.startswith('/org/freedesktop/portal/desktop/request/')
                or handle in backend.active or not 1 <= len(choices) <= MAX_CHOICES or len(app_id) > 256):
            return Message.new_method_return(message, 'ua{sv}', [response, results])
        uri = options.get('uri')
        if uri is None or uri.signature != 's':
            return Message.new_method_return(message, 'ua{sv}', [response, results])
        content = ContentIntent.parse(dict(version=1, sources=[dict(uri=uri.value)]))
        rows, fingerprints = [], {}
        for choice in dict.fromkeys(choices):
            desktop_id = choice+'.desktop'
            try:
                path = resolve_entry_path(desktop_id, backend.environment)
                entry = read_entry(desktop_id, path, backend.environment, for_handlers=True) if path else None
                if entry is None or entry.dbus_name:
                    continue
                fingerprint, _, _ = entry_plan(entry, backend.environment, content)
            except (OSError, ValueError, ConfigError):
                continue
            rows.append(dict(name=entry.name, choice=choice))
            fingerprints[choice] = fingerprint
        if not rows:
            return Message.new_method_return(message, 'ua{sv}', [response, results])

        value = dict(sender=message.sender, cancelled=False, uri_choices=choices)
        backend.active[handle] = value
        backend.record()
        try:
            initial = options.get('last_choice')
            request = dict(uri=uri.value, app_id=app_id, choices=rows,
                           last_choice=initial.value if initial and initial.signature == 's' else '')
            child = await asyncio.create_subprocess_exec(str(ROOT/'.local/venv/bin/python'),
                str(ROOT/'scripts/portal_uri_chooser.py'), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, env=backend.environment)
            value['process'] = child
            backend.record()
            if not value['cancelled']:
                output, _ = await asyncio.wait_for(child.communicate(json.dumps(request).encode()+b'\n'), 90)
                if not value['cancelled'] and child.returncode == 0:
                    choice = json.loads(output)
                    if choice is None:
                        response = 1
                    elif choice in fingerprints and await backend.authorized(message) and not value['cancelled']:
                        self.reap_approvals()
                        if len(self.approved) < MAX_CHOICES:
                            self.approved[handle] = (time.monotonic()+8, choice+'.desktop', uri.value, fingerprints[choice])
                            response, results = 0, {'choice': Variant('s', choice)}
            if value['cancelled']:
                response = 1
        finally:
            if (process := value.get('process')) is not None and process.returncode is None:
                await backend.stop_request(value)
            backend.active.pop(handle, None)
            backend.record()
        return Message.new_method_return(message, 'ua{sv}', [response, results])

    def close(self):
        self.channel.close()
