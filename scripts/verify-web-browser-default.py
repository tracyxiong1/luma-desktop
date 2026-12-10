#!/usr/bin/env python3
"""Exercise live default browser changes through Settings and the OpenURI portal."""
import argparse
import asyncio
from contextlib import ExitStack, contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import runpy
import ssl
import subprocess
import tempfile
from threading import Thread
import time
import traceback
from urllib.parse import urlsplit
from uuid import uuid4

from application_model import install_fixture_entry, process_start
from control_client import ControlClient
from mime_preferences import parse as parse_preferences
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
OPEN_URI = runpy.run_path(str(ROOT/'scripts/verify-open-uri-portal.py'))
PORTAL, HELPERS = (OPEN_URI[name] for name in ('PORTAL', 'HELPERS'))
WebDefaultControls = OPEN_URI['WebDefaultControls']
CHROMIUM = 'org.luma.VerifyChromium.desktop'
CHROME = 'org.luma.VerifyChrome.desktop'
FIREFOX = 'org.luma.VerifyFirefox.desktop'
SCHEMES = ('http', 'https')
TYPES = tuple('x-scheme-handler/'+scheme for scheme in SCHEMES)
TITLE = 'Luma launch verification'


class BrowserPage(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        match = re.fullmatch(r'/page/([a-f0-9]+)', urlsplit(self.path).path)
        if not match:
            self.send_error(404)
            return
        token = match[1]
        self.server.pages[token] = self.path
        body = f"""<!DOCTYPE html><meta charset="utf-8"><title>{TITLE} {token}</title>
<p>Luma default browser test</p>
<script>
fetch("/receipt/{token}", {{method: "POST", cache: "no-store",
    body: JSON.stringify({{href: location.href, agent: navigator.userAgent}})}});
</script>""".encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        match = re.fullmatch(r'/receipt/([a-f0-9]+)', self.path)
        length = int(self.headers.get('Content-Length', '0'))
        if not match or match[1] not in self.server.pages or not 1 <= length <= 4096:
            self.send_error(400)
            return
        receipt = json.loads(self.rfile.read(length))
        self.server.receipts[match[1]] = dict(receipt, request=self.server.pages[match[1]],
                                              tls=isinstance(self.connection, ssl.SSLSocket))
        self.send_response(204)
        self.end_headers()


@contextmanager
def loopback(tls=None):
    with ThreadingHTTPServer(('127.0.0.1', 0), BrowserPage) as server:
        if tls:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.pages, server.receipts = {}, {}
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)


def certificate(base, stores):
    pki = base/'pki'
    pki.mkdir(mode=0o700)
    ca, ca_key = pki/'ca.pem', pki/'ca.key'
    cert, key = pki/'server.pem', pki/'server.key'
    signing = pki/'server.csr'
    extensions = pki/'server.ext'
    extensions.write_text('subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n')
    with (pki/'openssl.log').open('wb') as log:
        for args in (
            ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=Luma browser test CA',
             '-addext', 'basicConstraints=critical,CA:TRUE', '-keyout', ca_key, '-out', ca],
            ['req', '-new', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=127.0.0.1', '-keyout', key,
             '-out', signing],
            ['x509', '-req', '-in', signing, '-CA', ca, '-CAkey', ca_key, '-CAcreateserial',
             '-days', '1', '-extfile', extensions, '-out', cert],
        ):
            subprocess.run(['openssl', *args], stdout=log, stderr=subprocess.STDOUT, check=True, timeout=10)
    for store in stores:
        store.mkdir(mode=0o700, parents=True)
        db = ['certutil', '-d', f'sql:{store}']
        subprocess.run([*db, '-N', '--empty-password'], check=True, timeout=5)
        subprocess.run([*db, '-A', '-n', 'Luma browser test CA', '-t', 'C,,', '-i', ca], check=True, timeout=5)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(cert, key)
    return tls


def install(home, profile, base, browsers, default, app_id):
    SessionProfile(profile).close()
    data = profile/'data'
    firefox_profile = base/'firefox'
    tls = certificate(base, (home/'.pki/nssdb', data/'pki/nssdb', firefox_profile))
    (firefox_profile/'user.js').write_text(
        'user_pref("browser.shell.checkDefaultBrowser", false);\n'
        'user_pref("browser.aboutwelcome.enabled", false);\n'
        'user_pref("datareporting.policy.dataSubmissionEnabled", false);\n'
        'user_pref("network.proxy.type", 0);\n')
    for desktop_id, name, argv, app_ids in (
        (default, f'Local {app_id} test',
         [browsers[app_id], '--ozone-platform=wayland', '--disable-gpu', '--disable-background-networking',
          '--no-proxy-server', '--no-first-run', '--no-default-browser-check', '--password-store=basic',
          '--disable-component-update', f'--user-data-dir={base/"chromium"}', '--window-size=1040,780', '--new-window'],
         (app_id,)),
        (FIREFOX, 'Local Firefox test',
         ['/usr/bin/env', 'MOZ_ENABLE_WAYLAND=1', browsers['firefox'], '--profile', firefox_profile, '--new-window'],
         ('firefox', 'firefox-default')),
    ):
        entry = install_fixture_entry(data, desktop_id, name, argv, app_ids=app_ids, mime_types=TYPES)
        entry.write_text('\n'.join(line+' %U' if line.startswith('Exec=') else line
                                   for line in entry.read_text().splitlines())+'\n')
    added = ''.join(f'{mime}={default};{FIREFOX};\n' for mime in TYPES)
    defaults = ''.join(f'{mime}={default};\n' for mime in TYPES)
    (data/'applications/mimeinfo.cache').write_text('[MIME Cache]\n'+added)
    (profile/'config/mimeapps.list').write_text('[Default Applications]\n'+defaults+'[Added Associations]\n'+added)
    return tls


async def exercise(desk, servers, report, record, default, app_id, profile):
    bus = await PORTAL['MessageBus'](bus_address=desk.session['dbus_address'], negotiate_unix_fd=True).connect()
    caller = PORTAL['PortalClient'](bus)
    frontend, path = PORTAL['FRONTEND'], PORTAL['OBJECT']
    await caller.init()

    async def owner():
        value, = await caller.call('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                                   'GetNameOwner', 's', [frontend])
        return value

    async def wait_for_standard_default(desktop_id, engine):
        """Observe the stock frontend's choice after its catalog notification."""
        name = 'Local Firefox test' if engine == 'firefox' else f'Local {app_id} test'
        access = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility'](desk.session, desk.run)
        started = time.monotonic()
        offers = []
        try:
            while time.monotonic()-started < 10:
                server = servers['https']
                handle, = await caller.call(frontend, path, OPEN_URI['INTERFACE'], 'OpenURI', 'ssa{sv}', [
                    '', f'https://127.0.0.1:{server.server_port}/check-default',
                    {'handle_token': PORTAL['Variant']('s', 'default_'+uuid4().hex),
                     'ask': PORTAL['Variant']('b', True)}])
                try:
                    pid = wait(lambda: next((request['pid'] for request in
                        HELPERS['read'](desk.run/'portal-state.json')['requests']
                        if request['handle'] == handle and request['pid']), None), 'actual default picker')
                    access.request('retarget', pid=pid)
                    access.node(name, 'list item')
                    offers.append(bool(access.find(name, 'list item', selected=True)))
                finally:
                    await caller.call(frontend, handle, PORTAL['REQUEST'], 'Close')
                    wait(lambda: not desk.window(OPEN_URI['CHOOSER']), 'default probe closes without opening a URL')
                if offers[-1]:
                    break
                await asyncio.sleep(.15)
        finally:
            access.close()
        report.setdefault('stock_preference_updates', []).append(dict(desktop_id=desktop_id, selected=offers,
            elapsed_ms=round((time.monotonic()-started)*1000)))
        assert offers and offers[-1], (desktop_id, offers)

    async def navigate(scheme, expected_engine, browser_process=None, *, saved_at=None):
        token = uuid4().hex
        server = servers[scheme]
        query = 'path=Some%20file&value=%26'
        url = f'{scheme}://127.0.0.1:{server.server_port}/page/{token}?{query}#Keep%23fragment'
        report['last_navigation'] = dict(scheme=scheme, engine=expected_engine, id=token)
        options = dict(handle_token=PORTAL['Variant']('s', 'browser_'+token),
                       ask=PORTAL['Variant']('b', False))
        if saved_at is not None:
            report['last_navigation']['ms_after_save'] = round((time.monotonic()-saved_at)*1000, 2)
        handle, = await caller.call(frontend, path, OPEN_URI['INTERFACE'], 'OpenURI', 'ssa{sv}', ['', url, options])
        response = await caller.response(handle)
        assert response == [0, {}], response
        receipt = wait(lambda: server.receipts.get(token), f'{expected_engine} executes the {scheme} page', 25)
        assert receipt['href'] == url and receipt['request'] == f'/page/{token}?{query}'
        assert receipt['tls'] is (scheme == 'https')
        is_firefox = expected_engine == 'firefox'
        if ('Firefox/' if is_firefox else 'Chrome/') not in receipt['agent']:
            preferences = parse_preferences((profile/'config/mimeapps.list').read_bytes())
            report['incorrect_browser'] = dict(receipt=receipt, expected=expected_engine,
                profile_default=preferences.get('Default Applications', f'x-scheme-handler/{scheme}', fallback=None))
            if report['upstream_portal']:
                report['config_monitor_on_mismatch'] = config_monitor(desk.session['portal_frontend_pid'],
                                                                      profile/'config')
            raise AssertionError('The real browser did not match the expected engine')
        title = f'{TITLE} {token}'
        window = wait(lambda: next((w for w in desk.state()['windows']
            if w['title'].startswith(title) and w['mapped'] and w['buffer']), None), 'the real Wayland browser window')
        pid = window['pid']
        image = Path(f'/proc/{pid}/exe').resolve(strict=True)
        start = process_start(pid)
        assert start is not None
        program = 'chrome' if expected_engine == 'google-chrome' else expected_engine
        assert program in image.name.lower(), image
        assert window['backend'] == 'wayland', (image, window)
        if report.get('upstream_runtime'):
            libraries = report['upstream_runtime']+'/lib/'
            assert libraries not in Path(f'/proc/{pid}/maps').read_text(), (pid, libraries)
        desktop_id = FIREFOX if is_firefox else default
        presentation = None
        if report['upstream_portal']:
            presentation = OPEN_URI['portal_presentation'](desk, desktop_id, window)
            previous = next((row['presentation'] for row in report['navigation']
                             if row['engine'] == expected_engine), None)
            if previous is not None:
                assert presentation == previous, (previous, presentation)
        else:
            wait(lambda: any(row['desktop_id'] == desktop_id and window['id'] in row['mapped_window_ids']
                             for row in desk.state()['applications']), 'the managed desktop entry owns the browser window')
        if browser_process is not None:
            assert browser_process == (pid, start), (browser_process, pid, start)
        report['navigation'].append(dict(engine=expected_engine, scheme=scheme, window=window['id'], pid=pid,
                                         start_ticks=start, image=image.name, page=receipt, presentation=presentation))
        if saved_at is not None:
            report['navigation'][-1]['ms_after_save'] = report['last_navigation']['ms_after_save']
        return pid, start

    def select(settings, desktop_id):
        def browser_launches():
            rows = HELPERS['read'](desk.run/'application-service-state.json')['launches']
            return {(row['instance'], row['pid']) for row in rows if row['desktop_id'] in (default, FIREFOX)}

        previous = browser_launches()
        settings.choose(desktop_id)
        settings.save(desktop_id)
        saved_at = time.monotonic()
        assert browser_launches() <= previous
        return saved_at

    def launcher_state():
        state = desk.state()
        shell = HELPERS['read'](desk.run/'shell-state.json')
        ui = shell.get('switcher_ui', {})
        windows = state['windows']
        return dict(dock=next((window for window in windows if window.get('shell_panel') == 'dock'), None),
                    applications=[{key: window[key] for key in ('id', 'app_id', 'active', 'mapped', 'fullscreen',
                                                               'x', 'y', 'width', 'height')}
                                  for window in windows if window['role'] == 'application'],
                    launcher=ui.get('buttons', {}).get('launcher'), output=state['outputs'][0]['scale'],
                    popup_visible=shell.get('catalog_popup_visible'),
                    popup_focused=ui.get('catalog_popup_native_focused'),
                    popup_authority=desk.control.request('metrics').get('shell_input', {}).get('popup_authority'))

    def open_settings():
        report['launcher'] = dict(before=launcher_state())
        original_click = desk.click

        def click(window, box):
            if window.get('shell_panel') == 'dock':
                report['launcher']['input'] = dict(window=window, box=box, state=launcher_state())
            original_click(window, box)

        desk.click = click
        try:
            return WebDefaultControls(desk)
        finally:
            desk.click = original_click
            report['launcher']['after'] = launcher_state()

    def check_launcher():
        hit = report['launcher']['input']
        window, button = hit['window'], hit['box']
        x = window['x'] - window['geometry_offset']['x'] + button['x'] + button['width']/2
        y = window['y'] - window['geometry_offset']['y'] + button['y'] + button['height']/2
        applications = hit['state']['applications']
        browser_windows = [app for app in applications if app['app_id'] == app_id and app['mapped']]
        assert len(browser_windows) == 2
        assert not any(app['fullscreen'] for app in browser_windows), browser_windows
        report['launcher']['overlapping_browser_windows'] = [
            app['id'] for app in browser_windows
            if app['x'] <= x < app['x']+app['width'] and app['y'] <= y < app['y']+app['height']]
        before = hit['state']['popup_authority']
        after = report['launcher']['after']['popup_authority']
        assert after['accepted'] == before['accepted']+1 and after['rejected'] == before['rejected'], (before, after)

    try:
        previous_owner = await owner()
        original_browser = await navigate('http', app_id)
        await navigate('https', app_id, original_browser)
        record(f'cold {app_id} receives HTTP and the running Wayland process receives HTTPS in the initial default')
        if report['upstream_portal']:
            report['config_monitor_before_save'] = config_monitor(desk.session['portal_frontend_pid'], profile/'config')

        settings = open_settings()
        check_launcher()
        record(f'the Dock opens Launcher with two existing {app_id} windows')
        assert settings.model()['default'] == default
        saved_at = select(settings, FIREFOX)
        if report['wait_for_portal_default']:
            await wait_for_standard_default(FIREFOX, 'firefox')
        firefox = await navigate('https', 'firefox', saved_at=saved_at)
        assert await owner() == previous_owner
        await navigate('http', 'firefox', firefox)
        assert firefox != original_browser
        record('Settings changes both associations and the original portal delivers HTTPS and HTTP to the same Firefox')

        activate_window(desk.control, desk.run, settings.window['id'], desk.send)
        saved_at = select(settings, default)
        if report['wait_for_portal_default']:
            await wait_for_standard_default(default, app_id)
        await navigate('http', app_id, original_browser, saved_at=saved_at)
        await navigate('https', app_id, original_browser)
        assert await owner() == previous_owner and not desk.window(OPEN_URI['CHOOSER'])
        record(f'switching back delivers both links to the original {app_id} without restarting the portal')

        return original_browser, firefox
    finally:
        bus.disconnect()


def config_monitor(pid, directory):
    """Observe the original frontend's kernel watches without allocating another instance."""
    info = Path('/proc', str(pid), 'fdinfo')
    try:
        directory_stat = directory.stat()
        # fdinfo uses the kernel's 12-bit major and 20-bit minor device encoding.
        device = os.major(directory_stat.st_dev) << 20 | os.minor(directory_stat.st_dev)
        identity = f'ino:{directory_stat.st_ino:x} sdev:{device:x} '
        watches = []
        for descriptor in info.iterdir():
            try:
                records = descriptor.read_text().splitlines()
            except FileNotFoundError:
                continue  # A descriptor was closed during enumeration.
            watches.extend(line for line in records if line.startswith('inotify wd:'))
    except OSError as error:
        return dict(pid=pid, error=error.strerror)
    return dict(pid=pid, watches=len(watches), config_directory_watched=any(identity in row for row in watches))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    browser = parser.add_mutually_exclusive_group()
    browser.add_argument('--chromium', type=Path, default=Path('/usr/bin/chromium'))
    browser.add_argument('--chrome', type=Path, help='use the supplied Google Chrome executable in place of Chromium')
    parser.add_argument('--firefox', type=Path, required=True)
    upstream = parser.add_mutually_exclusive_group()
    upstream.add_argument('--upstream-portal', action='store_true')
    upstream.add_argument('--upstream-portal-version', choices=('1.22.1',))
    upstream.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--wait-for-portal-default', action='store_true',
                        help='diagnose delayed adoption by waiting for the stock chooser to show the saved default')
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    product, bundle, launch = ROOT, None, HELPERS['launch']
    from portal_frontend import default_version

    portal_version = args.upstream_portal_version or (None if args.upstream_portal else default_version())
    if args.installed_bundle:
        store, bundle_name = args.installed_bundle
        product, bundle, launch = HELPERS['installed_launch'](store, bundle_name)
        portal_version = bundle.get('portal', {}).get('version')
    app_id, default = ('google-chrome', CHROME) if args.chrome else ('chromium', CHROMIUM)
    browsers = {app_id: (args.chrome or args.chromium).resolve(strict=True),
                'firefox': args.firefox.resolve(strict=True)}
    base = Path(tempfile.mkdtemp(prefix='web-browser-default-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run = base/'session'
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    product_inputs = (
        'settings/DefaultApplications.qml', 'settings/default_applications.py', 'scripts/default_applications_model.py',
        'scripts/mime_preferences.py', 'scripts/portal_backend.py', 'scripts/portal_open_uri.py', 'scripts/application_service.py',
        'scripts/desktop_catalog.py', 'scripts/application_content.py', 'scripts/content_handlers.py',
        'scripts/run-session.py', 'scripts/verify-session-profile.py', 'scripts/validation_remote.py',
        'scripts/validation_dock.py', 'scripts/application_model.py',
        'crates/luma-compositor/src/focus.rs', 'crates/luma-compositor/src/applications.rs',
        'crates/luma-compositor/src/switcher.rs', 'shell/Shell.qml', 'shell/main.py',
    )
    if portal_version:
        product_inputs += ('dependencies/portal/modern-source.json',)
    elif args.upstream_portal:
        product_inputs += ('dependencies/portal/upstream-source.json',)
    else:
        product_inputs += ('dependencies/portal/0002-openuri-through-luma-worker.patch',)
    inputs = [Path(__file__), ROOT/'scripts/verify-open-uri-portal.py', *(ROOT/name for name in product_inputs)]

    def sources():
        return {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in inputs}

    report = dict(passed=False, remote_input=args.remote_input,
                  upstream_portal=args.upstream_portal or bool(portal_version),
                  wait_for_portal_default=args.wait_for_portal_default,
                  checks=[], navigation=[], sources=sources())

    def record(note):
        report['checks'].append(note)
        print(note, flush=True)

    try:
        if bundle:
            proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
            report['installed_bundle'] = bundle
            report['product_source_sha256'] = {
                name: hashlib.sha256((product/name).read_bytes()).hexdigest() for name in product_inputs
            }
        report['browser_versions'] = {
            name: subprocess.check_output([path, '--version'], text=True, timeout=10).strip()
            for name, path in browsers.items()
        }
        with ExitStack() as stack:
            fixture = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='fixture-', dir=base)))
            home, profile = fixture/'home', fixture/'profile'
            home.mkdir(mode=0o700)
            tls = install(home, profile, fixture, browsers, default, app_id)
            servers = dict(http=stack.enter_context(loopback()), https=stack.enter_context(loopback(tls)))
            if args.upstream_portal_version:
                extra = ('--upstream-portal-version', args.upstream_portal_version)
            else:
                extra = ('--with-upstream-portal',) if args.upstream_portal else ()
            session_args = ('--with-portal',) if bundle else ('--profile', 'release', '--with-portal', *extra)
            with launch(run, home, profile, demo=False, remote=args.remote_input, extra_args=session_args,
                        extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'} if args.wait_for_portal_default
                        else None) as (_, session):
                report['core'] = session['compositor_build']
                if bundle:
                    proof['verify_compositor'](session, product, bundle)
                    report['frontend_sha256'] = proof['verify_portal_frontend'](session, product)
                elif report['upstream_portal']:
                    with Path('/proc', str(session['portal_frontend_pid']), 'exe').open('rb') as binary:
                        report['frontend_sha256'] = hashlib.file_digest(binary, 'sha256').hexdigest()
                if portal_version:
                    if bundle:
                        binary, _ = proof['portal_frontend_path'](product)
                        runtime = binary.parent.parent
                    else:
                        from portal_upstream_runtime import verify as verify_upstream

                        runtime = verify_upstream()
                    process = Path('/proc', str(session['portal_frontend_pid']))
                    assert (process/'exe').resolve(strict=True) == runtime/'libexec/xdg-desktop-portal'
                    mappings = (process/'maps').read_text()
                    assert all(str(runtime/'lib'/name) in mappings for name in ('libgio-2.0.so.0', 'libglib-2.0.so.0'))
                    report['upstream_runtime'] = str(runtime)
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        desk = HELPERS['Desktop'](run, session, control, remote)
                        processes = asyncio.run(exercise(desk, servers, report, record, default, app_id, profile))
                    finally:
                        if remote is not None:
                            remote.close(control)
            wait(lambda: all(process_start(pid) != start for pid, start in processes),
                 'the two original browser processes exit during session cleanup', 10)
        assert not fixture.exists()
        assert before == [path_identity(path) for path in refs]
        assert report['sources'] == sources()
        if bundle:
            record('the original portal and compositor were launched from the verified installed bundle')
        if report['upstream_portal']:
            record('all six browser windows resolve to the two original named Dock groups')
        record('the isolated session and browsers exit, temporary profiles are removed, and the reference display stays intact')
        report['passed'] = True
    except Exception:
        report['error'] = traceback.format_exc()
        print(report['error'], flush=True)
    finally:
        if bundle:
            try:
                report['sealed_after_run'] = Releases(Path(store)).validate(bundle_name) == (product, bundle)
            except (OSError, ValueError) as error:
                report.update(sealed_after_run=False, seal_error=str(error))
            if not report['sealed_after_run']:
                report['passed'] = False
        (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
