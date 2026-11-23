#!/usr/bin/env python3
"""Exercise sleep protection across an actual Core restart on a private logind bus."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import runpy
import shlex
import signal
import tempfile

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
CORE = runpy.run_path(str(ROOT/'scripts/verify-core-recovery.py'))
SLEEP = runpy.run_path(str(ROOT/'scripts/verify-logind-sleep.py'))
HINT = runpy.run_path(str(ROOT/'scripts/verify-logind-hint.py'))
HELPERS, LOCK, BLACK = (CORE[name] for name in ('HELPERS', 'LOCK', 'BLACK'))
FIRST = SLEEP['FIRST']


class DeferredSleepService(SLEEP['SleepService']):
    def __init__(self):
        super().__init__()
        self.hold_state = False
        self.pending_state = None
        self.inhibits_while_preparing = 0

    def receive(self, peer, message):
        response = super().receive(peer, message)
        if self.hold_state and response is not None and message.body == [SLEEP['MANAGER'], 'PreparingForSleep']:
            self.pending_state = peer, response
            return True
        if self.preparing and message.interface == SLEEP['MANAGER'] and message.member == 'Inhibit':
            self.inhibits_while_preparing += 1
            # Keep the earliest erroneous wake visible while the monitor awaits this reply.
            return True
        return response


def exercise(base, binary, bus, sleep, hint, remote_input, options, result):
    home, run, commands, profile = (base/name for name in ('home', 'run', 'commands', 'profile'))
    home.mkdir(mode=0o700)
    commands.mkdir(mode=0o700)
    locker = base/'locker'
    locker.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
    locker.chmod(0o700)
    flags = ('--recover-core', '--session-locker', str(locker), '--with-logind-lock',
             '--logind-lock-socket', str(bus.socket), '--with-logind-sleep-lock',
             '--with-logind-locked-hint')

    def receive(peer, message):
        response = sleep.receive(peer, message)
        return hint.receive(peer, message) if response is None else response

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    def frame(session, name):
        return capture(session['display'], session['xauthority'], base/(name+'.png'), session['host_window'])

    def status(directory):
        return HELPERS['read'](directory/'logind-lock.json')

    def deliver_state(peer, reply):
        async def send():
            await peer.send(reply)

        bus.run(send())

    def arm(directory, number):
        wait(lambda: status(directory).get('sleep') == 'armed' and len(sleep.inhibitors) == number,
             f'delay inhibitor {number} armed on the bound monitor')
        fd = sleep.inhibitors[-1]
        assert not sleep.closed(fd)
        return fd

    with HELPERS['launch'](run, home, profile, remote=remote_input, extra_args=flags,
                           **options) as (process, first), ExitStack() as descriptors:
        first_dir = Path(first['run_directory'])
        first_pid = first['compositor_pid']
        owner = bus.add(handler=receive)
        bus.bindings[(owner.unique_name, first_pid)] = FIRST
        bus.claim(owner)
        outsider = bus.add()
        inhibitor = arm(first_dir, 1)
        wait(lambda: hint.values() == [False], 'initial unlocked frame reported')
        assert frame(first, '00-awake').getextrema() != BLACK
        sleep.signal(bus, owner, True)
        wait(lambda: status(first_dir).get('sleep') == 'covered' and sleep.closed(inhibitor),
             'initial Core acknowledges the covered frame and releases the real delay FD')
        wait(lambda: hint.values() == [False, True], 'initial covered frame reported')
        assert frame(first, '01-sleep').getextrema() == BLACK and not (commands/'pid').exists()
        record('the original Core covers the desktop and releases the delay FD before its crash')

        def restart(previous, generation):
            pid = previous['compositor_pid']
            signal.pidfd_send_signal(CORE['pidfd'](descriptors, pid), signal.SIGKILL)
            replacement = CORE['ready'](process, run, generation)
            new_pid = replacement['compositor_pid']
            assert previous['session_pid'] == replacement['session_pid'] and pid != new_pid
            assert previous['runtime'] != replacement['runtime'] and not Path(previous['runtime']).exists()
            exe = Path(f'/proc/{new_pid}/exe')
            digest = LOCK['digest'](exe)
            assert digest == replacement['compositor_build']['sha256']
            if result['bundle_commit']:
                assert exe.resolve() == options['session_root']/'target'/result['bundle_profile']/'luma-compositor'
            result['compositor_builds'].append(digest)
            directory = Path(replacement['run_directory'])
            wait(lambda: new_pid in bus.requested_pids and status(directory).get('state') == 'waiting',
                 'new monitor tries to bind the actual replacement PID')
            return replacement

        second = restart(first, 2)
        second_dir = Path(second['run_directory'])
        second_pid = second['compositor_pid']
        assert hint.values() == [False, True]

        with ControlClient(second['runtime']) as control:
            def metrics():
                return control.request('metrics')

            result['before_binding'] = dict(sleep_lock=metrics()['sleep_lock'],
                                            monitor=status(second_dir), hints=hint.values())
            if result['before_binding']['sleep_lock'] == 'awake':
                wait(lambda: (commands/'locked').is_file(), 'unexpected locker acquired the replacement')
                (commands/'draw').touch()
                wait(lambda: frame(second, '02-early-locker').getpixel((125, 125)) == LOCK['LOCK_COLOR'],
                     'unexpected locker is actually displayed before logind binding')
                result['before_binding']['locker_presented'] = True
            assert metrics()['sleep_lock'] == 'waiting_for_logind'
            assert not (commands/'pid').exists() and metrics()['presented_windows'] == []
            assert frame(second, '02-unbound').getextrema() == BLACK
            client = RemoteInput(second, second_dir, control) if remote_input else None
            try:
                desktop = HELPERS['Desktop'](second_dir, second, control, client)
                desktop.send('key', 'a', 'Return')
                sleep.signal(bus, outsider, False, authentic=False)
                assert metrics()['sleep_lock'] == 'waiting_for_logind' and not (commands/'pid').exists()
                assert frame(second, '03-unbound-after-input').getextrema() == BLACK
                if client:
                    assert LOCK['REMOTE_STRIP'](client, 80, 384, 96, y=120).getextrema() == BLACK
                record('the unbound replacement shows only black and cannot start a locker or forward credentials')

                sleep.hold_state = True
                bus.bindings[(owner.unique_name, second_pid)] = FIRST
                peer, reply = wait(lambda: sleep.pending_state, 'live replacement query is held')
                assert peer is owner and reply.body[0].value is True
                sleep.signal(bus, owner, False)
                sleep.signal(bus, owner, True)
                sleep.hold_state = False
                deliver_state(owner, reply)

                def covered_or_early_wake():
                    if sleep.inhibits_while_preparing:
                        return 'early_wake'
                    if status(second_dir).get('sleep') == 'covered' and metrics()['sleep_lock'] == 'covered':
                        return 'covered'

                result['binding_sleep_state'] = wait(covered_or_early_wake, 'binding reconciles to the current sleep')
                if result['binding_sleep_state'] == 'early_wake':
                    wait(lambda: (commands/'locked').is_file(), 'locker started from the obsolete wake')
                    (commands/'draw').touch()
                    wait(lambda: frame(second, '04-early-wake').getpixel((125, 125)) == LOCK['LOCK_COLOR'],
                         'locker appeared while the newer sleep was pending')
                    result['early_wake_locker_presented'] = True
                assert result['binding_sleep_state'] == 'covered'
                wait(lambda: hint.values() == [False, True, True], 'the replacement reports its locked frame')
                assert len(sleep.inhibitors) == 1 and not (commands/'pid').exists()
                assert frame(second, '04-replacement-covered').getextrema() == BLACK
                record('a wake followed by another prepare during binding uses the latest sleep state and keeps protection')

                sleep.signal(bus, owner, False)
                new_inhibitor = arm(second_dir, 2)
                wait(lambda: (commands/'locked').is_file(), 'the new locker receives the locked event after wake')
                (commands/'draw').touch()
                wait(lambda: frame(second, '05-wake-locker').getpixel((125, 125)) == LOCK['LOCK_COLOR']
                     and (commands/'keyboard').is_file(), 'the genuine locker paints and receives keyboard focus')
                if client:
                    wait(lambda: LOCK['REMOTE_STRIP'](client, 100, 128, 64, y=100).getpixel((25, 25))
                         == LOCK['LOCK_COLOR'], 'the genuine lock surface also reaches RFB')
                assert metrics()['session_lock'] == 'locked'
                assert hint.values() == [False, True, True]
                record('trusted wake rearms the delay FD and starts a new locker while LockedHint stays true')
                desktop.send('key', 'z', 'Return')
                wait(lambda: (commands/'rejected').is_file(), 'incorrect password reaches the new locker')
                assert metrics()['presented_windows'] == [] and hint.values() == [False, True, True]
                desktop.send('key', 'a', 'Return')
                wait(lambda: metrics()['session_lock'] == 'unlocked' and hint.values() == [False, True, True, False],
                     'successful authentication submits the unlocked frame before clearing LockedHint')
                assert frame(second, '06-unlocked').getextrema() != BLACK
                record('only successful authentication after wake restores the desktop and clears LockedHint')
            finally:
                if client:
                    client.close(control)

        third = restart(second, 3)
        wait(lambda: sleep.closed(new_inhibitor), 'aborted awake Core retires its delay inhibitor')
        for marker in commands.iterdir():
            marker.unlink()
        with ControlClient(third['runtime']) as control:
            third_dir = Path(third['run_directory'])
            assert control.request('metrics')['sleep_lock'] == 'waiting_for_logind'
            assert frame(third, '07-awake-unbound').getextrema() == BLACK
            assert not (commands/'pid').exists()
            sleep.pending_state, sleep.hold_state = None, True
            bus.bindings[(owner.unique_name, third['compositor_pid'])] = FIRST
            peer, retired_reply = wait(lambda: sleep.pending_state, 'the original service holds the next lookup')
            assert peer is owner and retired_reply.body[0].value is False
            wait(lambda: hint.values() == [False, True, True, False, True],
                 'the original service reports the new Core protected')
            successor = bus.add(handler=receive)
            bus.bindings[(successor.unique_name, third['compositor_pid'])] = FIRST
            sleep.pending_state = None
            bus.run(owner.release_name(SLEEP['LOGIN']))
            bus.claim(successor)
            peer, active_reply = wait(lambda: sleep.pending_state, 'the replacement service receives its own lookup')
            assert peer is successor and active_reply.body[0].value is False
            deliver_state(owner, retired_reply)
            wait(lambda: hint.values() == [False, True, True, False, True, True],
                 'the successor receives a new protected frame hint')
            assert control.request('metrics')['sleep_lock'] == 'waiting_for_logind'
            assert not (commands/'pid').exists() and frame(third, '08-retired-reply').getextrema() == BLACK
            record('a late awake reply from the retired logind owner cannot start authentication')

            sleep.signal(bus, successor, True)
            sleep.signal(bus, successor, False)
            sleep.hold_state = False
            deliver_state(successor, active_reply)
            last_inhibitor = arm(third_dir, 3)
            assert status(third_dir)['owner'] == successor.unique_name
            assert status(third_dir)['sleep_sequence'] == 1
            wait(lambda: (commands/'locked').is_file(), 'the latest known awake state starts the replacement locker')
            assert control.request('metrics')['session_lock'] == 'locked'
        record('a prepare and wake during the new lookup preserve the protection cycle and then start authentication')

        HELPERS['command'](run, 'stop', session_root=options['session_root']).check_returncode()
        assert process.wait(timeout=18) == 0
        wait(lambda: sleep.closed(last_inhibitor), 'replacement inhibitor retires on operator stop')
        assert HELPERS['read'](run/'session.json')['session_status'] == 'stopped'
        assert not Path(third['runtime']).exists()
        record('operator stop closes the replacement inhibitor and retires the isolated session')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    options = dict(session_root=ROOT)
    bundle = {}
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        options.update(session_root=product, launcher=[
            '/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
            'launch', '--bundle', name, '--',
        ])
    base = Path(tempfile.mkdtemp(prefix='logind-core-recovery-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, checks=[], compositor_builds=[], remote_input=args.remote_input,
                  bundle_commit=bundle.get('commit'), bundle_profile=bundle.get('profile'))
    reference = CORE['EXIT']['reference_display']()
    host_bus = path_identity(SLEEP['LOGIND']['HOST_BUS'])
    try:
        binary, _ = LOCK['build_fixture'](base)
        with tempfile.TemporaryDirectory(prefix='luma-recovery-logind-') as temporary:
            bus = SLEEP['FixtureBus'](Path(temporary))
            sleep, hint = DeferredSleepService(), HINT['HintService'](FIRST)
            try:
                bus.start_daemon()
                bus.thread.start()
                exercise(base, binary, bus, sleep, hint, args.remote_input, options, result)
            finally:
                bus.close()
                sleep.close()
        assert CORE['EXIT']['reference_display']() == reference
        assert path_identity(SLEEP['LOGIND']['HOST_BUS']) == host_bus
        assert len(set(result['compositor_builds'])) == 1
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
