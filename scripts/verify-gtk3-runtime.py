#!/usr/bin/env python3
"""Check GTK3 library selection under the real Launcher and session bus."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shlex
import tempfile
import time

from application_dbus import DAEMON, bus_call
from application_model import install_fixture_entry
from control_client import ControlClient
from gtk3_runtime import LIBRARIES
from releasectl import Releases
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))

PROBE = """\
from ctypes import CDLL
import os
from pathlib import Path
import sys

application_id, compat, mode = sys.argv[1:]
if mode == 'handoff':
    # No client connection or window can exist before the helper exits.
    import time
    leader = os.getpid()
    if os.fork():
        os._exit(0)
    deadline = time.monotonic() + 5
    while Path(f'/proc/{leader}/stat').read_text().rsplit(') ', 1)[1][0] != 'Z':
        if time.monotonic() > deadline:
            raise TimeoutError('launcher did not exit')
        time.sleep(.01)
compat = Path(compat)
if (compat / 'lib/python3/dist-packages/gi').is_dir():
    sys.path.insert(0, str(compat / 'lib/python3/dist-packages'))
    native = compat / 'lib/x86_64-linux-gnu'
    os.environ['GI_TYPELIB_PATH'] = str(native / 'girepository-1.0')
    CDLL(str(native / 'libgirepository-1.0.so.1'))
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gio, GLib, Gtk

GLib.set_prgname(application_id if mode in ('exec', 'bus', 'welcome', 'handoff') else 'gtk3-'+mode)
flags = Gio.ApplicationFlags.FLAGS_NONE if mode in ('exec', 'handoff') else Gio.ApplicationFlags.IS_SERVICE
app = Gtk.Application(application_id=application_id, flags=flags)

def field(window):
    entry = Gtk.Entry()
    title = window.get_title()
    entry.connect('changed', lambda e: window.set_title(title + ' ' + e.get_text()))
    return entry

def show_welcome(clock, window):
    clock.disconnect(window.after_paint)
    dialog = Gtk.Dialog(title='Welcome', transient_for=window, modal=True)
    dialog.get_content_area().add(field(dialog))
    dialog.connect('response', lambda d, response: d.destroy())
    dialog.show_all()
    dialog.present()

def present(application):
    if mode == 'early':
        # Do not submit a Wayland request until Core has observed helper exit.
        import time
        Path(__file__).with_name('present-entered').touch()
        deadline = time.monotonic() + 15
        while not Path(__file__).with_name('allow-present').exists():
            if time.monotonic() >= deadline:
                raise TimeoutError('helper exit was not observed')
            time.sleep(0.02)
    window = application.get_active_window()
    if window is None:
        window = Gtk.ApplicationWindow(application=application, title=application_id)
        window.set_default_size(360, 180)
        child = field(window) if mode in ('welcome', 'handoff') else Gtk.Label(label='GTK3 runtime')
        if mode == 'handoff':
            child.connect('activate', lambda *_: window.destroy())
        window.add(child)
        window.show_all()
        if mode == 'welcome':
            # xdg_toplevel.set_parent before the parent's first buffer
            # is equivalent to a null parent. Submit the frame first.
            clock = window.get_frame_clock()
            window.after_paint = clock.connect_after('after-paint', show_welcome, window)
    window.present()

app.connect('activate', present)
raise SystemExit(app.run([sys.argv[0]]))
"""

FORWARD = """\
import os
import sys
sys.path.insert(0, sys.argv[1])
from application_dbus import activate, bus_command
token = os.environ['XDG_ACTIVATION_TOKEN']
command, name = bus_command(os.environ), sys.argv[2]
if sys.argv[3] == 'early':
    import subprocess
    from application_dbus import prepare_activation
    # Fire and forget. The service is intentionally held inside its Activate handler.
    service = prepare_activation(command, name)
    sys.exit(subprocess.call([command[0], '--address='+command[1], '--expect-reply=no',
        'call', service.owner, '/'+name.replace('.', '/'), 'org.freedesktop.Application', 'Activate',
        'a{sv}', '2', 'activation-token', 's', token, 'desktop-startup-id', 's', token]))
activate(command, name, activation_token=token, x11_startup_id=token)
"""


def welcome(desk, app):
    """Observe keyboard input on the original pair without clicking either window."""
    def visible():
        return [w for w in desk.state()['windows'] if w['mapped'] and w['visible'] and w['buffer']]

    def pair():
        windows = visible()
        parent = next((w for w in windows if w['app_id'] == app and w['title'] == app), None)
        child = next((w for w in windows if w['title'] == 'Welcome' and w['active']), None)
        if (parent and child and child['parent'] == parent['id'] and child['pid'] == parent['pid']
                and child['modal_hint'] and parent['blocked_by'] == child['id']
                and child['application'] == parent['application'] and not parent['active']):
            return parent, child

    desk.request_app(app + '.desktop')
    parent, child = wait(pair, 'the cold GTK service focuses its modal welcome window')
    desk.send('key', 'w')
    wait(lambda: any(w['id'] == child['id'] and w['title'] == 'Welcome w' for w in visible()),
         'the welcome field receives a real key')
    desk.send('key', 'Escape')
    wait(lambda: all(w['id'] != child['id'] for w in desk.state()['windows'])
         and any(w['id'] == parent['id'] and w['active'] for w in visible()),
         'closing the dialog restores focus to its original parent')
    desk.send('key', 'p')
    wait(lambda: any(w['id'] == parent['id'] and w['title'] == app + ' p' for w in visible()),
         'the parent field receives the next key')
    return parent


def handoff(desk, probe, compat, observe, record):
    app = 'org.example.Gtk3Handoff'
    desktop_id = app + '.desktop'
    install_fixture_entry(desk.run/'data', desktop_id, app,
                          ['/usr/bin/python3', probe, app, compat, 'handoff'], visible=True)
    desk.request_app(desktop_id)

    def launch():
        state = SESSION['read'](desk.run/'application-service-state.json')
        return next((row for row in state.get('launches', []) if row['desktop_id'] == desktop_id), None)

    def bound():
        window, instance = desk.window(app), launch()
        if (window and window['active'] and window['buffer'] and instance and instance['state'] == 'running'
                and window['launch_instance_generation'] == instance['instance_generation']
                and window['id'] in instance['window_ids'] and instance['exit_code'] is None):
            return window, instance['pid']

    window, leader = wait(bound, 'a real GTK window inherits the original launch after helper exit')
    assert window['pid'] != leader == os.getsid(window['pid']) == os.getpgid(window['pid'])
    libraries = observe(window['pid'])
    desk.send('key', 'h')
    wait(lambda: (w := desk.window(app)) and w['id'] == window['id'] and w['title'] == app + ' h',
         'the successor receives the first key without a click')
    desk.send('key', 'Return')
    wait(lambda: not desk.window(app) and launch()['state'] == 'exited'
         and not Path('/proc', str(leader)).exists(), 'closing the GUI retires and reaps the launcher')
    record('a GUI outlives its successful launcher, accepts input and closes cleanly', libraries=libraries)


def verify(desk, runtime, record, product_root=ROOT):
    run, session = desk.run, desk.session
    probe = run / 'gtk3-runtime-probe.py'
    probe.write_text(PROBE)
    compat = product_root / '.local/compat/usr'
    def observe(pid):
        paths = set()
        for line in Path(f'/proc/{pid}/maps').read_text().splitlines():
            columns = line.split(maxsplit=5)
            if len(columns) == 6 and columns[5].startswith('/'):
                paths.add(Path(columns[5]))
        matches = {}
        for library in LIBRARIES:
            mapped, = (p for p in paths if p.name.startswith(library))
            info = {'path': str(mapped), 'sha256': hashlib.sha256(mapped.read_bytes()).hexdigest()}
            if runtime:
                assert mapped == Path(runtime['libdir']) / library
                assert info['sha256'] == runtime['libraries'][library]
            else:
                assert mapped.is_relative_to('/usr/lib')
            matches[library] = info
        return matches

    sample = wait(lambda: next((window for window in desk.state()['windows']
                               if window['pid'] == session['gtk_pid'] and window['mapped']
                               and window['buffer']), None), 'GTK3 sample committed a buffer')
    record('the session GTK3 sample maps the selected pair of libraries', libraries=observe(sample['pid']))
    handoff(desk, probe, compat, observe, record)
    bus = ('/usr/bin/busctl', session['dbus_address'])
    for mode in ('exec', 'bus', 'legacy', 'forward', 'early', 'welcome'):
        app = f'org.luma.Gtk3Runtime.{mode}'
        command = ['/usr/bin/python3', str(probe), app, str(compat), mode]
        desktop_id = app + '.desktop'
        data = run / 'data'
        activation = {}
        if mode != 'exec':
            if mode in ('forward', 'early'):
                shim = run / 'forward-to-service.py'
                shim.write_text(FORWARD)
                install_fixture_entry(data, desktop_id, app,
                    ['/usr/bin/python3', shim, ROOT/'scripts', app, mode], visible=True)
            else:
                entry = data / 'applications' / desktop_id
                entry.write_text(f'[Desktop Entry]\nType=Application\nName={app}\nDBusActivatable=true\n')
            service = data / 'dbus-1/services' / (app + '.service')
            service.write_text(f'[D-BUS Service]\nName={app}\nExec={shlex.join(command)}\n')
            assert bus_call(bus, time.monotonic() + 3, DAEMON, 'NameHasOwner', 's', app) == ['b', 'false']
        else:
            install_fixture_entry(data, desktop_id, app, command, visible=True)
        surface_id = app if mode in ('exec', 'bus', 'welcome') else 'gtk3-'+mode
        if mode == 'welcome':
            window = welcome(desk, app)
            record('a cold GTK 3 service accepts keys in its welcome dialog then in its parent')
        elif mode == 'early':
            desk.request_app(desktop_id)

            def exited():
                state = SESSION['read'](run/'application-service-state.json')
                return next((item for item in state.get('launches', []) if item['desktop_id'] == desktop_id
                             and item['execution_state'] == 'exited' and item['exit_code'] == 0), None)

            wait(exited, 'the forwarding helper exited successfully before the service presents')
            wait((run/'present-entered').is_file, 'GTK received the forwarded activation')
            assert desk.window(surface_id) is None
            (run/'allow-present').touch()
            window = wait(lambda: next((w for w in desk.state()['windows'] if w['app_id'] == surface_id
                                       and w['mapped'] and w['buffer']), None), 'unblocked GTK service mapped')
        else:
            window = desk.open_app(app, surface_id, desktop_id=desktop_id)
        # Mapping can precede the bus owner's reply. Check the foreground
        # result before a subsequent Launcher click supersedes this request.
        wait(lambda: (w := desk.window(surface_id)) and w['id'] == window['id'] and w['active'],
             f'the requested GTK {mode} window becomes active')
        if mode != 'exec':
            owner = bus_call(bus, time.monotonic() + 3, DAEMON, 'GetConnectionUnixProcessID', 's', app)
            assert owner == ['u', str(window['pid'])], owner
            activation = {'cold_dbus_name': app, 'owner_pid': window['pid']}
            if mode in ('forward', 'early'):
                assert desk.window(surface_id)['launch_instance_generation'] is None
                record('a forwarded token activates the exact GTK service without transferring process ownership'
                       + (' after helper exit' if mode == 'early' else ''))
            if mode == 'legacy':
                def bound_and_focused():
                    current = desk.window(surface_id)
                    return (current and current['id'] == window['id'] and current['active']
                            and current['launch_instance_generation']
                            and any(a['id'] == current['application'] and a['desktop_id'] == desktop_id
                                    and a['identity_source'] == 'session_launch' for a in desk.state()['applications']))
                wait(bound_and_focused, 'GTK program name differs from its verified D-Bus ID')
                record('a GTK 3 D-Bus window with a distinct program name is visible, focused and grouped')
        record(f'a real Launcher {mode} application maps the selected pair of libraries',
               libraries=observe(window['pid']), **activation)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gtk3', choices=['system', 'luma'])
    parser.add_argument('--headless', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'))
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='gtk3-runtime-', dir=ROOT / '.local/verification'))
    print(base, flush=True)
    home, run = base / 'home', base / 'live'
    home.mkdir(mode=0o700)
    refs = tuple(map(Path, ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')))
    identities = [path_identity(path) for path in refs]
    result = dict(passed=False, gtk3=args.gtk3 or 'default', checks=[])
    product_root, launcher, bundle = ROOT, None, None
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product_root, bundle = releases.validate(name)
        launcher = ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
        result['installed_bundle'] = dict(name=name, commit=bundle['commit'], profile=bundle['profile'])
    sources = ['scripts/run-session.py', 'scripts/gtk3_runtime.py']
    if (product_root/'scripts/bootstrap-gtk3.sh').is_file():
        sources.append('scripts/bootstrap-gtk3.sh')
    sources += [str(path.relative_to(product_root)) for path in sorted((product_root/'dependencies/gtk3').iterdir())]
    result['source_sha256'] = {name: hashlib.sha256((product_root/name).read_bytes()).hexdigest() for name in sources}
    result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

    def record(name, **fields):
        result['checks'].append(dict(name=name, **fields))
        print(name, flush=True)

    try:
        flags = ['--with-gtk'] + (['--gtk3', args.gtk3] if args.gtk3 else [])
        if args.headless:
            flags.append('--headless')
        if args.profile:
            flags.extend(['--profile', args.profile])
        with SESSION['launch'](run, home, None, demo=False, remote=args.headless, extra_args=flags,
                               session_root=product_root, launcher=launcher) as (process, session):
            runtime = session['gtk3_runtime']
            expect_luma = args.gtk3 == 'luma' or (args.gtk3 is None and bundle is not None and 'gtk3' in bundle)
            assert (runtime is not None) == expect_luma
            if bundle and runtime:
                assert Path(runtime['libdir']).is_relative_to(product_root)
                assert runtime['libraries']==bundle['gtk3']['libraries']
            result['compositor_sha256'] = session['compositor_build']['sha256']
            result['gtk3_runtime'] = runtime
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.headless else None
                try:
                    verify(SESSION['Desktop'](run, session, control, remote), runtime, record, product_root)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in refs] == identities
        record('the private session exits with the reference display intact')
        if bundle:
            assert releases.validate(name)[1] == bundle
            result['installed_bundle']['sealed_after_run'] = True
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
