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
from releasectl import Releases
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
                await self.send_inhibitor(bus, Message.new_method_return(message, 'h', [0], [write_fd]))
            finally:
                os.close(write_fd)

        asyncio.create_task(transfer())
        return True

    async def send_inhibitor(self, bus, reply):
        await bus.send(reply)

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


class DelayedInhibitorService(SleepService):
    def __init__(self):
        super().__init__()
        self.hold_inhibitors = True
        self.pending = []

    async def send_inhibitor(self, bus, reply):
        if self.hold_inhibitors:
            release = asyncio.Event()
            self.pending.append((release, asyncio.current_task()))
            await release.wait()
        await super().send_inhibitor(bus, reply)

    def release(self, bus, index):
        bus.loop.call_soon_threadsafe(self.pending[index][0].set)

    async def finish(self):
        tasks = [task for _, task in self.pending]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def exercise_monitor_recovery(bus, service, session, run, commands, control, remote_input, record, hints, result,
                              stall, retry_root=None):
    hint = hints(FIRST) if hints else None

    def receive(peer, message):
        response = service.receive(peer, message)
        return hint.receive(peer, message) if response is None and hint else response

    def frame(name):
        return capture(session['display'], session['xauthority'], run/(name+'.png'), session['host_window'])

    def monitor_socket(pid):
        proc = Path(f'/proc/{pid}')
        argv = proc.joinpath('cmdline').read_bytes().split(b'\0')
        index = next(index for index, arg in enumerate(argv) if arg.endswith(b'/logind-lock.py'))
        return proc.joinpath('fd', str(int(argv[index+1]))).readlink()

    def kill(pid):
        descriptor = os.pidfd_open(pid)
        try:
            signal.pidfd_send_signal(descriptor, signal.SIGKILL)
            assert select.select([descriptor], [], [], 5)[0], 'monitor actually exited'
        finally:
            os.close(descriptor)

    def replacement(previous, count, sleep_state, *, timeout=10, reason=None):
        def ready():
            manifest = READ(run/'session.json')
            status = READ(run/'logind-lock.json')
            pid = manifest['logind_lock_pid']
            if (pid and pid != previous and manifest.get('logind_lock_restarts') == count
                    and status.get('monitor_pid') == pid and status.get('sleep') == sleep_state):
                assert manifest['compositor_pid'] == session['compositor_pid']
                assert manifest['shell_pid'] == session['shell_pid']
                assert manifest['logind_lock_exit_code'] == -signal.SIGKILL
                if reason is not None:
                    assert manifest.get('logind_lock_exit_reason') == reason
                return pid
        return wait(ready, f'replacement logind monitor {count} is {sleep_state}', timeout=timeout)

    def monitor_stopped(pid):
        try:
            state = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()[0]
        except FileNotFoundError:
            return False
        return state in ('T', 't')

    def pause(pid):
        os.kill(pid, signal.SIGSTOP)
        wait(lambda: monitor_stopped(pid), f'process {pid} has actually stopped')

    core, monitor = session['compositor_pid'], session['logind_lock_pid']
    initial_socket = monitor_socket(monitor)
    owner = bus.add(handler=receive)
    bus.bindings[(owner.unique_name, core)] = FIRST
    bus.claim(owner)
    wait(lambda: READ(run/'logind-lock.json').get('sleep') == 'armed', 'original monitor has its inhibitor')
    if retry_root and session.get('logind_lock_retry_supported'):
        healthy = HELPERS['command'](run, 'restart-logind', session_root=retry_root)
        assert healthy.returncode != 0 and 'not waiting for a retry' in healthy.stderr
        assert READ(run/'session.json')['logind_lock_pid'] == monitor
        record('an explicit retry request leaves the healthy monitor running')
        stale = run/'stale-control'
        stale.mkdir()
        (stale/'session.json').write_text(json.dumps(dict(
            session, logind_lock_status='restart_limited', session_start_ticks='0')))
        rejected = HELPERS['command'](stale, 'restart-logind', session_root=retry_root)
        assert rejected.returncode != 0 and 'no longer running' in rejected.stderr
        assert READ(run/'session.json')['logind_lock_pid'] == monitor
        record('a stale session owner identity cannot receive a retry request')
    if stall:
        supervisor = session['session_pid']
        pause(monitor)
        try:
            # Give the running supervisor time to send a probe, then withhold
            # its observations beyond the normal probe timeout.
            time.sleep(1.35)
            pause(supervisor)
            try:
                time.sleep(5.35)
            finally:
                os.kill(supervisor, signal.SIGCONT)
            time.sleep(.55)
            assert READ(run/'session.json')['logind_lock_pid'] == monitor and monitor_stopped(monitor)
        finally:
            if monitor_stopped(monitor):
                os.kill(monitor, signal.SIGCONT)
        record('a supervisor observation gap gives the same briefly paused monitor time to answer')
    remote = RemoteInput(session, run, control) if remote_input else None
    try:
        desk = HELPERS['Desktop'](run, session, control, remote)
        notes = wait(lambda: desk.window('org.luma.Probe'), 'existing Notes is mapped')
        desk.click(notes, dict(x=100, y=185, width=0, height=0))
        desk.send('type', '--clearmodifiers', '--', 'before')
        wait(lambda: READ(run/'qt-ime.json').get('text') == 'before', 'real Notes contains the original text')
        service.signal(bus, owner, True)
        wait(lambda: READ(run/'logind-lock.json').get('sleep') == 'covered'
             and service.closed(service.inhibitors[0]), 'Core presents the first protected frame')
        if hint:
            wait(lambda: hint.values() == [False, True], 'the original monitor reports locked')
        if stall:
            pause(monitor)
        else:
            kill(monitor)
        try:
            second = replacement(monitor, 1, 'covered', timeout=9 if stall else 2.5,
                                 reason='health_timeout' if stall else None)
        except AssertionError:
            result['monitor_exit'] = {key: value for key, value in READ(run/'session.json').items()
                                      if key.startswith('logind_lock')}
            result['monitor_still_stopped'] = monitor_stopped(monitor)
            raise
        finally:
            if stall and monitor_stopped(monitor):
                os.kill(monitor, signal.SIGCONT)
        assert not Path(f'/proc/{monitor}').exists()
        if stall:
            failure = READ(run/'session.json')['logind_lock_health_failure']
            assert failure['pid'] == monitor and failure['detected'] - failure['probe_sent'] >= 5
            result['health_failure'] = failure
            record('the watchdog diagnoses a sustained monitor stall and retires that exact process')
        assert monitor_socket(second) != initial_socket
        assert len(service.inhibitors) == 1
        assert frame('01-replacement-covered').getextrema() == ((0, 0),)*3
        assert not (commands/'pid').exists()
        if hint:
            wait(lambda: hint.values() == [False, True, True], 'the replacement reports the locked frame again')
        record('the replaced monitor binds the same sleeping Core on a new channel and keeps the output covered')

        service.signal(bus, owner, False)
        wait(lambda: READ(run/'logind-lock.json').get('sleep') == 'armed' and len(service.inhibitors) == 2,
             'the replacement monitor acquires a new delay FD after legitimate wake')
        wait(lambda: (commands/'locked').is_file(), 'the replacement accepts a fresh lock client')
        (commands/'draw').touch()
        color = LOCK['LOCK_COLOR']
        wait(lambda: frame('02-recovery-locker').getpixel((125, 125)) == color and (commands/'keyboard').is_file(),
             'the credentials UI is present and focused after wake')
        if remote:
            wait(lambda: LOCK['REMOTE_STRIP'](remote, 100, 128, 64, y=100).getpixel((25, 25)) == color,
                 'the original RFB lease decodes the resumed lock surface')
        desk.send('key', 'a', 'Return')
        restored = wait(lambda: desk.window('org.luma.Probe')
                        if control.request('metrics')['session_lock'] == 'unlocked' else None,
                        'the same Notes returns after authentication')
        assert (restored['pid'], restored['id']) == (notes['pid'], notes['id'])
        wait(lambda: READ(run/'qt-ime.json').get('focused') is True, 'the original Notes editor has input focus')
        desk.send('key', 'ctrl+End', 'type', '--clearmodifiers', '--', ' after')
        wait(lambda: READ(run/'qt-ime.json').get('text') == 'before after', 'the original window still receives input')
        if hint:
            wait(lambda: hint.values() == [False, True, True, False], 'a desktop frame clears the hint')
        record('trusted wake, authentication and input resume on the original window and input connection')

        second_fd = service.inhibitors[1]
        kill(second)
        wait(lambda: service.closed(second_fd), 'the crashed awake monitor releases the delay FD')
        third = replacement(second, 2, 'armed')
        assert len(service.inhibitors) == 3 and not service.closed(service.inhibitors[2])
        bus.signal(owner, FIRST)
        wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'the binding still accepts a system Lock')
        record('an awake crash closes the old delay FD, obtains a new one and restores actual logind Lock')

        if retry_root:
            service.signal(bus, owner, True)
            wait(lambda: READ(run/'logind-lock.json').get('sleep') == 'covered'
                 and service.closed(service.inhibitors[2]), 'the retry limit is reached while Core is covered')
            wait(lambda: control.request('metrics')['sleep_lock'] == 'covered', 'Core confirms the protected state')
        kill(third)
        fourth = replacement(third, 3, 'covered' if retry_root else 'armed')
        kill(fourth)
        wait(lambda: READ(run/'session.json').get('logind_lock_status') == 'restart_limited',
             'the monitor hits its retry limit')
        terminal = READ(run/'session.json')
        assert terminal['logind_lock_pid'] is None and terminal['logind_lock_restarts'] == 3
        assert terminal['compositor_pid'] == core and terminal['shell_pid'] == session['shell_pid']
        assert terminal['session_status'] == 'running'
        assert control.request('metrics')['session_lock'] == ('sleep_protected' if retry_root else 'locked')
        record('the monitor crash loop stops at its retry limit and leaves the original session locked and running')
        if retry_root:
            for marker in commands.iterdir():
                marker.unlink()
            service.signal(bus, owner, False)
            assert frame('03-wake-without-monitor').getextrema() == ((0, 0),)*3
            assert not (commands/'pid').exists() and len(service.inhibitors) == 3
            if remote:
                assert LOCK['REMOTE_STRIP'](remote, 80, 384, 96, y=120).getextrema() == ((0, 0),)*3
            record('wake while the monitor is absent leaves the same desktop and input protected')

            requested = HELPERS['command'](run, 'restart-logind', session_root=retry_root)
            if not terminal.get('logind_lock_retry_supported'):
                assert requested.returncode != 0
                compatible = HELPERS['command'](run, 'restart-logind', session_root=ROOT)
                assert compatible.returncode != 0 and 'does not support logind retry' in compatible.stderr
                result['previous_bundle'] = dict(command_status=requested.returncode,
                                                 new_cli_refused=True,
                                                 terminal=terminal['logind_lock_status'])
                assert READ(run/'session.json')['logind_lock_status'] == 'restart_limited'
                assert control.request('metrics')['sleep_lock'] == 'covered'
                raise AssertionError('the installed launcher has no manual logind retry')
            requested.check_returncode()
            fifth = replacement(fourth, 4, 'armed')
            assert monitor_socket(fifth) != initial_socket and len(service.inhibitors) == 4
            assert not service.closed(service.inhibitors[3])
            wait(lambda: (commands/'locked').is_file(), 'recovered monitor opens a new locker for the real wake state')
            (commands/'draw').touch()
            wait(lambda: frame('04-manual-retry-locker').getpixel((125, 125)) == color
                 and (commands/'keyboard').is_file(), 'new lock surface appears without exposing the desktop')
            assert control.request('metrics')['presented_windows'] == []
            if hint:
                assert hint.values()[-1] is True
            record('the sessionctl retry reopens the bridge, obtains a new inhibitor and retains authentication')

            desk.send('key', 'z', 'Return')
            wait(lambda: (commands/'rejected').is_file(), 'the new lock still rejects incorrect credentials')
            assert control.request('metrics')['session_lock'] == 'locked'
            desk.send('key', 'a', 'Return')
            wait(lambda: control.request('metrics')['session_lock'] == 'unlocked'
                 and READ(run/'qt-ime.json').get('focused') is True, 'authentication returns focus to the same Notes')
            restored = desk.window('org.luma.Probe')
            assert (restored['pid'], restored['id']) == (notes['pid'], notes['id'])
            desk.send('type', '--clearmodifiers', '--', ' retry')
            wait(lambda: READ(run/'qt-ime.json').get('text') == 'before after retry',
                 'the same application and input connection work after explicit retry')
            record('valid authentication resumes the original Notes window and input connection after manual retry')

            kill(fifth)
            sixth = replacement(fifth, 5, 'armed')
            assert len(service.inhibitors) == 5 and service.closed(service.inhibitors[3])
            assert not service.closed(service.inhibitors[4]) and Path(f'/proc/{sixth}').exists()
            record('a later fault uses the reopened automatic retry budget')
    finally:
        if remote:
            remote.close(control)


def exercise_inhibitor_delay(bus, service, session, run, commands, control, remote_input, record, hints, result):
    hint = hints(FIRST) if hints else None

    def receive(peer, message):
        response = service.receive(peer, message)
        return hint.receive(peer, message) if response is None and hint else response

    owner = bus.add(handler=receive)
    pid = session['compositor_pid']
    bus.bindings[(owner.unique_name, pid)] = FIRST
    bus.claim(owner)
    monitor_fds = Path(f"/proc/{session['logind_lock_pid']}/fd")

    def held_by_monitor(fd):
        pipe = Path(f'/proc/self/fd/{fd}').readlink()
        for entry in monitor_fds.iterdir():
            try:
                if entry.readlink() == pipe:
                    return True
            except FileNotFoundError:
                continue
        return False

    def status():
        return READ(run/'logind-lock.json')

    def frame(name):
        return capture(session['display'], session['xauthority'], run/(name+'.png'), session['host_window'])

    black = ((0, 0),)*3
    wait(lambda: len(service.pending) == 1, 'the first real inhibitor reply is deferred')
    assert frame('07-initial-request').getextrema() != black
    if hint:
        wait(lambda: hint.values() == [False], 'initial desktop reports unlocked')
    os.kill(pid, signal.SIGSTOP)
    try:
        service.signal(bus, owner, True)
        try:
            wait(lambda: status().get('sleep') == 'preparing', 'prepare forwarded while the Inhibit reply is withheld',
                 timeout=1.5)
        except AssertionError:
            result['while_inhibitor_withheld'] = dict(monitor=status(),
                                                      reply_sent=service.pending[0][1].done())
            raise
        assert status()['sleep_sequence'] == 1
        assert not service.pending[0][1].done()
        record('the monitor forwards prepare even though the real delay FD reply is withheld')

        first_fd = service.inhibitors[0]
        service.release(bus, 0)
        wait(lambda: held_by_monitor(first_fd), 'D-Bus transferred the late delay FD to the monitor')
        assert not service.closed(first_fd) and status()['sleep'] == 'preparing'
        record('the late delay FD is held while the paused Core still owes its protected frame')
    finally:
        os.kill(pid, signal.SIGCONT)
    wait(lambda: status().get('sleep') == 'covered' and service.closed(first_fd),
         'the first protected frame closes the actual delay FD')
    assert frame('08-first-covered').getextrema() == black
    if hint:
        wait(lambda: hint.values() == [False, True], 'the protected frame reports locked')
    record('the first black frame releases the late delay FD')

    service.signal(bus, owner, False)
    wait(lambda: len(service.pending) == 2, 'the next inhibitor reply is also deferred')
    wait(lambda: (commands/'locked').is_file(), 'the first lock client receives the locked event')
    locker_pid = int((commands/'pid').read_text())
    service.signal(bus, owner, True)
    wait(lambda: status().get('sleep') == 'covered' and status().get('sleep_sequence') == 2,
         'a second black frame is confirmed before the second inhibitor reply')
    wait(lambda: not Path(f'/proc/{locker_pid}').exists(), 'the second prepare retires the first locker')
    assert not service.pending[1][1].done()
    assert frame('09-second-covered').getextrema() == black
    remote = RemoteInput(session, run, control) if remote_input else None
    try:
        if remote:
            assert LOCK['REMOTE_STRIP'](remote, 80, 384, 96, y=120).getextrema() == black
        for marker in commands.iterdir():
            marker.unlink()
        service.hold_inhibitors = False
        service.signal(bus, owner, False)
        wait(lambda: status().get('sleep') == 'armed' and len(service.inhibitors) == 3,
             'fresh wake obtains a new inhibitor while the retired reply is still withheld')
        old_fd, fresh_fd = service.inhibitors[1:]
        assert held_by_monitor(fresh_fd) and not service.closed(fresh_fd)
        service.release(bus, 1)
        wait(lambda: service.closed(old_fd), 'the late descriptor of the retired cycle is closed')
        assert held_by_monitor(fresh_fd) and not service.closed(fresh_fd)
        record('a reply after the protected frame is discarded without changing the next cycle’s delay FD')

        desktop = HELPERS['Desktop'](run, session, control, remote)
        wait(lambda: (commands/'locked').is_file(), 'the second real locker receives the locked event')
        assert int((commands/'pid').read_text()) != locker_pid
        (commands/'draw').touch()
        color = LOCK['LOCK_COLOR']
        wait(lambda: frame('10-fresh-locker').getpixel((125, 125)) == color and (commands/'keyboard').is_file(),
             'the fresh credential surface receives input')
        if remote:
            wait(lambda: LOCK['REMOTE_STRIP'](remote, 100, 128, 64, y=100).getpixel((25, 25)) == color,
                 'the fresh credential surface reaches the authenticated remote session')
        if hint:
            assert hint.values() == [False, True]
        desktop.send('key', 'a', 'Return')
        wait(lambda: control.request('metrics')['session_lock'] == 'unlocked', 'fresh authentication unlocks')
        if hint:
            wait(lambda: hint.values() == [False, True, False], 'unlock clears the hint after the desktop frame')
        record('fresh authentication and frame-confirmed lock reporting still work after the late reply')

        service.signal(bus, owner, True)
        wait(lambda: status().get('sleep') == 'covered' and service.closed(fresh_fd),
             'the newly acquired inhibitor also releases after its covered frame')
        service.hold_inhibitors = True
        service.signal(bus, owner, False)
        wait(lambda: len(service.pending) == 3, 'a later delay request is held through its deadline')
        binding_queries = len(bus.requested_pids)
        wait(lambda: status().get('sleep') == 'inhibitor_unavailable', 'the timed-out request is reported')
        assert status()['owner'] == owner.unique_name and not service.pending[2][1].done()
        service.signal(bus, owner, True)
        wait(lambda: status().get('sleep') == 'covered' and status().get('sleep_sequence') == 4,
             'the same binding continues to protect the next sleep after timeout')
        assert len(bus.requested_pids) == binding_queries
        assert frame('11-after-timeout').getextrema() == black
        service.release(bus, 2)
        wait(lambda: service.closed(service.inhibitors[3]), 'the timed-out request discards its late descriptor')
        record('an inhibitor timeout keeps the current signal subscription and discards the eventual FD')
    finally:
        if remote:
            remote.close(control)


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
    if session.get('locker_retry_supported'):
        denied = HELPERS['command'](run, 'restart-locker')
        assert denied.returncode != 0 and 'not waiting for a retry' in denied.stderr
        assert metrics()['sleep_lock'] == 'covered' and not (commands/'pid').exists()
        record('explicit locker retry cannot start authentication while sleep protection is active')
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
    scenario = parser.add_mutually_exclusive_group()
    scenario.add_argument('--inhibitor-delay', action='store_true')
    scenario.add_argument('--monitor-recovery', action='store_true')
    scenario.add_argument('--monitor-stall', action='store_true')
    scenario.add_argument('--monitor-retry', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    options = {}
    bundle = None
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        options = dict(session_root=product, session_launcher=[
            '/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
            'launch', '--bundle', name, '--',
        ])
    base = Path(tempfile.mkdtemp(prefix='logind-sleep-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    files = [Path(__file__).resolve(), *(ROOT/'scripts'/name for name in (
        'run-session.py', 'logind-lock.py', 'verify-logind-lock.py', 'verify-logind-hint.py', 'verify-session-lock.py')),
        *(ROOT/'crates/luma-compositor/src'/name for name in (
        'logind_lock.rs', 'session_lock.rs', 'control.rs', 'backend.rs', 'output.rs')),
        ROOT/'tests/clients/session-lock.c']
    result = dict(passed=False, remote_input=args.remote_input, hint=args.with_hint, checks=[],
                  inhibitor_delay=args.inhibitor_delay, monitor_recovery=args.monitor_recovery,
                  monitor_stall=args.monitor_stall, monitor_retry=args.monitor_retry,
                  bundle_commit=bundle['commit'] if bundle else None,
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
            service = DelayedInhibitorService() if args.inhibitor_delay else SleepService()
            hints = (runpy.run_path(str(ROOT/'scripts/verify-logind-hint.py'))['HintService']
                     if args.with_hint else None)
            try:
                bus.start_daemon()
                bus.thread.start()
                with launch(base/'fixture', binary, args.remote_input, bus, sleep=True, hint=args.with_hint,
                            **options) as (
                        session, run, commands, control):
                    executable = Path(f"/proc/{session['compositor_pid']}/exe")
                    if bundle:
                        assert executable.resolve() == product/'target'/bundle['profile']/'luma-compositor'
                    result['compositor_sha256'] = LOCK['digest'](executable)
                    assert result['compositor_sha256'] == session['compositor_build']['sha256']
                    if args.inhibitor_delay:
                        exercise_inhibitor_delay(bus, service, session, run, commands, control, args.remote_input,
                                                 record, hints, result)
                    elif args.monitor_recovery or args.monitor_stall or args.monitor_retry:
                        exercise_monitor_recovery(bus, service, session, run, commands, control, args.remote_input,
                                                  record, hints, result, args.monitor_stall,
                                                  options.get('session_root', ROOT) if args.monitor_retry else None)
                    else:
                        exercise(bus, service, session, run, commands, control, args.remote_input, record, hints)
            finally:
                if args.inhibitor_delay and bus.thread.is_alive():
                    bus.run(service.finish())
                bus.close()
                service.close()
        assert tuple(map(path_identity, reference)) == original
        record('the reference display sockets and system bus retain their identities')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
