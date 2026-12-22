#!/usr/bin/env python3
"""Launch an explicit Chromium build and open a web link in the same private profile."""
import argparse
import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import runpy
import subprocess
import tempfile
from threading import Thread
from uuid import uuid4

from application_model import install_fixture_entry
from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
DESKTOP_ID = 'org.luma.Chromium.desktop'
TITLE = 'Luma private Chromium link'
LINK_PATH = '/private?paste=ready&view=browser'
WEB_TYPES = ('x-scheme-handler/http', 'x-scheme-handler/https')


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != LINK_PATH:
            self.send_error(404)
            return
        page = f'''<title>{TITLE}</title><input aria-label="Text">
        <script>
        const report = () => document.title = '{TITLE}' + ' zoom=' + devicePixelRatio;
        addEventListener('resize', report);
        report();
        </script>'''.encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def log_message(self, *_):
        pass


def record_restart_failure(desk, lock, diagnostics):
    try:
        diagnostics['profile_lock_pid'] = int(lock.readlink().name.rsplit('-', 1)[-1])
    except FileNotFoundError:
        diagnostics['profile_lock_pid'] = None
    except (OSError, ValueError) as error:
        diagnostics['profile_lock_error'] = str(error)

    pids = {diagnostics.get('profile_lock_pid')} - {None}
    try:
        service = json.loads((desk.run/'application-service-state.json').read_text())
        launches = [item for item in service['launches'] if item['desktop_id'] == DESKTOP_ID]
        pids.update(item['pid'] for item in launches if item['pid'] is not None)
        diagnostics['application_service'] = {
            'worker_status': service['worker_status'],
            'control_status': service['control_status'],
            'launches': launches,
            'catalog_entry': next((item for item in service['catalog']
                                   if item['desktop_id'] == DESKTOP_ID), None),
        }
    except (OSError, ValueError, KeyError, TypeError) as error:
        diagnostics['application_service_error'] = str(error)
    else:
        instance = launches[-1].get('instance') if launches else None
        if instance:
            output = desk.run/'applications'/instance/'output.log'
            try:
                with output.open('rb') as log:
                    size = log.seek(0, 2)
                    log.seek(max(0, size - 4096))
                    diagnostics['browser_output_tail'] = log.read(4096).decode(errors='replace')
            except OSError as error:
                diagnostics['browser_output_error'] = str(error)
    try:
        shell = json.loads((desk.run/'shell-state.json').read_text())
        diagnostics['launcher'] = {
            'service_ready': shell.get('application_service_ready'),
            'popup_visible': shell.get('catalog_popup_visible'),
            'actions': shell.get('switcher_ui', {}).get('catalog_actions', {}),
        }
    except (OSError, ValueError) as error:
        diagnostics['launcher_error'] = str(error)
    try:
        state = desk.state()
        diagnostics['windows'] = [
            {key: window.get(key) for key in
             ('id', 'app_id', 'pid', 'backend', 'mapped', 'visible', 'buffer', 'active')}
            for window in state['windows'] if window['active'] or window['pid'] in pids
        ]
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        diagnostics['window_state_error'] = str(error)


async def open_link(portal, session, url):
    bus = await portal['MessageBus'](bus_address=session['dbus_address']).connect()
    try:
        caller = portal['PortalClient'](bus)
        await caller.init()
        options = {'handle_token': portal['Variant']('s', 'browser_'+uuid4().hex)}
        handle, = await caller.call(
            portal['FRONTEND'], portal['OBJECT'], 'org.freedesktop.portal.OpenURI', 'OpenURI',
            'ssa{sv}', ['', url, options])
        reply = await caller.response(handle)
        assert reply == [0, {}], reply
    finally:
        bus.disconnect()


def browser_zoom(desk, pid, expected=None):
    def sample():
        prefix = f'{TITLE} zoom='
        for window in desk.state()['windows']:
            if window['pid'] == pid and window['visible'] and prefix in window['title']:
                zoom = float(window['title'].split(prefix, 1)[1].split()[0])
                if expected is None or math.isclose(zoom, expected, abs_tol=0.0001):
                    return zoom

    return wait(sample, 'the original browser window reports the expected site zoom')


def browser_executable(binary):
    return (Path('/opt/google/chrome/chrome').resolve(strict=True)
            if binary == Path('/opt/google/chrome/google-chrome').resolve() else binary)


def exercise(portal, desk, profile, binary, url, record, *, zoom=None):
    assert not (profile/'data/applications'/DESKTOP_ID).exists()
    desk.request_app(DESKTOP_ID)

    def owned_window():
        state = desk.state()
        window_ids = {wid for app in state['applications'] if app['desktop_id'] == DESKTOP_ID
                      for wid in app['mapped_window_ids']}
        return next((w for w in state['windows'] if w['id'] in window_ids and
                     w['backend'] == 'wayland' and w['visible'] and w['buffer']), None)

    window = wait(owned_window, 'the normal Launcher maps its owned Wayland browser')
    process = Path('/proc', str(window['pid']))
    assert (process/'exe').resolve(strict=True) == browser_executable(binary)
    profile_lock = profile/'config/luma-chromium/SingletonLock'
    assert profile_lock.is_symlink(), profile_lock
    assert profile_lock.readlink().name.rsplit('-', 1)[-1] == str(window['pid'])
    record('the Launcher opens the chosen executable inside the independent profile')
    if desk.session.get('host_backend') == 'headless':
        def dock_item():
            shell = json.loads((desk.run/'shell-state.json').read_text())
            return next((row for row in shell['dock_applications']
                         if row['desktop_id'] == DESKTOP_ID and window['id'] in row['window_ids']), None)

        dock = wait(dock_item, 'browser Dock identity')
        assert dock['identity_source'] == 'session_launch'
        if window['app_id'] == 'google-chrome':
            assert dock['name'] == 'Google Chrome'
        notes = wait(lambda: desk.window('org.luma.Probe'), 'Notes for focus switch')
        activate_window(desk.control, desk.run, notes['id'], desk.send)
        activate_window(desk.control, desk.run, window['id'], desk.send)
        assert wait(dock_item, 'original Dock item')['id'] == dock['id']
        record('Dock switches to Notes and back to the original browser window')
    asyncio.run(open_link(portal, desk.session, url))
    destination = wait(lambda: next((w for w in desk.state()['windows']
                                    if TITLE in w['title'] and w['visible'] and w['buffer']), None),
                       'the real Chromium loads the original link')
    assert destination['pid'] == window['pid'], 'OpenURI selected another browser process'
    record('OpenURI sends the exact web link to the original Chromium process')
    if zoom is not None:
        zoom['first_pid'] = window['pid']
        zoom['initial'] = browser_zoom(desk, window['pid'])
        desk.send('key', 'ctrl+minus')
        zoom['before_stop'] = browser_zoom(desk, window['pid'], zoom['initial'] * .9)
        zoom['prefs_existed_before_stop'] = (profile/'config/luma-chromium/Default/Preferences').is_file()
        record('the original browser applies the user\'s site zoom before desktop shutdown')


def install_explicit_default(profile, browser):
    alternative = 'org.luma.OtherBrowser.desktop'
    data = profile/'config/chosen-browser'
    install_fixture_entry(profile/'data', alternative, 'Test Web Handler',
                          [browser, '--ozone-platform=wayland', '--no-first-run',
                           '--no-default-browser-check', f'--user-data-dir={data}'],
                          visible=True, uri_argument=True, mime_types=WEB_TYPES)
    association = ''.join(f'{mime}={alternative};\n' for mime in WEB_TYPES)
    (profile/'config/mimeapps.list').write_text('[Default Applications]\n'+association+
                                              '[Added Associations]\n'+association)
    return data/'SingletonLock'


def verify_reopened_zoom(desk, profile, binary, url, zoom):
    lock = profile/'config/luma-chromium/SingletonLock'

    def active_browser():
        if not lock.is_symlink():
            return None
        try:
            pid = int(lock.readlink().name.rsplit('-', 1)[-1])
        except FileNotFoundError:
            return None
        return pid if any(w['active'] and w['pid'] == pid for w in desk.state()['windows']) else None

    try:
        desk.request_app(DESKTOP_ID)
        pid = wait(active_browser, 'the restarted Chromium owns the active Wayland window')
    except Exception as error:
        diagnostics = zoom['restart_failure'] = {'error': str(error)}
        record_restart_failure(desk, lock, diagnostics)
        raise
    assert pid != zoom['first_pid'] and Path(f'/proc/{pid}/exe').resolve(strict=True) == browser_executable(binary)
    zoom['restarted_pid'] = pid
    desk.send('key', 'ctrl+l')
    desk.send('type', '--clearmodifiers', '--', url)
    desk.send('key', 'Return')
    zoom['first_restarted_sample'] = browser_zoom(desk, pid)
    zoom['after_restart'] = browser_zoom(desk, pid, zoom['before_stop'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('chromium', type=Path)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--headless', action='store_true', help='run the desktop without a host display')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--bundled-browser', action='store_true',
                        help='exercise the bundled browser without a session executable override')
    parser.add_argument('--use-active-bundle', action='store_true',
                        help='launch the active selection and verify it matches --installed-bundle')
    parser.add_argument('--reopen-browser', action='store_true',
                        help='pass the same external browser on relogin and verify saved site zoom')
    parser.add_argument('--report', type=Path, help='new directory for the structured result')
    args = parser.parse_args()
    if args.headless and not args.remote_input:
        parser.error('--headless requires --remote-input')
    if args.bundled_browser and not args.installed_bundle:
        parser.error('--bundled-browser requires --installed-bundle')
    if args.use_active_bundle and not args.bundled_browser:
        parser.error('--use-active-bundle requires --bundled-browser')
    if args.report:
        args.report.mkdir(mode=0o700, parents=True)
    binary = args.chromium.resolve(strict=True)
    portal = runpy.run_path(str(ROOT/'scripts/verify-screenshot-portal.py'))
    helpers = portal['HELPERS']
    launch = helpers['launch']
    result = {'passed': False, 'remote_input': args.remote_input, 'checks': [],
              'browser': subprocess.check_output([binary, '--version'], text=True).strip()}
    zoom = result.setdefault('zoom_persistence', {}) if args.bundled_browser or args.reopen_browser else None
    with binary.open('rb') as stream:
        result['browser_sha256'] = hashlib.file_digest(stream, 'sha256').hexdigest()
    if args.installed_bundle:
        directory, manifest, launch = helpers['installed_launch'](*args.installed_bundle,
                                                                   use_active=args.use_active_bundle)
        if args.bundled_browser and ('chromium' not in manifest or binary != directory/'.local/chromium/chrome'):
            parser.error('expected the Chromium executable from the selected bundle')
        result['bundle'] = {key: manifest[key] for key in ('name', 'commit', 'payload')}
        result['bundle']['selection'] = 'active' if args.use_active_bundle else 'explicit'

    def verify_active_core(session):
        result['host_backend'] = session['host_backend']
        if args.headless:
            assert session['host_backend'] == 'headless' and session['display'] is None
            assert session['xwayland_pid'] is None
            assert Path(session['remote_exporter']['binary']).name == 'headless-capture'
        if args.use_active_bundle:
            executable = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
            expected = directory/'target'/manifest['profile']/'luma-compositor'
            assert executable == expected, f'active compositor {executable} differs from {expected}'
    reference = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    prior = tuple(map(path_identity, reference))

    def record(note):
        result['checks'].append(note)
        print(note, flush=True)

    def catalog(run):
        return helpers['read'](run/'shell-state.json').get('application_catalog', [])

    try:
        with (
            tempfile.TemporaryDirectory(prefix='luma-chromium-entry-') as scratch,
            ThreadingHTTPServer(('127.0.0.1', 0), Page) as server,
        ):
            base = Path(scratch)
            home, profile, run = (base/name for name in ('home', 'profile', 'desktop'))
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            flags = ('--profile', 'release', '--with-portal')
            if args.headless:
                flags += ('--headless',)
            if not args.bundled_browser:
                (profile/'config/mimeapps.list').write_text('[Default Applications]\n'+
                                                          ''.join(f'{mime}={DESKTOP_ID};\n' for mime in WEB_TYPES))
                flags += ('--chromium-executable', binary)
            url = f'http://127.0.0.1:{server.server_port}{LINK_PATH}'
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with launch(run, home, profile, demo=args.headless, remote=args.remote_input,
                            extra_args=flags) as (_, session):
                    verify_active_core(session)
                    with ControlClient(session['runtime']) as control:
                        remote = RemoteInput(session, run, control) if args.remote_input else None
                        try:
                            desktop = helpers['Desktop'](run, session, control, remote)
                            exercise(portal, desktop, profile, binary, url, record, zoom=zoom)
                        except AssertionError:
                            record_restart_failure(desktop, profile/'config/luma-chromium/SingletonLock',
                                                   result.setdefault('launch_failure', {}))
                            raise
                        finally:
                            if remote:
                                remote.close(control)

                if zoom is not None:
                    stopped = helpers['read'](run/'application-service-state.json')
                    previous = next((item for item in stopped.get('launches', []) if item.get('pid') == zoom['first_pid']), {})
                    zoom['exit_code'] = previous.get('exit_code')
                    preferences = profile/'config/luma-chromium/Default/Preferences'
                    zoom['prefs_existed_after_stop'] = preferences.is_file()
                    zoom['saved_host_zoom'] = helpers['read'](preferences).get('partition', {}).get('per_host_zoom_levels', {})
                    assert zoom['exit_code'] == 0 and zoom['prefs_existed_after_stop'], zoom
                reopened = base/'reopened'
                reopen_flags = ('--profile', 'release')
                if args.headless:
                    reopen_flags += ('--headless',)
                chosen_lock = None
                if args.bundled_browser:
                    chosen_lock = install_explicit_default(profile, binary)
                    reopen_flags += ('--with-portal',)
                elif args.reopen_browser:
                    reopen_flags += ('--chromium-executable', binary)
                with launch(reopened, home, profile, demo=False, remote=args.remote_input,
                            extra_args=reopen_flags) as (_, session):
                    verify_active_core(session)
                    wait(lambda: any(entry['desktop_id'] == 'org.luma.Notes.desktop' for entry in catalog(reopened)),
                         'the reopened directory has populated')
                    assert any(entry['desktop_id'] == DESKTOP_ID for entry in catalog(reopened)) == (zoom is not None)
                    if zoom is None:
                        assert (profile/'config/luma-chromium/Default/Preferences').is_file()
                        record('reopening without the option retains browser data and removes the session entry')
                    else:
                        record('reopening with the same browser keeps its entry')
                        with ControlClient(session['runtime']) as control:
                            remote = RemoteInput(session, reopened, control) if args.remote_input else None
                            try:
                                desktop = helpers['Desktop'](reopened, session, control, remote)
                                verify_reopened_zoom(desktop, profile, binary, url, zoom)
                            finally:
                                if remote:
                                    remote.close(control)
                        record('the restarted browser applies the saved site zoom')
                    if chosen_lock is not None:
                        asyncio.run(open_link(portal, session, url))
                        with ControlClient(session['runtime']) as control:
                            def chosen_window():
                                if not chosen_lock.is_symlink():
                                    return None
                                pid = int(chosen_lock.readlink().name.rsplit('-', 1)[-1])
                                return next((w for w in control.state()['state']['windows']
                                             if w['pid'] == pid and TITLE in w['title'] and w['visible']), None)

                            wait(chosen_window, 'the saved default receives the link in its own profile')
                        record('a saved default application takes precedence over bundled Chromium')
            finally:
                server.shutdown()
                worker.join()
        assert prior == tuple(map(path_identity, reference))
        result['passed'] = True
    finally:
        if args.report:
            (args.report/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
        print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
