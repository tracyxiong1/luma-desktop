#!/usr/bin/env python3
"""Verify logind Lock, service ownership and reconnection with an isolated D-Bus."""
import argparse
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import runpy
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time

from capture import capture
from control_client import ControlClient
from portal_runtime import verify
from validation import path_identity, wait
from validation_remote import RemoteInput

sys.path.insert(0, str(verify()))
from dbus_next import Message, MessageType, RequestNameReply
from dbus_next.aio import MessageBus

ROOT = Path(__file__).resolve().parents[1]
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
HELPERS = LOCK['HELPERS']
LOGIN = 'org.freedesktop.login1'
PATH = '/org/freedesktop/login1'
SESSION = LOGIN+'.Session'
FIRST = PATH+'/session/_101'
SECOND = PATH+'/session/_102'
THIRD = PATH+'/session/_103'
HOST_BUS = Path('/run/dbus/system_bus_socket')
READ = HELPERS['read']


class FixtureBus:
    def __init__(self, directory):
        self.socket = directory/'bus'
        self.address = f'unix:path={self.socket}'
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever)
        self.peers = []
        self.requested_pids = []
        self.bindings = {}
        self.process = None

    def run(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(timeout=5)

    def start_daemon(self):
        self.process = subprocess.Popen(['dbus-daemon', '--session', '--nofork', '--address='+self.address],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        wait(lambda: self.socket.is_socket() and self.process.poll() is None, 'private D-Bus socket')

    def add(self, owner=False, handler=None):
        async def connect():
            bus = await MessageBus(bus_address=self.address, negotiate_unix_fd=handler is not None).connect()
            self.peers.append(bus)
            if handler is not None:
                bus.add_message_handler(lambda message: handler(bus, message))

            def invoke(message):
                if (message.message_type != MessageType.METHOD_CALL or message.path != PATH
                        or message.interface != LOGIN+'.Manager' or message.member != 'GetSessionByPID'
                        or message.signature != 'u'):
                    return None
                pid = message.body[0]
                self.requested_pids.append(pid)
                path = self.bindings.get((bus.unique_name, pid))
                if path:
                    return Message.new_method_return(message, 'o', [path])
                return Message.new_error(message, LOGIN+'.NoSessionForPID', 'No matching fixture PID')

            bus.add_message_handler(invoke)
            if owner:
                assert await bus.request_name(LOGIN) == RequestNameReply.PRIMARY_OWNER
            return bus

        return self.run(connect())

    def claim(self, bus):
        assert self.run(bus.request_name(LOGIN)) == RequestNameReply.PRIMARY_OWNER

    def signal(self, bus, path, name='Lock', signature='', body=None):
        async def send():
            await bus.send(Message.new_signal(path, SESSION, name, signature, body or []))
        self.run(send())

    def close(self):
        if self.thread.is_alive():
            async def disconnect():
                for bus in self.peers:
                    if bus.connected:
                        bus.disconnect()
                await asyncio.gather(*(bus.wait_for_disconnect() for bus in self.peers), return_exceptions=True)
            self.run(disconnect())
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=5)
            assert not self.thread.is_alive()
        self.loop.close()
        if self.process is not None:
            self.process.terminate()
            self.process.communicate(timeout=5)


@contextmanager
def launch(base, binary, remote, bus=None, *, sleep=False, hint=False, extra_args=(),
           session_root=ROOT, session_launcher=None):
    home, commands, run = base/'home', base/'commands', base/'live'
    home.mkdir(0o700, parents=True)
    commands.mkdir(0o700)
    launcher = base/'locker'
    launcher.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
    launcher.chmod(0o700)
    args = ['--session-locker', str(launcher), '--with-logind-lock']
    if bus:
        args += ['--logind-lock-socket', str(bus.socket)]
    if sleep:
        assert bus is not None
        args.append('--with-logind-sleep-lock')
    if hint:
        assert bus is not None
        args.append('--with-logind-locked-hint')
    with HELPERS['launch'](run, home, None, remote=remote, extra_args=[*args, *extra_args],
                           extra_env={'XDG_SESSION_ID':'irrelevant-environment-id'},
                           session_root=session_root, launcher=session_launcher) as (_, session):
        assert session['display'] != ':1' and session['logind_lock'] is True
        assert session['logind_sleep_lock'] == sleep
        assert session['logind_locked_hint'] == hint
        with ControlClient(session['runtime']) as control:
            yield session, run, commands, control


def exercise(base, binary, *, remote_input, record):
    with tempfile.TemporaryDirectory(prefix='luma-logind-') as short:
        bus = FixtureBus(Path(short))
        try:
            bus.start_daemon()
            bus.thread.start()
            with launch(base, binary, remote_input, bus) as (session, run, commands, control):
                verify_requests(bus, session, run, commands, control, remote_input, record)
        finally:
            bus.close()


def verify_requests(bus, session, run, commands, control, remote_input, record):
    status = run/'logind-lock.json'
    pid = session['compositor_pid']

    def lock_status():
        return control.request('metrics')['session_lock']

    def frame(name):
        return capture(session['display'], session['xauthority'], run/(name+'.png'), session['host_window'])

    def observe(state, **expected):
        def matches():
            value = READ(status)
            return value if value.get('state') == state and all(value.get(k) == v for k, v in expected.items()) else None
        return wait(matches, f"logind bridge {state} {expected}")

    observe('waiting', reason='org.freedesktop.DBus.Error.NameHasNoOwner')
    assert lock_status() == 'unlocked'
    record('without logind the compositor stays available and exposes the waiting state')
    owner = bus.add(owner=True)
    observe('waiting', reason=LOGIN+'.NoSessionForPID')
    assert set(bus.requested_pids) == {pid}
    bus.bindings[(owner.unique_name, pid)] = FIRST
    observe('active', owner=owner.unique_name, session_path=FIRST, lock_requests=0)
    record('the current name owner resolves the real Core PID to one exact session')

    other = bus.add()
    bus.signal(other, FIRST)
    bus.signal(owner, SECOND)
    bus.signal(owner, PATH+'/session/self')
    bus.signal(owner, FIRST, 'Lock', 'u', [1])
    time.sleep(.25)
    assert READ(status)['lock_requests'] == 0 and lock_status() == 'unlocked'
    assert not (commands/'pid').exists()
    record('a different bus peer, wrong session, convenience object and wrong signature cannot lock')

    bus.signal(owner, FIRST)
    wait(lambda: lock_status() == 'locked', 'logind activates the real locker')
    observe('active', lock_requests=1)
    assert control.request('metrics')['presented_windows'] == []
    assert frame('01-logind-black').getextrema() == ((0, 0),)*3
    if remote_input:
        assert control.request('remote_input_status')['remote_input']['phase'] != 'active'
    record('a genuine session Lock covers all application pixels before any remote input lease')
    locker_pid = (commands/'pid').read_text()
    bus.signal(owner, FIRST)
    bus.signal(owner, FIRST, 'Unlock')
    observe('active', lock_requests=2)
    assert lock_status() == 'locked' and (commands/'pid').read_text() == locker_pid
    record('duplicate Lock reuses the current locker and an Unlock signal cannot bypass authentication')

    remote = RemoteInput(session, run, control) if remote_input else None
    try:
        desktop = HELPERS['Desktop'](run, session, control, remote)

        def unlock(name):
            (commands/'draw').touch()
            color = LOCK['LOCK_COLOR']
            wait(lambda: frame(name).getpixel((125, 125)) == color and
                 (commands/'keyboard').is_file(), 'visible lock surface with keyboard focus')
            if remote:
                wait(lambda: LOCK['REMOTE_STRIP'](remote, 100, 128, 64, y=100).getpixel((25, 25)) == color,
                     'current lock frame decoded over RFB')
            desktop.send('key', 'a', 'Return')
            wait(lambda: lock_status() == 'unlocked', 'legitimate protocol unlock')

        unlock('02-first-locker')
        for entry in commands.iterdir():
            entry.unlink()
        old = owner
        bus.run(old.release_name(LOGIN))
        observe('waiting')
        owner = bus.add()
        bus.bindings[(owner.unique_name, pid)] = SECOND
        bus.claim(owner)
        observe('active', owner=owner.unique_name, session_path=SECOND, lock_requests=2)
        bus.signal(old, FIRST)
        bus.signal(old, SECOND)
        bus.signal(owner, FIRST)
        time.sleep(.25)
        assert lock_status() == 'unlocked' and READ(status)['lock_requests'] == 2
        bus.signal(owner, SECOND)
        wait(lambda: lock_status() == 'locked', 'replacement logind session locks')
        observe('active', lock_requests=3)
        record('authority is rebound after owner replacement and only the new owner and path can lock again')

        bus.process.terminate()
        bus.process.communicate(timeout=5)
        observe('waiting')
        assert lock_status() == 'locked'
        record('system bus loss leaves an already locked session protected')

        bus.start_daemon()
        owner = bus.add()
        bus.bindings[(owner.unique_name, pid)] = THIRD
        bus.claim(owner)
        observe('active', owner=owner.unique_name, session_path=THIRD, lock_requests=3)
        unlock('03-locker-after-bus-restart')
        bus.signal(owner, THIRD)
        observe('active', lock_requests=4)
        wait(lambda: lock_status() == 'locked', 'new system bus can trigger lock')
        record('a new system bus connection resolves the Core and can lock after legitimate unlock')

        monitor_pid = session['logind_lock_pid']
        assert f'PPid:\t{session["session_pid"]}\n' in Path(f'/proc/{monitor_pid}/status').read_text()
        os.kill(monitor_pid, signal.SIGTERM)
        wait(lambda: READ(run/'session.json').get('logind_lock_exit_code') == -signal.SIGTERM,
             'launcher reports original monitor exit')
        assert lock_status() == 'locked'
        record('the launcher reports monitor exit and leaves an already locked session protected')
    finally:
        if remote:
            remote.close(control)


def verify_host(base, binary, record):
    with launch(base, binary, False) as (session, run, commands, control):
        result = subprocess.check_output(['busctl', '--system', '--json=short', 'call', LOGIN, PATH,
                                          LOGIN+'.Manager', 'GetSessionByPID', 'u', str(session['compositor_pid'])],
                                         text=True, timeout=5)
        expected, = json.loads(result)['data']
        match = wait(lambda: (status if (status := READ(run/'logind-lock.json')).get('state') == 'active'
                              else None), 'real system logind session')
        assert match['session_path'] == expected
        record('the real system bus resolves the running Core to its specific logind login session')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--observe-host', action='store_true', help='also resolve the real login session without sending signals')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='logind-lock-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    files = [Path(__file__).resolve(), ROOT/'scripts/run-session.py', ROOT/'scripts/logind-lock.py',
             ROOT/'scripts/verify-session-lock.py', ROOT/'tests/clients/session-lock.c',
             ROOT/'crates/luma-compositor/src/logind_lock.rs', ROOT/'crates/luma-compositor/src/main.rs']
    result = dict(passed=False, remote_input=args.remote_input, checks=[], observe_host=args.observe_host,
                  compositor_sha256=LOCK['digest'](LOCK['CORE']),
                  source_sha256={str(path.relative_to(ROOT)): LOCK['digest'](path) for path in files})
    references = (HOST_BUS, Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = tuple(map(path_identity, references))

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        binary, protocol = LOCK['build_fixture'](base)
        result['fixture_sha256'] = LOCK['digest'](binary)
        result['protocol_sha256'] = LOCK['digest'](protocol)
        exercise(base/'fixture', binary, remote_input=args.remote_input, record=record)
        if args.observe_host:
            verify_host(base/'host', binary, record)
        assert before == tuple(map(path_identity, references))
        record('the host bus and reference display paths retained their identities')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
