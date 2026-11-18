#!/usr/bin/env python3
"""Exercise an actual Wayland re-entry and a move to the previous coordinates."""
import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
import traceback

from capture import capture
from control_client import ControlClient
from qt_runtime import digest, runtime_libraries
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
WIRE_MOTION = re.compile(r'wl_pointer@\d+\.motion\(\d+, ([\d.]+), ([\d.]+)\)')


def near(actual, expected):
    return actual is not None and all(abs(a - b) < 0.015 for a, b in zip(actual, expected, strict=True))


def read(path):
    return json.loads(path.read_text()) if path.is_file() else {}


def assert_mapped(pid, expected):
    mappings = set()
    for line in Path('/proc', str(pid), 'maps').read_text().splitlines():
        parts = line.split(None, 5)
        if len(parts) == 6 and parts[5].startswith('/'):
            mappings.add(parts[5])
    for name, path in expected.items():
        matching = {p for p in mappings if Path(p).name.startswith(name)}
        assert matching == {path}, (name, matching)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--session', type=Path, help='Use a live private Luma session instead of starting one')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    run = (args.output or ROOT / '.local/verification' /
           f"pointer-enter-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}").resolve()
    run.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__).resolve(), ROOT / 'tests/clients/pointer_enter.py',
               ROOT / 'tests/clients/pointer_enter.qml', ROOT / 'tests/clients/qt_bootstrap.py',
               ROOT / 'scripts/validation_dock.py']
    result = dict(scope='stock Qt Quick, actual native Wayland and QWindow events', checks=[], commands=[],
                  source_sha256={str(p.relative_to(ROOT)): digest(p) for p in sources})
    launch = session = fixture = remote = control = None
    held = False
    try:
        if args.session:
            manifest = args.session.resolve()
        else:
            desktop = run / 'desktop'
            manifest = desktop / 'session.json'
            flags = ['--with-remote'] if args.remote_input else []
            launch = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-demo', *flags,
                                       '--output-dir', str(desktop)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

        def session_ready():
            if launch and launch.poll() is not None:
                raise RuntimeError(launch.communicate()[0].decode())
            return read(manifest)

        session = wait(session_ready, 'actual private desktop', 40)
        ticks = Path(f"/proc/{session['session_pid']}/stat").read_text().rsplit(')', 1)[1].split()[19]
        assert ticks == session['session_start_ticks']
        assert bool(session['remote']) == args.remote_input
        qt = session['qt_build']
        paths = {stem: qt[key] for stem, key in (('libQt6Gui.so', 'gui_library'),
                 ('libQt6WaylandClient.so', 'receipt_library'), ('libxdg-shell.so', 'xdg_shell_plugin'))}
        for path, key in zip(paths.values(), ('gui_library_sha256', 'library_sha256', 'xdg_shell_plugin_sha256'), strict=True):
            assert digest(path) == qt[key]
        result['qt_build'] = qt
        result['core'] = session['compositor_build']
        result['running_core_sha256'] = digest(Path(f"/proc/{session['compositor_pid']}/exe"))
        assert result['running_core_sha256'] == result['core']['sha256']

        engine_log = run / 'wire.log'
        observation = run / 'events.json'
        env = dict(os.environ, WAYLAND_DEBUG='client', QT_QPA_PLATFORM='wayland',
                   QT_WAYLAND_DISABLE_WINDOWDECORATION='1', XDG_RUNTIME_DIR=session['runtime'],
                   WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
                   LD_LIBRARY_PATH=os.pathsep.join((str(Path(qt['receipt_library']).parent), str(runtime_libraries()))),
                   LUMA_QT_GUI_LIBRARY=qt['gui_library'], LUMA_QT_GUI_LIBRARY_SHA256=qt['gui_library_sha256'],
                   LUMA_QT_XDG_SHELL_PLUGIN=qt['xdg_shell_plugin'],
                   LUMA_QT_XDG_SHELL_PLUGIN_SHA256=qt['xdg_shell_plugin_sha256'])
        for key in ('WAYLAND_SOCKET', 'DISPLAY', 'LUMA_SHELL_INPUT_RECEIPTS', 'LUMA_CONTROL_TOKEN'):
            env.pop(key, None)
        with engine_log.open('wb') as log:
            fixture = subprocess.Popen([str(ROOT / '.local/venv/bin/python'), str(sources[1]), str(observation)],
                                       env=env, stdout=log, stderr=log)

        control = ControlClient(session['runtime'])
        if args.remote_input:
            remote = RemoteInput(session, manifest.parent, control)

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

        if not remote:
            ev('windowfocus', '--sync', session['host_window'])

        def window():
            if fixture.poll() is not None:
                raise RuntimeError('Qt fixture exited; see wire.log')
            return next((w for w in control.state()['state']['windows']
                         if w['pid'] == fixture.pid and w['visible'] and (w['buffer'] or {}).get('width')), None)

        w = wait(window, 'mapped stock Qt Quick probe')
        result['window'] = w
        assert_mapped(fixture.pid, paths)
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
        result['passed'] = all(item['passed'] for item in result['checks'])
    except BaseException:
        result.update(passed=False, error=traceback.format_exc())
        print(result['error'], flush=True)
    finally:
        try:
            if held:
                ev('mouseup', 1)
        finally:
            try:
                if fixture:
                    if fixture.poll() is None:
                        fixture.terminate()
                    fixture.wait(timeout=8)
                if remote and remote.socket:
                    result['remote_terminal'] = remote.close(control)
            except Exception:
                result.update(passed=False, input_cleanup_error=traceback.format_exc())
            finally:
                if control:
                    control.close()
                if launch:
                    if launch.poll() is None:
                        os.kill(session['session_pid'] if session else launch.pid, signal.SIGTERM)
                    (run / 'launcher.log').write_bytes(launch.communicate(timeout=20)[0])
                    result['cleanup'] = bool(session and launch.returncode == 0 and not Path(session['runtime']).exists())
                    result['passed'] = result.get('passed', False) and result['cleanup']
        (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(run, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
