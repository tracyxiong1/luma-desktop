#!/usr/bin/env python3
"""Exercise an X11 menu advertised exclusively through the session Registrar."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile

from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def registrar_pid(owner, environment, product):
    reply = subprocess.check_output([
        'dbus-send', '--session', '--print-reply=literal', '--reply-timeout=1000',
        '--dest=org.freedesktop.DBus', '/org/freedesktop/DBus',
        'org.freedesktop.DBus.GetConnectionUnixProcessID', 'string:'+owner,
    ], env=environment, text=True, timeout=3)
    pid = int(reply.split()[-1])
    proc = Path('/proc', str(pid))
    assert proc.joinpath('cwd').resolve(strict=True) == product
    assert b'scripts/appmenu_registrar.py' in proc.joinpath('cmdline').read_bytes().split(b'\0')
    return pid


def exercise(desk, directory, environment, record, *, recovery=False, registrar_recovery=False, product=ROOT):
    def window():
        return next((w for w in desk.state()['windows'] if w['mapped'] and w['visible']
                     and (w.get('x11_owner') or {}).get('pid') == process.pid), None)

    def panel():
        return SESSION['read'](desk.run/'shell-state.json').get('top_panel', {})

    def menu():
        return panel().get('application_menu', {})

    def actions():
        path = directory/'actions.json'
        return json.loads(path.read_text()) if path.is_file() else []

    def registrar(method, xid, *args):
        return subprocess.run([
            'dbus-send', '--session', '--print-reply', '--reply-timeout=3500',
            '--dest=com.canonical.AppMenu.Registrar', '/com/canonical/AppMenu/Registrar',
            'com.canonical.AppMenu.Registrar.'+method, f'uint32:{xid}', *args,
        ], env=environment, capture_output=True, text=True, timeout=5)

    def registrar_owner():
        reply = subprocess.run([
            'dbus-send', '--session', '--print-reply', '--reply-timeout=1000',
            '--dest=org.freedesktop.DBus', '/org/freedesktop/DBus',
            'org.freedesktop.DBus.GetNameOwner', 'string:com.canonical.AppMenu.Registrar',
        ], env=environment, capture_output=True, text=True, timeout=3)
        return next((line.split('"')[1] for line in reply.stdout.splitlines() if 'string "' in line), None)

    def menu_entry(label):
        return menu().get('visible') and any(row['label'] == label for row in menu().get('entries', []))

    def focus(w):
        if not w['active']:
            desk.send('mousemove', w['x']+w['width']//2, w['y']+w['height']//2, 'click', 1)
            wait(lambda: (target := window()) and target['id'] == w['id'] and target['active'],
                 'the private X11 window receives real pointer focus')

    def open_menu(label):
        wait(lambda: menu_entry(label), f'the Registrar-only menu exposes {label}')
        bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')
        desk.click(bar, menu()['button'])
        wait(lambda: menu().get('opened') and menu().get('focused') and not menu().get('preparing'),
             'the original menu receives keyboard focus')

    sequence = 0

    def instruct(operation, **fields):
        nonlocal sequence
        sequence += 1
        path = directory/'request.json'
        signal = path.with_suffix('.tmp')
        signal.write_text(json.dumps(dict(id=sequence, operation=operation, **fields)))
        signal.replace(path)
        def replied():
            reply = SESSION['read'](directory/'response.json')
            return reply if reply.get('id') == sequence else None
        result = wait(replied, operation+' reaches the X11 peer')
        assert 'error' not in result, result

    def start_probe(directory):
        with (directory/'probe.log').open('wb') as log:
            probe = subprocess.Popen(['/usr/bin/python3', str(product/'tests/clients/registrar_menu_probe.py'),
                                      str(directory)], env=environment, stdout=log, stderr=subprocess.STDOUT)
        processes.callback(stop_probe, probe)
        return probe

    def stop_probe(probe):
        if probe.poll() is None:
            probe.terminate()
            probe.wait(timeout=5)

    with ExitStack() as processes:
        process = start_probe(directory)
        original = wait(lambda: window() or (process.poll() is not None and {'failed': True}),
                        'the original X11 window has a Core owner proof')
        assert 'failed' not in original, (directory/'probe.log').read_text()
        xid = original['x11_id']
        assert not original.get('dbus_menu') and not original.get('gtk_menu')
        registered = registrar('GetMenuForWindow', xid)
        assert registered.returncode == 0 and 'object path "/Menu"' in registered.stdout
        record('the mapped X11 window registered before mapping and exported no window menu property')

        focus(original)
        open_menu('Original action')
        desk.send('key', 'Return')
        wait(lambda: actions() == [['/Menu', 1]] and not menu().get('opened'), 'the original exporter got one action')
        record('the top bar invokes the original Registrar-only DBusMenu action')

        if registrar_recovery:
            owner = registrar_owner()
            assert owner is not None
            original_session = SESSION['read'](desk.run/'session.json')
            original_pid = registrar_pid(owner, environment, product)
            peer = os.pidfd_open(original_pid)
            processes.callback(os.close, peer)
            open_menu('Original action')
            desk.send('keydown', 'Return')
            try:
                signal.pidfd_send_signal(peer, signal.SIGKILL)
                replacement = wait(lambda: candidate if (candidate := registrar_owner()) != owner else None,
                                   'the private bus gets a replacement Registrar owner')
                assert registrar_pid(replacement, environment, product) != original_pid
                wait(lambda: not menu().get('opened') and menu_entry('Original action'),
                     'the new Registrar restores the original menu and closes the old popup')
                assert 'object path "/Menu"' in registrar('GetMenuForWindow', xid).stdout
                assert window()['id'] == original['id'] and window()['x11_owner'] == original['x11_owner']
                open_menu('Original action')
            finally:
                desk.send('keyup', 'Return')
            assert actions() == [['/Menu', 1]]
            desk.send('key', 'Return')
            wait(lambda: actions() == [['/Menu', 1], ['/Menu', 1]] and not menu().get('opened'),
                 'a fresh action reaches the original exporter and closes the menu')
            current = SESSION['read'](desk.run/'session.json')
            for field in ('compositor_pid', 'shell_pid', 'xwayland_pid', 'xwayland_generation'):
                assert current[field] == original_session[field], field
            if desk.remote:
                lease = desk.control.request('remote_input_status')['remote_input']
                assert lease['phase'] == 'active' and lease['browser_lease'] == desk.remote.lease
            record('the replacement Registrar restores the unchanged window and exporter without replaying the held key')

            # Freeze the public endpoint while the independent registry watches
            # this application's X11 resource get destroyed and recycled.
            with ExitStack() as paused:
                peer = os.pidfd_open(registrar_pid(replacement, environment, product))
                paused.callback(os.close, peer)
                signal.pidfd_send_signal(peer, signal.SIGSTOP)
                try:
                    instruct('recreate')
                    wait(lambda: (target := window()) and target['id'] != original['id'] and target['x11_id'] == xid,
                         'the original exporter maps a replacement resource at the same XID')
                finally:
                    signal.pidfd_send_signal(peer, signal.SIGKILL)
            wait(lambda: candidate if (candidate := registrar_owner()) != replacement else None,
                 'the bus gets a second replacement Registrar')
            assert 'string ""' in registrar('GetMenuForWindow', xid).stdout
            wait(lambda: not menu().get('visible'), 'the registration is gone for the recycled XID')
            instruct('register', path='/Menu')
            assert 'object path "/Menu"' in registrar('GetMenuForWindow', xid).stdout
            assert actions() == [['/Menu', 1], ['/Menu', 1]]
            record('a window destroyed while the public Registrar is unavailable loses its registration even after XID reuse')
            return

        if recovery:
            owner = registrar_owner()
            assert owner is not None
            original_session = SESSION['read'](desk.run/'session.json')
            server = os.pidfd_open(original_session['xwayland_pid'])
            processes.callback(os.close, server)
            open_menu('Original action')
            desk.send('keydown', 'Return')
            directory_before = directory
            old_probe = process
            try:
                signal.pidfd_send_signal(server, signal.SIGKILL)

                def replacement():
                    current = SESSION['read'](desk.run/'session.json')
                    return current if (current.get('xwayland_status') == 'running'
                                       and current['xwayland_generation'] > original_session['xwayland_generation']) else None

                new_session = wait(replacement, 'XWayland has restarted within the original session')
                assert new_session['compositor_pid'] == original_session['compositor_pid']
                assert new_session['shell_pid'] == original_session['shell_pid']
                assert old_probe.poll() is None, 'the old exporter still owns its D-Bus connection'
                wait(lambda: not menu().get('opened') and not menu().get('visible'), 'the old popup has closed')
                assert registrar_owner() == owner, 'XWayland loss retired the live Registrar D-Bus owner'
                removed = registrar('GetMenuForWindow', xid)
                assert removed.returncode == 0 and 'string ""' in removed.stdout
                record('the Registrar stays on the same bus and clears old X11 registrations while their exporters live')

                directory = directory_before.parent/'replacement-probe'
                directory.mkdir(mode=0o700)
                process = start_probe(directory)
                new = wait(lambda: window() or (process.poll() is not None and {'failed': True}),
                           'the replacement X11 window with its actual owner')
                assert 'failed' not in new, (directory/'probe.log').read_text()
                assert new['id'] != original['id'] and int(new['xwayland_generation']) == new_session['xwayland_generation']
                focus(new)
                open_menu('Original action')
            finally:
                desk.send('keyup', 'Return')
            assert not actions()
            assert json.loads((directory_before/'actions.json').read_text()) == [['/Menu', 1]]
            desk.send('key', 'Return')
            wait(lambda: actions() == [['/Menu', 1]], 'a fresh action reaches the new exporter')
            if desk.remote:
                lease = desk.control.request('remote_input_status')['remote_input']
                assert lease['phase'] == 'active' and lease['browser_lease'] == desk.remote.lease
            record('the original Shell opens the new Registrar menu and a fresh key invokes its action once')
            return

        rejected = registrar('RegisterWindow', xid, 'objpath:/Replacement')
        assert rejected.returncode != 0 and 'AccessDenied' in rejected.stderr
        assert 'object path "/Menu"' in registrar('GetMenuForWindow', xid).stdout
        record('an unrelated process cannot replace the menu from its own D-Bus connection')

        open_menu('Original action')
        desk.send('keydown', 'Return')
        try:
            instruct('register', path='/Replacement')
            wait(lambda: not menu().get('opened') and menu_entry('Replacement action'),
                 'registration replacement withdraws the original popup')
        finally:
            desk.send('keyup', 'Return')
        assert actions() == [['/Menu', 1]]
        open_menu('Replacement action')
        desk.send('key', 'Return')
        wait(lambda: actions() == [['/Menu', 1], ['/Replacement', 1]], 'one fresh action reaches the replacement')
        record('a held key cannot activate a replacement endpoint, but a fresh key can')

        open_menu('Replacement action')
        instruct('unregister')
        wait(lambda: not menu().get('opened') and not menu().get('visible'), 'explicit unregister removes the menu')
        assert 'string ""' in registrar('GetMenuForWindow', xid).stdout
        instruct('register', path='/Menu')
        open_menu('Original action')
        record('unregister removes the current popup and late re-registration restores menu access')

        desk.send('keydown', 'Return')
        try:
            instruct('recreate')
            new = wait(lambda: target if (target := window()) and target['id'] != original['id']
                       and target['x11_id'] == xid else None,
                       'the same X11 process maps the same numeric ID as a new window')
            wait(lambda: not menu().get('opened') and not menu().get('visible'),
                 'the destroyed registration cannot move to the replacement window')
            assert 'string ""' in registrar('GetMenuForWindow', xid).stdout
        finally:
            desk.send('keyup', 'Return')
        assert actions() == [['/Menu', 1], ['/Replacement', 1]]
        focus(new)
        instruct('register', path='/Menu')
        open_menu('Original action')
        desk.send('key', 'Return')
        wait(lambda: actions() == [['/Menu', 1], ['/Replacement', 1], ['/Menu', 2]],
             'only a fresh registration enables input for the new resource')
        record('destroy and same-process XID reuse require a fresh registration and a fresh key')

        open_menu('Original action')
        instruct('disconnect')
        wait(lambda: not menu().get('opened') and not menu().get('visible'), 'exporter disconnect removes the menu')
        assert window()['id'] == new['id'] and process.poll() is None
        assert 'string ""' in registrar('GetMenuForWindow', xid).stdout
        record('the menu is withdrawn when its D-Bus peer exits with the X11 window still mapped')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--xwayland-recovery', action='store_true')
    modes.add_argument('--registrar-recovery', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, launch, package = ROOT, None, None
    if args.installed_bundle:
        from releasectl import Releases

        releases = Releases(Path(args.installed_bundle[0]))
        name = args.installed_bundle[1]
        product, package = releases.validate(name)
        launch = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                  'launch', '--bundle', name, '--']
        check_core = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_compositor']
    base = Path(tempfile.mkdtemp(prefix='registrar-appmenu-', dir=ROOT/'.local/verification'))
    run, home, probe = base/'session', base/'home', base/'probe'
    home.mkdir(mode=0o700)
    probe.mkdir(mode=0o700)
    reference = Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')
    before = [path_identity(path) for path in reference]
    sources = ('scripts/verify-registrar-application-menu.py', 'tests/clients/registrar_menu_probe.py',
               'tests/clients/x11_startup_probe.py', 'scripts/x11_test_client.py', 'scripts/appmenu_registrar.py',
               'scripts/appmenu_supervision.py', 'scripts/dbus_menu_worker.py', 'scripts/gtk_menu_worker.py',
               'scripts/preference_watch.py',
               'scripts/run-session.py', 'scripts/x11_client_identity.py',
               'shell/gtk_menu.py', 'shell/main.py', 'shell/GtkApplicationMenu.qml')
    def fingerprints():
        return {path: hashlib.sha256((product/path).read_bytes()).hexdigest() for path in sources}

    result = dict(passed=False, remote=args.remote_input, recovery=args.xwayland_recovery,
                  registrar_recovery=args.registrar_recovery,
                  checks=[], source_sha256=fingerprints())

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        with SESSION['launch'](run, home, None, demo=False, remote=args.remote_input,
                               extra_args=['--with-x11', '--with-qt-appmenu'],
                               session_root=product, launcher=launch) as (launcher, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            compat = product/'.local/compat/usr/lib'
            environment = dict(os.environ, HOME=str(home), DISPLAY=session['xwayland_display'],
                               XAUTHORITY=session['xwayland_authority'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
                               PYTHONPATH=str(compat/'python3/dist-packages'),
                               GI_TYPELIB_PATH=str(compat/'x86_64-linux-gnu/girepository-1.0'),
                               LD_LIBRARY_PATH=str(compat/'x86_64-linux-gnu'))
            if package:
                check_core(session, product, package)
                peer = (run/'appmenu-registrar.log').read_text().splitlines()[0].removeprefix('READY ')
                pid = registrar_pid(peer, environment, product)
                result['installed_bundle'] = dict(commit=package['commit'], name=name, registrar_pid=pid)
                record('the live Registrar and Core both come from the installed package')
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), probe, environment, record,
                             recovery=args.xwayland_recovery, registrar_recovery=args.registrar_recovery,
                             product=product)
                finally:
                    if remote:
                        remote.close(control)
        assert launcher.returncode == 0 and before == [path_identity(path) for path in reference]
        assert result['source_sha256'] == fingerprints()
        if package:
            assert releases.validate(name)[1] == package
            result['installed_bundle']['sealed_after_run'] = True
        record('the isolated session shuts down with the reference display intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
