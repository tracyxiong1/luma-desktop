#!/usr/bin/env python3
"""Verify GTK picks the session input method under Exec and D-Bus activation."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import shlex
import sys
import tempfile
import time

from application_dbus import DAEMON, bus_call
from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from fcitx_gtk4_runtime import GTK3_MODULE, MODULE, load as load_fcitx_gtk
from releasectl import Releases
from stock_ime_runtime import GTK4_MODULE, HOST_GTK3, observe_daemon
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

name, backend, mode, destination, compat_path, toolkit = sys.argv[1:]
dest = Path(destination)
with dest.with_suffix('.stderr').open('ab') as log:
    os.dup2(log.fileno(), 2)
compat = Path(compat_path)
sys.path.insert(0, str(compat/'lib/python3/dist-packages'))
native = compat/'lib/x86_64-linux-gnu'
os.environ['GI_TYPELIB_PATH'] = str(native/'girepository-1.0')
os.environ['GDK_BACKEND'] = backend
if toolkit == '4.0':
    os.environ['GSK_RENDERER'] = 'cairo'
CDLL(str(native/'libgirepository-1.0.so.1'))
import gi
gi.require_version('Gtk', toolkit)
gi.require_version('Gdk', toolkit)
from gi.repository import Gdk, Gio, GLib, Gtk

GLib.set_prgname(name)
if backend == 'x11' and toolkit == '3.0':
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
    if toolkit == '4.0':
        window.set_child(entry)
    else:
        window.add(entry)

    preedit = None

    def record(*args):
        box = entry.get_allocation()
        temp = dest.with_suffix('.tmp')
        temp.write_text(json.dumps({
            'pid': os.getpid(), 'text': entry.get_text(), 'backend': Gdk.Display.get_default().__gtype__.name,
            'toolkit_version': [Gtk.get_major_version(), Gtk.get_minor_version(), Gtk.get_micro_version()],
            'module': Gtk.Settings.get_default().get_property('gtk-im-module'),
            'environment_module': os.environ.get('GTK_IM_MODULE'),
            'fcitx_no_preedit_apps': os.environ.get('FCITX_NO_PREEDIT_APPS'),
            'xmodifiers': os.environ.get('XMODIFIERS'),
            'preedit': preedit,
            'box': dict(x=box.x, y=box.y, width=box.width, height=box.height),
        }))
        temp.replace(dest)

    entry.connect('changed', record)
    if toolkit == '3.0':
        preedit = ''

        def preedit_changed(_entry, value):
            nonlocal preedit
            preedit = value
            record()

        entry.connect('preedit-changed', preedit_changed)
    if toolkit == '4.0':
        def first_frame(widget, clock):
            if widget.get_width() <= 5:
                return GLib.SOURCE_CONTINUE
            record()
            return GLib.SOURCE_REMOVE
        entry.add_tick_callback(first_frame)
    else:
        entry.connect('size-allocate', record)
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


def x11_candidate(desk):
    return next((window for window in desk.state()['windows']
                 if window['visible'] and window['buffer'] and window['title'] == 'Fcitx5 Input Window'), None)


def exercise(desk, record, toolkit, product):
    probe = desk.run/'gtk-ime-launch.py'
    probe.write_text(EDITOR)
    data = desk.run/'data'
    compat = product/'.local/compat/usr'
    bus = ('/usr/bin/busctl', desk.session['dbus_address'])
    for backend, mode in (('wayland', 'exec'), ('wayland', 'bus'), ('x11', 'exec'), ('x11', 'bus')):
        app = f'Org.luma.Ime.{backend}.{mode}'
        desktop_id = app+'.desktop'
        path = desk.run/(app+'.json')
        entry = data/'applications'/desktop_id
        command = ['/usr/bin/python3', str(probe), app, backend, mode, str(path),
                   str(compat), toolkit]
        if mode == 'bus':
            entry.write_text(
                f'[Desktop Entry]\nType=Application\nName={app}\nDBusActivatable=true\n')
            (data/'dbus-1/services'/(app+'.service')).write_text(
                f'[D-BUS Service]\nName={app}\nExec={shlex.join(command)}\n')
            assert bus_call(bus, time.monotonic()+3, DAEMON, 'NameHasOwner', 's', app) == ['b', 'false']
        else:
            install_fixture_entry(data, desktop_id, app, command, visible=True)
        expected_app_id = app+'.Editor' if backend == 'x11' and toolkit == '3.0' else app
        if backend == 'x11':
            with entry.open('a') as stream:
                stream.write(f'StartupWMClass={expected_app_id}\n')
        window = desk.open_app(app, app, desktop_id=desktop_id)
        assert window['app_id'] == expected_app_id, window['app_id']
        if mode == 'bus':
            owner = bus_call(bus, time.monotonic()+3, DAEMON, 'GetConnectionUnixProcessID', 's', app)
            assert owner == ['u', str(window['pid'])]
        state = wait(lambda: s if (s := SESSION['read'](path)).get('box', {}).get('width', 0) > 5 else None,
                     'GTK has allocated the entry')
        assert state['backend'] == {'x11': 'GdkX11Display', 'wayland': 'GdkWaylandDisplay'}[backend]
        print(app, {k: state[k] for k in ('backend', 'toolkit_version', 'module', 'environment_module')}, flush=True)
        desk.click(window, state['box'])
        desk.send('key', 'ctrl+space')
        if desk.remote:
            desk.send('type', '--clearmodifiers', '--', 'nihao')
        else:
            desk.send('type', '--clearmodifiers', '--delay', 60, '--', 'nihao')
        implementation = 'text-input-v3'
        if backend == 'x11':
            candidate = wait(lambda: x11_candidate(desk), 'X11 candidate')
            assert candidate['backend'] == 'x11' and candidate['role'] == 'popup'
            assert candidate['x11_owner']['pid'] == desk.session['ime_pid']
            assert not candidate['active'] and desk.window(app)['active']
            assert not desk.state()['input_method_keyboard_grabbed']
            assert state['module'] == 'fcitx:xim' and state['xmodifiers'] == '@im=fcitx'
            maps = Path(f"/proc/{window['pid']}/maps").read_text()
            if desk.session.get('stock_ime'):
                plugin = Path('/') / HOST_GTK3 if toolkit == '3.0' else compat.parent / GTK4_MODULE
                assert str(plugin.resolve(strict=True)) in maps
                implementation = 'Debian Fcitx D-Bus'
            elif toolkit == '3.0' and '/immodules/im-xim.so' in maps:
                implementation = 'XIM'
            else:
                libraries = compat/'lib/x86_64-linux-gnu'
                assert str((libraries/'libFcitx5GClient.so.2').resolve(strict=True)) in maps
                plugin = product / load_fcitx_gtk().relative_to(ROOT) / (GTK3_MODULE if toolkit == '3.0' else MODULE)
                assert str(plugin) in maps
                implementation = 'Fcitx D-Bus'
            if implementation != 'XIM':
                owner = bus_call(bus, time.monotonic()+3, DAEMON, 'GetConnectionUnixProcessID',
                                 's', 'org.fcitx.Fcitx5')
                assert owner == ['u', str(desk.session['ime_pid'])]
        else:
            wait(lambda: (w := desk.window(app)) and w['input_popups'], 'Wayland candidate')
            expected = ('wayland',) if toolkit == '3.0' else ('', 'wayland')
            assert state['module'] in expected and desk.state()['input_method_keyboard_grabbed']
        if toolkit == '3.0' and backend == 'x11' and state['fcitx_no_preedit_apps'] == '.*':
            assert SESSION['read'](path)['preedit'] == ''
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
        record(f'{backend} GTK {toolkit} {mode} uses the session frontend and commits Chinese',
               module=state['module'], implementation=implementation, toolkit_version=state['toolkit_version'],
               fcitx_no_preedit_apps=state['fcitx_no_preedit_apps'],
               pid=window['pid'], window_id=window['id'],
               app_id=window['app_id'], desktop_id=application['desktop_id'], application_id=application['id'])


def check_reconnect_composition(desk, observations):
    app = 'Org.luma.Ime.x11.bus'
    path = desk.run/(app+'.json')
    window = desk.window(app)
    editor = SESSION['read'](path)
    assert window and editor['text'] == '你好'
    desk.click(window, editor['box'])
    desk.send('key', 'ctrl+space')
    desk.send('type', '--clearmodifiers', '--', 'ceshi')
    shown = wait(lambda: x11_candidate(desk), 'real GTK preedit candidate before disconnect')
    assert shown['x11_owner']['pid'] == desk.session['ime_pid']
    observations['before_disconnect'] = SESSION['read'](path)['text']
    assert observations['before_disconnect'] == editor['text']

    first = desk.remote
    retired = first.close(desk.control)
    assert retired['phase'] == 'fenced'
    wait(lambda: not x11_candidate(desk), 'retired lease withdraws its candidate')
    observations['after_disconnect'] = SESSION['read'](path)['text']
    connection = RemoteInput(desk.session, desk.run, desk.control)
    try:
        assert connection.active['lease_generation'] > first.active['lease_generation']
        desk.remote = connection
        restored = desk.window(app)
        assert restored and (restored['pid'], restored['id']) == (window['pid'], window['id'])
        observations['before_new_input'] = SESSION['read'](path)['text']
        assert observations['before_new_input'] == observations['after_disconnect'] == editor['text'], observations
        desk.click(restored, editor['box'])
        desk.send('key', 'space')
        observations['after_new_space'] = wait(
            lambda: text if (text := SESSION['read'](path)['text']).endswith(' ') else None,
            'new lease types a space into the original editor',
        )
        assert observations['after_new_space'] == editor['text']+' ', observations
        desk.send('key', 'BackSpace')
        wait(lambda: SESSION['read'](path)['text'] == editor['text'], 'Backspace restores the confirmed text')
        desk.send('type', '--clearmodifiers', '--', 'nihao')
        wait(lambda: x11_candidate(desk), 'a new composition opens its own candidate')
        if editor['preedit'] is not None:
            if editor['fcitx_no_preedit_apps'] == '.*':
                observations['fresh_preedit'] = SESSION['read'](path)['preedit']
                assert observations['fresh_preedit'] == ''
            else:
                observations['fresh_preedit'] = wait(
                    lambda: value if (value := SESSION['read'](path)['preedit']).replace(' ', '') == 'nihao' else None,
                    'all fresh Pinyin keys reach GTK3')
        desk.send('key', 'space')
        observations['after_fresh_commit'] = wait(
            lambda: text if (text := SESSION['read'](path)['text']) == '你好你好' else None,
            'new authenticated input commits a fresh composition',
        )
    finally:
        connection.close(desk.control)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--toolkit', choices=('3.0', '4.0'), default='3.0')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--stock-ime', action='store_true', help='use the original Debian Fcitx frontends')
    parser.add_argument('--ime-backports', action='store_true', help='use the original Debian Backports Fcitx')
    parser.add_argument('--stock-capture', action='store_true', help='use the original Debian VNC capture')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'),
                        help='test an explicitly named and verified installation')
    parser.add_argument('--check-reconnect-composition', action='store_true',
                        help='require a new RFB lease to discard uncommitted XWayland text')
    args = parser.parse_args()
    if args.check_reconnect_composition and not args.remote_input:
        parser.error('--check-reconnect-composition requires --remote-input')
    if args.stock_capture and not args.remote_input:
        parser.error('--stock-capture requires --remote-input')
    if args.installed_bundle and (args.stock_ime or args.ime_backports or args.stock_capture):
        parser.error('An installed bundle selects the input method and remote capture from its manifest')
    product, launcher, releases = ROOT, None, None
    flags = ('--with-x11', '--with-ime', '--with-x11-ime')
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, manifest = releases.validate(name)
        args.profile = manifest['profile']
        launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
    else:
        flags += ('--profile', args.profile)
    base = Path(tempfile.mkdtemp(prefix='ime-launchers-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'live'
    home.mkdir(mode=0o700)
    ref = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(p) for p in ref]
    sources = ('scripts/run-session.py', 'scripts/launch-ime.py',
               'scripts/application_model.py', 'scripts/application_service.py', 'scripts/fcitx_gtk4_runtime.py',
               'dependencies/compat-packages.sha256', 'crates/luma-compositor/src/launch_intents.rs',
               'crates/luma-compositor/src/window_owners.rs', 'crates/luma-compositor/src/xwayland.rs')
    result = dict(passed=False, remote=args.remote_input, toolkit=args.toolkit, profile=args.profile,
                  checks=[], source_sha256={
        path: hashlib.sha256((product/path).read_bytes()).hexdigest() for path in sources})
    for fixture in (Path(__file__), ROOT/'scripts/verify-session-profile.py'):
        result['source_sha256'][str(fixture.relative_to(ROOT))] = hashlib.sha256(fixture.read_bytes()).hexdigest()
    if releases:
        result['installed_bundle'] = {key: manifest[key] for key in ('name', 'commit', 'payload')}

    def record(message, **detail):
        result['checks'].append(dict(name=message, **detail))
        print(message, flush=True)

    if args.stock_ime:
        flags += ('--stock-ime',)
    if args.ime_backports:
        flags += ('--ime-backports',)
    if args.stock_capture:
        flags += ('--remote-stock-capture',)
    try:
        with SESSION['launch'](run, home, None, demo=False, remote=args.remote_input,
                               extra_args=flags, session_root=product, launcher=launcher) as (process, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                seat = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = Desktop(run, session, control, seat)
                    exercise(desk, record, args.toolkit, product)
                    if session.get('stock_ime'):
                        ime_root = Path(session.get('ime_backports_root') or '/')
                        result['stock_ime_files'] = observe_daemon(session['ime_pid'], ime_root)
                    if args.check_reconnect_composition:
                        result['reconnect_composition'] = observations = {}
                        check_reconnect_composition(desk, observations)
                        record('the next authenticated lease preserves committed text and discards the old composition')
                finally:
                    if seat:
                        seat.close(control)
        assert process.returncode == 0 and identities == [path_identity(p) for p in ref]
        if releases:
            result['sealed_after_run'] = releases.validate(name) == (product, manifest)
            assert result['sealed_after_run']
        record('private session cleaned up and preserved the reference display')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
