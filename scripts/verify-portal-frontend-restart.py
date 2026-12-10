#!/usr/bin/env python3
"""Exercise live screenshot and file requests across actual portal process exits."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import signal
import sys
import tempfile
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from PIL import Image

from control_client import ControlClient
from validation import path_identity, portal_launch_is_queued, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
PORTAL = runpy.run_path(str(ROOT/'scripts/verify-screenshot-portal.py'))
SESSION = PORTAL['HELPERS']
FRONTEND, OBJECT = PORTAL['FRONTEND'], PORTAL['OBJECT']
DBUS = 'org.freedesktop.DBus'
DBUS_PATH = '/org/freedesktop/DBus'
FILE_CHOOSER = 'org.freedesktop.portal.FileChooser'
SCREENSHOT = PORTAL['INTERFACE']
Variant = PORTAL['Variant']


async def exercise(desk, folder, product, record, *, backend=False, upstream_frontend=None):
    session, run = desk.session, desk.run
    component = 'backend' if backend else 'frontend'
    service = PORTAL['BACKEND'] if backend else FRONTEND
    pid_field = f'portal_{component}_pid'
    images = Path(session['runtime'])/'screenshots'
    bus = await PORTAL['MessageBus'](bus_address=session['dbus_address'],
                                    negotiate_unix_fd=upstream_frontend is not None).connect()
    client = PORTAL['PortalClient'](bus)
    await client.init()

    def status():
        return SESSION['read'](run/'session.json')

    def active_window(app_id):
        window = desk.window(app_id)
        return window if window and window['active'] else None

    def retired(app_id):
        wait(lambda: not desk.window(app_id) and not SESSION['read'](run/'portal-state.json').get('requests'),
             'all windows and requests from the old portal frontend have retired')

    async def find_owner(name):
        pid, = await client.call(DBUS, DBUS_PATH, DBUS, 'GetConnectionUnixProcessID', 's', [name])
        proc = Path('/proc', str(pid))
        if name == FRONTEND:
            exe = proc.joinpath('exe').resolve(strict=True)
            if upstream_frontend:
                assert exe == upstream_frontend
            else:
                assert exe.name == 'xdg-desktop-portal' and exe.is_relative_to(product/'.local/portal-builds')
        else:
            assert proc.joinpath('cwd').resolve(strict=True) == product
            assert b'scripts/portal_backend.py' in proc.joinpath('cmdline').read_bytes().split(b'\0')
        assert int(proc.joinpath('stat').read_text().rsplit(') ', 1)[1].split()[1]) == session['session_pid']
        return pid

    async def settings():
        setting, = await client.call(FRONTEND, OBJECT, 'org.freedesktop.portal.Settings', 'Read',
                                     'ss', ['org.freedesktop.appearance', 'color-scheme'])
        return setting.value.value

    def terminate(pid):
        peer = os.pidfd_open(pid)
        try:
            signal.pidfd_send_signal(peer, signal.SIGKILL)
        finally:
            os.close(peer)

    async def replacement(previous):
        def replacement():
            current = status()
            return current if (current.get('portal_status') == 'running'
                               and current[pid_field] != previous[pid_field]) else None
        current = wait(replacement, 'the original session supervisor starts a new private portal owner', 18)
        assert current[pid_field] == await find_owner(service)
        restarts = f'portal_{component}_restarts'
        assert current[restarts] == previous[restarts] + 1
        assert current[f'portal_last_{component}_exit'] == -signal.SIGKILL
        other = 'portal_frontend_pid' if backend else 'portal_backend_pid'
        for field in (other, 'portal_permission_pid', 'compositor_pid', 'shell_pid'):
            assert current[field] == session[field], field
        if desk.remote:
            lease = desk.control.request('remote_input_status')['remote_input']
            assert lease['phase'] == 'active' and lease['browser_lease'] == desk.remote.lease

    async def replace(handle):
        previous, pid = status(), await find_owner(service)
        assert previous[pid_field] == pid and previous['portal_status'] == 'running'
        terminate(pid)
        await replacement(previous)
        if backend:
            code, values = await client.response(handle)
            assert code == 2 and (not values or
                                  (set(values) == {'uris'} and not values['uris'].value)), (code, values)

    async def screenshot(token):
        handle, = await client.call(FRONTEND, OBJECT, SCREENSHOT, 'Screenshot', 'sa{sv}',
                                    ['', {'handle_token': Variant('s', token)}])
        return handle

    async def save_file(token):
        handle, = await client.call(FRONTEND, OBJECT, FILE_CHOOSER, 'SaveFile', 'ssa{sv}', [
            '', 'Save recovery test',
            {'handle_token': Variant('s', token), 'current_name': Variant('s', 'recovered.txt'),
             'current_folder': Variant('ay', os.fsencode(folder)+b'\0')}])
        return handle

    async def open_uri(uri):
        handle, = await client.call(FRONTEND, OBJECT, 'org.freedesktop.portal.OpenURI', 'OpenURI', 'ssa{sv}',
                                    ['', uri, {'handle_token': Variant('s', 'uri_'+uuid4().hex)}])
        return handle

    def pause(peer, process):
        signal.pidfd_send_signal(peer, signal.SIGSTOP)
        wait(lambda: Path('/proc', str(process), 'stat').read_text().rsplit(') ', 1)[1].startswith('T '),
             'the owned portal peer is stopped', 3)

    async def queued_open_uri():
        previous = status()
        pid = await find_owner(service)
        frontend = await find_owner(FRONTEND)
        queued = portal_launch_is_queued(pid)
        launch_log = run/'application-authority.jsonl'
        opened = run.parent/'opened.jsonl'
        supervisor = session['session_pid']
        service_fd, front_fd = os.pidfd_open(supervisor), os.pidfd_open(frontend)
        try:
            try:
                pause(service_fd, supervisor)
                handle = await open_uri('https://example.invalid/backend-retired')
                wait(queued, 'the real OpenURI packet reaches the application service queue', 3)
                pause(front_fd, frontend)
                terminate(pid)
            finally:
                signal.pidfd_send_signal(service_fd, signal.SIGCONT)
            wait(lambda: 'The original portal request closed before delivery' in launch_log.read_text(),
                 'the application worker rejects a queued request from the dead backend', 4)
            assert not opened.exists()
        finally:
            signal.pidfd_send_signal(front_fd, signal.SIGCONT)
            os.close(front_fd)
            os.close(service_fd)
        assert await client.response(handle) == [2, {}]
        await replacement(previous)
        fresh = 'https://example.invalid/recovered'
        assert await client.response(await open_uri(fresh)) == [0, {}]
        wait(opened.is_file, 'the real handler received the fresh URI')
        rows = [json.loads(line) for line in opened.read_text().splitlines()]
        assert [row['uri'] for row in rows] == [fresh]
        record('a queued OpenURI from the dead backend cannot launch an app, and the fresh request reaches a real handler')

    async def queued_directory_reveal():
        async def reveal(path, token):
            with path.open('rb') as source:
                request = PORTAL['Message'](destination=FRONTEND, path=OBJECT,
                    interface='org.freedesktop.portal.OpenURI', member='OpenDirectory',
                    signature='sha{sv}', body=['', 0, {'handle_token': Variant('s', token)}],
                    unix_fds=[source.fileno()])
                reply = await asyncio.wait_for(bus.call(request), 6)
            assert reply.message_type == PORTAL['MessageType'].METHOD_RETURN, reply.body
            return reply.body[0]

        def registrations():
            rows = (run/'application-authority.jsonl').read_text().splitlines()
            return [row for row in map(json.loads, rows) if row.get('command') == 'worker_register_portal_instance']

        previous = status()
        frontend = await find_owner(FRONTEND)
        backend_pid = await find_owner(PORTAL['BACKEND'])
        assert (frontend, backend_pid) == (previous['portal_frontend_pid'], previous['portal_backend_pid'])
        queued = portal_launch_is_queued(backend_pid)
        first, fresh = folder/'interrupted.txt', folder/'reopened.txt'
        first.touch()
        fresh.touch()
        token = 'reveal_'+uuid4().hex
        before = registrations()
        supervisor = session['session_pid']
        with os.fdopen(os.pidfd_open(supervisor), 'rb') as worker, \
                os.fdopen(os.pidfd_open(frontend), 'rb') as owner:
            try:
                pause(worker.fileno(), supervisor)
                handle = await reveal(first, token)
                wait(queued, 'the real FileManager1 handoff reaches the application worker', 3)
                signal.pidfd_send_signal(owner.fileno(), signal.SIGKILL)
                poller = select.poll()
                poller.register(owner.fileno(), select.POLLIN)
                assert poller.poll(3000), 'the original private frontend did not exit'
            finally:
                signal.pidfd_send_signal(worker.fileno(), signal.SIGCONT)
        await replacement(previous)
        wait(lambda: 'The original portal request closed before delivery' in
             (run/'application-authority.jsonl').read_text(), 'the worker rejects the original caller lifetime', 4)
        assert registrations() == before and not desk.window('org.luma.Files')
        assert handle not in client.replies
        record('a real queued directory reveal is discarded after the original frontend exits')

        assert await reveal(fresh, token) == handle
        assert await client.response(handle) == [0, {}]
        window = wait(lambda: desk.window('org.luma.Files'), 'Files maps after the replacement frontend starts')
        def selected():
            state = SESSION['read'](run/'files-state.json')
            if state.get('path') == str(folder) and not state.get('busy'):
                return [state['rows'][index]['name'] for index in state['selected_rows']] == [fresh.name]
        wait(selected, 'Files highlights only the new item')
        new = registrations()
        assert len(new) == len(before)+1 and new[-1]['request']['pid'] == window['pid'], new
        record('the same client and token reveal only the new item through the replacement frontend')

    try:
        scheme = await settings()
        shot_token = 'shot_'+uuid4().hex
        consent = PORTAL['PROMPT']
        handle = await screenshot(shot_token)
        first = wait(lambda: active_window(consent), 'the original screenshot approval is visible')
        desk.send('key', 'Tab')
        desk.send('keydown', 'space')
        try:
            await replace(handle)
            retired(consent)
            assert not list(images.iterdir()) and handle not in client.replies
            assert await screenshot(shot_token) == handle
            second = wait(lambda: active_window(consent), 'a new consent window opens for the same caller and token')
            assert second['id'] != first['id']
        finally:
            desk.send('keyup', 'space')
        await asyncio.sleep(0.2)
        assert not list(images.iterdir()) and handle not in client.replies
        assert active_window(consent)['id'] == second['id']
        record('the original screenshot approval is discarded, including a held approval key and reused request token')

        desk.send('key', 'Tab', 'space')
        response, values = await client.response(handle)
        assert response == 0 and set(values) == {'uri'}
        uri = urlsplit(values['uri'].value)
        path = Path(unquote(uri.path))
        output = desk.state()['outputs'][0]
        with Image.open(path) as shot:
            assert shot.format == 'PNG' and shot.width == output['width'] and shot.height == output['height']
        assert uri.scheme == 'file' and path.parent == images and path.stat().st_mode & 0o777 == 0o600
        retired(consent)
        assert list(images.iterdir()) == [path]
        record(f'fresh approval from the same caller produces one private screenshot through the replacement {component}')

        chooser = 'org.luma.FileChooser'
        save_token = 'save_'+uuid4().hex
        handle = await save_file(save_token)
        old = wait(lambda: desk.window(chooser), 'the old file chooser is open')
        if backend:
            original_bytes = path.read_bytes()
            partial = images/'.Screenshot-interrupted.pending'
            partial.write_bytes(b'incomplete PNG')
        await replace(handle)
        retired(chooser)
        assert handle not in client.replies and not list(folder.iterdir())
        if backend:
            assert not partial.exists() and path.read_bytes() == original_bytes
            record('the new backend keeps existing screenshots and discards an interrupted encoded file')
        log = run/(handle.rsplit('/', 1)[-1]+'-chooser.json')
        log.unlink(missing_ok=True)
        assert await save_file(save_token) == handle
        new = wait(lambda: desk.window(chooser), 'the replacement service opens a fresh chooser')
        assert new['id'] != old['id']
        def accept_button():
            state = SESSION['read'](log)
            box = state.get('ui', {}).get('accept')
            return box if state.get('path') == str(folder) and box and box['enabled'] else None
        button = wait(accept_button, 'the new chooser has a valid Save action')
        desk.click(desk.window(chooser), button)
        response, values = await client.response(handle)
        assert response == 0 and values['uris'].value == [(folder/'recovered.txt').as_uri()], values
        retired(chooser)
        assert not list(folder.iterdir()) and await settings() == scheme
        record(f'a second {component} restart retires the old chooser and reopens SaveFile for the original client')
        if backend:
            await queued_open_uri()
        elif upstream_frontend:
            await queued_directory_reveal()
    finally:
        bus.disconnect()
        await bus.wait_for_disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--backend-recovery', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'))
    parser.add_argument('--upstream-portal', action='store_true',
                        help='verify frontend recovery with the locked unmodified portal')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.upstream_portal and (args.installed_bundle or args.backend_recovery):
        parser.error('--upstream-portal verifies frontend restart in a workspace session')
    if args.profile and args.installed_bundle:
        parser.error('--profile requires a workspace session')
    product, launcher, package = ROOT, None, None
    from portal_frontend import default_version

    portal_version = None if args.upstream_portal else default_version()
    if args.installed_bundle:
        from releasectl import Releases
        releases = Releases(Path(args.installed_bundle[0]))
        name = args.installed_bundle[1]
        product, package = releases.validate(name)
        launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
        proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
        portal_version = package.get('portal', {}).get('version')
    base = Path(tempfile.mkdtemp(prefix='portal-frontend-restart-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    folder = home/'Documents'
    home.mkdir(mode=0o700)
    folder.mkdir(mode=0o700)
    profile = None
    if args.backend_recovery:
        profile = base/'profile'
        runpy.run_path(str(ROOT/'scripts/verify-open-uri-portal.py'))['install'](profile, base)
    if args.upstream_portal or portal_version:
        from session_profile import SessionProfile
        profile = profile or base/'profile'
        SessionProfile(profile).close()
        profile_config = profile/'config/xdg-desktop-portal/portals.conf'
        profile_config.parent.mkdir(mode=0o700, exist_ok=True)
        original_config = b'[preferred]\ndefault=none\n'
        profile_config.write_bytes(original_config)
        profile_config.chmod(0o600)
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in reference]
    sources = ('scripts/run-session.py', 'scripts/portal_supervision.py', 'scripts/portal_backend.py',
               'scripts/portal_open_uri.py', 'scripts/verify-portal-frontend-restart.py', 'scripts/portal_screenshot.py',
               'scripts/application_service.py', 'scripts/application_exec_gate.py', 'scripts/portal_launch_lifetime.py',
               'crates/luma-compositor/src/screenshot.rs')
    result = dict(passed=False, remote=args.remote_input, backend_recovery=args.backend_recovery,
                  upstream_portal=args.upstream_portal or bool(portal_version), checks=[],
                  sources={path: hashlib.sha256((product/path).read_bytes()).hexdigest() for path in sources})

    def record(check):
        print(check, flush=True)
        result['checks'].append(check)

    try:
        flags = ['--with-portal']
        frontend = None
        if args.upstream_portal:
            from portal_frontend_build import verify as verify_frontend
            frontend = verify_frontend(upstream=True).resolve(strict=True)
            flags.append('--with-upstream-portal')
        elif portal_version and package:
            frontend, _ = proof['portal_frontend_path'](product)
        elif portal_version:
            from portal_upstream_runtime import verify as verify_upstream
            frontend = verify_upstream()/'libexec/xdg-desktop-portal'
        if frontend:
            result['frontend_sha256'] = hashlib.sha256(frontend.read_bytes()).hexdigest()
        if args.profile:
            flags.extend(('--profile', args.profile))
        with SESSION['launch'](run, home, profile, remote=args.remote_input, extra_args=flags,
                               session_root=product, launcher=launcher) as (_, session):
            result['compositor'] = session['compositor_build']
            if package:
                proof['verify_compositor'](session, product, package)
                proof['verify_portal_frontend'](session, product)
            if frontend:
                current_config = Path(session['runtime'])/'portal-descriptors/portals.conf'
                assert current_config.read_bytes() == b'[preferred]\ndefault=luma\n'
                assert profile_config.read_bytes() == original_config
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    asyncio.run(exercise(SESSION['Desktop'](run, session, control, remote), folder, product, record,
                                         backend=args.backend_recovery, upstream_frontend=frontend))
                finally:
                    if remote:
                        remote.close(control)
        assert before == [path_identity(path) for path in reference]
        record('recovery and normal shutdown leave the reference display intact')
        if frontend:
            assert profile_config.read_bytes() == original_config
            record('the private portal selection persists across restarts without changing the profile configuration')
        if package:
            assert releases.validate(name)[1] == package
            result['installed_bundle'] = dict(commit=package['commit'], sealed_after_run=True)
            record('the live Core and replacement portal processes were verified in the installed package')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
