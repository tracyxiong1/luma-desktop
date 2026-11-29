#!/usr/bin/env python3
"""Cross-toolkit input and clipboard through native XTest or authenticated RFB."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, pin_paths, wait, x11_display_paths
from validation_dock import activate_window
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--native-only', action='store_true')
parser.add_argument('--with-ime', action='store_true')
parser.add_argument('--remote-input', action='store_true', help='drive actual client windows over the authenticated RFB connection')
parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
parser.add_argument('--gtk-paste-rounds', type=int, default=1,
                    help='repeat GTK to Chromium clipboard transfer with a new value each round')
args = parser.parse_args()
if args.gtk_paste_rounds < 1:
    parser.error('--gtk-paste-rounds must be positive')
kind = 'compat-rfb' if args.remote_input else 'compat'
run = ROOT / '.local/verification' / f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
result = {'scope': 'One isolated software output; GTK 3, Qt Quick and sandboxed Chromium',
          'input': 'authenticated RFB' if args.remote_input else 'native XTEST', 'checks': [],
          'gtk_paste_rounds': args.gtk_paste_rounds,
          'verifier_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
product, bundle = ROOT, None
launcher = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
if args.installed_bundle:
    store, name = args.installed_bundle
    releases = Releases(Path(store))
    product, bundle = releases.validate(name)
    launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store',
                str(releases.store), 'launch', '--bundle', name, '--']
    result['installed_bundle'] = dict(name=name, commit=bundle['commit'], profile=bundle['profile'])

flags = ['--with-demo', '--with-gtk', '--with-chromium']
if args.with_ime:
    flags += ['--with-ime']
if not args.native_only:
    flags += ['--with-x11']
if args.remote_input:
    flags += ['--with-remote']
process = subprocess.Popen([*launcher, *flags, '--output-dir', str(run)],
                           cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
session = None
remote = None
display_pins = ExitStack()
displays = {}

def record(name, **details):
    result['checks'].append(dict(name=name, passed=True, **details))
    print(name, flush=True)

try:
    def started():
        if process.poll() is not None:
            raise RuntimeError(f'Compatibility session exited during startup ({process.returncode})')
        return (run/'session.json').exists()

    wait(started, 'session startup', 40)
    session = json.loads((run / 'session.json').read_text())
    result['compositor_build'] = session['compositor_build']
    for display in (session['display'], session['xwayland_display']):
        if display:
            displays.update(display_pins.enter_context(pin_paths(x11_display_paths(display))))
    if bundle:
        binary = product/'target'/bundle['profile']/'luma-compositor'
        assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == binary
        assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
        with binary.open('rb') as f:
            assert result['compositor_build']['sha256'] == hashlib.file_digest(f, 'sha256').hexdigest()
        record('the installed compositor and Shell run from the selected bundle')

    env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])

    def ev(*values):
        if remote:
            remote.input(*values)
        else:
            subprocess.run(['xdotool', *map(str, values)], env=env, check=True, capture_output=True)

    def type_text(text, *, paced=False):
        delay = ['--delay', 20] if paced and not remote else []
        ev('type', '--clearmodifiers', *delay, text)

    def client_state(kind):
        path = run / f'{kind}-state.json'
        return json.loads(path.read_text()) if path.exists() else {}

    with ControlClient(session['runtime']) as control, ExitStack() as connection:
        if args.remote_input:
            remote = RemoteInput(session, run, control)

            def retire_remote():
                result['remote_terminal'] = remote.close(control)

            connection.callback(retire_remote)

        def windows():
            return control.state()['state']['windows']

        def window(title):
            return next((w for w in windows() if w['title'] == title and w['buffer'] and w['width'] > 0), None)

        def activate(w):
            action = activate_window(control, run, w['id'], ev)
            action['input'] = result['input']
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
        result['client_backends'] = {label: client['backend'] for label, client in
                                     (('qt', qt), ('gtk', gtk), ('chromium', chrome))}
        assert set(result['client_backends'].values()) == {'wayland'}, result['client_backends']
        wait(lambda: any(w['role'] == 'shell' for w in windows()), 'Shell')
        if not remote:
            ev('search', '--name', '^Luma Desktop$', 'windowfocus', '--sync')
        for index in range(args.gtk_paste_rounds):
            result['gtk_paste_iteration'] = index + 1
            text = f'GTK-to-Chromium-{index+1}' if args.gtk_paste_rounds > 1 else 'GTK-to-Chromium'
            activate(gtk)
            click_widget('gtk', 'Luma GTK Probe', 'entry')
            if index:
                ev('key', 'ctrl+a')
            type_text(text, paced=True)
            wait(lambda: client_state('gtk').get('text') == text, 'GTK real input')
            if not index:
                capture(session['display'], session['xauthority'], run / 'gtk.png')
            copy_selection()
            activate(chrome)
            replace_text = ['ctrl+a'] if index else []
            ev('mousemove', chrome['x'] + 120, chrome['y'] + 150, 'click', 1, 'key', *replace_text, 'ctrl+v')
            chrome = wait(lambda: window('Luma Chromium | ' + text), 'GTK to Chromium clipboard')
            result.setdefault('gtk_paste_values', []).append(text)
        capture(session['display'], session['xauthority'], run / 'chromium.png')
        record('GTK input and GTK -> Chromium clipboard' if remote else 'native GTK input and GTK -> Chromium clipboard',
               text=text, browser_sandbox_disabled=False)

        ev('key', 'ctrl+a')
        text = 'Chromium-to-Qt'
        type_text(text, paced=True)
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
            result['client_backends']['xwayland'] = x11['backend']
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
        stdout, stderr = process.communicate(timeout=12)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
    print(run)
    try:
        if run.exists():
            (run/'launcher.log').write_bytes(stdout+stderr)
        if session:
            result['launcher_exit'] = process.returncode
            assert process.returncode == 0, 'private session launcher did not exit cleanly'
            assert not Path(session['runtime']).exists(), 'private runtime was not cleaned'
            assert displays and all(path_identity(path) != identity for path, identity in displays.items()), (
                'an original private display path was not cleaned')
            if bundle:
                assert releases.validate(name)[1] == bundle, 'the installed bundle changed during validation'
            record('session runtime and display cleanup')
    except Exception as error:
        result.update(passed=False, cleanup_error=str(error))
        raise
    finally:
        display_pins.close()
        if run.exists():
            (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
