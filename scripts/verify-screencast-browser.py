#!/usr/bin/env python3
"""Verify an installed Chrome's getDisplayMedia against the real Luma portal."""
import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
from threading import Thread
import traceback

from playwright.sync_api import sync_playwright

from application_model import install_fixture_entry
from capture import capture as capture_x11
from control_client import ControlClient
from screencast_runtime import ROOT, digest, verify
from session_profile import SessionProfile
from validation import wait
from validation_remote import RemoteInput
from validation_screencast import add_bundle_arguments, select_bundle

HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
HTML = ROOT/'tests/clients/screencast_browser.html'
DESKTOP_ID = 'org.luma.ChromeScreencast.desktop'
TITLE = 'Luma ScreenCast browser check'
CONSENT = 'org.luma.ScreencastConsent'


@contextmanager
def page_server():
    class Page(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            if self.path not in ('/', '/?surface=window'):
                self.send_error(404)
                return
            page = HTML.read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(page)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(page)

    with ThreadingHTTPServer(('127.0.0.1', 0), Page) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/'
        finally:
            server.shutdown()
            thread.join(timeout=5)


def exercise(work, base, desk, url, record, result, window_fixture=None, stop_key='F7'):
    debug = work/'browser'/'DevToolsActivePort'
    if window_fixture:
        target = desk.open_app(window_fixture['WINDOW_TARGET_TITLE'], window_fixture['WINDOW_TARGET'])
        physical = [target[key] for key in ('width', 'height')]
        before, after = (list(bytes.fromhex(window_fixture[key][1:]))
                         for key in ('WINDOW_START_COLOR', 'WINDOW_UPDATED_COLOR'))
    def browser_window():
        state = desk.state()
        ids = {window_id for app in state['applications'] if app['desktop_id'] == DESKTOP_ID
               for window_id in app['mapped_window_ids']}
        return next((window for window in state['windows'] if window['id'] in ids
                     and window['backend'] == 'wayland' and window['visible'] and window['buffer']), None)

    desk.request_app(DESKTOP_ID)
    browser = wait(browser_window, 'the Launcher maps the owned Wayland browser')
    result['browser_app_id'] = browser['app_id']
    result['browser_executable_sha256'] = digest(Path('/proc', str(browser['pid']), 'exe'))
    wait(debug.is_file, 'the owned browser debugging endpoint')
    port = int(debug.read_text().splitlines()[0])
    session = desk.session
    if not window_fixture:
        physical = [desk.state()['outputs'][0][name] for name in ('physical_width', 'physical_height')]
        before, after = [177, 26, 106], [32, 152, 64]
    scale = desk.state()['outputs'][0]['scale']

    def capture(name):
        return capture_x11(session['display'], session['xauthority'], base/name if name else None,
                           session['host_window'])

    def indicator():
        return next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'screen_sharing'
                     and w['visible'] and w['buffer']), None)

    with sync_playwright() as playwright:
        chrome = playwright.chromium.connect_over_cdp(f'http://127.0.0.1:{port}', no_defaults=True)
        page = chrome.contexts[0].pages[0]
        page.wait_for_url(url)
        assert page.title() == TITLE

        def presented_consent():
            prompt = desk.window(CONSENT)
            if prompt and prompt['active'] and prompt['id'] in desk.control.request('metrics')['presented_windows']:
                return prompt

        def request_consent():
            page.locator('#share').click()

            def choice():
                if prompt := presented_consent():
                    return prompt
                state = page.evaluate('window.captureResult')
                if state['status'] != 'requesting':
                    raise AssertionError(state)
                return None

            try:
                return wait(choice, 'the real Luma consent window for Chrome', 8)
            except (AssertionError, TimeoutError):
                capture('chrome-request.png')
                result['failure_windows'] = [
                    dict(app_id=w['app_id'], title=w['title'], active=w['active'])
                    for w in desk.state()['windows'] if w['visible']]
                raise

        def approve():
            if window_fixture:
                # The other app was opened first and is the last source in the chooser.
                desk.send('key', 'Shift_L+Tab', 'space', 'End', 'Return', 'Tab')
            desk.send('key', 'Tab', 'space')

        request_consent()
        desk.send('key', 'Escape')
        wait(lambda: not desk.window(CONSENT), 'Luma dismisses the rejected request')
        assert page.evaluate('document.querySelector("video").srcObject === null') and not indicator()
        if page.evaluate('captureResult.status') == 'requesting':
            # Chrome can offer another source after the compositor cancels.
            wait(lambda: (window := browser_window()) and window['active'], 'Chrome regains focus')
            desk.send('key', 'Escape')
        page.wait_for_function("captureResult.status === 'error'", timeout=8000)
        result['denial'] = page.evaluate('captureResult')
        assert not indicator()
        record('Chrome gets no media when the user cancels Luma consent')

        request_consent()
        approve()
        wait(lambda: not desk.window(CONSENT) and indicator()
             and (browser := browser_window()) and browser['active'],
             'Chrome regains focus with the approved capture source')

        def browser_confirmation():
            if page.evaluate('captureResult.status') != 'requesting':
                return 'finished'
            # Native Chrome Views controls are outside the web document. The
            # blue Share button is the only filled accent in the lower right.
            browser = browser_window()
            if not browser:
                return None
            image = capture(None)
            left, right = (round((browser['x']+browser['width']*fraction)*scale) for fraction in (.55, .92))
            top, bottom = (round((browser['y']+browser['height']*fraction)*scale) for fraction in (.68, 1))
            blue = (11, 87, 208)
            for y in range(top, min(bottom, image.height)-8, 3):
                for x in range(left, min(right, image.width)-30, 5):
                    if all(image.getpixel((x+dx, y+dy)) == blue for dx in (0, 12, 24) for dy in (0, 5)):
                        return x+12, y+3
            return None

        try:
            button = wait(browser_confirmation, 'Chrome renders its native Share confirmation', 8)
            if button != 'finished':
                desk.send('mousemove', *button, 'click', 1)
            page.wait_for_function("captureResult.status !== 'requesting'", timeout=10000)
        except Exception:
            capture('chrome-approved.png')
            raise
        result['approved'] = page.evaluate('captureResult')
        assert result['approved']['status'] == 'live', result['approved']
        surface = 'window' if window_fixture else 'monitor'
        assert result['approved']['settings']['displaySurface'] == surface, result['approved']

        def first_frame_or_confirmation():
            if presented_consent():
                return 'reopen'
            frame = page.evaluate('readSharedVideo', before)
            return frame if frame and frame['samples'] > 1200 else None

        result['system_confirmations'] = 1
        function = '(expected) => (frame => frame && frame.samples > 1200 && frame)(readSharedVideo(expected))'
        try:
            if wait(first_frame_or_confirmation, 'Chrome reopens the source or decodes video', 12) == 'reopen':
                # Chrome can create a second portal session to open the source
                # chosen in its preview. Luma requires consent for each session.
                approve()
                result['system_confirmations'] += 1
            first = page.wait_for_function(function, arg=before, timeout=12000).json_value()
        except Exception:
            result['decoded_probe'] = page.evaluate('readSharedVideo', before)
            result['video_status'] = page.evaluate('videoStatus()')
            capture('chrome-decoding.png')
            raise
        if window_fixture:
            paint = work/(window_fixture['WINDOW_TARGET']+'.color')
            change = paint.with_suffix('.new')
            change.write_text(window_fixture['WINDOW_UPDATED_COLOR'])
            change.replace(paint)
        else:
            page.locator('#change').click()
        second = page.wait_for_function(function, arg=after, timeout=12000).json_value()
        assert [first['width'], first['height']] == [second['width'], second['height']] == physical
        result['decoded'] = [first, second]
        if window_fixture:
            assert min(first['samples'], second['samples']) >= physical[0]*physical[1]*.99/8
            record('Chrome decodes both color states of the selected Wayland window at its actual size')
        else:
            record('Chrome decodes both real desktop color states at monitor size')

        banner = wait(indicator, 'the desktop exposes Stop sharing')
        if window_fixture:
            browser = wait(lambda: (window := browser_window()) and window['active'] and window,
                           'Chrome keeps keyboard focus during the window share')
            if stop_key != 'F7':
                generation = desk.state()['screencast_generation']
                desk.send('key', 'Super_L+F7')
                wait(lambda: not desk.control.request('metrics')['system_keys']['physical_keys'],
                     'former stop chord releases')
                assert desk.state()['screencast_generation'] == generation
                assert page.evaluate("captureResult.status !== 'ended'")
                record('the former Stop sharing chord leaves the live window share running')
            desk.send('key', 'Super_L+'+stop_key)
        else:
            desk.click(banner, dict(x=banner['width']-90, y=4, width=60, height=32))
        page.wait_for_function("captureResult.status === 'ended'", timeout=12000)
        wait(lambda: not indicator(), 'the sharing indicator is gone after stopping')
        if window_fixture:
            current = browser_window()
            assert current['id'] == browser['id'] and current['active']
            record(f'Super+{stop_key} ends the JavaScript video track and preserves Chrome focus')
        else:
            record('Stop sharing ends the live JavaScript video track')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chrome', type=Path, default=Path('/usr/bin/google-chrome-stable'))
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--window', action='store_true')
    parser.add_argument('--stop-key', choices=('F7','F1'), default='F7')
    add_bundle_arguments(parser)
    options = parser.parse_args()
    if options.stop_key != 'F7' and not options.window:
        parser.error('--stop-key requires --window')
    chrome = options.chrome.resolve(strict=True)
    product_root, launcher, installed = select_bundle(parser, options, ROOT)
    base = Path(tempfile.mkdtemp(prefix='screencast-chrome-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, checks=[], window=options.window,
                  consent_sha256=digest(product_root/'portal/ScreenshotConsent.qml'),
                  version=subprocess.check_output([chrome, '--version'], text=True).strip(),
                  remote_input=options.remote_input, page_sha256=digest(HTML))
    if installed:
        result.update(installed_bundle=installed, runtime=installed['screencast']['runtime'])
    else:
        result['runtime'] = verify().name
    profile_name = installed['profile'] if installed else 'release'

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    try:
        with tempfile.TemporaryDirectory(prefix='luma-screen-chrome-', dir='/tmp') as temporary, page_server() as url:
            work = Path(temporary)
            profile, home = work/'profile', work/'home'
            SessionProfile(profile).close()
            window_fixture = None
            if options.window:
                window_fixture = runpy.run_path(str(ROOT/'scripts/verify-screencast-portal.py'))
                window_fixture['install_window_fixtures'](work, profile)
                url += '?surface=window'
            home.mkdir(mode=0o700)
            install_fixture_entry(profile/'data', DESKTOP_ID, 'Chrome ScreenCast check',
                [chrome, '--ozone-platform=wayland', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
                 '--disable-background-networking', '--disable-component-update', '--no-proxy-server',
                 '--password-store=basic', f'--user-data-dir={work/"browser"}', '--remote-debugging-port=0',
                 '--window-position=30,100', '--window-size=880,600', '--enable-logging',
                 f'--log-file={base/"chrome.log"}',
                 '--vmodule=shared_screencast_stream=4,screencast_portal=2,base_capturer_pipewire=4,desktop_capture_device=4', url],
                visible=True, app_ids=('google-chrome', 'chromium', 'chromium-browser', 'org.chromium.Chromium'))
            live = base/'live'
            with HELPERS['launch'](live, home, profile, remote=options.remote_input,
                                   demo=not options.window, session_root=product_root, launcher=launcher,
                                   extra_args=['--profile', profile_name, '--with-screen-cast']) as (_, session):
                result['compositor'] = session['compositor_build']
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, live, control) if options.remote_input else None
                    try:
                        desk = HELPERS['Desktop'](live, session, control, remote)
                        if options.stop_key != 'F7':
                            shortcuts = desk.state()['shortcuts']
                            bindings = dict(shortcuts['bindings'], stop_sharing=options.stop_key)
                            reply = control.request('set_shortcuts', revision=shortcuts['revision'], bindings=bindings)
                            assert reply['status'] == 'accepted' and reply['shortcuts']['bindings'] == bindings
                        exercise(work, base, desk, url, record, result, window_fixture, options.stop_key)
                    finally:
                        if remote:
                            remote.close(control)
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
