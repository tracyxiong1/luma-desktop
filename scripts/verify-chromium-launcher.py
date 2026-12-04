#!/usr/bin/env python3
"""Launch an explicit Chromium build and open a web link in the same private profile."""
import argparse
import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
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
        page = f'<title>{TITLE}</title><input aria-label="Text">'.encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def log_message(self, *_):
        pass


async def open_link(portal, session, url):
    bus = await portal['MessageBus'](bus_address=session['dbus_address']).connect()
    try:
        caller = portal['PortalClient'](bus)
        await caller.init()
        options = {'handle_token': portal['Variant']('s', 'browser_'+uuid4().hex)}
        handle, = await caller.call(
            portal['FRONTEND'], portal['OBJECT'], 'org.freedesktop.portal.OpenURI', 'OpenURI',
            'ssa{sv}', ['', url, options])
        assert await caller.response(handle) == [0, {}]
    finally:
        bus.disconnect()


def exercise(portal, desk, profile, binary, url, record):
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
    assert (process/'exe').resolve(strict=True) == binary
    profile_lock = profile/'config/luma-chromium/SingletonLock'
    assert profile_lock.is_symlink(), profile_lock
    assert profile_lock.readlink().name.rsplit('-', 1)[-1] == str(window['pid'])
    record('the Launcher opens the chosen executable inside the independent profile')
    asyncio.run(open_link(portal, desk.session, url))
    destination = wait(lambda: next((w for w in desk.state()['windows']
                                    if TITLE in w['title'] and w['visible'] and w['buffer']), None),
                       'the real Chromium loads the original link')
    assert destination['pid'] == window['pid'], 'OpenURI selected another browser process'
    record('OpenURI sends the exact web link to the original Chromium process')


def check_explicit_default(portal, desk, profile, url, record):
    alternative = 'org.luma.OtherBrowser.desktop'
    marker = profile/'opened-web-link'
    install_fixture_entry(profile/'data', alternative, 'Test Web Handler',
                          ['/usr/bin/python3', '-c',
                           'from pathlib import Path; import sys; Path(sys.argv[1]).write_text(sys.argv[2])',
                           str(marker)], uri_argument=True, mime_types=WEB_TYPES)
    (profile/'config/mimeapps.list').write_text('[Default Applications]\n'+
                                              ''.join(f'{mime}={alternative};\n' for mime in WEB_TYPES))
    asyncio.run(open_link(portal, desk.session, url))
    wait(lambda: marker.is_file() and marker.read_text() == url,
         'an explicit default still receives the link instead of bundled Chromium')
    record('a saved default application takes precedence over bundled Chromium')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('chromium', type=Path)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--bundled-browser', action='store_true',
                        help='exercise the bundled browser without a session executable override')
    args = parser.parse_args()
    if args.bundled_browser and not args.installed_bundle:
        parser.error('--bundled-browser requires --installed-bundle')
    binary = args.chromium.resolve(strict=True)
    portal = runpy.run_path(str(ROOT/'scripts/verify-screenshot-portal.py'))
    helpers = portal['HELPERS']
    launch = helpers['launch']
    result = {'passed': False, 'remote_input': args.remote_input, 'checks': [],
              'browser': subprocess.check_output([binary, '--version'], text=True).strip()}
    with binary.open('rb') as stream:
        result['browser_sha256'] = hashlib.file_digest(stream, 'sha256').hexdigest()
    if args.installed_bundle:
        directory, manifest, launch = helpers['installed_launch'](*args.installed_bundle)
        if args.bundled_browser and ('chromium' not in manifest or binary != directory/'.local/chromium/chrome'):
            parser.error('expected the Chromium executable from the selected bundle')
        result['bundle'] = {key: manifest[key] for key in ('name', 'commit', 'payload')}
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
            if not args.bundled_browser:
                (profile/'config/mimeapps.list').write_text('[Default Applications]\n'+
                                                          ''.join(f'{mime}={DESKTOP_ID};\n' for mime in WEB_TYPES))
                flags += ('--chromium-executable', binary)
            url = f'http://127.0.0.1:{server.server_port}{LINK_PATH}'
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with launch(run, home, profile, demo=False, remote=args.remote_input,
                            extra_args=flags) as (_, session):
                    with ControlClient(session['runtime']) as control:
                        remote = RemoteInput(session, run, control) if args.remote_input else None
                        try:
                            desktop = helpers['Desktop'](run, session, control, remote)
                            exercise(portal, desktop, profile, binary, url, record)
                            if args.bundled_browser:
                                check_explicit_default(portal, desktop, profile, url, record)
                        finally:
                            if remote:
                                remote.close(control)
            finally:
                server.shutdown()
                worker.join()

            reopened = base/'reopened'
            with launch(reopened, home, profile, demo=False, extra_args=('--profile', 'release')):
                wait(lambda: any(entry['desktop_id'] == 'org.luma.Notes.desktop' for entry in catalog(reopened)),
                     'the reopened directory has populated')
                assert any(entry['desktop_id'] == DESKTOP_ID for entry in catalog(reopened)) == args.bundled_browser
                assert (profile/'config/luma-chromium/Default/Preferences').is_file()
                record('reopening the same bundle keeps its browser entry and data' if args.bundled_browser else
                       'reopening without the option retains browser data and removes the session entry')
        assert prior == tuple(map(path_identity, reference))
        result['passed'] = True
    finally:
        print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
