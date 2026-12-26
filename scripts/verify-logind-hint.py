#!/usr/bin/env python3
"""Check frame-confirmed LockedHint writes against an isolated logind service."""
import argparse
import json
import os
from pathlib import Path
import runpy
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
LOCK, HELPERS, READ = (LOGIND[name] for name in ('LOCK', 'HELPERS', 'READ'))
LOGIN, SESSION, FIRST, SECOND, THIRD = (LOGIND[name] for name in (
    'LOGIN', 'SESSION', 'FIRST', 'SECOND', 'THIRD'))


class HintService:
    def __init__(self, path, *, denied=False):
        self.path = path
        self.denied = denied
        self.calls = []
        self.hold_locked_reply = False
        self.pending = None

    def receive(self, bus, message):
        if (message.message_type != MessageType.METHOD_CALL or message.interface != SESSION
                or message.member != 'SetLockedHint'):
            return None
        self.calls.append((message.path, message.signature, message.body))
        if message.path != self.path or message.signature != 'b':
            return Message.new_error(message, LOGIN+'.InvalidHint', 'Incorrect session or signature')
        if self.denied:
            return Message.new_error(message, 'org.freedesktop.DBus.Error.AccessDenied', 'Fixture policy')
        if self.hold_locked_reply and message.body == [True]:
            self.pending = message
            return True
        return Message.new_method_return(message)

    def values(self):
        assert all(path == self.path and signature == 'b' for path, signature, _ in self.calls)
        return [body[0] for _, _, body in self.calls]


def exercise(bus, service, session, run, commands, control, remote_input, record):
    pid = session['compositor_pid']
    assert f'PPid:\t{session["session_pid"]}\n' in Path(f'/proc/{pid}/status').read_text()

    def claim(fixture):
        peer = bus.add(handler=fixture.receive)
        bus.bindings[(peer.unique_name, pid)] = fixture.path
        bus.claim(peer)
        return peer

    owner = claim(service)

    def status():
        return READ(run/'logind-lock.json')

    def reported(peer, locked):
        wait(lambda: (value := status()).get('owner') == peer.unique_name
             and value.get('hint') == 'reported' and value['locked_hint'] is locked,
             f'published LockedHint={locked}')

    def capture_frame(name):
        return capture(session['display'], session['xauthority'], run/(name+'.png'), session['host_window'])

    def metrics():
        return control.request('metrics')

    def black(name):
        return capture_frame(name).getextrema() == ((0, 0),)*3

    reported(owner, False)
    assert service.values() == [False] and not black('00-presented-desktop')
    record('the owning session receives the initial hint once the normal desktop is presented')

    os.kill(pid, signal.SIGSTOP)
    try:
        bus.signal(owner, FIRST)
        wait(lambda: status().get('lock_requests') == 1, 'monitor forwarded genuine Lock', timeout=2)
        assert service.values() == [False]
    finally:
        os.kill(pid, signal.SIGCONT)
    reported(owner, True)
    assert service.values() == [False, True]
    assert metrics()['presented_windows'] == []
    wait(lambda: black('01-protected-frame'), 'protected black canvas')
    if remote_input:
        assert control.request('remote_input_status')['remote_input']['phase'] != 'active'
    record('Lock is forwarded while Core is stopped and the true hint waits for the protected frame')

    bus.signal(owner, FIRST)
    bus.signal(owner, FIRST, 'Unlock')
    wait(lambda: status().get('lock_requests') == 2, 'duplicate lock forwarded')
    assert metrics()['session_lock'] == 'locked' and service.values() == [False, True]
    record('duplicate Lock and the system Unlock signal leave the reported locked state intact')

    remote = RemoteInput(session, run, control) if remote_input else None
    try:
        desktop = HELPERS['Desktop'](run, session, control, remote)
        (commands/'draw').touch()
        color = LOCK['LOCK_COLOR']
        wait(lambda: capture_frame('02-locker').getpixel((125, 125)) == color
             and (commands/'keyboard').is_file(), 'real locker ready for input')
        if remote:
            wait(lambda: LOCK['REMOTE_STRIP'](remote, 100, 128, 64, y=100).getpixel((25, 25)) == color,
                 'RFB displays current locker')
        desktop.send('key', 'z', 'Return')
        wait(lambda: (commands/'rejected').is_file(), 'invalid credential rejected')
        assert service.values() == [False, True] and metrics()['session_lock'] == 'locked'
        desktop.send('key', 'a', 'Return')
        reported(owner, False)
        wait(lambda: not black('03-desktop-restored') and metrics()['presented_windows'], 'composited desktop restored')
        assert service.values() == [False, True, False]
        record('only accepted credentials and a submitted desktop frame produce the unlocked hint')

        for entry in commands.iterdir():
            entry.unlink()
        service.hold_locked_reply = True
        bus.signal(owner, FIRST)
        wait(lambda: service.pending is not None and metrics()['session_lock'] == 'locked', 'prior owner holds reply')
        assert service.values() == [False, True, False, True]
        bus.run(owner.release_name(LOGIN))
        wait(lambda: status().get('state') == 'waiting', 'prior owner relinquished authority')
        assert status()['locked_hint'] is None
        denied = HintService(SECOND, denied=True)
        successor = claim(denied)
        wait(lambda: status().get('owner') == successor.unique_name and status().get('hint') == 'unavailable',
             'new owner rejects its independently requested hint')
        async def late_reply():
            await owner.send(Message.new_method_return(service.pending))

        bus.run(late_reply())
        time.sleep(.2)
        assert status()['owner'] == successor.unique_name and status()['locked_hint'] is None
        assert denied.values() == [True] and metrics()['session_lock'] == 'locked'
        record('a delayed old reply cannot supersede a replacement owner or its permission failure')

        bus.run(successor.release_name(LOGIN))
        wait(lambda: status().get('state') == 'waiting', 'denying owner gone')
        rebound = HintService(THIRD)
        current = claim(rebound)
        reported(current, True)
        assert rebound.values() == [True]
        record('a new owner receives the existing protected state on its newly resolved session path')

        locker_pid = int((commands/'pid').read_text())
        assert f'PPid:\t{pid}\n' in Path(f'/proc/{locker_pid}/status').read_text()
        (commands/'draw').unlink(missing_ok=True)
        (commands/'locked').unlink()
        os.kill(locker_pid, signal.SIGKILL)
        wait(lambda: (commands/'locked').is_file() and (commands/'locked').read_text().strip()
             and int((commands/'locked').read_text()) != locker_pid, 'replacement locker is confirmed')
        assert black('04-locker-lost') and rebound.values() == [True] and status()['locked_hint'] is True
        record('replacing the locker keeps the desktop black and does not clear the locked hint')
    finally:
        if remote:
            remote.close(control)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='logind-hint-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    files = [Path(__file__).resolve(), *(ROOT/'scripts'/name for name in (
        'run-session.py', 'logind-lock.py', 'verify-logind-lock.py', 'verify-session-lock.py')),
        *(ROOT/'crates/luma-compositor/src'/name for name in ('logind_lock.rs', 'session_lock.rs', 'backend.rs', 'output.rs')),
        ROOT/'tests/clients/session-lock.c']
    result = dict(passed=False, remote_input=args.remote_input, checks=[],
                  compositor_sha256=LOCK['digest'](LOCK['CORE']),
                  source_sha256={str(path.relative_to(ROOT)): LOCK['digest'](path) for path in files})
    references = tuple(map(Path, ('/tmp/.X11-unix/X1', '/tmp/.X1-lock', '/run/dbus/system_bus_socket')))
    before = tuple(map(path_identity, references))

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        binary, protocol = LOCK['build_fixture'](base)
        result['fixture_sha256'] = LOCK['digest'](binary)
        result['protocol_sha256'] = LOCK['digest'](protocol)
        with tempfile.TemporaryDirectory(prefix='luma-hint-bus-') as shared:
            bus = FixtureBus(Path(shared))
            try:
                bus.start_daemon()
                bus.thread.start()
                with launch(base/'fixture', binary, args.remote_input, bus, hint=True) as (
                        session, run, commands, control):
                    exercise(bus, HintService(FIRST), session, run, commands, control, args.remote_input, record)
            finally:
                bus.close()
        assert tuple(map(path_identity, references)) == before
        record('the reference display and real system bus retain their identities')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
