#!/usr/bin/env python3
"""Exercise logind sleep protection and real inhibitor FDs on an isolated bus."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import runpy
import select
import signal
import tempfile
import time

from capture import capture
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
LOGIND = runpy.run_path(str(ROOT/'scripts/verify-logind-lock.py'))
FixtureBus, launch = LOGIND['FixtureBus'], LOGIND['launch']
Message, MessageType = LOGIND['Message'], LOGIND['MessageType']
from dbus_next import Variant

LOCK, HELPERS, READ = (LOGIND[name] for name in ('LOCK', 'HELPERS', 'READ'))
LOGIN, PATH, FIRST = (LOGIND[name] for name in ('LOGIN', 'PATH', 'FIRST'))
MANAGER = LOGIN+'.Manager'


class SleepService:
    def __init__(self, *, deny=False):
        self.deny = deny
        self.preparing = False
        self.inhibitors = []

    def receive(self, bus, message):
        if message.message_type != MessageType.METHOD_CALL or message.path != PATH:
            return None
        if (message.interface == 'org.freedesktop.DBus.Properties' and message.member == 'Get'
                and message.body == [MANAGER, 'PreparingForSleep']):
            return Message.new_method_return(message, 'v', [Variant('b', self.preparing)])
        if message.interface != MANAGER or message.member != 'Inhibit':
            return None
        if (self.deny or message.signature != 'ssss' or message.body[:2] != ['sleep', 'Luma Desktop']
                or not message.body[2] or message.body[3] != 'delay' or self.preparing):
            return Message.new_error(message, LOGIN+'.Unavailable', 'Inhibitor refused by fixture')
        read_fd, write_fd = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        self.inhibitors.append(read_fd)

        async def transfer():
            try:
                await bus.send(Message.new_method_return(message, 'h', [0], [write_fd]))
            finally:
                os.close(write_fd)

        asyncio.create_task(transfer())
        return True

    def signal(self, bus, peer, preparing, *, authentic=True, path=PATH, interface=MANAGER):
        if authentic:
            self.preparing = preparing

        async def send():
            await peer.send(Message.new_signal(path, interface, 'PrepareForSleep', 'b', [preparing]))

        bus.run(send())

    @staticmethod
    def closed(fd):
        return bool(select.select([fd], [], [], 0)[0]) and os.read(fd, 1) == b''

    def close(self):
        for fd in self.inhibitors:
            os.close(fd)
        self.inhibitors.clear()


def exercise(bus, service, session, run, commands, control, remote_input, record, hints):
    pid = session['compositor_pid']
    assert f'PPid:\t{session["session_pid"]}\n' in Path(f'/proc/{pid}/status').read_text()
    def claim(sleeper, hint):
        def receive(peer, message):
            result = sleeper.receive(peer, message)
            return hint.receive(peer, message) if result is None and hint else result
        peer = bus.add(handler=receive)
        bus.bindings[(peer.unique_name, pid)] = FIRST
        bus.claim(peer)
        return peer

    initial_hint = hints(FIRST) if hints else None
    owner = claim(service, initial_hint)

    def status():
        return READ(run/'logind-lock.json')

    def arm(number):
        wait(lambda: status().get('sleep') == 'armed' and len(service.inhibitors) == number,
             f'sleep delay inhibitor {number}')
        fd = service.inhibitors[-1]
        assert not service.closed(fd)
        return fd

    def black(name):
        image = capture(session['display'], session['xauthority'], run/(name+'.png'), session['host_window'])
        return image.getextrema() == ((0, 0),)*3

    def metrics():
        return control.request('metrics')

    first_fd = arm(1)
    if initial_hint:
        wait(lambda: status().get('hint') == 'reported', 'initial normal frame hint')
        assert initial_hint.values() == [False]
    assert metrics()['session_lock'] == 'unlocked'
    assert not black('00-before-sleep')
    outsider = bus.add()
    service.signal(bus, outsider, True, authentic=False)
    service.signal(bus, owner, True, authentic=False, path=FIRST)
    service.signal(bus, owner, True, authentic=False, interface=LOGIN+'.Session')
    time.sleep(.2)
    assert not service.closed(first_fd) and metrics()['sleep_lock'] == 'awake'
    assert status()['sleep_sequence'] == 0
    record('the actual delay FD is held while unbound senders, paths and interfaces are ignored')

    os.kill(pid, signal.SIGSTOP)
    try:
        service.signal(bus, owner, True)
        service.signal(bus, owner, True)
        wait(lambda: status().get('sleep') == 'preparing', 'prepare reaches the monitor', timeout=2)
        assert status()['sleep_sequence'] == 1
        assert not service.closed(first_fd)
        record('the inhibitor remains held while Core is stopped and cannot submit a protected frame')
    finally:
        os.kill(pid, signal.SIGCONT)
    wait(lambda: status().get('sleep') == 'covered' and service.closed(first_fd), 'released after protected frame')
    assert metrics()['sleep_lock'] == 'covered' and metrics()['session_lock'] == 'sleep_protected'
    assert metrics()['presented_windows'] == []
    wait(lambda: black('01-covered'), 'whole canvas covered')
    if initial_hint:
        wait(lambda: status().get('locked_hint') is True, 'matching protected frame hint')
        assert initial_hint.values() == [False, True]
    assert not (commands/'pid').exists()
    if remote_input:
        assert control.request('remote_input_status')['remote_input']['phase'] != 'active'
    record('Core submits black pixels before releasing the delay FD, including before a remote lease')

    remote = RemoteInput(session, run, control) if remote_input else None
    try:
        desktop = HELPERS['Desktop'](run, session, control, remote)
        desktop.send('key', 'a', 'Return')
        assert metrics()['sleep_lock'] == 'covered'
        assert black('02-protected-during-input') and not (commands/'pid').exists()

        def locker():
            wait(lambda: metrics()['session_lock'] == 'locked', 'fresh locker confirmed')
            (commands/'draw').touch()
            color = LOCK['LOCK_COLOR']
            def visible():
                image = capture(session['display'], session['xauthority'], run/'locker.png', session['host_window'])
                return image.getpixel((125, 125)) == color and (commands/'keyboard').is_file()
            wait(visible, 'genuine lock surface with keyboard focus')
            if remote:
                wait(lambda: LOCK['REMOTE_STRIP'](remote, 100, 128, 64, y=100).getpixel((25, 25)) == color,
                     'auth surface decodes on RFB')
            return int((commands/'pid').read_text())

        service.signal(bus, owner, False)
        second_fd = arm(2)
        original_locker = locker()
        if initial_hint:
            assert initial_hint.values() == [False, True]
        desktop.send('key', 'a', 'Return')
        wait(lambda: metrics()['session_lock'] == 'unlocked', 'legitimate credentials after wake')
        if initial_hint:
            wait(lambda: status().get('locked_hint') is False, 'unlocked frame hint after wake')
            assert initial_hint.values() == [False, True, False]
            record('sleep frame acknowledgements and LockedHint share the channel and wake keeps the true hint until authentication')
        record('wake rearms the delay FD and desktop access requires authentication in a new locker')

        for entry in commands.iterdir():
            entry.unlink()
        bus.signal(owner, FIRST)
        prior = locker()
        assert prior != original_locker
        desktop.send('key', 'a')
        # Give the original locker a real input edge, withhold its Return, and
        # exercise a new sleep generation before a queued older frame can ack.
        os.kill(pid, signal.SIGSTOP)
        try:
            service.signal(bus, owner, True)
            wait(lambda: status().get('sleep_sequence') == 2, 'second sleep request', timeout=2)
            service.signal(bus, owner, False)
            third_fd = arm(3)
            assert service.closed(second_fd)
            service.signal(bus, owner, True)
            wait(lambda: status().get('sleep_sequence') == 3, 'third sleep request', timeout=2)
            assert not service.closed(third_fd)
        finally:
            os.kill(pid, signal.SIGCONT)
        wait(lambda: status().get('sleep') == 'covered' and service.closed(third_fd), 'current generation acknowledged')
        wait(lambda: not Path(f'/proc/{prior}').exists(), 'original focused locker retired')
        assert black('03-latest-protected-frame')
        record('an early wake and another prepare retire the previous locker and wait for the newest frame')

        for entry in commands.iterdir():
            entry.unlink()
        bus.run(owner.release_name(LOGIN))
        wait(lambda: status().get('state') == 'waiting', 'sleep monitor unbound')
        assert black('04-owner-loss')
        replacement = SleepService(deny=True)
        try:
            successor = claim(replacement, hints(FIRST) if hints else None)
            wait(lambda: status().get('owner') == successor.unique_name
                 and status().get('sleep') == 'inhibitor_unavailable', 'successor awake property reconciled')
            assert locker() != prior
            desktop.send('key', 'Return')
            wait(lambda: (commands/'rejected').is_file(), 'old partial credential discarded')
            assert metrics()['session_lock'] == 'locked'
            desktop.send('key', 'a', 'Return')
            wait(lambda: metrics()['session_lock'] == 'unlocked', 'explicit auth after rebinding')
            record('loss of the sleep owner preserves protection and its successor restores fresh authenticated unlock')

            assert not replacement.inhibitors
            replacement.signal(bus, successor, True)
            wait(lambda: status().get('sleep') == 'covered' and black('05-cover-without-inhibitor'),
                 'session protects itself even when delay FD was denied')
            record('a denied inhibitor is reported while an authentic prepare signal still covers the session')
        finally:
            replacement.close()
    finally:
        if remote:
            remote.close(control)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--with-hint', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='logind-sleep-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    files = [Path(__file__).resolve(), *(ROOT/'scripts'/name for name in (
        'run-session.py', 'logind-lock.py', 'verify-logind-lock.py', 'verify-logind-hint.py', 'verify-session-lock.py')),
        *(ROOT/'crates/luma-compositor/src'/name for name in (
        'logind_lock.rs', 'session_lock.rs', 'control.rs', 'winit.rs')),
        ROOT/'tests/clients/session-lock.c']
    result = dict(passed=False, remote_input=args.remote_input, hint=args.with_hint, checks=[],
                  compositor_sha256=LOCK['digest'](LOCK['CORE']),
                  source_sha256={str(path.relative_to(ROOT)): LOCK['digest'](path) for path in files})
    reference = tuple(map(Path, ('/tmp/.X11-unix/X1', '/tmp/.X1-lock', '/run/dbus/system_bus_socket')))
    original = tuple(map(path_identity, reference))

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        binary, protocol = LOCK['build_fixture'](base)
        result['fixture_sha256'] = LOCK['digest'](binary)
        result['protocol_sha256'] = LOCK['digest'](protocol)
        with tempfile.TemporaryDirectory(prefix='luma-sleep-bus-') as shared:
            bus = FixtureBus(Path(shared))
            service = SleepService()
            hints = (runpy.run_path(str(ROOT/'scripts/verify-logind-hint.py'))['HintService']
                     if args.with_hint else None)
            try:
                bus.start_daemon()
                bus.thread.start()
                with launch(base/'fixture', binary, args.remote_input, bus, sleep=True, hint=args.with_hint) as (
                        session, run, commands, control):
                    exercise(bus, service, session, run, commands, control, args.remote_input, record, hints)
            finally:
                bus.close()
                service.close()
        assert tuple(map(path_identity, reference)) == original
        record('the reference display sockets and system bus retain their identities')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
