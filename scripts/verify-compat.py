#!/usr/bin/env python3
"""Real XTest -> compositor -> GTK/Chromium/X11 input and clipboard checks."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--native-only', action='store_true')
parser.add_argument('--with-ime', action='store_true')
args = parser.parse_args()
run = ROOT / '.local/verification' / f"compat-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
flags = ['--with-demo', '--with-gtk', '--with-chromium']
if args.with_ime:
    flags += ['--with-ime']
if not args.native_only:
    flags += ['--with-x11']
process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), *flags, '--output-dir', str(run)],
                           cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
result = {'scope': 'One isolated software output; GTK 3, Qt Quick and sandboxed Chromium', 'checks': []}
session = None

def record(name, **details):
    result['checks'].append(dict(name=name, passed=True, **details))
    print(name, flush=True)

try:
    wait(lambda: (run / 'session.json').exists(), 'session startup', 40)
    session = json.loads((run / 'session.json').read_text())
    result['compositor_build'] = session['compositor_build']
    env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])

    def ev(*values):
        subprocess.run(['xdotool', *map(str, values)], env=env, check=True, capture_output=True)

    def client_state(kind):
        path = run / f'{kind}-state.json'
        return json.loads(path.read_text()) if path.exists() else {}

    with ControlClient(session['runtime']) as control:
        def windows():
            return control.state()['state']['windows']

        def window(title):
            return next((w for w in windows() if w['title'] == title and w['buffer'] and w['width'] > 0), None)

        def activate(w):
            action = activate_window(control, run, w['id'], ev)
            result.setdefault('dock_input', []).append(action)

        def copy_selection():
            generation = control.request('metrics')['clipboard_generation']
            ev('key', 'ctrl+a', 'ctrl+c')
            wait(lambda: control.request('metrics')['clipboard_generation'] > generation, 'client owns clipboard')

        def click_widget(kind, title, name):
            w = window(title)
            geometry = json.loads((run / f'{kind}-geometry.json').read_text())[name]
            offset = w['geometry_offset']
            ev('mousemove', w['x'] - offset['x'] + geometry[0] + geometry[2] // 2,
               w['y'] - offset['y'] + geometry[1] + geometry[3] // 2, 'click', 1)

        qt = wait(lambda: window('Luma Notes'), 'Qt application')
        gtk = wait(lambda: window('Luma GTK Probe'), 'GTK application')
        chrome = wait(lambda: window('Luma Chromium Probe'), 'Chromium application')
        wait(lambda: any(w['role'] == 'shell' for w in windows()), 'Shell')
        ev('search', '--name', '^Luma Desktop$', 'windowfocus', '--sync')
        activate(gtk)
        click_widget('gtk', 'Luma GTK Probe', 'entry')
        text = 'GTK-to-Chromium'
        ev('type', '--clearmodifiers', '--delay', 20, text)
        wait(lambda: client_state('gtk').get('text') == text, 'GTK real input')
        capture(session['display'], session['xauthority'], run / 'gtk.png')
        copy_selection()
        activate(chrome)
        ev('mousemove', chrome['x'] + 120, chrome['y'] + 150, 'click', 1, 'key', 'ctrl+v')
        chrome = wait(lambda: window('Luma Chromium | ' + text), 'GTK to Chromium clipboard')
        capture(session['display'], session['xauthority'], run / 'chromium.png')
        record('native GTK input and GTK -> Chromium clipboard', text=text, browser_sandbox_disabled=False)

        ev('key', 'ctrl+a')
        text = 'Chromium-to-Qt'
        ev('type', '--clearmodifiers', '--delay', 20, text)
        wait(lambda: window('Luma Chromium | ' + text), 'Chromium real input')
        copy_selection()
        activate(qt)
        ev('mousemove', qt['x'] + 100, qt['y'] + 180, 'click', 1, 'key', 'ctrl+a', 'ctrl+v')
        wait(lambda: (run / 'input.txt').exists() and (run / 'input.txt').read_text() == text, 'Chromium to Qt clipboard')
        record('Chromium input and Chromium -> Qt clipboard', text=text)

        activate(gtk)
        click_widget('gtk', 'Luma GTK Probe', 'dialog_button')
        dialog = wait(lambda: window('Luma GTK Probe Dialog'), 'GTK transient')
        assert dialog['parent'] == gtk['id'] and dialog['active']
        ev('type', '--clearmodifiers', 'dialog-focus')
        wait(lambda: client_state('gtk').get('dialog_text') == 'dialog-focus', 'GTK transient input')
        capture(session['display'], session['xauthority'], run / 'dialog.png')
        ev('key', 'Escape')
        wait(lambda: not client_state('gtk').get('dialog_open', True) and window('Luma GTK Probe')['active'], 'restore parent focus')
        record('GTK transient focus, input and restoration', parent_id=gtk['id'], dialog_id=dialog['id'])

        click_widget('gtk', 'Luma GTK Probe', 'combo')
        wait(lambda: window('Luma GTK Probe')['popup_count'] > 0, 'native popup mapped')
        capture(session['display'], session['xauthority'], run / 'popup.png')
        ev('key', 'Down', 'Return')
        wait(lambda: client_state('gtk').get('selection') == 'Second' and window('Luma GTK Probe')['popup_count'] == 0, 'popup selection and destruction')
        # First pointer movement after destruction must use the NEW position.
        click_widget('gtk', 'Luma GTK Probe', 'entry')
        ev('key', 'ctrl+a')
        ev('type', '--clearmodifiers', 'after-popup')
        wait(lambda: client_state('gtk').get('text') == 'after-popup', 'first click after popup closes')
        # External activation must dismiss a current popup and change actual focus.
        click_widget('gtk', 'Luma GTK Probe', 'combo')
        wait(lambda: window('Luma GTK Probe')['popup_count'] > 0, 'second native popup')
        activate(qt)
        wait(lambda: window('Luma GTK Probe')['popup_count'] == 0, 'dismiss popup on app activation')
        record('GTK popup grabs, keyboard selection, first subsequent click and external activation')

        if not args.native_only:
            x11 = wait(lambda: window('Luma X11 Probe'), 'X11 surface association')
            assert x11['backend'] == 'x11' and x11['role'] == 'application'
            activate(x11)
            click_widget('x11', 'Luma X11 Probe', 'entry')
            ev('type', '--clearmodifiers', 'X11-to-Wayland')
            wait(lambda: client_state('x11').get('text') == 'X11-to-Wayland', 'X11 keyboard focus and real input')
            capture(session['display'], session['xauthority'], run / 'x11.png')
            copy_selection()
            activate(gtk)
            click_widget('gtk', 'Luma GTK Probe', 'entry')
            ev('key', 'ctrl+a', 'ctrl+v')
            wait(lambda: client_state('gtk').get('text') == 'X11-to-Wayland', 'X11 to Wayland clipboard')
            ev('key', 'ctrl+a')
            ev('type', '--clearmodifiers', 'Wayland-to-X11')
            copy_selection()
            activate(x11)
            click_widget('x11', 'Luma X11 Probe', 'entry')
            ev('key', 'ctrl+a', 'ctrl+v')
            wait(lambda: client_state('x11').get('text') == 'Wayland-to-X11', 'Wayland to X11 clipboard')
            record('X11 surface, real input and bidirectional Wayland clipboard', buffer=x11['buffer'])
            start = window('Luma X11 Probe')
            sx, sy = start['x'] + 150, start['y'] + 24
            ev('mousemove', sx, sy, 'mousedown', 1, 'sleep', .15,
               'mousemove', sx + 10, sy + 10, 'sleep', .15,
               'mousemove', sx + 100, sy + 50, 'sleep', .2, 'mouseup', 1)
            moved = wait(lambda: (w if (w := window('Luma X11 Probe')) and
                         (w['x'], w['y']) == (start['x'] + 100, start['y'] + 50) else None), 'X11 interactive move')
            sx, sy = moved['x'] + moved['width'] - 2, moved['y'] + moved['height'] - 2
            ev('mousemove', sx, sy, 'mousedown', 1, 'sleep', .15,
               'mousemove', sx + 80, sy + 40, 'sleep', .2, 'mouseup', 1)
            resized = wait(lambda: (w if (w := window('Luma X11 Probe')) and
                           (w['width'], w['height']) == (start['width'] + 80, start['height'] + 40) else None), 'X11 interactive resize')
            capture(session['display'], session['xauthority'], run / 'x11-resized.png')
            record('X11 interactive move and resize', before=[start[k] for k in ['x','y','width','height']],
                   after=[resized[k] for k in ['x','y','width','height']])
            click_widget('x11', 'Luma X11 Probe', 'dialog_button')
            # Mapping precedes asynchronous client-owner proof. Require the
            # actual trusted relationship and focus, rather than assuming the
            # first buffered snapshot is already the completed transaction.
            dialog = wait(lambda: (w if (w := window('Luma X11 Probe Dialog'))
                          and w['parent'] == x11['id'] and w['active'] else None),
                          'X11 transient ownership and actual focus')
            assert dialog['parent'] == x11['id'] and dialog['active']
            ev('type', '--clearmodifiers', 'x11-dialog')
            wait(lambda: client_state('x11').get('dialog_text') == 'x11-dialog', 'X11 transient input')
            ev('key', 'Escape')
            wait(lambda: not client_state('x11').get('dialog_open', True) and window('Luma X11 Probe')['active'], 'X11 parent focus restoration')
            record('X11 transient focus, input and restoration')
            bad_env = dict(env, DISPLAY=session['xwayland_display'], XAUTHORITY='/dev/null')
            denied = subprocess.run(['xdpyinfo'], env=bad_env, capture_output=True, timeout=5)
            assert denied.returncode != 0, 'X11 accepted a connection without the private cookie'
            record('X11 rejects connections without the session cookie')
        result['windows'] = windows()
        result['versions'] = {'gtk': '3.24.38', 'qt': '6.11.3',
                              'chromium': subprocess.check_output(['chromium', '--version'], text=True).strip(),
                              'xwayland': '24.1.14 (software build)' if not args.native_only else None}
        result['passed'] = True
except Exception as error:
    result.update(passed=False, error=str(error))
    if session:
        try:
            with ControlClient(session['runtime']) as control:
                result['failure_state'] = control.state()['state']
            result['failure_clients'] = {kind: client_state(kind) for kind in ('gtk', 'x11')}
        except Exception as snapshot_error:
            result['failure_snapshot_error'] = str(snapshot_error)
        capture(session['display'], session['xauthority'], run / 'failure.png')
    raise
finally:
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.communicate(timeout=12)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
    print(run)
    try:
        if session:
            assert not Path(session['runtime']).exists(), 'private runtime was not cleaned'
            if session['xwayland_display']:
                number = session['xwayland_display'][1:]
                assert not Path('/tmp/.X11-unix/X' + number).exists(), 'XWayland socket was not cleaned'
                assert not Path('/tmp/.X' + number + '-lock').exists(), 'XWayland lock was not cleaned'
            record('session runtime and display cleanup')
    except Exception as error:
        result.update(passed=False, cleanup_error=str(error))
        raise
    finally:
        if run.exists():
            (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
