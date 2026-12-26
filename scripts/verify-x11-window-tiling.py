#!/usr/bin/env python3
"""Exercise the real XWayland titlebar, X11 geometry and Shell tile actions."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import traceback

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
RECTANGLE = ('x', 'y', 'width', 'height')
WINDOW_LABELS = {'minimize': 'Minimize', 'maximize': 'Fill', 'unmaximize': 'Restore from Fill',
                 'fullscreen': 'Full Screen', 'unfullscreen': 'Exit Full Screen'}

# Write the standard WM_SIZE_HINTS-typed property through Xlib on this
# test's private XWayland display. The real XWM must consume PropertyNotify.
SET_HINTS = """
import ctypes as c
import json
import sys

class SizeHints(c.Structure):
    _fields_ = [('flags', c.c_long), ('geometry', c.c_int * 4),
                ('minimum', c.c_int * 2), ('maximum', c.c_int * 2),
                ('increments', c.c_int * 2), ('aspect', c.c_int * 4),
                ('base', c.c_int * 2), ('gravity', c.c_int)]

lib = c.CDLL('libX11.so.6')
lib.XOpenDisplay.argtypes = [c.c_char_p]
lib.XOpenDisplay.restype = c.c_void_p
lib.XSetWMNormalHints.argtypes = [c.c_void_p, c.c_ulong, c.POINTER(SizeHints)]
lib.XSetWMNormalHints.restype = None
lib.XSync.argtypes = [c.c_void_p, c.c_int]
lib.XCloseDisplay.argtypes = [c.c_void_p]
display = lib.XOpenDisplay(None)
assert display
window = int(sys.argv[1])
hints = SizeHints()
flags = dict(minimum=4, maximum=5, increments=6, aspect=7, base=8)
for name, values in json.loads(sys.argv[2]).items():
    hints.flags |= 1 << flags[name]
    getattr(hints, name)[:] = values
lib.XSetWMNormalHints(display, window, c.byref(hints))
lib.XSync(display, 0)
lib.XCloseDisplay(display)
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, manifest = ROOT, None
    profile = args.profile
    launcher = [str(ROOT / 'scripts/run-session.sh')]
    if args.installed_bundle:
        store, bundle_name = args.installed_bundle
        releases = Releases(Path(store))
        product, manifest = releases.validate(bundle_name)
        profile = manifest['profile']
        launcher = [sys.executable, '-B', str(ROOT / 'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', bundle_name, '--']
    run = ROOT / '.local/verification' / f'x11-tiling-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources = [Path(__file__), ROOT / 'tests/clients/gtk_probe.py',
               ROOT / 'scripts/x11-modal-state.py',
               *sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs')),
               *sorted((ROOT / 'shell').glob('*.qml')), *sorted((ROOT / 'shell').glob('*.py')),
               *(ROOT / 'scripts' / name for name in ('run-session.py', 'run-session.sh', 'validation_dock.py',
                 'validation_remote.py', 'verify-remote-input-integration.py', 'validation.py', 'control_client.py',
                 'capture.py'))]

    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    source_paths = {str(path.relative_to(ROOT)): product / path.relative_to(ROOT) for path in sources}
    source_paths[str(Path(__file__).relative_to(ROOT))] = Path(__file__)
    result = dict(mode='RFB' if args.remote_input else 'Native XTEST', checks=[], actions=[],
                  source_sha256={name: digest(path) for name, path in source_paths.items()})
    if manifest:
        result['bundle'] = manifest
    process = session = remote = None
    try:
        flags = ['--with-remote'] if args.remote_input else ['--max-output-size', '3200x2400']
        process = subprocess.Popen([*launcher, '--with-x11', '--profile', profile,
                                    *flags, '--output-dir', str(run)], start_new_session=True)

        def started():
            if process.poll() is not None:
                raise RuntimeError(f'Session supervisor exited with {process.returncode}')
            return (run / 'session.json').is_file()

        wait(started, 'isolated XWayland desktop', 40)
        session = json.loads((run / 'session.json').read_text())
        core = Path(f'/proc/{session["compositor_pid"]}/exe')
        result['core_sha256'] = digest(core)
        assert result['core_sha256'] == session['compositor_build']['sha256']
        if manifest:
            shell = Path(f'/proc/{session["shell_pid"]}/cwd').resolve(strict=True)
            assert core.resolve(strict=True) == product/'target'/profile/'luma-compositor' and shell == product
        result['qt_build'] = session['qt_build']
        x11_env = dict(os.environ, DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
        host_env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])

        def send(*values):
            with (run / 'input.jsonl').open('a') as log:
                log.write(json.dumps(dict(time_ns=time.monotonic_ns(), arguments=values)) + '\n')
            if remote:
                remote.input(*values)
            else:
                subprocess.run(['xdotool', *map(str, values)], env=host_env, check=True, timeout=5,
                               capture_output=True)

        def record(name, **observations):
            result['checks'].append(dict(name=name, passed=True, **observations))
            print(name, flush=True)

        def rect(window):
            return [window[key] for key in RECTANGLE]

        with ControlClient(session['runtime']) as control:
            if args.remote_input:
                remote = RemoteInput(session, run, control)
                result['remote_handshake'] = remote.handshake
            else:
                send('windowfocus', '--sync', session['host_window'])
            wait(lambda: (run / 'shell-state.json').is_file(), 'original Shell UI state')

            def state():
                return control.state()['state']

            def window():
                return next((w for w in state()['windows'] if w['pid'] == session['x11_pid']
                             and w['role'] == 'application' and w['backend'] == 'x11' and w['visible']), None)

            original = wait(window, 'original presented GTK X11 window')
            assert original['title'] == 'Luma X11 Probe' and original['x11_id']
            xid = str(original['x11_id'])
            floating = rect(original)

            def query(*arguments):
                return subprocess.check_output([*arguments], env=x11_env, timeout=5, text=True)

            def set_hints(**limits):
                subprocess.run([sys.executable, '-c', SET_HINTS, xid, json.dumps(limits)], env=x11_env,
                               check=True, capture_output=True, timeout=5)
                return query('xprop', '-id', xid, 'WM_NORMAL_HINTS')

            def x_geometry():
                data = query('xwininfo', '-id', xid)
                fields = ('Absolute upper-left X', 'Absolute upper-left Y', 'Width', 'Height')
                return [int(re.search(r'^\s*' + field + r':\s*(-?\d+)', data, re.M)[1]) for field in fields]

            def output():
                return state()['outputs'][0]

            def move(x, y):
                scale = output()['scale']
                send('mousemove', round(x * scale), round(y * scale))

            def diagnostic():
                return json.loads((run / 'shell-state.json').read_text())

            def action(operation, pointer=False, enabled=None):
                def inspect(_):
                    menus = diagnostic()['switcher_ui']['window_menus']
                    menu = next(item for item in menus if item['visible'] and item['native_focused'])
                    controls = menu['state_controls']
                    assert all(item['window'] == str(original['id']) for item in controls)
                    actual = {item['operation'] for item in controls if item['geometry']['enabled']}
                    assert actual.intersection(WINDOW_LABELS) == enabled, (actual, enabled)

                receipt = activate_window_menu(control, run, original['id'], send, operation=operation, pointer=pointer,
                                               inspect_action=inspect if enabled is not None else None)
                result['actions'].append(receipt['window_action'])
                assert receipt['window_action']['action_state'] in ('submitted', 'applied', 'deferred')

            def bar_action(operation, enabled, key):
                # The dedicated menu-bar shortcut also reaches the real panel in fullscreen.
                action('activate')
                send('keydown', 'Super_L', 'key', 'F2', 'keyup', 'Super_L')
                wait(lambda: (panel := diagnostic()['top_panel'])['native_focused'] and panel['desktop_focused'],
                     'the current menu bar receives keyboard focus')
                send('key', 'Right')
                wait(lambda: diagnostic()['top_panel']['window_focused'], 'the Window menu button has focus')
                send('key', 'space')

                def menu():
                    return diagnostic()['top_panel']['menu']

                opened = wait(lambda: current if (current := menu())['visible'] and current['native_focused']
                              and current['page'] == 'window' and current['focused_action'] == 'Activate Window' else None,
                              'the actual Window menu opens on its first action')
                assert opened['window'] == str(original['id'])
                actual = {row['name'] for row in opened['actions'] if row['enabled']}
                assert actual.intersection(WINDOW_LABELS.values()) == {WINDOW_LABELS[op] for op in enabled}, actual
                label = WINDOW_LABELS[operation]
                for _ in opened['actions']:
                    current = menu()
                    assert current['opening'] == opened['opening']
                    if current['focused_action'] == label:
                        break
                    send('key', 'Tab')
                    wait(lambda: menu()['focused_action'] != current['focused_action'], 'the Window menu advances')
                else:
                    raise AssertionError(f'Window menu cannot reach {label}')
                previous = diagnostic()['window_actions']['last']
                send('keydown', key)
                try:
                    wait(lambda: diagnostic()['window_actions']['pending'] == 1
                         and menu()['opening'] == opened['opening'], f'{key} captures the original Window action')
                finally:
                    send('keyup', key)

                def applied():
                    reply = diagnostic()['window_actions']['last']
                    return (reply if not menu()['visible'] and reply != previous and reply['event'] == 'reply'
                            and reply['window'] == str(original['id']) and reply['operation'] == operation
                            and reply['status'] == 'accepted' and reply['consumed'] else None)

                result['actions'].append(wait(applied, f'the Window menu applies {label} to the original X11 window'))

            def layout(tile, expected=None, full=False, axes=(False, False)):
                def committed():
                    w = window()
                    return (w and w['id'] == original['id'] and w['x11_id'] == original['x11_id']
                            and not w['layout_pending'] and w['tile'] == tile and w['fullscreen'] == full
                            and (w['maximized_horizontal'], w['maximized_vertical']) == axes
                            and (expected is None or rect(w) == expected)
                            and [w['buffer']['width'], w['buffer']['height']] == rect(w)[2:]
                            and x_geometry() == rect(w) and w)
                return wait(committed, f'committed compositor, buffer and X11 geometry {tile} {expected}')

            def begin():
                w = window()
                x, y = w['x'] + 150, w['y'] + 24
                move(x - 14, y)
                move(x, y)
                wait(lambda: control.request('metrics')['pointer_window'] == original['id'], 'pointer on original GTK header')
                send('mousedown', 1)
                # GTK first sees the ordinary press before requesting the
                # root window manager to take over the real move.
                for delta in (12, 26, 45):
                    send('sleep', .08)
                    move(x - delta, y + 8)
                return x, y

            def preview(name, position, expected, refusal=None):
                if position is not None:
                    move(*position)
                p = wait(lambda: (p if (p := state()['tile_preview']) and p['tile'] == name
                                  and p['refusal'] == refusal else None),
                         f'visible X11 tile preview {name}')
                assert p['window'] == original['id'] and rect(p) == expected and p['refusal'] == refusal, p
                scale = output()['scale']
                center = (round((p['x'] + p['width'] / 2) * scale), round((p['y'] + p['height'] / 2) * scale))

                def pixels():
                    rgb = capture(session['display'], session['xauthority'], run / f'{name}-{refusal}.png',
                                  session['host_window']).getpixel(center)
                    return rgb if (rgb[0] - rgb[2] if refusal else rgb[2] - rgb[0]) > 40 else None
                return wait(pixels, 'colored tile overlay in the actual output')

            def clear():
                wait(lambda: state()['tile_preview'] is None and not control.request('metrics')['pointer_grabbed'],
                     'X11 move and preview cleared')

            work = output()['work_area']
            x, y, width, height = rect(work)
            half_w, half_h = width // 2, height // 2
            right, bottom = output()['width'] - 3, output()['height'] - 3
            targets = [
                ('left', (3, 220), [x, y, half_w, height]),
                ('right', (right, 220), [x + half_w, y, width - half_w, height]),
                ('top_left', (3, 3), [x, y, half_w, half_h]),
                ('top_right', (right, 3), [x + half_w, y, width - half_w, half_h]),
                ('bottom_left', (3, bottom), [x, y + half_h, half_w, height - half_h]),
                ('bottom_right', (right, bottom), [x + half_w, y + half_h, width - half_w, height - half_h]),
            ]
            action('activate')
            for name, position, expected in targets:
                begin()
                rgb = preview(name, position, expected)
                send('mouseup', 1)
                clear()
                placed = layout(name, expected)
                assert '_NET_WM_STATE_MAXIMIZED' not in query('xprop', '-id', xid, '_NET_WM_STATE')
                action('untile', pointer=name == 'left')
                restored = layout(None, floating)
                record(f'{name} uses a GTK drag, correct X11 geometry, sized buffer and menu restore',
                       rgb=rgb, target=rect(placed), restored=rect(restored))

            action('tile_right', pointer=True)
            layout('right', targets[1][2])
            action('fullscreen')
            layout(None, [0, 0, output()['width'], output()['height']], full=True)
            action('unfullscreen')
            layout('right', targets[1][2])
            record('direct Dock tiling survives entering and leaving X11 fullscreen')

            tx, ty = begin()
            destination = (750, 240)
            move(*destination)
            expected = [round(destination[0] - (tx - targets[1][2][0]) / targets[1][2][2] * (floating[2] - 1)),
                        destination[1] - (ty - targets[1][2][1]), *floating[2:]]
            detached = layout(None, expected)
            send('key', 'Escape')
            layout('right', targets[1][2])
            send('mouseup', 1)
            clear()
            record('X11 title drag restores the grabbed point and Escape restores the original tile', detached=rect(detached))

            begin()
            preview(*targets[0])
            send('mouseup', 1)
            clear()
            layout('left', targets[0][2])
            action('untile')
            layout(None, floating)
            record('one X11 drag can detach and choose a different tile while keeping the saved floating rectangle')

            action('tile_right')
            layout('right', targets[1][2])
            state_request = [sys.executable, str(product / 'scripts/x11-modal-state.py'), xid]
            query(*state_request, 'add', '--state', 'horizontal')
            horizontal = [x, floating[1], width, floating[3]]
            layout(None, horizontal, axes=(True, False))
            property_value = query('xprop', '-id', xid, '_NET_WM_STATE')
            assert 'MAXIMIZED_HORZ' in property_value and 'MAXIMIZED_VERT' not in property_value
            action('unmaximize', enabled={'minimize', 'maximize', 'unmaximize', 'fullscreen'})
            layout(None, floating)
            record('an independent EWMH maximize request leaves the tile and Dock restores the original float',
                   horizontal=horizontal, state_property=property_value)

            single_axis_actions = {'minimize', 'maximize', 'unmaximize', 'fullscreen'}
            single_axis_rects = (
                ('horizontal', (True, False), horizontal),
                ('vertical', (False, True), [floating[0], y, floating[2], height]),
            )
            for axis, axes, expected in single_axis_rects:
                query(*state_request, 'add', '--state', axis)
                layout(None, expected, axes=axes)
                action('maximize', enabled=single_axis_actions)
                layout(None, rect(work), axes=(True, True))
                action('unmaximize', enabled={'minimize', 'unmaximize', 'fullscreen'})
                layout(None, floating)

                query(*state_request, 'add', '--state', axis)
                layout(None, expected, axes=axes)
                key = 'Return' if axis == 'horizontal' else 'KP_Enter'
                bar_action('fullscreen', single_axis_actions, key)
                layout(None, [0, 0, output()['width'], output()['height']], full=True, axes=axes)
                bar_action('unfullscreen', {'minimize', 'unfullscreen'}, key)
                layout(None, expected, axes=axes)
                bar_action('unmaximize', single_axis_actions, key)
                restored = layout(None, floating)
                record(f'{axis} X11 maximization supports Dock Fill and Window menu fullscreen and restore',
                       single_axis=expected, restored=rect(restored), window=restored['id'], xid=xid, key=key)

            for reason, limits, message in (
                ('minimum_size', dict(minimum=(700, 180)), 'Window is too large for this tile'),
                ('maximum_size', dict(maximum=(620, 800)), 'Window cannot grow to fill this tile'),
                ('size_increment', dict(minimum=(21, 32), increments=(10, 20)),
                 'This tile does not match the window’s resize increments'),
                ('aspect_ratio', dict(minimum=(20, 32), aspect=(1, 1, 1, 1)),
                 'This tile does not match the window’s aspect ratio'),
                ('aspect_ratio', dict(aspect=(1, 2, 2, 3)),
                 'This tile does not match the window’s aspect ratio'),
            ):
                hints = set_hints(**limits)
                wait(lambda: window()['tile_left_refusal'] == reason, f'XWM consumed {reason} from WM_NORMAL_HINTS')
                begin()
                rgb = preview(*targets[0], refusal=reason)
                panel = run / 'shell-state.json'
                wait(lambda: json.loads(panel.read_text())['top_panel']['name'] == message, 'size explanation in the live Shell')
                send('mouseup', 1)
                clear()
                layout(None, floating)
                record(f'{reason} refuses the actual X11 drop and restores X server geometry',
                       rgb=rgb, hints=hints, explanation=message)
            # Keep the 620x620 grid inside the actual, non-square work area.
            # The client uses its own decorations, so the tile is its X11 size.
            assert half_w > 620 and height > 620 and half_w != height
            base = (half_w - 620, height - 620)
            compatible = dict(base=base, increments=(10, 20), aspect=(1, 1, 1, 1))
            valid_hints = set_hints(**compatible)
            wait(lambda: window()['tile_left_refusal'] is None, 'explicit base makes the tile eligible')
            begin()
            initial_rgb = preview(*targets[0])
            rejected_hints = set_hints(base=(base[0] + 1, base[1]), increments=(10, 20))
            refused_rgb = preview('left', None, targets[0][2], refusal='size_increment')
            set_hints(**compatible)
            corrected_rgb = preview('left', None, targets[0][2])
            send('mouseup', 1)
            clear()
            placed = layout('left', targets[0][2])
            record('a stationary preview responds to X11 hints and places a legal base-adjusted tile',
                   rgb_before=initial_rgb, rgb_refused=refused_rgb, rgb_after=corrected_rgb,
                   valid_hints=valid_hints, rejected_hints=rejected_hints, geometry=rect(placed))

            changed_hints = set_hints(aspect=(2, 1, 2, 1))
            layout(None, floating)
            record('changed hints restore the exact floating rectangle when an applied X11 tile becomes invalid',
                   hints=changed_hints, restored=floating)

            malformed = set_hints(increments=(0, -4), aspect=(1, 0, 0, 1))
            action('tile_right')
            layout('right', targets[1][2])
            action('untile')
            layout(None, floating)
            record('nonpositive resize steps and undefined aspect constraints preserve a usable X11 window',
                   hints=malformed)
            set_hints()
            wait(lambda: not window()['tile_right_refusal'], 'X11 limits cleared')
            action('tile_right')
            layout('right', targets[1][2])
            width, height, scale = 1000, 752, 1.5
            change = (remote.configure_output(width, height, scale) if remote
                      else control.request('configure_output', width=width, height=height, scale=scale))
            wait(lambda: output()['configuration_id'] == change['configuration_id'], 'applied X11 output change')
            work = output()['work_area']
            split = work['width'] // 2
            scaled_right = [work['x'] + split, work['y'], work['width'] - split, work['height']]
            scaled_left = [work['x'], work['y'], split, work['height']]
            layout('right', scaled_right)
            if remote:
                log = run / 'remote-exporter-1.log'
                physical = f'{round(width * scale)}, {round(height * scale)},'
                wait(lambda: re.search(r'rfbNewFramebuffer\([^,]+, [^,]+, ' + physical, log.read_text()),
                     'actual RFB exporter resize completed')
            # Keep a 480x480 grid in X11 client pixels at 1.5x. A width
            # measured in output pixels instead must fail the same grid.
            assert scaled_left[2] == scaled_right[2] == 500 and work['height'] > 480
            base = (20, work['height'] - 480)
            rejected = set_hints(base=(base[0] + 1, base[1]), increments=(20, 16))
            wait(lambda: window()['tile_right_refusal'] == 'size_increment', 'changed scaled X11 grid was read')
            layout(None, floating)
            accepted = set_hints(base=base, increments=(20, 16), aspect=(1, 1, 1, 1))
            wait(lambda: window()['tile_right_refusal'] is None, 'half tile is aligned in X11 client pixels')
            action('tile_right')
            layout('right', scaled_right)
            begin()
            preview('left', (3, 220), scaled_left)
            send('mouseup', 1)
            clear()
            layout('left', scaled_left)
            record('a changed 1.5x output reflows the tile and checks the grid in X11 client pixels',
                   work=rect(work), right=scaled_right, left=scaled_left, rejected_hints=rejected,
                   accepted_hints=accepted)
            if remote:
                begin()
                move(750, 240)
                layout(None)
                result['terminal'] = remote.close(control)
                clear()
                layout('left', scaled_left)
                record('RFB disconnect during X11 drag cancels detach and restores the X11 slot')
                remote = RemoteInput(session, run, control)

            set_hints()
            action('untile')
            layout(None, floating)
            width, height, scale = 800, 480, 1
            change = (remote.configure_output(width, height, scale) if remote
                      else control.request('configure_output', width=width, height=height, scale=scale))
            wait(lambda: output()['configuration_id'] == change['configuration_id'], 'narrow X11 output')
            work = output()['work_area']
            wx, wy, ww, wh = rect(work)
            fitted_size = [min(floating[2], ww), min(floating[3], wh)]
            action('tile_right')
            tiled = layout('right', [wx + ww//2, wy, ww - ww//2, wh])
            tx, ty = begin()
            anchor = round((tx - tiled['x']) / tiled['width'] * (fitted_size[0] - 1))
            destination = (wx + (ww - fitted_size[0])//2 + anchor, ty)
            move(*destination)
            # The exporter can deliver the last motion after the detached buffer commits.
            detached = layout(None, [destination[0] - anchor, wy, *fitted_size])
            result['narrow_detach'] = rect(detached)
            send('mouseup', 1)
            clear()
            change = (remote.configure_output(1280, 800, 1) if remote
                      else control.request('configure_output', width=1280, height=800, scale=1))
            wait(lambda: output()['configuration_id'] == change['configuration_id'], 'expanded X11 output')
            expanded = layout(None, [detached['x'], detached['y'], *floating[2:]])
            record('a fitted X11 title drag preserves the grabbed point and the original floating size',
                   fitted=rect(detached), expanded=rect(expanded))
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
        if session:
            try:
                with ControlClient(session['runtime']) as control:
                    result['failure_state'] = control.state()['state']
            except Exception as secondary:
                result['failure_state_error'] = str(secondary)
    finally:
        if remote and remote.socket:
            try:
                with ControlClient(session['runtime']) as control:
                    result['terminal'] = remote.close(control)
            except Exception as failure:
                result.update(passed=False, terminal_error=str(failure))
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            result['supervisor_exit'] = process.wait(timeout=20)
        if session:
            pids = [v for k, v in session.items() if k.endswith('_pid') and isinstance(v, int)]
            pids.extend(session.get('remote_pids', []))
            result['cleanup'] = result['supervisor_exit'] == 0 and not Path(session['runtime']).exists() and all(
                not Path(f'/proc/{pid}').exists() for pid in pids)
            for display in (session['display'], session['xwayland_display']):
                number = display[1:].split('.')[0]
                result['cleanup'] &= not Path(f'/tmp/.X11-unix/X{number}').exists()
                result['cleanup'] &= not Path(f'/tmp/.X{number}-lock').exists()
        result['sources_unchanged'] = all(digest(source_paths[p]) == sha for p, sha in result['source_sha256'].items())
        if manifest:
            try:
                result['sealed_after_run'] = releases.validate(bundle_name) == (product, manifest)
            except (OSError, ValueError) as error:
                result.update(sealed_after_run=False, seal_error=str(error))
            result['passed'] = result.get('passed', False) and result['sealed_after_run']
        result['passed'] = result.get('passed', False) and result.get('cleanup', False) and result['sources_unchanged']
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(run, flush=True)
    if not result['passed']:
        raise SystemExit(result.get('error', 'X11 tiling verification or cleanup failed'))


if __name__ == '__main__':
    main()
