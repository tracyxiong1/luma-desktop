#!/usr/bin/env python3
"""Exercise an actual Wayland re-entry and a move to the previous coordinates."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import time
import traceback

from capture import capture
from control_client import ControlClient
from qt_runtime import PLUGIN_PATH, digest, runtime_libraries
from validation import DesktopTarget, owned_process, source_digests, verification_root, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
WIRE_MOTION = re.compile(r'wl_pointer[@#]\d+\.motion\(\d+, ([\d.]+), ([\d.]+)\)')
DRAG = re.compile(r'wl_data_device[@#]\d+\.start_drag\(wl_data_source[@#](\d+), '
                  r'wl_surface[@#](\d+), [^,]+, (\d+)\)')


def drag_request(wire, offset, shift_first):
    """One physical press and one Shift on the same surface, then one start_drag."""
    gesture = wire[offset:]
    request, = DRAG.finditer(gesture)
    before = gesture[:request.start()]
    inputs = re.findall(r'wl_((?:pointer|keyboard)[@#]\d+)\.(?:button|key)'
                        r'\((\d+), \d+, (\d+), (\d+)\)', before)
    assert len(inputs) == 2, inputs
    shift, press = inputs if shift_first else reversed(inputs)
    assert shift[0].startswith('keyboard') and shift[2:] == ('42', '1'), inputs
    assert press[0].startswith('pointer') and press[2:] == ('272', '1'), inputs
    assert shift[1] != press[1]
    assert before.rfind('wl_' + press[0] + '.motion(') > max(before.rfind('.key('), before.rfind('.button('))
    source, surface, serial = request.groups()
    for name, *_ in inputs:
        device = re.escape(name)
        focus = re.findall(r'wl_' + device + r'\.(enter|leave)\(\d+, wl_surface[@#](\d+)', wire[:offset])
        assert focus[-1] == ('enter', surface), (name, focus, surface)
        assert not re.search(r'wl_' + device + r'\.(enter|leave)\(', before)
    return dict(press=int(press[1]), shift=int(shift[1]), start_drag=int(serial),
                keyboard=shift[0], pointer=press[0], source=int(source), surface=int(surface))


def check_drag_serial(engine_log, ev, move, last, control, record):
    for shift_first, y in ((True, 180), (False, 215)):
        start = (265, y)
        move(start)
        wait(lambda: last('MouseMove', start) or last('Enter', start), 'pointer reaches the drag source')
        offset = len(engine_log.read_text())

        def gesture():
            return engine_log.read_text()[offset:]

        with ExitStack() as release:
            release.callback(ev, 'keyup', 'Shift_L')
            release.callback(ev, 'mouseup', 1)
            if shift_first:
                ev('keydown', 'Shift_L')
            ev('mousedown', 1)
            if not shift_first:
                ev('keydown', 'Shift_L')
            move((350, y))
            wait(lambda: DRAG.search(gesture()), 'real Qt Quick Drag.Automatic request')
            details = drag_request(engine_log.read_text(), offset, shift_first)
            correct = details['press'] == details['start_drag']
            if correct:
                # Smithay clears pointer focus when it accepts the implicit grab.
                wait(lambda: re.search('wl_' + re.escape(details['pointer']) + r'\.leave\(\d+, wl_surface[@#]'
                                       + str(details['surface']) + r'\)', gesture()), 'DnD takes over the grab')

        wait(lambda: (m := control.request('metrics'))['pointer_buttons_pressed'] == 0
             and not m['pointer_grabbed'] and m['pointer_internal_pressed_count'] == 0, 'released pointer')
        wait(lambda: re.search('wl_' + re.escape(details['keyboard']) + r'\.key\(\d+, \d+, 42, 0\)', gesture()),
             'released Shift')
        if correct:
            source = r'wl_data_source[@#]' + str(details['source'])
            wait(lambda: re.search(source + r'\.cancelled\(\)', gesture()), 'unaccepted source cancelled')
            assert not re.search(source + r'\.(dnd_drop_performed|dnd_finished|send)\(', gesture())
        assert len(DRAG.findall(gesture())) == 1
        record('Shift before press' if shift_first else 'Shift after press', correct, **details)
        if not correct:
            break  # The rejected request may leave Qt in its nested drag loop.


def near(actual, expected):
    return actual is not None and all(abs(a - b) < 0.015 for a, b in zip(actual, expected, strict=True))


def read(path):
    return json.loads(path.read_text()) if path.is_file() else {}


def probe_runtime(qt, libraries, mode):
    """Only the ordinary test client may switch to the wheel. Keep Shell on Luma."""
    assert qt['mode'] == 'luma' and mode in ('luma', 'upstream')
    prefix = Path(qt['receipt_library']).parent.parent
    manifest = prefix/'build.json'
    assert digest(manifest) == qt['build_manifest_sha256']
    inputs = read(manifest)['inputs']
    project = {'libQt6Gui.so': (qt['gui_library'], qt['gui_library_sha256']),
               'libQt6WaylandClient.so': (qt['receipt_library'], qt['library_sha256']),
               'libxdg-shell.so': (qt['xdg_shell_plugin'], qt['xdg_shell_plugin_sha256'])}
    for path, expected in project.values():
        assert digest(path) == expected, path
    paths, hashes = {}, {}
    for stem, relative in (('libQt6Gui.so', 'lib/libQt6Gui.so.6'),
                           ('libQt6WaylandClient.so', 'lib/libQt6WaylandClient.so.6'),
                           ('libxdg-shell.so', PLUGIN_PATH), ('libqwayland.so', 'plugins/platforms/libqwayland.so'),
                           ('libQt6Quick.so', 'lib/libQt6Quick.so.6')):
        if mode == 'luma' and stem in project:
            paths[stem], hashes[stem] = project[stem]
        else:
            paths[stem] = str((libraries.parent/relative).resolve(strict=True))
            hashes[stem] = inputs['wheel/' + relative]
            assert digest(paths[stem]) == hashes[stem], stem
    env = {'LD_LIBRARY_PATH': str(libraries)}
    if mode == 'luma':
        env.update(LD_LIBRARY_PATH=os.pathsep.join((str(prefix/'lib'), str(libraries))),
                   LUMA_QT_GUI_LIBRARY=qt['gui_library'], LUMA_QT_GUI_LIBRARY_SHA256=qt['gui_library_sha256'],
                   LUMA_QT_XDG_SHELL_PLUGIN=qt['xdg_shell_plugin'],
                   LUMA_QT_XDG_SHELL_PLUGIN_SHA256=qt['xdg_shell_plugin_sha256'])
    return env, paths, hashes


def assert_mapped(maps, expected):
    mappings = set()
    for line in maps.splitlines():
        parts = line.split(None, 5)
        if len(parts) == 6 and parts[5].startswith('/'):
            path = re.sub(r'\\([0-7]{3})', lambda match: chr(int(match[1], 8)), parts[5])
            mappings.add((path, tuple(int(item, 16) for item in parts[3].split(':')), int(parts[4])))
    for name, path in expected.items():
        matching = {item for item in mappings if Path(item[0]).name.startswith(name)}
        info = Path(path).stat()
        assert matching == {(path, (os.major(info.st_dev), os.minor(info.st_dev)), info.st_ino)}, (name, matching)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target_group = parser.add_mutually_exclusive_group()
    target_group.add_argument('--session', type=Path, help='Use a live private Luma session instead of starting one')
    target_group.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--probe-qt', choices=('luma', 'upstream'), default='luma',
                        help='select Gui, WaylandClient and xdg-shell for the unprivileged pointer probe alone')
    parser.add_argument('--drag-serial', action='store_true',
                        help='also check Drag.Automatic with Shift before and after the button press')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    run = (args.output or verification_root(ROOT) /
           f"pointer-enter-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}").resolve()
    run.mkdir(parents=True, mode=0o700)
    target = DesktopTarget(runpy.run_path(str(ROOT/'scripts/verify-session-profile.py')), args.installed_bundle)
    fixture_root = ROOT if args.drag_serial else target.root
    home = run/'home'
    home.mkdir(mode=0o700)
    result = dict(scope='stock Qt Quick, actual native Wayland and QWindow events', checks=[], commands=[],
                  probe_qt=args.probe_qt, remote_input=args.remote_input,
                  source_sha256=source_digests(ROOT, fixture_root,
                      drivers=['scripts/verify-pointer-enter.py', 'scripts/validation_dock.py', 'scripts/validation.py',
                               'scripts/validation_remote.py', 'scripts/verify-session-profile.py'],
                      runtime=['tests/clients/pointer_enter.py', 'tests/clients/pointer_enter.qml',
                               'tests/clients/qt_bootstrap.py', 'scripts/qt_runtime.py']))
    desktop = ExitStack()
    launch = remote = None
    held = False
    try:
        if args.session:
            manifest = args.session.resolve()
            session = wait(lambda: read(manifest), 'actual private desktop', 40)
        else:
            manifest = run/'desktop/session.json'
            launch, session = desktop.enter_context(target.launch(manifest.parent, home, None, remote=args.remote_input))
        ticks = Path(f"/proc/{session['session_pid']}/stat").read_text().rsplit(')', 1)[1].split()[19]
        assert ticks == session['session_start_ticks']
        assert bool(session['remote']) == args.remote_input
        qt = session['qt_build']
        assert session.get('shell_qt_build', qt)['build_manifest_sha256'] == qt['build_manifest_sha256']
        libraries = target.libraries if target.manifest else runtime_libraries()
        env, paths, result['probe_sha256'] = probe_runtime(qt, libraries, args.probe_qt)
        result['qt_build'] = qt
        result['core'] = session['compositor_build']
        result['running_core_sha256'] = digest(Path(f"/proc/{session['compositor_pid']}/exe"))
        assert result['running_core_sha256'] == result['core']['sha256']

        engine_log = run / 'wire.log'
        observation = run / 'events.json'
        env.update(HOME=str(home), PATH=os.defpath, LANG='C.UTF-8', WAYLAND_DEBUG='client', QT_QPA_PLATFORM='wayland',
                   QT_WAYLAND_DISABLE_WINDOWDECORATION='1', XDG_RUNTIME_DIR=session['runtime'],
                   WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'])
        with engine_log.open('wb') as log:
            command = [str(target.root/'.local/venv/bin/python'), '-B',
                       str(fixture_root/'tests/clients/pointer_enter.py'), str(observation)]
            if args.drag_serial:
                command.append('--drag-serial')
                result['drag_serial'] = dict(fixture='verifier', passed=False)
            fixture = desktop.enter_context(owned_process(command, env=env, stdout=log, stderr=log, stop_timeout=8))

        control = desktop.enter_context(ControlClient(session['runtime']))
        if args.remote_input:
            remote = RemoteInput(session, manifest.parent, control)

            @desktop.callback
            def release_remote():
                if remote.socket:
                    result['remote_terminal'] = remote.close(control)

        def ev(*arguments):
            nonlocal held
            result['commands'].append(list(arguments))
            if arguments == ('mousedown', 1):
                held = True
            if remote:
                remote.input(*arguments)
            else:
                subprocess.run(['xdotool', *map(str, arguments)], check=True, capture_output=True,
                               env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']))
            if arguments == ('mouseup', 1):
                held = False

        @desktop.callback
        def release_button():
            if held:
                ev('mouseup', 1)

        if not remote:
            ev('windowfocus', '--sync', session['host_window'])

        def window():
            if fixture.poll() is not None:
                raise RuntimeError('Qt fixture exited; see wire.log')
            return next((w for w in control.state()['state']['windows']
                         if w['pid'] == fixture.pid and w['visible'] and (w['buffer'] or {}).get('width')), None)

        w = wait(window, 'mapped stock Qt Quick probe')
        result['window'] = w
        assert_mapped(Path('/proc', str(fixture.pid), 'maps').read_text(), paths)
        result['actual_mappings'] = paths
        result['activation'] = activate_window_menu(control, manifest.parent, w['id'], ev)
        output = control.state()['state']['outputs'][0]
        scale = output['scale']
        origin = (w['x'] - w['geometry_offset']['x'], w['y'] - w['geometry_offset']['y'])

        def pixel(point):
            return tuple(round((o + p) * scale) for o, p in zip(origin, point, strict=True))

        def move(point):
            ev('mousemove', *pixel(point))

        def current():
            return read(observation)

        def last(kind, point=None):
            events = current().get('events', [])
            return events and events[-1]['kind'] == kind and (point is None or near(events[-1]['point'], point))

        def count(kind):
            return sum(event['kind'] == kind for event in current()['events'])

        def wire(point):
            return sum(near(tuple(map(float, xy)), point) for xy in WIRE_MOTION.findall(engine_log.read_text()))

        def record(name, passed, **details):
            result['checks'].append(dict(name=name, passed=bool(passed), **details))
            print(name, bool(passed), flush=True)

        plain, button = (220, 130), (70, 40)
        ev('mousemove', round((output['width'] - 40) * scale), round(165 * scale))
        wait(lambda: control.request('metrics')['pointer_window'] != w['id'], 'pointer parked outside the probe')
        move(plain)
        wait(lambda: last('Enter', plain), 'enter on the client content')
        move((225, 135))
        wait(lambda: last('MouseMove', (225, 135)), 'first content move reaches QWindow')
        move(plain)
        wait(lambda: last('MouseMove', plain), 'cache a real move at the old coordinate')
        ev('mousemove', round((output['width'] - 40) * scale), round(165 * scale))
        wait(lambda: last('Leave'), 'pointer leaves the client')
        move(button)
        wait(lambda: last('Enter', button) and current()['hovered'], 'enter directly on the stock button')
        prior = current()
        count_before = wire(plain)
        move(plain)
        wait(lambda: wire(plain) > count_before, 'original Wayland client receives motion to the old coordinate')
        # The old build omits this event. Observe its stable state after the
        # wire reaches the client, then continue exercising the other gestures.
        try:
            wait(lambda: last('MouseMove', plain) and not current()['hovered'], 'first move clears hover', 1)
            delivered = True
        except AssertionError:
            delivered = False
        after = current()
        def button_pixel():
            image = capture(session['display'], session['xauthority'], run / 'after-first-move.png', session['host_window'])
            return image.getpixel(pixel((32, 29)))[:3]
        if delivered:
            wait(lambda: button_pixel() == (73, 121, 230), 'idle button appears in the actual frame')
        record('same old coordinates after re-entry deliver a real Move and clear stock hover',
               delivered, before=prior, after=after, pixel=button_pixel())

        move((243, 139))
        wait(lambda: last('MouseMove', (243, 139)) and not current()['hovered'], 'later distinct motion still works')
        record('ordinary motion at a distinct coordinate remains deliverable', True)
        move(button)
        wait(lambda: current()['hovered'], 'stock control reenters for click')
        clicks = current()['clicks']
        ev('click', 1)
        wait(lambda: current()['clicks'] == clicks + 1, 'stock control receives one click')
        record('ordinary press and release activate exactly once', count('MouseButtonPress') == count('MouseButtonRelease') == 1)

        ev('mousedown', 1)
        wait(lambda: count('MouseButtonPress') == 2, 'real new press before drag')
        move((120, 68))
        wait(lambda: last('MouseMove', (120, 68)), 'real pressed pointer moves out of control')
        move((180, 95))
        wait(lambda: last('MouseMove', (180, 95)), 'real drag reaches QWindow')
        ev('mouseup', 1)
        wait(lambda: count('MouseButtonRelease') == 2, 'actual paired drag release')
        record('drag outside delivers movement and release without activating the button',
               current()['clicks'] == clicks + 1 and control.request('metrics')['pointer_buttons_pressed'] == 0)

        # Start a separate physical double-click after the preceding drag.
        time.sleep(current()['double_click_interval'] / 1000 + 0.05)
        move(button)
        wait(lambda: current()['hovered'], 'stock control ready for two real clicks')
        doubled = count('MouseButtonDblClick')
        ev('click', 1, 'sleep', .08, 'click', 1)
        wait(lambda: count('MouseButtonRelease') == 4, 'both real double-click releases reach QWindow')
        record('normal double-click recognition and release counts are retained',
               count('MouseButtonDblClick') == doubled + 1 and control.request('metrics')['pointer_buttons_pressed'] == 0)
        if args.drag_serial:
            before = len(result['checks'])
            check_drag_serial(engine_log, ev, move, last, control, record)
            cases = result['checks'][before:]
            result['drag_serial']['passed'] = len(cases) == 2 and all(case['passed'] for case in cases)
        result['passed'] = all(item['passed'] for item in result['checks'])
    except BaseException:
        result.update(passed=False, error=traceback.format_exc())
        print(result['error'], flush=True)
    finally:
        try:
            desktop.close()
            if launch:
                result['cleanup'] = launch.returncode == 0 and not Path(session['runtime']).exists()
                result['passed'] = result.get('passed', False) and result['cleanup']
        except Exception:
            result.update(passed=False, cleanup_error=traceback.format_exc())
        try:
            target.check_seal(result)
        except Exception:
            result.update(passed=False, seal_error=traceback.format_exc())
        (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(run, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
