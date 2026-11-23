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
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
EXIT = runpy.run_path(str(ROOT/'scripts/verify-core-session-exit.py'))
HELPERS = LOCK['HELPERS']
FILES = 'org.luma.Files'
BLACK = ((0, 0),) * 3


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


def protected_recovery(base, binary, remote_input, record, options, built):
    run, home, profile, commands = (base/name for name in ('run', 'home', 'profile', 'commands'))
    home.mkdir(parents=True, mode=0o700)
    commands.mkdir(mode=0o700)
    target = home/'Before'
    target.mkdir()
    locker = base/'locker'
    locker.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
    locker.chmod(0o700)
    flags = ('--recover-core', '--session-locker', str(locker), '--with-x11')

    with HELPERS['launch'](run, home, profile, remote=remote_input, restore_apps=True,
                           demo=False, extra_args=flags, **options) as (process, first), ExitStack() as pids:
        assert first['core_recovery']['generation'] == 1 and first['session_pid'] == process.pid
        built(first, options)
        first_dir = Path(first['run_directory'])
        old_remote, old_token, old_cookie = None, None, None
        old_core = pidfd(pids, first['compositor_pid'])
        old_shell = pidfd(pids, first['shell_pid'])
        old_xwayland = pidfd(pids, first['xwayland_pid'])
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
            desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
            wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'initial Core locks')
            wait(lambda: (commands/'locked').is_file(), 'initial client receives the locked event')
            old_locker = int((commands/'pid').read_text())
            locker_descriptor = pidfd(pids, old_locker)
            (commands/'locked').unlink()
            signal.pidfd_send_signal(old_core, signal.SIGKILL)

        second = ready(process, run, 2)
        built(second, options)
        second_dir = Path(second['run_directory'])
        assert second['session_pid'] == first['session_pid'] and second['session_start_ticks'] == first['session_start_ticks']
        assert second['runtime'] != first['runtime'] and second_dir != first_dir
        assert not Path(first['runtime']).exists()
        assert HELPERS['read'](first_dir/'session.json')['session_status'] == 'failed'
        assert HELPERS['read'](first_dir/'session.json')['session_failure']['component'] == 'compositor'
        for descriptor in (old_core, old_shell, old_xwayland, locker_descriptor):
            wait(lambda: select.select([descriptor], [], [], 0)[0], 'old Core, Shell, XWayland and locker retired')
        assert second['xwayland_pid'] != first['xwayland_pid']
        assert second['xwayland_authority'] != first['xwayland_authority']
        try:
            lease = SessionProfile(profile, existing=True)
        except RuntimeError as error:
            assert 'already in use' in str(error)
        else:
            lease.close()
            raise AssertionError('running recovery supervisor released its profile lease')
        record('real Core failure retires the old processes and advances the same profile owner to a fresh generation')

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


def circuit(base, record, options, built):
    run, home, profile = (base/name for name in ('run', 'home', 'profile'))
    home.mkdir(parents=True, mode=0o700)
    with HELPERS['launch'](run, home, profile, demo=False, extra_args=('--recover-core',),
                           **options) as (process, first):
        current = first
        for generation, fault in ((1, signal.SIGSTOP), (2, signal.SIGKILL), (3, signal.SIGKILL)):
            built(current, options)
            with ControlClient(current['runtime']) as control:
                assert control.request('metrics')['session_lock'] == 'unlocked'
            with ExitStack() as stack:
                signal.pidfd_send_signal(pidfd(stack, current['compositor_pid']), fault)
            if generation < 3:
                current = ready(process, run, generation+1)
        assert process.wait(timeout=18) != 0
        terminal = HELPERS['read'](run/'session.json')
        assert terminal['session_status'] == 'failed' and terminal['core_recovery']['generation'] == 3
        assert HELPERS['read'](run/'generation-001/session.json')['session_failure']['reason'] == 'health_timeout'
        assert not (run/'generation-004').exists() and not Path(current['runtime']).exists()
        record('the existing watchdog recovers a stalled Core and the restart limit retires a crash loop')


def terminal_cases(base, record, options, built):
    home = base/'home'
    home.mkdir(parents=True, mode=0o700)
    for fault in ('display', 'stop'):
        run, profile = base/fault, base/(fault+'-profile')
        with HELPERS['launch'](run, home, profile, demo=False, extra_args=('--recover-core',),
                               **options) as (process, session), ExitStack() as stack:
            built(session, options)
            pid = (int(Path('/tmp/.X'+session['display'][1:]+'-lock').read_text())
                   if fault == 'display' else session['compositor_pid'])
            signal.pidfd_send_signal(pidfd(stack, pid), signal.SIGKILL)
            if fault == 'display':
                assert process.wait(timeout=18) != 0
                final = HELPERS['read'](run/'session.json')
                assert final['session_status'] == 'failed'
                assert final['session_failure']['component'] == 'display_backend'
                assert final['core_recovery']['generation'] == 1
                record('display backend loss remains terminal with automatic Core recovery enabled')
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
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    options = dict(session_root=ROOT)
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
    result = dict(passed=False, checks=[], core_builds=[])
    if bundle:
        result['bundle_commit'] = bundle['commit']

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
        protected_recovery(base/'native', binary, False, record, options, built)
        protected_recovery(base/'rfb', binary, True, record, options, built)
        circuit(base/'circuit', record, options, built)
        terminal_cases(base/'terminal', record, options, built)
        assert len(set(result['core_builds'])) == 1 and reference == EXIT['reference_display']()
        record('all attempts use isolated displays while the reference display is preserved')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
