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
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
RECTANGLE = ('x', 'y', 'width', 'height')

# Write the standard WM_SIZE_HINTS-typed property through Xlib on this
# test's private XWayland display. The real XWM must consume PropertyNotify.
SET_HINTS = """
import ctypes as c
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
window, minimum, maximum = map(int, sys.argv[1:])
hints = SizeHints()
if minimum:
    hints.flags |= 1 << 4
    hints.minimum[:] = (minimum, 180)
if maximum:
    hints.flags |= 1 << 5
    hints.maximum[:] = (maximum, 800)
lib.XSetWMNormalHints(display, window, c.byref(hints))
lib.XSync(display, 0)
lib.XCloseDisplay(display)
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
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

    result = dict(mode='RFB' if args.remote_input else 'Native XTEST', checks=[], actions=[],
                  source_sha256={str(path.relative_to(ROOT)): digest(path) for path in sources})
    process = session = remote = None
    try:
        flags = ['--with-remote'] if args.remote_input else ['--max-output-size', '3200x2400']
        process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-x11',
                                    *flags, '--output-dir', str(run)], start_new_session=True)

        def started():
            if process.poll() is not None:
                raise RuntimeError(f'Session supervisor exited with {process.returncode}')
            return (run / 'session.json').is_file()

        wait(started, 'isolated XWayland desktop', 40)
        session = json.loads((run / 'session.json').read_text())
        result['core_sha256'] = digest(Path(f'/proc/{session["compositor_pid"]}/exe'))
        assert result['core_sha256'] == session['compositor_build']['sha256']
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

            def x_geometry():
                data = query('xwininfo', '-id', xid)
                fields = ('Absolute upper-left X', 'Absolute upper-left Y', 'Width', 'Height')
                return [int(re.search(r'^\s*' + field + r':\s*(-?\d+)', data, re.M)[1]) for field in fields]

            def output():
                return state()['outputs'][0]

            def move(x, y):
                scale = output()['scale']
                send('mousemove', round(x * scale), round(y * scale))

            def action(operation, pointer=False):
                receipt = activate_window_menu(control, run, original['id'], send, operation=operation, pointer=pointer)
                result['actions'].append(receipt['window_action'])
                assert receipt['window_action']['action_state'] in ('submitted', 'applied', 'deferred')

            def layout(tile, expected=None, full=False, axes=(False, False)):
                def committed():
                    w = window()
                    return (w and w['id'] == original['id'] and w['x11_id'] == original['x11_id']
                            and not w['layout_pending'] and w['tile'] == tile and w['fullscreen'] == full
                            and (w['maximized_horizontal'], w['maximized_vertical']) == axes
                            and (expected is None or rect(w) == expected)
                            and [w['buffer']['width'], w['buffer']['height']] == rect(w)[2:] and w)
                presented = wait(committed, f'committed X11 geometry {tile} {expected}')
                assert x_geometry() == rect(presented), (x_geometry(), presented)
                return presented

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
                move(*position)
                p = wait(lambda: (p if (p := state()['tile_preview']) and p['tile'] == name else None),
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
            state_request = [sys.executable, str(ROOT / 'scripts/x11-modal-state.py'), xid]
            query(*state_request, 'add', '--state', 'horizontal')
            horizontal = [x, floating[1], width, floating[3]]
            layout(None, horizontal, axes=(True, False))
            property_value = query('xprop', '-id', xid, '_NET_WM_STATE')
            assert 'MAXIMIZED_HORZ' in property_value and 'MAXIMIZED_VERT' not in property_value
            query(*state_request, 'remove', '--state', 'horizontal')
            layout(None, floating)
            record('an independent EWMH maximize request leaves the tile and can restore the original float',
                   horizontal=horizontal, state_property=property_value)

            for reason, limits, message in (
                ('minimum_size', (700, 0), 'Window is too large for this tile'),
                ('maximum_size', (0, 620), 'Window cannot grow to fill this tile'),
            ):
                subprocess.run([sys.executable, '-c', SET_HINTS, xid, *map(str, limits)], env=x11_env,
                               check=True, capture_output=True, timeout=5)
                hints = query('xprop', '-id', xid, 'WM_NORMAL_HINTS')
                wait(lambda: window()['tile_left_refusal'] == reason, 'XWM consumed real WM_NORMAL_HINTS')
                begin()
                rgb = preview(*targets[0], refusal=reason)
                panel = run / 'shell-state.json'
                wait(lambda: json.loads(panel.read_text())['top_panel']['name'] == message, 'size explanation in the live Shell')
                send('mouseup', 1)
                clear()
                layout(None, floating)
                record(f'{reason} refuses the actual X11 drop and restores X server geometry',
                       rgb=rgb, hints=hints, explanation=message)
            subprocess.run([sys.executable, '-c', SET_HINTS, xid, '0', '0'], env=x11_env,
                           check=True, capture_output=True, timeout=5)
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
            begin()
            preview('left', (3, 220), scaled_left)
            send('mouseup', 1)
            clear()
            layout('left', scaled_left)
            record('a changed 1.5x output reflows the X11 tile and accepts another real drag',
                   work=rect(work), right=scaled_right, left=scaled_left)
            if remote:
                begin()
                move(750, 240)
                layout(None)
                result['terminal'] = remote.close(control)
                clear()
                layout('left', scaled_left)
                record('RFB disconnect during X11 drag cancels detach and restores the X11 slot')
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
        result['sources_unchanged'] = all(digest(ROOT / p) == sha for p, sha in result['source_sha256'].items())
        result['passed'] = result.get('passed', False) and result.get('cleanup', False) and result['sources_unchanged']
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(run, flush=True)
    if not result['passed']:
        raise SystemExit(result.get('error', 'X11 tiling verification or cleanup failed'))


if __name__ == '__main__':
    main()
