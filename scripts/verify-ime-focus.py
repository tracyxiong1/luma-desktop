#!/usr/bin/env python3
"""Verify immediate remote IME toggling after focus/DPR changes.

Originally failed at cycle zero; keep the input sequence free of readiness waits.
Only the owned fixture's input and optional Wayland protocol log are recorded.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import time

from playwright.sync_api import sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--cycles', type=int, default=40)
    parser.add_argument('--wayland-debug', action='store_true')
    args = parser.parse_args()
    if not 1 <= args.cycles <= 100:
        parser.error('cycles must be in 1..100')
    run = ROOT / '.local/verification' / f"ime-focus-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    env = dict(os.environ)
    if args.wayland_debug:
        env['WAYLAND_DEBUG'] = '1'
    process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-demo', '--with-ime',
                               '--with-remote', '--output-dir', str(run)], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    result = {'scope': 'immediate Ctrl+Space from remote toolbar after native focus/DPR change',
              'wayland_debug': args.wayland_debug, 'cycles': [], 'gpu_validation': False,
              'compositor_sha256': hashlib.sha256((ROOT / 'target/debug/luma-compositor').read_bytes()).hexdigest()}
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
        result['qt_runtime'] = session['qt_build']
        with sync_playwright() as playwright, ControlClient(session['runtime']) as control:
            browser = BrowserFixture(run, playwright)
            page = browser.page
            result['browser'] = browser.browser.version
            def sent(frame):
                if isinstance(frame, bytes) and frame and frame[0] in (4, 255):
                    wire.append({'monotonic': time.monotonic(), 'hex': frame.hex()})
            page.on('websocket', lambda ws: ws.on('framesent', sent))
            link = (run / 'remote-url').read_text().strip()
            page.goto(link)
            page.locator('body[data-state="connected"]').wait_for()
            browser.focus()
            cdp = page.context.new_cdp_session(page)
            def app():
                return next(w for w in control.state()['state']['windows'] if w['pid'] == session['demo_pid'])
            def state():
                return json.loads((run / 'qt-ime.json').read_text())
            def click(x, y):
                box = page.locator('canvas').bounding_box()
                page.mouse.click(box['x'] + x, box['y'] + y)
            expected = state()['text']
            for cycle in range(args.cycles):
                dpr = 1 if cycle % 2 else 2
                wire.clear()
                click(1200, 20)
                cdp.send('Emulation.setDeviceMetricsOverride', {'width': 1440 + 4 * dpr, 'height': 1040,
                    'deviceScaleFactor': dpr, 'mobile': False})
                wait(lambda: control.state()['state']['outputs'][0]['scale'] == dpr
                     and page.evaluate('document.body.dataset.state') == 'connected', 'output and viewer ready')
                window = app()
                click(window['x'] + 100, window['y'] + 180)
                page.keyboard.press('Control+End')
                page.locator('#ime').click()
                page.keyboard.type('nihao', delay=40)
                try:
                    wait(lambda: state()['preedit'].replace(' ', '') == 'nihao', 'Pinyin after refocus', 3)
                except AssertionError:
                    result['failure'] = {'cycle': cycle, 'dpr': dpr, 'state': state(),
                                         'wire_keys': wire.copy(), 'control': control.state()['state'],
                                         'metrics': control.request('metrics')}
                    raise
                page.keyboard.press('Space')
                expected += '你好'
                wait(lambda: not state()['preedit'] and state()['text'] == expected, 'exact Chinese commit')
                page.locator('#ime').click()
                page.keyboard.type('x', delay=30)
                expected += 'x'
                wait(lambda: state()['text'] == expected, 'exact English text restored')
                result['cycles'].append({'cycle': cycle, 'dpr': dpr, 'passed': True, 'text_length': len(expected)})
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
            browser.close()
            browser = None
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
            result['cleanup'] = all(result['cleanup_details'].values())
            result['passed'] = result.get('passed', False) and result['cleanup']
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        print(run, flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'IME focus diagnostic failed'))


if __name__ == '__main__':
    main()
