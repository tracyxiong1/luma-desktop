#!/usr/bin/env python3
"""Exercise opt-in Core recovery, held profiles and protected replacement frames."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import shlex
import signal
import subprocess
import tempfile
from urllib.parse import parse_qs, urlsplit

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, pin_paths, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
EXIT = runpy.run_path(str(ROOT/'scripts/verify-core-session-exit.py'))
LAYOUT = runpy.run_path(str(ROOT/'scripts/verify-window-layout-recovery.py'))
DBUS = runpy.run_path(str(ROOT/'scripts/verify-session-bus.py'))
HELPERS = LOCK['HELPERS']
FILES = 'org.luma.Files'
BLACK = ((0, 0),) * 3


def source_hashes():
    paths = (Path(__file__), ROOT/'scripts/core_recovery.py', ROOT/'scripts/verify-session-lock.py',
             ROOT/'scripts/verify-core-session-exit.py', ROOT/'scripts/sessionctl.py',
             ROOT/'scripts/verify-session-bus.py', ROOT/'tests/clients/dbus_service_probe.py')
    return LAYOUT['sources']() | {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                                 for path in paths}


def ready(process, run, generation):
    def current():
        if process.poll() is not None:
            raise AssertionError('recovery supervisor exited before publishing a ready generation')
        state = HELPERS['read'](run/'session.json')
        return state if (state.get('session_status') == 'running' and state.get('shell_status') == 'running'
                         and state['core_recovery']['generation'] == generation) else None
    return wait(current, f'Core generation {generation} is ready', 45)


def pidfd(stack, pid):
    descriptor = os.pidfd_open(pid)
    stack.callback(os.close, descriptor)
    return descriptor


def private_display(session):
    backend = HELPERS['read'](Path(session['run_directory'])/'backend-display.json')
    assert session['display'] == f":{backend['display']}"
    stat = Path(f"/proc/{backend['server_pid']}/stat").read_text().rsplit(') ', 1)[1].split()
    assert int(stat[1]) == session['session_pid']
    return backend


def submit_fullscreen_exit(desk, window, journal, stack, remote_input):
    previous_layout = dict(tile='right') if remote_input else dict(maximized=True)
    operation = 'tile_right' if remote_input else 'maximize'
    LAYOUT['action'](desk, window, operation)
    LAYOUT['mode'](desk, window['id'], **previous_layout)
    LAYOUT['action'](desk, window, 'fullscreen')
    fullscreen = LAYOUT['mode'](desk, window['id'], maximized=not remote_input, fullscreen=True)
    expected = dict(base={'tiled': 'right'} if remote_input else 'maximized', fullscreen=True)
    LAYOUT['checkpoint'](desk, journal, 1, expected)
    saved = journal.read_bytes()

    stack.enter_context(LAYOUT['pause_files'](window['pid']))
    reply = LAYOUT['action'](desk, fullscreen, 'unfullscreen')['window_action']
    assert reply['action_state'] == 'submitted', reply
    return fullscreen, saved, previous_layout


def pending_fullscreen_exit(desk, fullscreen, journal, saved):
    state = LAYOUT['files'].by_id(desk.control, fullscreen['id'])
    fields = ('pid', 'window_generation', 'workspace', 'maximized', 'fullscreen', 'tile',
              'x', 'y', 'width', 'height', 'buffer')
    assert state['layout_pending'] and all(state[field] == fullscreen[field] for field in fields), state
    assert journal.read_bytes() == saved


def protected_recovery(base, binary, remote_input, fault, record, options, built):
    run, home, profile, commands = (base/name for name in ('run', 'home', 'profile', 'commands'))
    home.mkdir(parents=True, mode=0o700)
    commands.mkdir(mode=0o700)
    target = home/'Before'
    target.mkdir()
    locker = base/'locker'
    locker.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
    locker.chmod(0o700)
    flags = ('--recover-core', '--session-locker', str(locker), '--with-x11')
    layout_journal = profile/'state/window-placements.json'
    layout = None
    bus_probe = base/'bus-probe.json'
    if fault == 'session_bus':
        SessionProfile(profile).close()
        DBUS['service_entry'](profile/'data', DBUS['PROFILE_SERVICE'], bus_probe)
        options = dict(options, extra_env={'PYTHONPATH': str(DBUS['verify_dbus_runtime']())})

    def bus_service(session):
        address = session['dbus_address']
        name = DBUS['PROFILE_SERVICE']
        daemon = DBUS['daemon']
        bus_id = daemon(address, 'GetId')
        assert daemon(address, 'NameHasOwner', 's', name) == 'b false'
        bus_probe.unlink(missing_ok=True)
        assert DBUS['call'](address, name, '/'+name.replace('.', '/'), 'org.freedesktop.Application',
                            'Activate', 'a{sv}', '0') == ''
        report = HELPERS['read'](bus_probe)
        assert report['pid'] == int(daemon(address, 'GetConnectionUnixProcessID', 's', name).split()[1])
        assert report['group'] == session['dbus_pid'] and not report['control_token_present']
        assert report['environment']['XDG_RUNTIME_DIR'] == session['runtime']
        assert report['connections'] == dict(wayland=True, x11=True)
        return bus_id, report['pid']

    with HELPERS['launch'](run, home, profile, remote=remote_input, restore_apps=True,
                           demo=False, extra_args=flags, **options) as (process, first), ExitStack() as pids:
        assert first['core_recovery']['generation'] == 1 and first['session_pid'] == process.pid
        built(first, options)
        first_dir = Path(first['run_directory'])
        old_remote, old_token, old_cookie = None, None, None
        old_core = pidfd(pids, first['compositor_pid'])
        old_shell = pidfd(pids, first['shell_pid'])
        old_xwayland = pidfd(pids, first['xwayland_pid'])
        old_bus = pidfd(pids, first['dbus_pid'])
        backend = private_display(first)
        old_display = pidfd(pids, backend['server_pid'])
        old_paths = pids.enter_context(pin_paths(map(Path, backend['files'])))
        assert {str(path): identity for path, identity in old_paths.items()} == backend['files']
        owned = [old_core, old_shell, old_xwayland, old_display, old_bus]
        old_locker = None
        with ControlClient(first['runtime']) as control:
            first_epoch = control.epoch
            old_remote = RemoteInput(first, first_dir, control) if remote_input else None
            if old_remote:
                pids.callback(old_remote.socket.close)
                old_cookie = old_remote.cookie
                old_token = parse_qs(urlsplit((run/'remote-url').read_text().strip()).fragment)['token'][0]
                assert (run/'remote-url').read_bytes() == (first_dir/'remote-url').read_bytes()
            desk = HELPERS['Desktop'](first_dir, first, control, old_remote)
            window = desk.open_app('Files', FILES)
            activate_window_menu(control, first_dir, window['id'], desk.send)
            desk.send('key', 'ctrl+l', 'type', '--clearmodifiers', '--', str(target))
            wait(lambda: HELPERS['read'](run/'files-state.json').get('ui', {}).get('addressText') == str(target),
                 'real Files address typed')
            desk.send('key', 'Return')
            wait(lambda: HELPERS['read'](run/'files-state.json').get('path') == str(target),
                 'real Files navigates')
            wait(lambda: FILES+'.desktop' in HELPERS['read'](profile/'state/applications.json').get('applications', []),
                 'mapped Files profile saved')
            if fault == 'compositor':
                layout = submit_fullscreen_exit(desk, window, layout_journal, pids, remote_input)
            if fault == 'session_bus':
                assert control.request('metrics')['session_lock'] == 'unlocked'
                first_bus_id, old_service = bus_service(first)
                owned.append(pidfd(pids, old_service))
                record('the original unlocked desktop cold-starts a service on its private bus')
            else:
                desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
                wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'initial Core locks')
                wait(lambda: (commands/'locked').is_file(), 'initial client receives the locked event')
                old_locker = int((commands/'pid').read_text())
                owned.append(pidfd(pids, old_locker))
                (commands/'locked').unlink()
            if layout:
                fullscreen, saved, previous_layout = layout
                pending_fullscreen_exit(desk, fullscreen, layout_journal, saved)
            target_fd = {'compositor': old_core, 'display_backend': old_display, 'session_bus': old_bus}[fault]
            signal.pidfd_send_signal(target_fd, signal.SIGKILL)

        second = ready(process, run, 2)
        built(second, options)
        second_dir = Path(second['run_directory'])
        assert second['session_pid'] == first['session_pid'] and second['session_start_ticks'] == first['session_start_ticks']
        assert second['runtime'] != first['runtime'] and second_dir != first_dir
        assert not Path(first['runtime']).exists()
        failed = HELPERS['read'](first_dir/'session.json')
        assert failed['session_status'] == 'failed' and failed['session_failure']['component'] == fault
        assert failed['session_failure']['exit_code'] == -signal.SIGKILL
        if layout:
            assert layout_journal.read_bytes() == saved
            assert not Path('/proc', str(fullscreen['pid'])).exists()
        for descriptor in owned:
            wait(lambda: select.select([descriptor], [], [], 0)[0], 'the original display and session processes retired')
        assert all(path_identity(path) != identity for path, identity in old_paths.items())
        assert private_display(second)['server_pid'] != backend['server_pid']
        if fault == 'display_backend':
            cleanup = HELPERS['read'](first_dir/'backend-display-cleanup.json')
            assert cleanup['server_exit'] == -signal.SIGKILL and not cleanup['preserved']
            assert set(cleanup['removed'] + cleanup['already_gone']) == set(backend['files'])
        assert second['xwayland_pid'] != first['xwayland_pid']
        assert second['xwayland_authority'] != first['xwayland_authority']
        try:
            lease = SessionProfile(profile, existing=True)
        except RuntimeError as error:
            assert 'already in use' in str(error)
        else:
            lease.close()
            raise AssertionError('running recovery supervisor released its profile lease')
        record(f'{fault} failure retires the old processes and advances the same profile owner to a fresh generation')

        if old_remote:
            wait(lambda: not old_remote.socket.thread.is_alive(), 'the old authenticated websocket closes')
            assert second['remote_input_source'] != first['remote_input_source']
            assert EXIT['session_code'](second['remote']['url'], cookie=old_cookie) == 401
            assert EXIT['session_code'](second['remote']['url'], token=old_token) == 403
            assert (run/'remote-url').read_bytes() == (second_dir/'remote-url').read_bytes()
            record('the previous RFB lease, cookie and URL token cannot authenticate to the replacement')

        with ControlClient(second['runtime']) as control:
            assert control.epoch != first_epoch
            wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'replacement lock confirmed')
            assert int((commands/'pid').read_text()) != old_locker
            assert control.request('metrics')['presented_windows'] == []
            def frame():
                return capture(second['display'], second['xauthority'], second_dir/'protected.png',
                               second['host_window']).getextrema()
            assert frame() == BLACK
            client = RemoteInput(second, second_dir, control) if remote_input else None
            try:
                desk = HELPERS['Desktop'](second_dir, second, control, client)
                if client:
                    assert LOCK['REMOTE_STRIP'](client, 80, 384, 96, y=120).getextrema() == BLACK
                record('the replacement presents a protected frame before any local or remote desktop input')
                (commands/'draw').touch()
                wait(lambda: (commands/'painted').is_file(), 'new locker paints')
                colors = tuple((value, value) for value in LOCK['LOCK_COLOR'])
                wait(lambda: frame() == colors, 'replacement lock role reaches the actual output')
                if client:
                    wait(lambda: LOCK['REMOTE_STRIP'](client, 80, 384, 96, y=120).getextrema() == colors,
                         'replacement lock role reaches the authenticated RFB client')
                desk.send('key', 'z', 'Return')
                wait(lambda: (commands/'rejected').is_file(), 'new locker rejects the wrong credential')
                assert control.request('metrics')['presented_windows'] == []
                desk.send('key', 'a', 'Return')
                wait(lambda: (commands/'unlocked').is_file() and control.request('metrics')['session_lock'] == 'unlocked',
                     'only the replacement locker can unlock')
                restored = wait(lambda: current if (current := desk.window(FILES))
                                and current['pid'] != window['pid'] and target.name in current['title'] else None,
                                'restored Files reopens the persisted folder')
                wait(lambda: restored['id'] in control.request('metrics')['presented_windows'],
                     'restored Files is presented after unlock')
                if fault == 'session_bus':
                    bus_id, new_service = bus_service(second)
                    assert bus_id != first_bus_id and new_service != old_service
                    assert second['dbus_address'] != first['dbus_address']
                    destination = target/'After'
                    destination.mkdir()
                    LAYOUT['files'].activate(desk, restored)
                    desk.send('key', 'ctrl+l', 'type', '--clearmodifiers', '--', str(destination))
                    wait(lambda: HELPERS['read'](run/'files-state.json').get('ui', {}).get('addressText') == str(destination),
                         'the restored application receives real input')
                    desk.send('key', 'Return')
                    LAYOUT['application'].expect_tabs(run, [destination], 0)
                    record('the new bus activates a fresh service and the restored Files accepts real input')
                if layout:
                    restored = LAYOUT['mode'](desk, restored['id'], maximized=not remote_input, fullscreen=True)
                    assert layout_journal.read_bytes() == saved
                    record('automatic Core recovery presents the last committed fullscreen after unlock')
                    LAYOUT['action'](desk, restored, 'unfullscreen')
                    LAYOUT['mode'](desk, restored['id'], **previous_layout)
                    base_layout = {'tiled': 'right'} if remote_input else 'maximized'
                    LAYOUT['checkpoint'](desk, layout_journal, 1, dict(base=base_layout, fullscreen=False))
                    destination = target/'After'
                    destination.mkdir()
                    LAYOUT['files'].activate(desk, restored)
                    desk.send('key', 'ctrl+l', 'type', '--clearmodifiers', '--', str(destination))
                    wait(lambda: HELPERS['read'](run/'files-state.json').get('ui', {}).get('addressText') == str(destination),
                         'replacement Files receives the new folder address')
                    desk.send('key', 'Return')
                    LAYOUT['application'].expect_tabs(run, [destination], 0)
                    assert LAYOUT['files'].by_id(control, restored['id'])['pid'] == restored['pid']
                    record('fresh input exits to the saved underlying layout and navigates the replacement Files')
                wait(lambda: any(w['backend'] == 'x11' and w['pid'] == second['x11_pid'] and w['visible']
                                 for w in desk.state()['windows']), 'replacement XWayland presents its own client')
                record('after the new lock authorizes access the restored Files window shows its original folder')
            finally:
                if client:
                    client.close(control)
        HELPERS['command'](run, 'stop', session_root=options['session_root']).check_returncode()
        assert process.wait(timeout=18) == 0
        assert HELPERS['read'](run/'session.json')['session_status'] == 'stopped'
        assert not Path(second['runtime']).exists() and not (run/'remote-url').exists()
        assert not (run/'generation-003').exists()
        record('an operator stop retires the replacement and ends recovery without another Core')
        if fault == 'session_bus':
            return dict(input='authenticated RFB' if remote_input else 'native XTEST',
                        original_bus=first['dbus_pid'], replacement_bus=second['dbus_pid'],
                        original_service=old_service, replacement_service=new_service,
                        original_files=window['pid'], replacement_files=restored['pid'],
                        same_supervisor=first['session_pid'] == second['session_pid'],
                        old_bus_exit=failed['session_failure']['exit_code'])
        if layout:
            return dict(input='authenticated RFB' if remote_input else 'native XTEST',
                        underlying_layout=base_layout, journal_sha256=hashlib.sha256(saved).hexdigest(),
                        supervisor_pid=second['session_pid'], old_core=first['compositor_pid'],
                        new_core=second['compositor_pid'], exit_code=failed['session_failure']['exit_code'],
                        old_files=fullscreen['pid'], new_files=restored['pid'])


def circuit(base, record, options, built):
    run, home, profile = (base/name for name in ('run', 'home', 'profile'))
    home.mkdir(parents=True, mode=0o700)
    with HELPERS['launch'](run, home, profile, demo=False, extra_args=('--recover-core',),
                           **options) as (process, first):
        current = first
        for generation in range(1, 4):
            built(current, options)
            with ControlClient(current['runtime']) as control:
                assert control.request('metrics')['session_lock'] == 'unlocked'
            with ExitStack() as stack:
                target = {1: current['compositor_pid'], 2: private_display(current)['server_pid'],
                          3: current['dbus_pid']}[generation]
                fault = signal.SIGSTOP if generation == 1 else signal.SIGKILL
                signal.pidfd_send_signal(pidfd(stack, target), fault)
            if generation < 3:
                current = ready(process, run, generation+1)
        assert process.wait(timeout=18) != 0
        terminal = HELPERS['read'](run/'session.json')
        assert terminal['session_status'] == 'failed' and terminal['core_recovery']['generation'] == 3
        assert HELPERS['read'](run/'generation-001/session.json')['session_failure']['reason'] == 'health_timeout'
        for generation, component in ((2, 'display_backend'), (3, 'session_bus')):
            failed = HELPERS['read'](run/f'generation-{generation:03d}'/'session.json')
            assert failed['session_failure']['component'] == component
        assert not (run/'generation-004').exists() and not Path(current['runtime']).exists()
        record('Core, display and private bus failures share one bounded restart budget')


def terminal_cases(base, record, options, built):
    home = base/'home'
    home.mkdir(parents=True, mode=0o700)
    for fault in ('session_bus', 'stop'):
        run, profile = base/fault, base/(fault+'-profile')
        flags = () if fault == 'session_bus' else ('--recover-core',)
        with HELPERS['launch'](run, home, profile, demo=False, extra_args=flags,
                               **options) as (process, session), ExitStack() as stack:
            built(session, options)
            pid = session['dbus_pid'] if fault == 'session_bus' else private_display(session)['server_pid']
            signal.pidfd_send_signal(pidfd(stack, pid), signal.SIGKILL)
            if fault == 'session_bus':
                assert process.wait(timeout=18) != 0
                final = HELPERS['read'](run/'session.json')
                assert final['session_status'] == 'failed'
                assert final['session_failure']['component'] == 'session_bus'
                assert 'core_recovery' not in final
                record('session bus loss remains terminal without automatic recovery enabled')
            else:
                wait(lambda: HELPERS['read'](run/'session.json').get('session_status') == 'recovering',
                     'owner publishes the recovery transition')
                HELPERS['command'](run, 'stop', session_root=options['session_root']).check_returncode()
                assert process.wait(timeout=18) == 0
                assert HELPERS['read'](run/'session.json')['session_status'] == 'stopped'
                assert not (run/'generation-002/session.json').exists()
                record('operator stop during recovery prevents another published session')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--session-bus-only', choices=('native', 'rfb'), help='test only the requested private D-Bus recovery path')
    args = parser.parse_args()
    options = dict(session_root=ROOT, launcher=[str(ROOT/'scripts/run-session.sh'), '--profile', args.profile])
    product, bundle = ROOT, None
    if args.installed_bundle:
        from releasectl import Releases
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        options.update(session_root=product, launcher=[
            '/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
            'launch', '--bundle', name, '--',
        ])
    base = Path(tempfile.mkdtemp(prefix='core-recovery-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, checks=[], core_builds=[], source_sha256=source_hashes(), gpu_validation=False)
    result['product_recovery_sha256'] = hashlib.sha256((product/'scripts/core_recovery.py').read_bytes()).hexdigest()
    if bundle:
        result['bundle_commit'] = bundle['commit']
        result['bundle_payload_sha256'] = bundle['payload']['sha256']

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    def built(manifest, _options):
        proc = Path(f"/proc/{manifest['compositor_pid']}/exe")
        assert hashlib.sha256(proc.read_bytes()).hexdigest() == manifest['compositor_build']['sha256']
        if bundle:
            assert proc.resolve() == product/'target'/bundle['profile']/'luma-compositor'
        result['core_builds'].append(manifest['compositor_build']['sha256'])

    reference = EXIT['reference_display']()
    try:
        command = options.get('launcher', [str(ROOT/'scripts/run-session.sh')])
        invalid = subprocess.run([*command, '--recover-core'], capture_output=True, text=True, timeout=12)
        assert invalid.returncode == 2 and '--recover-core requires --session-profile' in invalid.stderr
        record('automatic recovery requires a private profile')
        binary, _ = LOCK['build_fixture'](base)
        def bus_case(kind):
            return protected_recovery(base/f'bus-{kind}', binary, kind == 'rfb', 'session_bus', record, options, built)

        if args.session_bus_only:
            result['session_bus'] = [bus_case(args.session_bus_only)]
        else:
            result['pending_layouts'] = [
                protected_recovery(base/'native', binary, False, 'compositor', record, options, built),
                protected_recovery(base/'rfb', binary, True, 'compositor', record, options, built),
            ]
            protected_recovery(base/'display-native', binary, False, 'display_backend', record, options, built)
            protected_recovery(base/'display-rfb', binary, True, 'display_backend', record, options, built)
            result['session_bus'] = [bus_case(kind) for kind in ('native', 'rfb')]
            circuit(base/'circuit', record, options, built)
            terminal_cases(base/'terminal', record, options, built)
        assert len(set(result['core_builds'])) == 1 and reference == EXIT['reference_display']()
        assert source_hashes() == result['source_sha256']
        result['reference_unchanged'] = True
        record('all attempts use isolated displays while the reference display is preserved')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
