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
MANAGER = LOGIN + '.Manager'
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
        self.sleep_state = None
        self.sleep_sequence = 0
        self.hint_state = None
        self.locked_hint = None
        self.hint_generation = 0

    def publish(self, state, **values):
        result = dict(state=state, monitor_pid=os.getpid(), lock_requests=self.requests, **values)
        if self.sleep_state is not None:
            result.update(sleep=self.sleep_state, sleep_sequence=self.sleep_sequence)
        if self.hint_state is not None:
            result.update(hint=self.hint_state, locked_hint=self.locked_hint)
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


def discard_reply(task):
    if not task.cancelled() and task.exception() is None:
        for fd in task.result().unix_fds:
            os.close(fd)


async def call(bus, destination, path, interface, member, signature, body, result_signature):
    request = Message(destination=destination, path=path, interface=interface, member=member,
                      signature=signature, body=body, flags=MessageFlag.NO_AUTOSTART)
    pending = asyncio.create_task(bus.call(request))
    try:
        reply = await asyncio.wait_for(asyncio.shield(pending), TIMEOUT)
    except BaseException:
        pending.add_done_callback(discard_reply)
        raise
    valid = (reply.sender == destination and reply.message_type == MessageType.METHOD_RETURN
             and reply.signature == result_signature)
    if valid and result_signature == 'h' and reply.body == [0] and len(reply.unix_fds) == 1:
        fd, = reply.unix_fds
        try:
            os.set_inheritable(fd, False)
        except OSError:
            os.close(fd)
            raise
        return fd
    for fd in reply.unix_fds:
        os.close(fd)
    if not valid or reply.unix_fds or result_signature == 'h':
        raise Unavailable(reply.error_name or 'unexpected_dbus_reply')
    return reply.body[0] if result_signature else None


async def daemon(bus, method, argument, signature=''):
    return await call(bus, BUS, BUS_PATH, BUS, method, 's', [argument], signature)


async def cancel_tasks(tasks):
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def until_signal(events, expected):
    while await events.get() != expected:
        pass


class CoreReplies:
    """One reader for correlated frame acknowledgements and lock state packets."""
    def __init__(self, channel, generation):
        self.channel = channel
        self.generation = generation
        self.frame = None
        self.frame_changed = asyncio.Event()
        self.locked = None
        self.hint_changed = asyncio.Event()

    async def read(self):
        loop = asyncio.get_running_loop()
        while True:
            reply = await loop.sock_recv(self.channel, 16)
            if not reply:
                raise ConnectionError('Core lock socket closed')
            if len(reply) == 9 and reply[0] == ord('F'):
                self.frame = reply[1:]
                self.frame_changed.set()
            if len(reply) == 10 and reply[:9] == b'H'+self.generation and reply[9] <= 1:
                self.locked = bool(reply[9])
                self.hint_changed.set()

    async def wait_frame(self, token):
        while self.frame != token:
            await self.frame_changed.wait()
            self.frame_changed.clear()

    async def next_hint(self):
        await self.hint_changed.wait()
        self.hint_changed.clear()
        return self.locked


async def publish_hints(bus, owner, path, changed, replies, report, publish):
    loop = asyncio.get_running_loop()
    await loop.sock_sendall(replies.channel, b'H'+replies.generation)
    while True:
        locked = await replies.next_hint()
        if changed.is_set():
            return
        try:
            await call(bus, owner, path, SESSION, 'SetLockedHint', 'b', [locked], '')
        except (Unavailable, TimeoutError):
            report.hint_state = 'unavailable'
            report.locked_hint = None
        else:
            report.hint_state = 'reported'
            report.locked_hint = locked
        if not changed.is_set():
            publish()


async def sleep_cycles(bus, owner, changed, events, channel, replies, report, publish):
    loop = asyncio.get_running_loop()
    inhibitor = None
    acquisition = None

    async def release_inhibitor():
        nonlocal acquisition, inhibitor
        if acquisition is not None:
            await cancel_tasks((acquisition,))
            acquisition = None
        if inhibitor is not None:
            os.close(inhibitor)
            inhibitor = None

    def update(state):
        report.sleep_state = state
        publish()

    async def acquire_inhibitor(sequence):
        nonlocal inhibitor
        try:
            inhibitor = await call(bus, owner, LOGIN_PATH, MANAGER, 'Inhibit', 'ssss',
                                   ['sleep', 'Luma Desktop', 'Cover the session before sleep', 'delay'], 'h')
        except (Unavailable, TimeoutError, OSError):
            state = 'inhibitor_unavailable'
        else:
            state = 'armed'
        if not changed.is_set() and report.sleep_sequence == sequence:
            update(state)

    async def prepare():
        report.sleep_sequence += 1
        token = report.sleep_sequence.to_bytes(8, 'big')
        await loop.sock_sendall(channel, b'S'+token)
        update('preparing')
        return token

    property_value = await call(bus, owner, LOGIN_PATH, 'org.freedesktop.DBus.Properties',
                                'Get', 'ss', [MANAGER, 'PreparingForSleep'], 'v')
    if property_value.signature != 'b':
        raise Unavailable('invalid_logind_sleep_state')
    preparing = property_value.value
    try:
        while not changed.is_set():
            # A lookup or an earlier frame acknowledgement can leave several
            # signals queued. Reconcile state before opening authentication,
            # while still retiring old credentials after a completed sleep.
            saw_prepare = preparing
            while not events.empty():
                preparing = events.get_nowait()
                saw_prepare |= preparing
            if saw_prepare and not preparing:
                await prepare()
                continue
            if not preparing:
                # This is a single nonblocking packet. If the channel is full,
                # reconnect and reconcile again rather than queue an old wake.
                channel.send(b'W')
                update('arming')
                # Keep consuming sleep signals while logind sends the descriptor.
                acquisition = asyncio.create_task(acquire_inhibitor(report.sleep_sequence))
                await until_signal(events, True)

            if changed.is_set():
                return
            token = await prepare()
            awake = asyncio.create_task(until_signal(events, False))
            frame = asyncio.create_task(replies.wait_frame(token))
            tasks = (awake, frame)
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if frame in done:
                    frame.result()
                    await release_inhibitor()
                    update('covered')
                await awake
            finally:
                await cancel_tasks(tasks)
            await release_inhibitor()
            preparing = False
    finally:
        await release_inhibitor()


async def watch(address, pid, channel, report, sleep_enabled, hint_enabled):
    bus = MessageBus(bus_address=address, negotiate_unix_fd=sleep_enabled)
    changed = asyncio.Event()
    sleep_events = asyncio.Queue(maxsize=32) if sleep_enabled else None
    owner = path = None
    tasks = []

    def publish():
        report.publish('active', owner=owner, session_path=path)

    def receive(message):
        if message.unix_fds and message.message_type not in (MessageType.METHOD_RETURN, MessageType.ERROR):
            for fd in message.unix_fds:
                os.close(fd)
            return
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
            publish()
        if (sleep_events is not None and not changed.is_set() and path is not None
                and message.sender == owner and message.path == LOGIN_PATH and message.interface == MANAGER
                and message.member == 'PrepareForSleep' and message.signature == 'b'):
            if sleep_events.full():
                changed.set()
            else:
                sleep_events.put_nowait(message.body[0])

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
        path = await call(bus, owner, LOGIN_PATH, MANAGER, 'GetSessionByPID', 'u', [pid], 'o')
        if not re.fullmatch(SESSION_PATH + r'[A-Za-z0-9_]+', path) or path in {
                SESSION_PATH+'self', SESSION_PATH+'auto'}:
            raise Unavailable('invalid_logind_session_path')
        await daemon(bus, 'AddMatch', f"type='signal',sender='{owner}',path='{path}',"
                                     f"interface='{SESSION}',member='Lock'")
        if sleep_enabled:
            await daemon(bus, 'AddMatch', f"type='signal',sender='{owner}',path='{LOGIN_PATH}',"
                                         f"interface='{MANAGER}',member='PrepareForSleep'")
        if changed.is_set():
            return
        report.sleep_state = 'waiting' if sleep_enabled else None
        report.hint_state = 'waiting' if hint_enabled else None
        report.locked_hint = None
        publish()
        tasks = [asyncio.create_task(bus.wait_for_disconnect()), asyncio.create_task(changed.wait())]
        if sleep_enabled or hint_enabled:
            report.hint_generation += 1
            replies = CoreReplies(channel, report.hint_generation.to_bytes(8, 'big'))
            tasks.append(asyncio.create_task(replies.read()))
        if sleep_enabled:
            tasks.append(asyncio.create_task(sleep_cycles(
                bus, owner, changed, sleep_events, channel, replies, report, publish)))
        if hint_enabled:
            tasks.append(asyncio.create_task(publish_hints(bus, owner, path, changed, replies, report, publish)))
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        report.sleep_state = 'waiting' if sleep_enabled else None
        report.hint_state = 'waiting' if hint_enabled else None
        report.locked_hint = None
        report.publish('waiting', reason='logind_binding_changed')
    finally:
        await cancel_tasks(tasks)
        bus.remove_message_handler(receive)
        if bus.connected:
            bus.disconnect()


async def monitor(bus_socket, pid, channel, report, sleep_enabled, hint_enabled):
    address = 'unix:path=' + quote_from_bytes(os.fsencode(bus_socket), safe='/')
    while True:
        try:
            await watch(address, pid, channel, report, sleep_enabled, hint_enabled)
        except (AuthError, InvalidMessageError, OSError, EOFError, TimeoutError, Unavailable) as error:
            report.sleep_state = 'waiting' if sleep_enabled else None
            report.hint_state = 'waiting' if hint_enabled else None
            report.locked_hint = None
            report.publish('waiting', reason=(str(error) if isinstance(error, Unavailable)
                                             else type(error).__name__))
        await asyncio.sleep(0.5)


async def answer_health(channel):
    loop = asyncio.get_running_loop()
    while probe := await loop.sock_recv(channel, 8):
        if len(probe) == 8:
            await loop.sock_sendall(channel, probe)


async def run_monitor(health, watch_logind):
    tasks = (asyncio.create_task(answer_health(health)), asyncio.create_task(watch_logind))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        await cancel_tasks(tasks)


if __name__ == '__main__':
    fd, pid, bus_socket, status, health_fd, *features = sys.argv[1:]
    with socket.socket(fileno=int(fd)) as channel, socket.socket(fileno=int(health_fd)) as health:
        channel.setblocking(False)
        asyncio.run(run_monitor(health, monitor(
            bus_socket, int(pid), channel, Report(Path(status)), 'sleep' in features, 'hint' in features)))
