#!/usr/bin/env python3
"""Verify GTK3 picks the session input method under Exec and D-Bus activation."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import shlex
import tempfile
import time

from application_dbus import DAEMON, bus_call
from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))

EDITOR = """\
from ctypes import CDLL
import json
import os
from pathlib import Path
import sys

name, backend, mode, destination, compat_path = sys.argv[1:]
dest = Path(destination)
with dest.with_suffix('.stderr').open('ab') as log:
    os.dup2(log.fileno(), 2)
compat = Path(compat_path)
sys.path.insert(0, str(compat/'lib/python3/dist-packages'))
native = compat/'lib/x86_64-linux-gnu'
os.environ['GI_TYPELIB_PATH'] = str(native/'girepository-1.0')
os.environ['GDK_BACKEND'] = backend
CDLL(str(native/'libgirepository-1.0.so.1'))
import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
from gi.repository import Gdk, Gio, GLib, Gtk

GLib.set_prgname(name)
if backend == 'x11':
    Gdk.set_program_class(name+'.Editor')
flags = Gio.ApplicationFlags.IS_SERVICE if mode == 'bus' else Gio.ApplicationFlags.FLAGS_NONE
app = Gtk.Application(application_id=name, flags=flags)

def activate(application):
    window = application.get_active_window()
    if window is not None:
        window.present()
        return
    window = Gtk.ApplicationWindow(application=application, title=name)
    window.set_default_size(420, 180)
    entry = Gtk.Entry()
    entry.set_margin_start(32)
    entry.set_margin_end(32)
    entry.set_valign(Gtk.Align.CENTER)
    window.add(entry)

    def record(*args):
        box = entry.get_allocation()
        temp = dest.with_suffix('.tmp')
        temp.write_text(json.dumps({
            'pid': os.getpid(), 'text': entry.get_text(), 'backend': Gdk.Display.get_default().__gtype__.name,
            'module': Gtk.Settings.get_default().get_property('gtk-im-module'),
            'environment_module': os.environ.get('GTK_IM_MODULE'),
            'xmodifiers': os.environ.get('XMODIFIERS'),
            'box': dict(x=box.x, y=box.y, width=box.width, height=box.height),
        }))
        temp.replace(dest)

    entry.connect('size-allocate', record)
    entry.connect('changed', record)
    window.show_all()
    entry.grab_focus()
    window.present()

app.connect('activate', activate)
raise SystemExit(app.run([sys.argv[0]]))
"""


class Desktop(SESSION['Desktop']):
    def window(self, app):
        editor = SESSION['read'](self.run/(app+'.json'))
        launches = SESSION['read'](self.run/'application-service-state.json').get('launches', ())
        instances = {item['instance_generation'] for item in launches
                     if item['desktop_id'] == app+'.desktop'}
        return next((w for w in self.state()['windows']
                     if w['pid'] == editor.get('pid') and w['title'] == app
                     and w['mapped'] and w['visible'] and w['buffer']
                     and w['launch_instance_generation'] in instances), None)


def exercise(desk, record):
    probe = desk.run/'gtk-ime-launch.py'
    probe.write_text(EDITOR)
    data = desk.run/'data'
    bus = ('/usr/bin/busctl', desk.session['dbus_address'])
    for backend, mode in (('x11', 'exec'), ('x11', 'bus'), ('wayland', 'exec'), ('wayland', 'bus')):
        app = f'Org.luma.Ime.{backend}.{mode}'
        desktop_id = app+'.desktop'
        path = desk.run/(app+'.json')
        entry = data/'applications'/desktop_id
        command = ['/usr/bin/python3', str(probe), app, backend, mode, str(path), str(ROOT/'.local/compat/usr')]
        if mode == 'bus':
            entry.write_text(
                f'[Desktop Entry]\nType=Application\nName={app}\nDBusActivatable=true\n')
            (data/'dbus-1/services'/(app+'.service')).write_text(
                f'[D-BUS Service]\nName={app}\nExec={shlex.join(command)}\n')
            assert bus_call(bus, time.monotonic()+3, DAEMON, 'NameHasOwner', 's', app) == ['b', 'false']
        else:
            install_fixture_entry(data, desktop_id, app, command, visible=True)
        if backend == 'x11':
            with entry.open('a') as stream:
                stream.write(f'StartupWMClass={app}.Editor\n')
        window = desk.open_app(app, app, desktop_id=desktop_id)
        assert window['app_id'] == (app+'.Editor' if backend == 'x11' else app), window['app_id']
        if mode == 'bus':
            owner = bus_call(bus, time.monotonic()+3, DAEMON, 'GetConnectionUnixProcessID', 's', app)
            assert owner == ['u', str(window['pid'])]
        state = wait(lambda: s if (s := SESSION['read'](path)).get('box', {}).get('width', 0) > 5 else None,
                     'GTK has allocated the entry')
        assert state['backend'] == {'x11': 'GdkX11Display', 'wayland': 'GdkWaylandDisplay'}[backend]
        print(app, {k: state[k] for k in ('backend','module','environment_module')}, flush=True)
        desk.click(window, state['box'])
        desk.send('key', 'ctrl+space')
        if desk.remote:
            desk.send('type', '--clearmodifiers', '--', 'nihao')
        else:
            desk.send('type', '--clearmodifiers', '--delay', 60, '--', 'nihao')
        if backend == 'x11':
            wait(lambda: any(w['visible'] and w['title'] == 'Fcitx5 Input Window'
                             for w in desk.state()['windows']), 'X11 candidate')
            assert not desk.state()['input_method_keyboard_grabbed']
            assert state['module'] == 'xim' and state['xmodifiers'] == '@im=fcitx'
        else:
            wait(lambda: (w := desk.window(app)) and w['input_popups'], 'Wayland candidate')
            assert state['module'] == 'wayland' and desk.state()['input_method_keyboard_grabbed']
        if mode == 'bus':
            capture(desk.session['display'], desk.session['xauthority'],
                    desk.run/(backend+'-candidates.png'), desk.session['host_window'])
        desk.send('key', 'space')
        wait(lambda: SESSION['read'](path).get('text') == '你好', f'{app} accepts actual Chinese')
        assert state['environment_module'] is None
        assert desk.window(app)['id'] == window['id']
        # Fcitx can share the input mode across fixtures with the same executable.
        desk.send('key', 'ctrl+space', 'a')
        wait(lambda: SESSION['read'](path).get('text') == '你好a', f'{app} returns to Latin input')
        desk.send('key', 'BackSpace')
        wait(lambda: SESSION['read'](path).get('text') == '你好', f'{app} retains the Chinese commit')
        def named_app():
            state = desk.state()
            return next((row for row in state['applications'] if row['desktop_id'] == desktop_id
                         and row['name'] == app and window['id'] in row['window_ids']), None)
        application = wait(named_app, f'{app} is grouped under the desktop entry')
        wait(lambda: any(row.get('application_id') == application['id'] and row.get('name') == app
                         for row in SESSION['read'](desk.run/'shell-state.json').get('dock_applications', ())),
             f'{app} has its own Dock item')
        record(f'{backend} GTK {mode} uses the session frontend and commits Chinese',
               module=state['module'], pid=window['pid'], window_id=window['id'],
               app_id=window['app_id'], desktop_id=application['desktop_id'], application_id=application['id'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='ime-launchers-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'live'
    home.mkdir(mode=0o700)
    ref = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(p) for p in ref]
    files = [Path(__file__), *[ROOT/p for p in ('scripts/run-session.py', 'scripts/launch-ime.py',
                   'scripts/application_model.py', 'scripts/application_service.py', 'scripts/verify-session-profile.py',
                   'crates/luma-compositor/src/launch_intents.rs',
                   'crates/luma-compositor/src/window_owners.rs',
                   'crates/luma-compositor/src/xwayland.rs')]]
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files})

    def record(message, **detail):
        result['checks'].append(dict(name=message, **detail))
        print(message, flush=True)

    flags = ('--with-x11', '--with-ime', '--with-x11-ime')
    try:
        with SESSION['launch'](run, home, None, demo=False, remote=args.remote_input,
                               extra_args=flags) as (process, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                seat = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(Desktop(run, session, control, seat), record)
                finally:
                    if seat:
                        seat.close(control)
        assert process.returncode == 0 and identities == [path_identity(p) for p in ref]
        record('private session cleaned up and preserved the reference display')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
