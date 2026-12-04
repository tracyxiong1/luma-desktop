#!/usr/bin/env python3
"""Verify profile scrolling through Settings, real pointer input, and Wayland clients."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import tempfile

from capture import capture
from control_client import ControlClient
from qt_runtime import runtime_libraries
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
APP = 'org.luma.Settings'
PREF = 'reverse-scrolling.json'
AXIS = re.compile(r'wl_pointer@\d+\.(axis|axis_value120|axis_relative_direction)\(([^)]*)\)')


@contextmanager
def desktop(base, home, profile, remote, launch, extra_args):
    with launch(base, home, profile, remote=remote, demo=False, extra_args=extra_args) as (supervisor, session):
        with ControlClient(session['runtime']) as control:
            seat = RemoteInput(session, base, control) if remote else None
            try:
                yield SESSION['Desktop'](base, session, control, seat)
            finally:
                if seat:
                    seat.close(control)
    assert supervisor.returncode == 0


def view(desk):
    return SESSION['read'](desk.run/'display-settings.json')


def open_mouse(desk, initial):
    settings = desk.open_app('System Settings', APP)
    desk.send('key', 'ctrl+f')
    wait(lambda: view(desk).get('ui', {}).get('finder', {}).get('field', {}).get('focused'),
         'the real Settings search field has focus')
    desk.send('type', '--clearmodifiers', '--', 'reverse scrolling')
    wait(lambda: view(desk)['ui']['finder']['names'] == ['Reverse scrolling'], 'search finds the checkbox')
    desk.send('key', 'Return')
    wait(lambda: view(desk)['ui'].get('section') == 'mouse' and view(desk)['ui']['mouse']['reverse']['focused'],
         'search opens Mouse and Trackpad and focuses the current checkbox')
    assert view(desk)['ui']['mouse']['checked'] is initial
    return settings


def choose(desk, enabled, storage='saved'):
    panel = wait(lambda: mouse if (mouse := view(desk)['ui']['mouse'])['reverse']['enabled'] else None,
                 'preference accepts a new input')
    if desk.remote:
        desk.click(desk.window(APP), panel['reverse'])
    else:
        if not panel['reverse']['focused']:
            desk.click(desk.window(APP), panel['reverse'])
        else:
            desk.send('key', 'space')
    wait(lambda: (scroll := desk.state()['scrolling'])['reversed'] is enabled
         and scroll['storage']['status'] == storage, 'actual compositor and storage update')
    wait(lambda: view(desk)['ui']['mouse']['checked'] is enabled, 'Qt checkbox reflects compositor state')


@contextmanager
def probe(desk):
    session, run = desk.session, desk.run
    qt = session['qt_build']
    engine_log = run/'wheel-wire.log'
    events = run/'wheel-events.json'
    environment = dict(os.environ, WAYLAND_DEBUG='client', QT_QPA_PLATFORM='wayland',
                       QT_WAYLAND_DISABLE_WINDOWDECORATION='1', XDG_RUNTIME_DIR=session['runtime'],
                       WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
                       LD_LIBRARY_PATH=os.pathsep.join((str(Path(qt['receipt_library']).parent), str(runtime_libraries()))),
                       LUMA_QT_GUI_LIBRARY=qt['gui_library'], LUMA_QT_GUI_LIBRARY_SHA256=qt['gui_library_sha256'],
                       LUMA_QT_XDG_SHELL_PLUGIN=qt['xdg_shell_plugin'],
                       LUMA_QT_XDG_SHELL_PLUGIN_SHA256=qt['xdg_shell_plugin_sha256'])
    for key in ('WAYLAND_SOCKET', 'DISPLAY', 'LUMA_SHELL_INPUT_RECEIPTS', 'LUMA_CONTROL_TOKEN'):
        environment.pop(key, None)
    with engine_log.open('wb') as stream:
        process = subprocess.Popen([ROOT/'.local/venv/bin/python', ROOT/'tests/clients/pointer_enter.py', events],
                                   env=environment, stdout=stream, stderr=stream)
    try:
        window = wait(lambda: next((w for w in desk.state()['windows']
                                    if w['pid'] == process.pid and w['visible'] and w['buffer']), None),
                      'actual Wayland wheel probe')
        activate_window_menu(desk.control, run, window['id'], desk.send)
        yield window, events, engine_log
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)


def measure(desk, fixture, reversed):
    window, events, wire = fixture
    screen = desk.state()['outputs'][0]
    offset = window['geometry_offset']
    x = round((window['x'] - offset['x'] + window['width']/2)*screen['scale'])
    y = round((window['y'] - offset['y'] + window['height']/2)*screen['scale'])
    desk.send('mousemove', x, y)

    def wheels():
        return [event for event in SESSION['read'](events).get('events', []) if event['kind'] == 'Wheel']

    observed = []
    for button, axis, expected in ((4, 0, -120), (5, 0, 120), (6, 1, -120), (7, 1, 120)):
        previous = len(wheels())
        wire_start = wire.stat().st_size
        desk.send('click', button)
        delivery = wait(lambda: rows if len(rows := wheels()) > previous else None,
                        f'Qt receives wheel button {button}')
        assert len(delivery) == previous+1, delivery
        wheel = delivery[-1]
        with wire.open('rb') as stream:
            stream.seek(wire_start)
            wire_events = []
            for name, values in AXIS.findall(stream.read().decode(errors='replace')):
                parts = [part.strip() for part in values.split(',')]
                assert int(parts[-2]) == axis, (name, parts)
                wire_events.append((name, parts[-1]))
        details = dict(wire_events)
        step = int(details['axis_value120'])
        delta = float(details['axis'])
        assert step == (-expected if reversed else expected) and delta == step / 8, details
        assert int(details['axis_relative_direction']) == int(reversed), details
        assert wheel['inverted'] is reversed and wheel['angle'][axis] == 0
        assert wheel['angle'][1-axis] == -step, wheel
        observed.append(dict(button=button, axis=axis, step=step, delta=delta, inverted=wheel['inverted']))
    return observed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    runtime = parser.add_mutually_exclusive_group()
    runtime.add_argument('--remote-exporter-build', type=Path)
    runtime.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.remote_exporter_build and not args.remote_input:
        parser.error('--remote-exporter-build requires --remote-input')
    base = Path(tempfile.mkdtemp(prefix='reverse-scrolling-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile, repair = base/'home', base/'profile', base/'repair-profile'
    home.mkdir(mode=0o700)
    saved = profile/'config'/PREF
    ref = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(p) for p in ref]
    code = (Path(__file__), *[ROOT/p for p in (
        'scripts/run-session.py', 'scripts/verify-session-profile.py', 'scripts/validation_remote.py',
        'scripts/validation_dock.py',
        'tests/clients/pointer_enter.py', 'tests/clients/pointer_enter.qml', 'settings/main.py',
        'settings/Displays.qml', 'settings/Mouse.qml', 'settings/SettingsFinder.qml',
        'crates/luma-compositor/src/scrolling.rs', 'crates/luma-compositor/src/input.rs',
        'crates/luma-compositor/src/profile_storage.rs', 'crates/luma-compositor/src/control.rs',
        'crates/luma-compositor/src/main.rs', 'crates/luma-compositor/src/state.rs')])
    result = dict(passed=False, remote=args.remote_input, checks=[],
                  source_sha256={str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in code})

    def record(name, **observed):
        result['checks'].append(dict(name=name, **observed))
        print(name, flush=True)

    try:
        launch, extra_args, bundle = SESSION['launch'], (), None
        if args.installed_bundle:
            product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
            extra_args = ('--profile', bundle['profile'])
            result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
        elif args.remote_exporter_build:
            extra_args = ('--remote-exporter-build', str(args.remote_exporter_build))
        with desktop(base/'first', home, profile, args.remote_input, launch, extra_args) as desk:
            core = desk.session['compositor_build']['sha256']
            executable = Path('/proc', str(desk.session['compositor_pid']), 'exe').resolve(strict=True)
            assert hashlib.sha256(executable.read_bytes()).hexdigest() == core
            if bundle:
                assert executable == product/'target'/bundle['profile']/'luma-compositor'
            result['running_core_sha256'] = core
            if args.remote_input:
                exporter = desk.session['remote_exporter']
                actual = hashlib.sha256(Path('/proc', str(exporter['pid']), 'exe').read_bytes()).hexdigest()
                assert actual == exporter['binary_sha256']
                result['running_exporter_sha256'] = actual
                result['exporter_build_manifest_sha256'] = exporter['build_manifest_sha256']
            assert not desk.state()['scrolling']['reversed'] and not saved.exists()
            with probe(desk) as fixture:
                original = measure(desk, fixture, False)
            record('standard vertical and horizontal wheel steps reach Qt and the Wayland wire', axes=original)
            open_mouse(desk, False)
            choose(desk, True)
            assert json.loads(saved.read_bytes()) is True
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'reverse-scrolling.png',
                    desk.session['host_window'])
            rejected = desk.control.request('set_reverse_scrolling', reversed='false')
            assert rejected['reason'] == 'invalid_scrolling_preference' and desk.state()['scrolling']['reversed']
            record('the actual Settings checkbox enables and saves the preference', invalid_command_rejected=True)
            with probe(desk) as fixture:
                observed = measure(desk, fixture, True)
            assert [row['step'] for row in observed] == [-row['step'] for row in original]
            record('both wheel axes invert their wire values and Qt direction', axes=observed)

        with desktop(base/'reopen', home, profile, args.remote_input, launch, extra_args) as desk:
            assert desk.state()['scrolling']['reversed']
            with probe(desk) as fixture:
                assert measure(desk, fixture, True) == observed
            settings = open_mouse(desk, True)
            record('the reopened profile reverses input before Settings starts')
            saved.unlink()
            saved.mkdir()
            choose(desk, False, storage='write_failed')
            wait(lambda: view(desk)['ui']['mouse']['status'] == 'Could not save the scrolling preference.',
                 'the active page reports storage failure')
            saved.rmdir()
            choose(desk, True)
            assert json.loads(saved.read_bytes()) is True and desk.window(APP)['id'] == settings['id']
            record('a blocked save reports failure and a fresh input persists the change in the same window')

        SessionProfile(repair).close()
        repair_path = repair/'config'/PREF
        repair_path.write_text('"true"\n')
        with desktop(base/'repair', home, repair, args.remote_input, launch, extra_args) as desk:
            open_mouse(desk, False)
            wait(lambda: view(desk)['ui']['mouse']['status'] == 'Could not read the saved scrolling preference.',
                 'malformed profile preference is visible')
            assert json.loads(repair_path.read_bytes()) == 'true' and json.loads(saved.read_bytes()) is True
            with probe(desk) as fixture:
                assert measure(desk, fixture, False) == original
            record('a distinct malformed profile keeps default wheel direction and leaves the saved profile alone')
        assert [path_identity(p) for p in ref] == identities
        record('private sessions clean up without changing the reference display')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error) or repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
