#!/usr/bin/env python3
"""Verify immediate remote IME toggling after focus/DPR changes.

Originally failed at cycle zero; keep the input sequence free of readiness waits.
Only the owned fixture's input and optional Wayland protocol log are recorded.
"""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import socket
import subprocess
import time
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError, sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from measurement_window import browser_window_pid
from remote_measurement import ViewerMeasurement, check_capture, launch_flags, link_mode
from stock_ime_runtime import default_runtime as default_ime_runtime
from validation import path_identity, verification_root, verifier_session_env, wait

ROOT = Path(__file__).resolve().parents[1]


def toolbar_click(page, selector, native=None):
    locator = page.locator(selector)
    if native:
        # Firefox mouse coordinates precede its real browser zoom.
        assert locator.is_enabled(), f'{selector} disabled'
        native.browser_click(locator)
    elif selector == '#ime':
        # This button sends Ctrl+Space and refocuses the canvas. Keep locator
        # actionability, but don't wait for a navigation or retry a toggle.
        locator.click(no_wait_after=True)
    else:
        locator.click()


def observe_keys(page, cdp, wire):
    def record(frame, timestamp):
        if isinstance(frame, bytes) and ((len(frame) == 8 and frame[0] == 4) or
                                        (len(frame) == 12 and frame[:2] == b'\xff\0')):
            wire.append({'monotonic': timestamp, 'hex': frame.hex()})

    if cdp is None:
        def opened(socket):
            if urlsplit(socket.url).path == '/websocket':
                socket.on('framesent', lambda frame: record(frame, time.monotonic()))

        page.on('websocket', opened)
        return 'Playwright WebSocket callback'

    def sent(event):
        response = event['response']
        if response['opcode'] == 2:
            record(base64.b64decode(response['payloadData']), event['timestamp'])

    cdp.on('Network.webSocketFrameSent', sent)
    cdp.send('Network.enable')
    return 'CDP Network.webSocketFrameSent'


def report_metrics(control):
    # The diagnostic needs lease generations, never the browser credential.
    reply = control.request('metrics')
    reply.get('remote_input', {}).pop('browser_lease', None)
    return reply


def failure_site(error):
    # Browser exceptions can include a full link or session credentials.
    # Preserve the location and the check in diagnose(), never the raw message.
    return {'error': type(error).__name__,
            'frames': [f'{Path(f.filename).name}:{f.lineno}' for f in traceback.extract_tb(error.__traceback__)]}


def editor_identity(window):
    return {key: window[key] for key in ('id', 'pid', 'window_generation')}


def new_lease(previous, current):
    if current['phase'] != 'active' or current['browser_lease'] == previous['browser_lease']:
        return False
    assert current['browser_lease'] and current['source_epoch'] == previous['source_epoch']
    assert current['owner_generation'] == previous['owner_generation']
    assert current['lease_generation'] > previous['lease_generation']
    assert current['terminal_count'] == previous['expected_terminal']
    return current['lease_generation']


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--cycles', type=int, default=40)
    parser.add_argument('--wayland-debug', action='store_true')
    parser.add_argument('--ime-wayland-debug', action='store_true', help='trace the private Fcitx Wayland client')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--direct-desktop', action='store_true', help='use Headless HD instead of X11 RFB')
    engine = parser.add_mutually_exclusive_group()
    engine.add_argument('--firefox-executable', type=Path, help='use Firefox with native zoom on the private display')
    engine.add_argument('--chromium-executable', type=Path)
    parser.add_argument('--stock-capture', action='store_true', help='use original Debian capture in checkout runs')
    parser.add_argument('--stock-ime', action='store_true', help='use original Debian Fcitx in checkout runs')
    parser.add_argument('--ime-backports', action='store_true', help='use the original Debian Backports Fcitx in checkout runs')
    parser.add_argument('--reconnect-preedit', action='store_true',
                        help='alternate Disconnect and page reload with an uncommitted Fcitx candidate')
    parser.add_argument('--restore-bandwidth-checkbox', action='store_true',
                        help='model form restoration on HD reload without selecting a manual encoding')
    args = parser.parse_args()
    if not __debug__:
        parser.error('assertions are required')
    if not 1 <= args.cycles <= 100:
        parser.error('cycles must be in 1..100')
    if args.restore_bandwidth_checkbox and not (args.direct_desktop and args.reconnect_preedit and args.cycles >= 2):
        parser.error('--restore-bandwidth-checkbox requires HD preedit reconnects and at least two cycles')
    if args.installed_bundle and (args.stock_capture or args.stock_ime or args.ime_backports):
        parser.error('installed bundles select their own capture and input method runtimes')
    if args.direct_desktop and args.stock_capture:
        parser.error('--stock-capture requires the X11 backend')
    backend, mode = ('headless', 'hd') if args.direct_desktop else ('x11', 'rfb')
    firefox = args.firefox_executable is not None
    if firefox:
        remote = runpy.run_path(str(ROOT/'scripts/verify-remote-dual-output.py'))
        args.firefox_executable = args.firefox_executable.resolve(strict=True)
    run = verification_root(ROOT) / f"ime-focus-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    env = dict(os.environ)
    if args.wayland_debug:
        env['WAYLAND_DEBUG'] = '1'
    if args.ime_wayland_debug:
        env['LUMA_IME_WAYLAND_DEBUG'] = 'client'
    product, bundle = ROOT, None
    command = [str(ROOT / 'scripts/run-session.sh'), '--profile', args.profile]
    result = {'scope': 'immediate Ctrl+Space from remote toolbar after native focus/DPR change',
              'wayland_debug': args.wayland_debug, 'cycles': [], 'gpu_validation': False,
              'ime_wayland_debug': env.get('LUMA_IME_WAYLAND_DEBUG', '0'),
              'text_input': 'paired XTest key events on the private browser display',
              'reconnect_preedit': args.reconnect_preedit, 'mode': mode,
              'restore_bandwidth_checkbox': args.restore_bandwidth_checkbox,
              'browser_engine': 'firefox' if firefox else 'chromium', 'document_requests': 0,
              'verifier_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'browser_fixture_sha256': hashlib.sha256((ROOT / 'scripts/browser_fixture.py').read_bytes()).hexdigest()}
    if args.installed_bundle:
        from releasectl import Releases

        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        command = ['/usr/bin/python3', '-B', str(ROOT / 'scripts/releasectl.py'), '--store', str(releases.store),
                   'launch', '--bundle', name, '--']
        result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        result['installed_bundle']['payload_sha256'] = bundle['payload']['sha256']
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference_before = [path_identity(path) for path in references]
    flags = ['--with-demo', '--with-ime', *launch_flags(backend, mode), '--output-dir', str(run)]
    if args.stock_capture:
        flags.append('--remote-stock-capture')
    if args.stock_ime:
        flags.append('--stock-ime')
    if args.ime_backports:
        flags.append('--ime-backports')
    process = subprocess.Popen([*command, *flags],
                               cwd=product, env=verifier_session_env(env), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               start_new_session=True)
    session = browser = None
    wire = []
    try:
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run / 'session.json').exists()
        wait(ready, 'IME focus diagnostic session', 40)
        session = json.loads((run / 'session.json').read_text())
        if bundle:
            ime_runtime = bundle.get('ime', {}).get('runtime')
        elif args.ime_backports:
            ime_runtime = 'backports'
        elif args.stock_ime:
            ime_runtime = 'system'
        else:
            ime_runtime = default_ime_runtime()
        assert bool(session.get('stock_ime')) == bool(ime_runtime)
        assert bool(session.get('ime_backports_root')) == (ime_runtime == 'backports')
        result['qt_runtime'] = session['qt_build']
        result['host_backend'] = session['host_backend']
        result['capture'] = check_capture(session, backend, product, bundle)
        executable = Path('/proc', str(session['compositor_pid']), 'exe')
        with executable.open('rb') as binary:
            result['compositor_sha256'] = hashlib.file_digest(binary, 'sha256').hexdigest()
        assert result['compositor_sha256'] == session['compositor_build']['sha256']
        if bundle:
            assert executable.resolve(strict=True) == product / 'target' / bundle['profile'] / 'luma-compositor'
            assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
        with sync_playwright() as playwright, ControlClient(session['runtime']) as control:
            browser = BrowserFixture(run, playwright, firefox=firefox,
                                     firefox_executable=args.firefox_executable,
                                     firefox_native_viewport=firefox, chromium_executable=args.chromium_executable,
                                     firefox_prefs=remote['FirefoxViewport'].preferences if firefox else None)
            page = browser.page
            result['browser'] = browser.browser.version
            if firefox:
                result['firefox_viewport_sha256'] = hashlib.sha256(Path(remote['__file__']).read_bytes()).hexdigest()
                executable = args.firefox_executable
                if args.direct_desktop:
                    pid = browser_window_pid(browser)
                    running = Path('/proc', str(pid), 'exe')
                    assert running.resolve(strict=True) in (executable, executable.with_name('firefox-bin'))
                    executable = running
                cdp = None
                viewport = remote['FirefoxViewport'](browser)
                viewport(1440, 1040, 1)
                native = remote['Viewer'](run, session, control, page, native_browser_zoom=True)
            else:
                executable = Path('/proc', str(browser.children[-1].pid), 'exe')
                if args.chromium_executable:
                    assert executable.resolve(strict=True) == args.chromium_executable.resolve(strict=True)
                cdp = page.context.new_cdp_session(page)
                native = None

                def viewport(width, height, scale):
                    cdp.send('Emulation.setDeviceMetricsOverride', {'width': width, 'height': height,
                             'deviceScaleFactor': scale, 'mobile': False})

            with executable.open('rb') as binary:
                result['browser_executable_sha256'] = hashlib.file_digest(binary, 'sha256').hexdigest()
            result['wire_clock'] = observe_keys(page, cdp, wire)
            viewer = ViewerMeasurement(page)
            link = (run / 'remote-url').read_text().strip()
            assert link_mode(link) == mode
            page.goto(link)
            page.locator('body[data-state="connected"]').wait_for()
            result['viewer'] = viewer.read(mode)
            if args.restore_bandwidth_checkbox:
                # Model a restored form control before the Luma module runs.
                # Do not dispatch a change event or write a user preference.
                page.add_init_script('''(() => {
                    const restore = new MutationObserver(() => {
                        const field = document.querySelector('#bandwidth-saving');
                        if (!field) return;
                        restore.disconnect();
                        if (field.dataset.mode === undefined) {
                            field.checked = true;
                            field.dataset.restoredForTest = '1';
                        }
                    });
                    restore.observe(document, {childList: true, subtree: true});
                })()''')
            browser.focus()

            def observe_document(request):
                if request.is_navigation_request() and request.frame == page.main_frame:
                    result['document_requests'] += 1

            page.on('request', observe_document)

            def app():
                return next(w for w in control.state()['state']['windows'] if w['pid'] == session['demo_pid'])
            def state():
                return json.loads((run / 'qt-ime.json').read_text())
            def output():
                return control.state()['state']['outputs'][0]
            def click(x, y):
                screen = output()
                box = page.locator('canvas').bounding_box()
                send = native.mouse_click if native else page.mouse.click
                send(box['x'] + (x - screen['x']) * box['width'] / screen['width'],
                     box['y'] + (y - screen['y']) * box['height'] / screen['height'])

            def lease():
                return control.request('remote_input_status')['remote_input']

            def button(selector):
                try:
                    toolbar_click(page, selector, native)
                except (PlaywrightError, AssertionError):
                    diagnose('click ' + selector)
                    raise

            def diagnose(description, expected_text=None):
                failure = result['failure'] = {
                    'cycle': cycle, 'dpr': dpr, 'check': description,
                    'expected_text': expected_text, 'monotonic': time.monotonic(),
                }
                # Editor polling may leave protocol notifications queued in Playwright.
                # Drain them after a failure and keep Chromium's original timestamps.
                try:
                    if cdp:
                        cdp.send('Performance.getMetrics')
                    else:
                        page.wait_for_timeout(0)
                except PlaywrightError as error:
                    failure['wire_observation_error'] = type(error).__name__
                failure['wire_keys'] = wire.copy()
                try:
                    failure['state'] = state()
                    failure['control'] = control.state()['state']
                    failure['metrics'] = report_metrics(control)
                except (OSError, ValueError, RuntimeError) as error:
                    failure['observation_error'] = type(error).__name__

            def expect_editor(check, description, timeout=15, *, expected_text=None):
                try:
                    return wait(check, description, timeout)
                except AssertionError:
                    diagnose(description, expected_text)
                    raise

            def reconnect_preedit(cycle, expected):
                # Exercise both reconnect paths at both scales in four cycles.
                method = 'reload' if cycle % 4 in (1, 2) else 'disconnect'
                original, stale = app(), lease()
                assert stale['phase'] == 'active' and stale['browser_lease'] and original['active']
                assert editor_identity(original) == identity
                button('#ime')
                browser.tap_x11_keys('ceshi', interval=0.04)
                expect_editor(lambda: state()['preedit'].replace(' ', '') == 'ceshi' and app()['input_popups'],
                              'the original editor displays the uncommitted Fcitx candidate', expected_text=expected)
                assert state()['text'] == expected
                attempt = result['reconnect_attempt'] = {'cycle': cycle, 'method': method, 'window': original['id']}

                def clean_preedit(*, focused=False):
                    client, window = state(), app()
                    attempt['editor'] = {key: client[key] for key in ('text', 'preedit', 'focused')}
                    attempt['window_active'] = window['active']
                    attempt['popups'] = len(window['input_popups'])
                    return (not client['preedit'] and not window['input_popups']
                            and (not focused or (window['active'] and client['focused'])))

                viewer.handshakes.clear()
                if method == 'reload':
                    page.reload(wait_until='domcontentloaded')
                else:
                    button('#disconnect')
                    page.locator('#reconnect').wait_for(state='visible', timeout=10000)
                    expect_editor(clean_preedit, 'disconnect withdraws preedit and its candidate', expected_text=expected)
                    assert state()['text'] == expected
                    button('#reconnect')
                page.locator('body[data-state="connected"]').wait_for(timeout=15000)
                generation = wait(lambda: new_lease(stale, lease()), 'a new authenticated lease')
                if args.direct_desktop and method == 'reload':
                    encoding = attempt['encoding'] = page.locator('#bandwidth-saving').evaluate('''field => ({
                        restored: field.dataset.restoredForTest === '1',
                        mode: field.dataset.mode,
                        saved: JSON.parse(sessionStorage.getItem('luma.viewer.encoding'))?.bandwidthSaving ?? null
                    })''')
                    if args.restore_bandwidth_checkbox:
                        assert encoding == {'restored': True, 'mode': 'automatic', 'saved': None}
                observed = viewer.read(mode)
                assert observed['dpr'] == dpr and output()['scale'] == dpr
                expect_editor(lambda: clean_preedit(focused=True),
                              'the new lease restores the same editor with clean input state', expected_text=expected)
                assert editor_identity(app()) == identity and state()['text'] == expected
                page.locator('canvas').focus()
                browser.tap_x11_keys(('space',))
                expect_editor(lambda: state()['text'] == expected + ' ' and not state()['preedit'],
                              'the first Space inserts one space and never confirms the old candidate',
                              expected_text=expected + ' ')
                browser.tap_x11_keys('x')
                entered = expect_editor(lambda: client if (client := state())['preedit'] or client['text'] != expected + ' '
                                        else None, 'new input reaches the original editor')
                if entered['preedit']:
                    assert entered['preedit'] == 'x' and entered['text'] == expected + ' '
                    browser.tap_x11_keys(('Escape',))
                    expect_editor(lambda: (client := state())['text'] == expected + ' ' and not client['preedit'],
                                  'Escape cancels fresh composition without committing it',
                                  expected_text=expected + ' ')
                    button('#ime')
                    browser.tap_x11_keys('x')
                expect_editor(lambda: state()['text'] == expected + ' x' and not state()['preedit'],
                              'fresh English input reaches the same editor', expected_text=expected + ' x')
                result.pop('reconnect_attempt')
                return {'method': method, 'window': original['id'], 'retained_mode': bool(entered['preedit']),
                        'encoding': attempt.get('encoding'),
                        'lease_generation': generation, 'viewer': observed}

            identity = result['editor'] = editor_identity(app())
            expected = state()['text']
            reloads = 0
            for cycle in range(args.cycles):
                dpr = 1 if cycle % 2 else 2
                work = output()['work_area']
                click(work['x'] + work['width'] - 24, work['y'] + 40)
                wait(lambda: not app()['active'], 'the desktop click removes Notes focus')
                viewport(1440 + 4 * dpr, 1040, dpr)
                wait(lambda: control.state()['state']['outputs'][0]['scale'] == dpr
                     and page.evaluate('document.body.dataset.state') == 'connected', 'output and viewer ready')
                window = app()
                assert editor_identity(window) == identity
                click(window['x'] + 100, window['y'] + 180)
                page.keyboard.press('Control+End')
                button('#ime')
                browser.tap_x11_keys('nihao', interval=0.04)
                expect_editor(lambda: state()['preedit'].replace(' ', '') == 'nihao',
                              'Pinyin after refocus', 3, expected_text=expected)
                browser.tap_x11_keys(('space',))
                expected += '你好'
                expect_editor(lambda: not state()['preedit'] and state()['text'] == expected,
                              'exact Chinese commit', expected_text=expected)
                button('#ime')
                browser.tap_x11_keys('x')
                expected += 'x'
                expect_editor(lambda: state()['text'] == expected and not state()['preedit'],
                              'exact English text restored', expected_text=expected)
                assert viewer.read(mode)['dpr'] == dpr
                sample = {'cycle': cycle, 'dpr': dpr, 'passed': True, 'text_length': len(expected)}
                if args.reconnect_preedit:
                    sample['preedit_reconnect'] = reconnect_preedit(cycle, expected)
                    reloads += sample['preedit_reconnect']['method'] == 'reload'
                    expected += ' x'
                    sample['text_length'] = len(expected)
                assert editor_identity(app()) == identity
                assert result['document_requests'] == reloads, 'unexpected viewer navigation'
                result['cycles'].append(sample)
                print('cycle', cycle, flush=True)
            def released_keys():
                metrics = report_metrics(control)
                result['metrics'] = metrics
                # Text is committed on key press. The final release arrives
                # separately from the authenticated RFB stream.
                return not any(metrics[key] for key in ('keyboard_pressed_count', 'keyboard_ctrl',
                                                        'pointer_buttons_pressed', 'pointer_internal_pressed_count'))

            wait(released_keys, 'Core receives the final RFB key release', 2)
            gate = result['metrics']['ime_gate']
            assert gate['pending_keys'] == gate['suppressed_keys'] == result['metrics']['keyboard_pressed_count'] == 0
            assert not result['metrics']['keyboard_ctrl']
            assert gate['counters']['timeout'] == gate['counters']['overflow'] == 0, gate
            result['final_text'] = state()['text']
            assert result['final_text'] == expected and not state()['preedit']
            if session.get('stock_ime'):
                from stock_ime_runtime import observe_daemon

                result['system_fcitx'] = observe_daemon(session['ime_pid'], Path(session.get('ime_backports_root') or '/'))
            browser.close()
            browser = None
        if bundle:
            assert releases.validate(name) == (product, bundle)
            result['installed_bundle']['sealed_after_run'] = True
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, **failure_site(error))
        if wire and 'failure' not in result:
            result['failure'] = {'cycle': len(result['cycles']), 'wire_keys': wire}
    finally:
        if browser:
            browser.close()
        if process.poll() is None:
            os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
        process.communicate(timeout=20)
        if session:
            owned = [session[key] for key in ('session_pid', 'compositor_pid', 'shell_pid', 'demo_pid', 'ime_pid')]
            owned.extend(session['remote_pids'])
            with socket.socket() as probe:
                port_closed = probe.connect_ex(('127.0.0.1', session['remote']['port'])) != 0
            result['cleanup_details'] = {'runtime_removed': not Path(session['runtime']).exists(),
                'credentials_removed': not (run / 'remote-url').exists(), 'port_closed': port_closed,
                'owned_processes_gone': all(not Path(f'/proc/{pid}').exists() for pid in owned)}
            result['reference_unchanged'] = [path_identity(path) for path in references] == reference_before
            result['cleanup'] = (process.returncode == 0 and all(result['cleanup_details'].values())
                                 and result['reference_unchanged'])
            result['passed'] = result.get('passed', False) and result['cleanup']
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        print(run, flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'IME focus diagnostic failed'))


if __name__ == '__main__':
    main()
