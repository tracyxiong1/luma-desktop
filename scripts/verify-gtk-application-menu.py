#!/usr/bin/env python3
"""Exercise GTK's actual per-window Gio menubar in an isolated Luma desktop."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
COMPAT = ROOT/'.local/compat/usr/lib'


def exercise(desk, session, record):
    def panel():
        return SESSION['read'](desk.run/'shell-state.json').get('top_panel', {})

    def menu():
        return panel().get('application_menu', {})

    window = wait(lambda: next((w for w in desk.state()['windows']
                                if w['mapped'] and w.get('gtk_menu') and w['title'] == 'Luma GTK Probe'), None),
                  'GTK Wayland application exports its real per-surface menu')
    activate_window(desk.control, desk.run, window['id'], desk.send)
    state = wait(lambda: menu() if menu().get('visible') and len(menu().get('entries', [])) == 2 else None,
                 'Shell obtains real Gio actions')
    assert state['window'] == str(window['id']) and state['entries'] == [
        {'label': 'Tools › Apply Sample', 'enabled': True},
        {'label': 'Tools › Finish Sample', 'enabled': False},
    ], state
    record('the actual GTK window supplies the menubar and the real disabled action state')

    endpoint = dict(window['gtk_menu'], pid=os.getpid())
    env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
               PYTHONPATH=str(COMPAT/'python3/dist-packages'),
               GI_TYPELIB_PATH=str(COMPAT/'x86_64-linux-gnu/girepository-1.0'),
               LD_LIBRARY_PATH=str(COMPAT/'x86_64-linux-gnu'))
    rejected = subprocess.run(['/usr/bin/python3', str(ROOT/'scripts/gtk_menu_worker.py'), json.dumps(endpoint)],
                              env=env, capture_output=True, timeout=5)
    assert rejected.returncode == 2 and not rejected.stdout, rejected.stderr
    record('a different process cannot bind the GTK window to the real exporter bus name')

    def open_menu():
        if not panel().get('native_focused'):
            desk.send('key', 'Super_L+F2')
            wait(lambda: panel().get('native_focused') and panel().get('desktop_focused'), 'panel keyboard entry')
        if panel().get('selected_menu') != 'application':
            desk.send('key', 'Left')
        wait(lambda: panel().get('selected_menu') == 'application', 'application menu button selected')
        desk.send('key', 'Down')
        wait(lambda: menu().get('opened'), 'actual popup opens')

    open_menu()
    desk.send('key', 'Return')
    wait(lambda: any(w['id'] == window['id'] and w['title'] == 'GTK menu applied sample-target'
                     for w in desk.state()['windows']), 'original GTK window receives its typed parameter')
    wait(lambda: menu().get('entries') and menu()['entries'][1]['enabled'], 'action enabled signal updates the menu')
    record('keyboard invokes the original typed GAction and the enabled state updates from the exporter')

    bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')
    desk.click(bar, menu()['button'])
    wait(lambda: menu().get('opened'), 'the actual menu button opens by mouse')
    desk.send('key', 'Down', 'Return')
    wait(lambda: any(w['id'] == window['id'] and w['title'] == 'GTK menu finished'
                     for w in desk.state()['windows']), 'newly enabled action actually executes')
    record('the pointer opens the application menu and the newly enabled action can be selected')

    desk.open_app('System Settings', 'org.luma.Settings')
    wait(lambda: not menu().get('visible') and not menu().get('opened') and menu().get('window') == '',
         'GTK actions withdraw as focus moves to an unsupported window')
    record('an unsupported foreground window keeps the existing Shell menus and has no borrowed application actions')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='gtk-application-menu-', dir=ROOT/'.local/verification'))
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in refs]
    sources = ('scripts/verify-gtk-application-menu.py', 'scripts/gtk_menu_worker.py', 'tests/clients/gtk_probe.py',
               'shell/gtk_menu.py', 'shell/main.py', 'shell/TopPanel.qml', 'shell/GtkApplicationMenu.qml',
               'crates/luma-compositor/src/control.rs', 'crates/luma-compositor/src/gtk_shell.rs',
               'protocols/gtk-shell.xml')
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        with SESSION['launch'](run, home, None, demo=False, remote=args.remote_input, extra_args=('--with-gtk',),
                               extra_env={'LUMA_GTK_MENU_FIXTURE':'1'}) as (proc, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), session, record)
                finally:
                    if remote:
                        remote.close(control)
        assert proc.returncode == 0 and [path_identity(path) for path in refs] == original
        record('the private session shuts down with the existing display untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
