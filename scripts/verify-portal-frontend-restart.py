#!/usr/bin/env python3
"""Exercise live screenshot and file requests across actual portal frontend exits."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import sys
import tempfile
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from PIL import Image

from control_client import ControlClient
from validation import path_identity, wait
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


async def exercise(desk, folder, product, record):
    session, run = desk.session, desk.run
    images = Path(session['runtime'])/'screenshots'
    bus = await PORTAL['MessageBus'](bus_address=session['dbus_address']).connect()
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

    async def frontend_pid():
        pid, = await client.call(DBUS, DBUS_PATH, DBUS, 'GetConnectionUnixProcessID', 's', [FRONTEND])
        proc = Path('/proc', str(pid))
        exe = proc.joinpath('exe').resolve(strict=True)
        assert exe.name == 'xdg-desktop-portal' and exe.is_relative_to(product/'.local/portal-builds')
        assert int(proc.joinpath('stat').read_text().rsplit(') ', 1)[1].split()[1]) == session['session_pid']
        return pid

    async def settings():
        setting, = await client.call(FRONTEND, OBJECT, 'org.freedesktop.portal.Settings', 'Read',
                                     'ss', ['org.freedesktop.appearance', 'color-scheme'])
        return setting.value.value

    async def replace():
        previous, pid = status(), await frontend_pid()
        assert previous['portal_frontend_pid'] == pid and previous['portal_status'] == 'running'
        peer = os.pidfd_open(pid)
        try:
            signal.pidfd_send_signal(peer, signal.SIGKILL)
        finally:
            os.close(peer)
        def replacement():
            current = status()
            return current if (current.get('portal_status') == 'running'
                               and current['portal_frontend_pid'] != pid) else None
        current = wait(replacement, 'the original session supervisor starts a new private portal owner', 18)
        assert current['portal_frontend_pid'] == await frontend_pid()
        assert current['portal_frontend_restarts'] == previous['portal_frontend_restarts'] + 1
        assert current['portal_last_frontend_exit'] == -signal.SIGKILL
        for field in ('portal_backend_pid', 'portal_permission_pid', 'compositor_pid', 'shell_pid'):
            assert current[field] == session[field], field
        if desk.remote:
            lease = desk.control.request('remote_input_status')['remote_input']
            assert lease['phase'] == 'active' and lease['browser_lease'] == desk.remote.lease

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

    try:
        scheme = await settings()
        shot_token = 'shot_'+uuid4().hex
        consent = PORTAL['PROMPT']
        handle = await screenshot(shot_token)
        first = wait(lambda: active_window(consent), 'the original screenshot approval is visible')
        desk.send('key', 'Tab')
        desk.send('keydown', 'space')
        try:
            await replace()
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
        record('fresh approval from the same caller produces one private screenshot through the replacement frontend')

        chooser = 'org.luma.FileChooser'
        save_token = 'save_'+uuid4().hex
        handle = await save_file(save_token)
        old = wait(lambda: desk.window(chooser), 'the old file chooser is open')
        await replace()
        retired(chooser)
        assert handle not in client.replies and not list(folder.iterdir())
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
        record('a second frontend restart retires the old chooser and reopens SaveFile for the original client')
    finally:
        bus.disconnect()
        await bus.wait_for_disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, launcher, package = ROOT, None, None
    if args.installed_bundle:
        from releasectl import Releases
        releases = Releases(Path(args.installed_bundle[0]))
        name = args.installed_bundle[1]
        product, package = releases.validate(name)
        launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
        verify_core = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_compositor']
    base = Path(tempfile.mkdtemp(prefix='portal-frontend-restart-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    folder = home/'Documents'
    home.mkdir(mode=0o700)
    folder.mkdir(mode=0o700)
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in reference]
    sources = ('scripts/run-session.py', 'scripts/portal_supervision.py', 'scripts/portal_backend.py',
               'scripts/portal_open_uri.py', 'scripts/verify-portal-frontend-restart.py')
    result = dict(passed=False, remote=args.remote_input, checks=[],
                  sources={path: hashlib.sha256((product/path).read_bytes()).hexdigest() for path in sources})

    def record(check):
        print(check, flush=True)
        result['checks'].append(check)

    try:
        with SESSION['launch'](run, home, None, remote=args.remote_input, extra_args=['--with-portal'],
                               session_root=product, launcher=launcher) as (_, session):
            result['compositor'] = session['compositor_build']
            if package:
                verify_core(session, product, package)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    asyncio.run(exercise(SESSION['Desktop'](run, session, control, remote), folder, product, record))
                finally:
                    if remote:
                        remote.close(control)
        assert before == [path_identity(path) for path in reference]
        record('recovery and normal shutdown leave the reference display intact')
        if package:
            assert releases.validate(name)[1] == package
            result['installed_bundle'] = dict(commit=package['commit'], sealed_after_run=True)
            record('the live Core and both replacement frontends were verified in the installed package')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
