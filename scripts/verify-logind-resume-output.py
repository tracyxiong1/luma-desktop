#!/usr/bin/env python3
"""Combine logind wake, authenticated input and live lock-surface output changes."""
import argparse
import json
from pathlib import Path
import runpy
import sys
import tempfile
import time

from capture import capture
from releasectl import Releases
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SLEEP = runpy.run_path(str(ROOT/'scripts/verify-logind-sleep.py'))
LOCK, HELPERS = SLEEP['LOCK'], SLEEP['HELPERS']


def exercise(bus, service, session, run, commands, control, remote, case, record):
    owner = bus.add(handler=service.receive)
    bus.bindings[(owner.unique_name, session['compositor_pid'])] = SLEEP['FIRST']
    bus.claim(owner)

    def status():
        return HELPERS['read'](run/'logind-lock.json')

    def metric():
        return control.request('metrics')

    def state():
        return control.state()['state']

    def text():
        return (run/'input.txt').read_text() if (run/'input.txt').is_file() else ''

    def mark(name):
        marker = commands/name
        return marker.read_text().strip() if marker.is_file() else ''

    def frame(name, color):
        image = capture(session['display'], session['xauthority'], run/(name+'.png'), session['host_window'])
        return image.getextrema() == tuple((channel, channel) for channel in color)

    def solid(name, color):
        wait(lambda: frame(name, color), 'entire host canvas '+name)
        assert metric()['presented_windows'] == []
        if remote:
            width = state()['output_canvas']['physical_width']
            for x in (80, width-120):
                expected = tuple((channel, channel) for channel in color)
                wait(lambda: LOCK['REMOTE_STRIP'](remote, x, 24, 24, y=120).getextrema() == expected,
                     f'RFB decodes {name} at x={x}')

    def topology(connected):
        if remote:
            remote.sequence += 1
            code, _, reply = remote.http('/output/secondary', dict(
                lease=remote.lease, sequence=remote.sequence, connected=connected))
            assert code == 202, reply
        else:
            reply = control.request('set_virtual_secondary_connected', connected=connected)
            assert reply['status'] == 'accepted', reply
        serial = reply['configuration_id']
        def complete():
            current = state()
            canvas = current.get('output_canvas')
            return (canvas and current.get('virtual_secondary_connected') is connected
                    and canvas['configuration_id'] == serial and canvas['presented_configuration_id'] == serial)
        wait(complete, 'protected topology frame shown')

    desk = HELPERS['Desktop'](run, session, control, remote)
    notes = wait(lambda: desk.window('org.luma.Probe'), 'actual original Notes')
    assert len(state()['outputs']) == 2
    desk.click(notes, dict(x=100, y=185, width=0, height=0))
    desk.send('type', '--clearmodifiers', '--', 'Wake note')
    wait(lambda: text() == 'Wake note', 'actual Notes contains text')
    wait(lambda: status().get('sleep') == 'armed' and len(service.inhibitors) == 1, 'initial inhibitor')
    first_fd = service.inhibitors[0]

    service.signal(bus, owner, True)
    wait(lambda: status().get('sleep') == 'covered' and service.closed(first_fd), 'protected sleep frame released inhibitor')
    solid('01-sleep-dual', LOCK['BLACK'])
    topology(False)
    if remote:
        remote.configure_output(1440, 860, 1)
    else:
        desk.send('windowsize', '--sync', session['host_window'], 1440, 860)
    wait(lambda: len(state()['outputs']) == 1 and state()['outputs'][0]['physical_width'] == 1440,
         'actual detached output and wider canvas')
    solid('02-sleep-single-resized', LOCK['BLACK'])
    desk.send('key', 'x', 'Return')
    assert text() == 'Wake note' and not mark('pid')
    record('logind protection covers unplug and host resize without desktop pixels or input')

    service.signal(bus, owner, False)
    wait(lambda: status().get('sleep') == 'armed' and len(service.inhibitors) == 2, 'wake rearms inhibitor')
    assert not service.closed(service.inhibitors[1])
    wait(lambda: metric()['session_lock'] == 'locked' and mark('locked'), 'fresh lock confirmed after wake')
    (commands/'draw').touch()
    solid('03-wake-single', LOCK['LOCK_COLOR'])
    wait(lambda: mark('keyboard'), 'fresh locker is focused')
    locker_pid = int(mark('pid'))
    record('wake draws a fresh credential surface on the active output')

    topology(True)
    solid('04-wake-dual', LOCK['LOCK_COLOR'])
    assert [output['scale'] for output in state()['outputs']] == [1, 1.5]
    record('replug creates a real lock surface at the remembered mixed scale')

    if case != 'frame':
        (commands/'hold-resize').touch()
        (commands/'keyboard-left').unlink(missing_ok=True)
        desk.send('keydown', 'Shift_L')
        try:
            wait(lambda: bool(mask := mark('depressed-modifiers')) and int(mask) != 0,
                 'actual modifier was delivered to the locker')
            topology(False)
            wait(lambda: mark('resize-pending') and mark('keyboard-left') and mark('output-removed'),
                 'old lock surface loses focus while replacements are withheld')
            solid('05-lock-surface-gap', LOCK['BLACK'])
        finally:
            desk.send('keyup', 'Shift_L')
        # Keep the replacement buffer withheld while the X11/RFB reader drains the key release.
        if not remote:
            wait(lambda: metric()['native_host_keys']['raw_down'] == 0, 'host released the held modifier')
        time.sleep(.15)
        (commands/'enter-keys').unlink(missing_ok=True)
        (commands/'hold-resize').unlink()
        solid('06-lock-replacement', LOCK['LOCK_COLOR'])
        key_count = int(wait(lambda: mark('enter-keys'), 'new lock surface receives keyboard enter'))
        depressed = int(wait(lambda: mark('depressed-modifiers'), 'new lock surface receives modifier state'))
        assert (key_count, depressed) == (0, 0), {'enter_keys': key_count, 'depressed': depressed}
        record('a modifier released while all lock surfaces are blank cannot reappear on keyboard enter')

    if case != 'focus':
        if state()['virtual_secondary_connected']:
            topology(False)
            solid('07-before-paced-resize', LOCK['LOCK_COLOR'])
        (commands/'resize-pending').unlink(missing_ok=True)
        (commands/'pace-resize').touch()
        topology(True)
        wait(lambda: mark('resize-pending'), 'locker requests a frame callback while holding its old buffer')
        wait(lambda: mark('resize-frame'), 'black protected frame releases the paced locker', timeout=3)
        solid('08-paced-lock-replacement', LOCK['LOCK_COLOR'])
        record('the protected frame releases the real Wayland callback before the resized lock buffer arrives')

    assert int(mark('pid')) == locker_pid and text() == 'Wake note'
    desk.send('key', 'Return')
    wait(lambda: mark('rejected'), 'empty credentials rejected')
    assert metric()['session_lock'] == 'locked'
    desk.send('key', 'a', 'Return')
    wait(lambda: metric()['session_lock'] == 'unlocked' and desk.window('org.luma.Probe'),
         'explicit authentication restores Notes')
    restored = desk.window('org.luma.Probe')
    assert (restored['id'], restored['pid']) == (notes['id'], notes['pid'])
    desk.send('key', 'ctrl+End', 'type', '--clearmodifiers', '--', ' after')
    wait(lambda: text() == 'Wake note after', 'same original Notes receives editing input')
    record('only fresh credentials unlock and the original window resumes editing')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--case', choices=('both', 'focus', 'frame'), default='both')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, bundle, launch_options = ROOT, None, {}
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        launch_options = dict(session_root=product, session_launcher=[
            sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
            'launch', '--bundle', name, '--',
        ])
    base = Path(tempfile.mkdtemp(prefix='logind-resume-output-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    sources = {name: ROOT/name for name in (
        'scripts/verify-logind-resume-output.py', 'scripts/verify-logind-lock.py',
        'scripts/verify-logind-sleep.py', 'scripts/verify-session-lock.py',
        'scripts/validation_remote.py', 'tests/clients/session-lock.c',
    )}
    sources.update((name, product/name) for name in (
        'scripts/run-session.py', 'scripts/logind-lock.py', 'crates/luma-compositor/src/winit.rs',
        'crates/luma-compositor/src/winit/virtual_secondary.rs',
        'crates/luma-compositor/src/session_lock.rs', 'crates/luma-compositor/src/logind_lock.rs',
    ))
    if bundle:
        sources['scripts/verify-release-bundle.py'] = ROOT/'scripts/verify-release-bundle.py'
    result = dict(passed=False, case=args.case, remote_input=args.remote_input, gpu_validation=False,
                  actual_suspend=False, checks=[],
                  source_sha256={name: LOCK['digest'](path) for name, path in sources.items()})
    if bundle:
        result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'payload')}
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'), Path('/run/dbus/system_bus_socket')]
    before = [path_identity(path) for path in reference]

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        binary, protocol = LOCK['build_fixture'](base)
        result['fixture_sha256'] = LOCK['digest'](binary)
        result['protocol_sha256'] = LOCK['digest'](protocol)
        with tempfile.TemporaryDirectory(prefix='luma-wake-bus-') as socket_dir:
            bus = SLEEP['FixtureBus'](Path(socket_dir))
            service = SLEEP['SleepService']()
            try:
                bus.start_daemon()
                bus.thread.start()
                flags = ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']
                if not args.remote_input:
                    flags += ['--max-output-size', '3200x2400']
                with SLEEP['launch'](base/'fixture', binary, args.remote_input, bus, sleep=True,
                                     extra_args=flags, **launch_options) as (session, run, commands, control):
                    executable = Path(f"/proc/{session['compositor_pid']}/exe")
                    result['compositor_sha256'] = LOCK['digest'](executable)
                    assert result['compositor_sha256'] == session['compositor_build']['sha256']
                    if bundle:
                        checks = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
                        checks['verify_compositor'](session, product, bundle)
                        checks['verify_qt'](session['shell_pid'], product, 'shell/main.py')
                        record('the real compositor and Shell run from the sealed installation')
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        exercise(bus, service, session, run, commands, control, remote, args.case, record)
                    finally:
                        if remote:
                            remote.close(control)
            finally:
                bus.close()
                service.close()
        assert before == [path_identity(path) for path in reference]
        assert all(LOCK['digest'](path) == result['source_sha256'][name] for name, path in sources.items())
        if bundle:
            assert releases.validate(name) == (product, bundle)
            result['installed_bundle']['sealed_after_run'] = True
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
