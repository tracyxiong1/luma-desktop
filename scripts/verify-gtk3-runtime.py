#!/usr/bin/env python3
"""Check GTK3 library selection under the real Launcher and session bus."""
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
from control_client import ControlClient
from gtk3_runtime import LIBRARIES
from releasectl import Releases
from validation import path_identity, wait

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))

PROBE = """\
from ctypes import CDLL
import os
from pathlib import Path
import sys

application_id, compat, mode = sys.argv[1:]
compat = Path(compat)
sys.path.insert(0, str(compat / 'lib/python3/dist-packages'))
native = compat / 'lib/x86_64-linux-gnu'
os.environ['GI_TYPELIB_PATH'] = str(native / 'girepository-1.0')
CDLL(str(native / 'libgirepository-1.0.so.1'))
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gio, GLib, Gtk

GLib.set_prgname(application_id)
flags = Gio.ApplicationFlags.IS_SERVICE if mode == 'bus' else Gio.ApplicationFlags.FLAGS_NONE
app = Gtk.Application(application_id=application_id, flags=flags)

def present(application):
    window = application.get_active_window()
    if window is None:
        window = Gtk.ApplicationWindow(application=application, title=application_id)
        window.set_default_size(360, 180)
        window.add(Gtk.Label(label='GTK3 runtime'))
        window.show_all()
    window.present()

app.connect('activate', present)
raise SystemExit(app.run([sys.argv[0]]))
"""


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
    bus = ('/usr/bin/busctl', session['dbus_address'])
    for mode in ('exec', 'bus'):
        app = f'org.luma.Gtk3Runtime.{mode}'
        command = ['/usr/bin/python3', str(probe), app, str(compat), mode]
        desktop_id = app + '.desktop'
        data = run / 'data'
        activation = {}
        if mode == 'bus':
            entry = data / 'applications' / desktop_id
            entry.write_text(f'[Desktop Entry]\nType=Application\nName={app}\nDBusActivatable=true\n')
            service = data / 'dbus-1/services' / (app + '.service')
            service.write_text(f'[D-BUS Service]\nName={app}\nExec={shlex.join(command)}\n')
            assert bus_call(bus, time.monotonic() + 3, DAEMON, 'NameHasOwner', 's', app) == ['b', 'false']
        else:
            install_fixture_entry(data, desktop_id, app, command, visible=True)
        window = desk.open_app(app, app)
        if mode == 'bus':
            owner = bus_call(bus, time.monotonic() + 3, DAEMON, 'GetConnectionUnixProcessID', 's', app)
            assert owner == ['u', str(window['pid'])], owner
            activation = {'cold_dbus_name': app, 'owner_pid': window['pid']}
        record(f'a real Launcher {mode} application maps the selected pair of libraries',
               libraries=observe(window['pid']), **activation)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gtk3', choices=['system', 'luma'])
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
        with SESSION['launch'](run, home, None, demo=False, extra_args=flags,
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
                verify(SESSION['Desktop'](run, session, control), runtime, record, product_root)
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
