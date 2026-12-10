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
import signal
import socket
import subprocess
import time

from playwright.sync_api import Error as PlaywrightError, sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from stock_ime_runtime import default_runtime as default_ime_runtime
from validation import path_identity, wait

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--cycles', type=int, default=40)
    parser.add_argument('--wayland-debug', action='store_true')
    parser.add_argument('--ime-wayland-debug', action='store_true', help='trace the private Fcitx Wayland client')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--stock-capture', action='store_true', help='use original Debian capture in checkout runs')
    parser.add_argument('--stock-ime', action='store_true', help='use original Debian Fcitx in checkout runs')
    parser.add_argument('--ime-backports', action='store_true', help='use the original Debian Backports Fcitx in checkout runs')
    parser.add_argument('--reconnect-preedit', action='store_true',
                        help='alternate Disconnect and page reload with an uncommitted Fcitx candidate')
    args = parser.parse_args()
    if not 1 <= args.cycles <= 100:
        parser.error('cycles must be in 1..100')
    if args.installed_bundle and (args.stock_capture or args.stock_ime or args.ime_backports):
        parser.error('installed bundles select their own capture and input method runtimes')
    run = ROOT / '.local/verification' / f"ime-focus-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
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
              'reconnect_preedit': args.reconnect_preedit,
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
    flags = ['--with-demo', '--with-ime', '--with-remote', '--output-dir', str(run)]
    if args.stock_capture:
        flags.append('--remote-stock-capture')
    if args.stock_ime:
        flags.append('--stock-ime')
    if args.ime_backports:
        flags.append('--ime-backports')
    process = subprocess.Popen([*command, *flags],
                               cwd=product, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               start_new_session=True)
    session = browser = None
    link = ''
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
        executable = Path('/proc', str(session['compositor_pid']), 'exe')
        with executable.open('rb') as binary:
            result['compositor_sha256'] = hashlib.file_digest(binary, 'sha256').hexdigest()
        assert result['compositor_sha256'] == session['compositor_build']['sha256']
        if bundle:
            assert executable.resolve(strict=True) == product / 'target' / bundle['profile'] / 'luma-compositor'
            assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
        with sync_playwright() as playwright, ControlClient(session['runtime']) as control:
            browser = BrowserFixture(run, playwright)
            page = browser.page
            result['browser'] = browser.browser.version
            cdp = page.context.new_cdp_session(page)

            def sent(event):
                response = event['response']
                if response['opcode'] != 2:
                    return
                frame = base64.b64decode(response['payloadData'])
                if ((len(frame) == 8 and frame[0] == 4) or
                        (len(frame) == 12 and frame[:2] == b'\xff\0')):
                    wire.append({'monotonic': event['timestamp'], 'hex': frame.hex()})

            cdp.on('Network.webSocketFrameSent', sent)
            cdp.send('Network.enable')
            link = (run / 'remote-url').read_text().strip()
            page.goto(link)
            page.locator('body[data-state="connected"]').wait_for()
            browser.focus()
            def app():
                return next(w for w in control.state()['state']['windows'] if w['pid'] == session['demo_pid'])
            def state():
                return json.loads((run / 'qt-ime.json').read_text())
            def output():
                return control.state()['state']['outputs'][0]
            def click(x, y):
                screen = output()
                box = page.locator('canvas').bounding_box()
                page.mouse.click(box['x'] + (x - screen['x']) * box['width'] / screen['width'],
                                 box['y'] + (y - screen['y']) * box['height'] / screen['height'])

            def active_lease():
                owner = control.request('remote_input_status')['remote_input']
                return owner['browser_lease'] if owner['phase'] == 'active' else None

            def expect_editor(check, description, timeout=15, *, expected_text=None):
                try:
                    return wait(check, description, timeout)
                except AssertionError:
                    failure = result['failure'] = {
                        'cycle': cycle, 'dpr': dpr, 'check': description,
                        'expected_text': expected_text, 'monotonic': time.monotonic(),
                    }
                    # Editor polling may leave protocol notifications queued in Playwright.
                    # Drain them after a failure and keep Chromium's original timestamps.
                    try:
                        cdp.send('Performance.getMetrics')
                    except PlaywrightError as error:
                        failure['wire_observation_error'] = type(error).__name__
                    failure['wire_keys'] = wire.copy()
                    try:
                        failure['state'] = state()
                        failure['control'] = control.state()['state']
                        failure['metrics'] = control.request('metrics')
                    except (OSError, ValueError, RuntimeError) as error:
                        failure['observation_error'] = type(error).__name__
                    raise

            def reconnect_preedit(cycle, expected):
                # Exercise both reconnect paths at both scales in four cycles.
                method = 'reload' if cycle % 4 in (1, 2) else 'disconnect'
                original = app()
                stale = active_lease()
                assert stale and original['active']
                page.locator('#ime').click()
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
                    return not client['preedit'] and not window['input_popups'] and (window['active'] or not focused)

                if method == 'reload':
                    page.reload(wait_until='domcontentloaded')
                else:
                    page.locator('#disconnect').click()
                    page.locator('#reconnect').wait_for(state='visible', timeout=10000)
                    expect_editor(clean_preedit, 'disconnect withdraws preedit and its candidate', expected_text=expected)
                    assert state()['text'] == expected
                    page.locator('#reconnect').click()
                page.locator('body[data-state="connected"]').wait_for(timeout=15000)
                wait(lambda: (lease := active_lease()) and lease != stale, 'a new authenticated lease')
                expect_editor(lambda: clean_preedit(focused=True),
                              'the new lease restores the same editor with clean input state', expected_text=expected)
                assert (app()['id'], app()['pid'], state()['text']) == (original['id'], original['pid'], expected)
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
                    page.locator('#ime').click()
                    browser.tap_x11_keys('x')
                expect_editor(lambda: state()['text'] == expected + ' x' and not state()['preedit'],
                              'fresh English input reaches the same editor', expected_text=expected + ' x')
                result.pop('reconnect_attempt')
                return {'method': method, 'window': original['id'], 'retained_mode': bool(entered['preedit'])}

            expected = state()['text']
            for cycle in range(args.cycles):
                dpr = 1 if cycle % 2 else 2
                work = output()['work_area']
                click(work['x'] + work['width'] - 24, work['y'] + 40)
                wait(lambda: not app()['active'], 'the desktop click removes Notes focus')
                cdp.send('Emulation.setDeviceMetricsOverride', {'width': 1440 + 4 * dpr, 'height': 1040,
                    'deviceScaleFactor': dpr, 'mobile': False})
                wait(lambda: control.state()['state']['outputs'][0]['scale'] == dpr
                     and page.evaluate('document.body.dataset.state') == 'connected', 'output and viewer ready')
                window = app()
                click(window['x'] + 100, window['y'] + 180)
                page.keyboard.press('Control+End')
                page.locator('#ime').click()
                browser.tap_x11_keys('nihao', interval=0.04)
                expect_editor(lambda: state()['preedit'].replace(' ', '') == 'nihao',
                              'Pinyin after refocus', 3, expected_text=expected)
                browser.tap_x11_keys(('space',))
                expected += '你好'
                expect_editor(lambda: not state()['preedit'] and state()['text'] == expected,
                              'exact Chinese commit', expected_text=expected)
                page.locator('#ime').click()
                browser.tap_x11_keys('x')
                expected += 'x'
                expect_editor(lambda: state()['text'] == expected, 'exact English text restored', expected_text=expected)
                sample = {'cycle': cycle, 'dpr': dpr, 'passed': True, 'text_length': len(expected)}
                if args.reconnect_preedit:
                    sample['preedit_reconnect'] = reconnect_preedit(cycle, expected)
                    expected += ' x'
                    sample['text_length'] = len(expected)
                result['cycles'].append(sample)
                print('cycle', cycle, flush=True)
            def released_keys():
                metrics = control.request('metrics')
                result['metrics'] = metrics
                # Text is committed on key press. The final release arrives
                # separately from the authenticated RFB stream.
                return metrics['keyboard_pressed_count'] == 0 and not metrics['keyboard_ctrl']

            wait(released_keys, 'Core receives the final RFB key release', 2)
            gate = result['metrics']['ime_gate']
            assert gate['pending_keys'] == gate['suppressed_keys'] == result['metrics']['keyboard_pressed_count'] == 0
            assert not result['metrics']['keyboard_ctrl']
            assert gate['counters']['timeout'] == gate['counters']['overflow'] == 0, gate
            result['final_text'] = state()['text']
            if session.get('stock_ime'):
                from stock_ime_runtime import observe_daemon

                result['system_fcitx'] = observe_daemon(session['ime_pid'], Path(session.get('ime_backports_root') or '/'))
            browser.close()
            browser = None
        if bundle:
            assert releases.validate(name) == (product, bundle)
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error).replace(link.partition('#token=')[2], '<redacted>') if link else str(error))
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
