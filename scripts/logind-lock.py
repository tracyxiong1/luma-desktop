#!/usr/bin/env python3
"""Bridge the owning logind session's Lock signal to the launcher's private Core socket."""
import asyncio
import json
import os
from pathlib import Path
import re
import socket
import sys
from urllib.parse import quote_from_bytes

from portal_runtime import verify

sys.path.insert(0, str(verify()))
from dbus_next import Message, MessageFlag, MessageType
from dbus_next.aio import MessageBus
from dbus_next.errors import AuthError, InvalidMessageError

BUS = 'org.freedesktop.DBus'
BUS_PATH = '/org/freedesktop/DBus'
LOGIN = 'org.freedesktop.login1'
LOGIN_PATH = '/org/freedesktop/login1'
SESSION = LOGIN + '.Session'
SESSION_PATH = LOGIN_PATH + '/session/'
TIMEOUT = 3


class Unavailable(Exception):
    pass


class Report:
    def __init__(self, path):
        self.path = path
        self.requests = 0
        self.last = None
        self.write_failed = False

    def publish(self, state, **values):
        result = dict(state=state, lock_requests=self.requests, **values)
        if result == self.last:
            return
        temporary = self.path.with_suffix('.tmp')
        try:
            temporary.write_text(json.dumps(result) + '\n')
            temporary.replace(self.path)
        except OSError as error:
            if not self.write_failed:
                print(f'Cannot write logind lock status: {error}', file=sys.stderr, flush=True)
            self.write_failed = True
            return
        self.write_failed = False
        self.last = result


async def call(bus, destination, path, interface, member, signature, body, result_signature):
    request = Message(destination=destination, path=path, interface=interface, member=member,
                      signature=signature, body=body, flags=MessageFlag.NO_AUTOSTART)
    reply = await asyncio.wait_for(bus.call(request), TIMEOUT)
    if reply.message_type != MessageType.METHOD_RETURN or reply.signature != result_signature:
        raise Unavailable(reply.error_name or 'unexpected_dbus_reply')
    return reply.body[0] if result_signature else None


async def daemon(bus, method, argument, signature=''):
    return await call(bus, BUS, BUS_PATH, BUS, method, 's', [argument], signature)


async def watch(address, pid, channel, report):
    bus = MessageBus(bus_address=address)
    changed = asyncio.Event()
    owner = path = None

    def receive(message):
        if message.message_type != MessageType.SIGNAL:
            return
        if (message.sender == BUS and message.path == BUS_PATH and message.interface == BUS
                and message.member == 'NameOwnerChanged' and message.signature == 'sss'
                and message.body[0] == LOGIN and message.body[2] != owner):
            changed.set()
        if (not changed.is_set() and path is not None and message.sender == owner and message.path == path
                and message.interface == SESSION and message.member == 'Lock' and message.signature == ''):
            try:
                channel.send(b'L')
            except BlockingIOError:
                # A duplicate lock can be coalesced when the Core already has queued requests.
                return
            except OSError:
                changed.set()
                return
            report.requests += 1
            report.publish('active', owner=owner, session_path=path)

    try:
        await asyncio.wait_for(bus.connect(), TIMEOUT)
        bus.add_message_handler(receive)
        rule = (f"type='signal',sender='{BUS}',path='{BUS_PATH}',interface='{BUS}',"
                f"member='NameOwnerChanged',arg0='{LOGIN}'")
        await daemon(bus, 'AddMatch', rule)
        owner = await daemon(bus, 'GetNameOwner', LOGIN, 's')
        if not re.fullmatch(r':[A-Za-z0-9_.-]+', owner):
            raise Unavailable('invalid_logind_owner')
        # Query the actual Core PID on the same connection that authenticates
        # the sender. An environment session ID or convenience path can name
        # a different login and does not identify the signal object.
        path = await call(bus, owner, LOGIN_PATH, LOGIN + '.Manager', 'GetSessionByPID', 'u', [pid], 'o')
        if not re.fullmatch(SESSION_PATH + r'[A-Za-z0-9_]+', path) or path in {
                SESSION_PATH+'self', SESSION_PATH+'auto'}:
            raise Unavailable('invalid_logind_session_path')
        await daemon(bus, 'AddMatch', f"type='signal',sender='{owner}',path='{path}',"
                                     f"interface='{SESSION}',member='Lock'")
        if changed.is_set():
            return
        report.publish('active', owner=owner, session_path=path)
        disconnected = asyncio.create_task(bus.wait_for_disconnect())
        replaced = asyncio.create_task(changed.wait())
        _, pending = await asyncio.wait((disconnected, replaced), return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        outcomes = await asyncio.gather(disconnected, replaced, return_exceptions=True)
        if isinstance(outcomes[0], Exception):
            raise outcomes[0]
        report.publish('waiting', reason='logind_binding_changed')
    finally:
        bus.remove_message_handler(receive)
        if bus.connected:
            bus.disconnect()


async def monitor(bus_socket, pid, channel, report):
    address = 'unix:path=' + quote_from_bytes(os.fsencode(bus_socket), safe='/')
    while True:
        try:
            await watch(address, pid, channel, report)
        except (AuthError, InvalidMessageError, OSError, EOFError, TimeoutError, Unavailable) as error:
            report.publish('waiting', reason=(str(error) if isinstance(error, Unavailable)
                                             else type(error).__name__))
        await asyncio.sleep(0.5)


if __name__ == '__main__':
    fd, pid, bus_socket, status = sys.argv[1:]
    with socket.socket(fileno=int(fd)) as channel:
        channel.setblocking(False)
        asyncio.run(monitor(bus_socket, int(pid), channel, Report(Path(status))))
