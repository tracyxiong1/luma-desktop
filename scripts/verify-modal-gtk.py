#!/usr/bin/env python3
"""Real GTK3 modal state changes, input, lifecycle and CSD resize."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import traceback

from capture import capture
from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check-gtk-parent-unset', action='store_true',
                        help='reproduce the upstream GtkWindow Wayland parent-unset failure')
    args = parser.parse_args()
    run = ROOT / '.local/verification' / f"modal-gtk-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    process = fixture = session = None
    result = {'scope': 'GTK 3.24.38 native gtk_shell1 modal hints, software backend', 'checks': []}
    try:
        process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-demo', '--with-remote',
            '--output-dir', str(run)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run / 'session.json').exists()
        wait(ready, 'session', 40)
        session = json.loads((run / 'session.json').read_text())
        result['compositor_build'] = session['compositor_build']
        compat = ROOT / '.local/compat/usr'
        environment = dict(os.environ, XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display'],
            DBUS_SESSION_BUS_ADDRESS=session['dbus_address'], GDK_BACKEND='wayland', GTK_CSD='1', GTK_IM_MODULE='simple',
            WAYLAND_DEBUG=os.environ.get('LUMA_GTK_MODAL_DEBUG', '0'),
            PYTHONPATH=str(compat / 'lib/python3/dist-packages'),
            GI_TYPELIB_PATH=str(compat / 'lib/x86_64-linux-gnu/girepository-1.0'),
            LD_LIBRARY_PATH=str(compat / 'lib/x86_64-linux-gnu') + ':' + os.environ.get('LD_LIBRARY_PATH', ''),
            XDG_CONFIG_HOME=str(run / 'fixture-config'), XDG_CACHE_HOME=str(run / 'fixture-cache'),
            LUMA_GTK_TITLE='Luma GTK Modal', LUMA_GTK_STATE_LOG=str(run / 'gtk-state.json'),
            LUMA_GTK_GEOMETRY_LOG=str(run / 'gtk-geometry.json'))
        environment.pop('DISPLAY', None)
        with (run / 'fixture.log').open('wb') as log:
            fixture = subprocess.Popen(['/usr/bin/python3', str(ROOT / 'tests/clients/gtk_modal_probe.py')],
                env=environment, stdin=subprocess.PIPE, stdout=log, stderr=log, start_new_session=True)
        def client():
            if fixture.poll() is not None:
                raise RuntimeError(f'GTK fixture exited with {fixture.returncode}; see fixture.log')
            path = run / 'gtk-state.json'
            return json.loads(path.read_text()) if path.exists() else {}
        sequence = 0
        def command(op, **values):
            nonlocal sequence
            sequence += 1
            fixture.stdin.write((json.dumps(dict(sequence=sequence, op=op, **values)) + '\n').encode())
            fixture.stdin.flush()
            wait(lambda: client().get('sequence') == sequence, 'GTK command ' + op)
        def ev(*args):
            subprocess.run(['xdotool', *map(str, args)], env=dict(os.environ, DISPLAY=session['display'],
                XAUTHORITY=session['xauthority']), check=True, capture_output=True)
        def record(name, **details):
            result['checks'].append(dict(name=name, passed=True, **details))
            print(name, flush=True)
        with ControlClient(session['runtime']) as control:
            def windows():
                return control.state()['state']['windows']
            def window(title):
                return next((w for w in windows() if w['title'] == title and w['buffer'] and w['buffer']['width']), None)
            def parent():
                return window('Luma GTK Modal')
            def dialog():
                return window('Luma GTK Modal Dialog')
            def activate(w, expected):
                assert control.request('activate', window=w['id'])['status'] == 'accepted'
                wait(lambda: (v := window(expected)) and v['active'], 'GTK keyboard focus')
            def widget(name, scale=1):
                w = parent(); box = json.loads((run / 'gtk-geometry.json').read_text())[name]
                offset = w['geometry_offset']
                ev('mousemove', round((w['x'] - offset['x'] + box[0] + 12) * scale),
                   round((w['y'] - offset['y'] + box[1] + box[3] // 2) * scale), 'click', 1)
            def open_dialog(scale=1):
                activate(parent(), 'Luma GTK Modal')
                widget('dialog_button', scale)
                wait(lambda: dialog() and dialog()['active'], 'GTK dialog')
                assert dialog()['modal_hint'] and parent()['blocked_by'] == dialog()['id']

            wait(lambda: client() and parent() and window('Luma Notes'), 'clients mapped')
            wait(lambda: (run / 'gtk-geometry.json').exists(), 'GTK controls laid out')
            ev('search', '--name', '^Luma Desktop$', 'windowfocus', '--sync')
            open_dialog()
            activate(parent(), 'Luma GTK Modal Dialog')
            widget('entry')
            ev('type', '--clearmodifiers', 'modal')
            wait(lambda: client()['dialog_text'] == 'modal', 'dialog input after parent click')
            assert client()['text'] == '' and dialog()['active']
            record('GTK modal hint redirects parent activation and click; real text stays in dialog')

            note = window('Luma Notes')
            activate(note, 'Luma Notes')
            ev('mousemove', note['x'] + 100, note['y'] + 180, 'click', 1)
            ev('type', '--clearmodifiers', 'unrelated')
            wait(lambda: (run / 'input.txt').read_text() == 'unrelated', 'other application input')
            activate(parent(), 'Luma GTK Modal Dialog')
            record('another application remains usable while GTK modal exists')

            command('modal', enabled=False)
            wait(lambda: not dialog()['modal_hint'] and parent()['blocked_by'] is None, 'unset GTK modal')
            activate(parent(), 'Luma GTK Modal')
            widget('entry')
            ev('type', '--clearmodifiers', 'released')
            wait(lambda: client()['text'] == 'released', 'parent after unset')
            command('modal', enabled=True)
            wait(lambda: dialog()['active'] and dialog()['modal_hint'], 'set GTK modal')
            ev('type', '--clearmodifiers', 'again')
            wait(lambda: client()['dialog_text'] == 'modalagain', 'dialog after modal set')
            record('live unset and set modal release and restore parent blocking')

            if args.check_gtk_parent_unset:
                command('parent', enabled=False)
                wait(lambda: dialog()['parent'] is None, 'GTK parent unset')
                activate(parent(), 'Luma GTK Modal')
                assert parent()['blocked_by'] is None
                command('parent', enabled=True)
                wait(lambda: dialog()['parent'] == parent()['id'] and dialog()['active'], 'GTK parent restored')
                record('live GtkWindow parent unset and restoration')
            else:
                command('replace_parent')
                wait(lambda: (w := window('Luma GTK Independent')) and dialog()['parent'] == w['id'],
                     'GTK parent replacement')
                activate(parent(), 'Luma GTK Modal')
                assert parent()['blocked_by'] is None
                activate(window('Luma GTK Independent'), 'Luma GTK Modal Dialog')
                command('parent', enabled=True)
                wait(lambda: dialog()['parent'] == parent()['id'], 'GTK parent restored')
                activate(parent(), 'Luma GTK Modal Dialog')
                command('close_independent')
                record('live GTK parent replacement moves blocking to the new parent and back')

            command('hide')
            wait(lambda: not dialog(), 'GTK dialog unmapped')
            activate(parent(), 'Luma GTK Modal')
            assert parent()['blocked_by'] is None
            command('show')
            wait(lambda: dialog() and dialog()['modal_hint'], 'GTK dialog remapped')
            activate(parent(), 'Luma GTK Modal Dialog')
            command('close')
            wait(lambda: not dialog() and parent()['active'], 'GTK parent after close')
            record('GTK surface release, hidden dialog remap and destruction restore parent focus')

            start = parent()
            # GTK's CSD resize input border sits just outside the xdg geometry.
            sx, sy = start['x'] + start['width'] + 2, start['y'] + start['height'] + 2
            ev('mousemove', sx, sy, 'mousedown', 1, 'sleep', .15, 'mousemove', sx + 80, sy + 40,
               'sleep', .2, 'mouseup', 1)
            wait(lambda: parent()['width'] == start['width'] + 80 and parent()['height'] == start['height'] + 40,
                 'native GTK CSD resize')
            record('GTK edge constraints keep native CSD resize working', before=[start['width'], start['height']],
                   after=[parent()['width'], parent()['height']])

            configuration = control.request('configure_output', width=1280, height=800, scale=2)
            assert configuration['status'] == 'accepted'
            wait(lambda: control.state()['state']['outputs'][0]['configuration_id'] == configuration['configuration_id'], '2x output')
            command('geometry')
            open_dialog(2)
            wait(lambda: dialog()['buffer']['scale'] == 2, 'GTK native 2x buffer')
            activate(parent(), 'Luma GTK Modal Dialog')
            ev('type', '--clearmodifiers', 'hidpi')
            wait(lambda: client()['dialog_text'] == 'hidpi', '2x modal text')
            time.sleep(.25)
            capture(session['display'], session['xauthority'], run / 'gtk-modal-2x.png', session['host_window'])
            command('close')
            wait(lambda: not dialog() and parent()['active'], '2x parent restoration')
            record('2x GTK modal buffer, real input and close restoration')
            result['windows'] = windows()
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
        if session:
            try:
                with ControlClient(session['runtime']) as control:
                    result['failure_windows'] = control.state()['state']['windows']
                capture(session['display'], session['xauthority'], run / 'failure.png', session['host_window'])
            except Exception as failure_error:
                result['failure_capture_error'] = str(failure_error)
    finally:
        if fixture and fixture.poll() is None:
            fixture.terminate(); fixture.wait(timeout=5)
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            process.communicate(timeout=20)
        if session:
            result['cleanup'] = not Path(session['runtime']).exists() and not (run / 'remote-url').exists() and all(
                not Path(f'/proc/{pid}').exists() for pid in [session['session_pid'], session['compositor_pid'],
                session['shell_pid'], session['demo_pid'], *session['remote_pids'], *([fixture.pid] if fixture else [])])
            result['passed'] = result.get('passed', False) and result['cleanup']
        files = [*sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs')), Path(__file__),
                 ROOT / 'tests/clients/gtk_probe.py', ROOT / 'tests/clients/gtk_modal_probe.py', ROOT / 'protocols/gtk-shell.xml']
        result['source_sha256'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(run, flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'GTK modal validation or cleanup failed'))


if __name__ == '__main__':
    main()
