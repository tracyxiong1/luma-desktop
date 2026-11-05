#!/usr/bin/env python3
"""Real isolated Chromium -> authenticated RFB -> Smithay -> native Qt."""
import argparse
import base64
import ctypes
import io
import json
import os
from pathlib import Path
import signal
import secrets
import socket
import struct
import subprocess
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import uuid

from PIL import Image, ImageChops
from playwright.sync_api import sync_playwright

from capture import capture
from control_client import ControlClient
from validation import wait
from network_fault import FaultProxy

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
scope = parser.add_mutually_exclusive_group()
scope.add_argument('--network', action='store_true', help='also inject delay and directional blackholes')
scope.add_argument('--display', action='store_true', help='also negotiate DPR and dynamic output geometry')
args = parser.parse_args()
kind = 'remote-network' if args.network else 'remote-display' if args.display else 'remote'
run = ROOT / '.local/verification' / f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-demo', '--with-ime',
                            '--with-remote', '--output-dir', str(run)], cwd=ROOT,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
result = {'scope': 'sandboxed Chromium on a second private Xvfb, private Luma output, lossless RFB',
          'gpu_validation': False, 'user_pc_browser': 'not_tested', 'checks': []}
session = browser = None
browser_display_process = None
browser_display_lease = None
browser_processes = []
fault_proxy = None


def record(name, **details):
    result['checks'].append(dict(name=name, passed=True, **details))
    print(name, flush=True)


def manifest():
    return json.loads((run / 'session.json').read_text())


def client_state():
    path = run / 'qt-ime.json'
    return json.loads(path.read_text()) if path.exists() else {}


def http(path, *, token=None, origin=None, cookie=None, data=None):
    base = manifest()['remote']['url'].rstrip('/')
    headers = {}
    if origin is not None:
        headers['Origin'] = base if origin is True else origin
    if cookie:
        headers['Cookie'] = cookie
    if data is not None or token is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps(data if data is not None else {'token': token}).encode()
    request = urllib.request.Request(base + path, headers=headers, data=data)
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


def websocket_status(cookie=None, origin=None):
    port = manifest()['remote']['port']
    with socket.create_connection(('127.0.0.1', port), timeout=3) as connection:
        headers = ['GET /websocket?lease=' + str(uuid.uuid4()) + ' HTTP/1.1',
                   f'Host: 127.0.0.1:{port}', 'Connection: Upgrade', 'Upgrade: websocket',
                   'Sec-WebSocket-Version: 13', 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==']
        if cookie:
            headers.append('Cookie: ' + cookie)
        if origin:
            headers.append('Origin: ' + origin)
        connection.sendall(('\r\n'.join(headers) + '\r\n\r\n').encode())
        return int(connection.recv(4096).split(b' ', 2)[1])


def held_input():
    # Read server state, independently of browser-side key tracking.
    x11 = ctypes.CDLL('libX11.so.6')
    pointer = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = pointer
    x11.XDefaultRootWindow.argtypes = [pointer]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XQueryKeymap.argtypes = [pointer, ctypes.c_void_p]
    x11.XQueryPointer.argtypes = [pointer, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p,
                                 ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                 ctypes.c_void_p, ctypes.c_void_p]
    x11.XCloseDisplay.argtypes = [pointer]
    display = x11.XOpenDisplay(session['display'].encode())
    assert display
    try:
        keys = (ctypes.c_ubyte * 32)()
        x11.XQueryKeymap(display, keys)
        root, child = ctypes.c_ulong(), ctypes.c_ulong()
        rx, ry, wx, wy = [ctypes.c_int() for _ in range(4)]
        mask = ctypes.c_uint()
        x11.XQueryPointer(display, x11.XDefaultRootWindow(display), ctypes.byref(root), ctypes.byref(child),
                         ctypes.byref(rx), ctypes.byref(ry), ctypes.byref(wx), ctypes.byref(wy), ctypes.byref(mask))
        return {'keys': [key for key in range(8, 256) if keys[key // 8] & (1 << (key % 8))],
                'buttons': mask.value & (256 | 512 | 1024)}
    finally:
        x11.XCloseDisplay(display)


try:
    def ready():
        if process.poll() is not None:
            raise AssertionError(process.communicate())
        return (run / 'session.json').exists()
    wait(ready, 'session startup', 40)
    session = manifest()
    os.environ['XAUTHORITY'] = session['xauthority']
    base = session['remote']['url'].rstrip('/')
    link = (run / 'remote-url').read_text().strip()
    token = link.split('#token=', 1)[1]
    assert (run / 'remote-url').stat().st_mode & 0o777 == 0o600
    assert http('/session')[0] == 401
    assert http('/session', token='wrong', origin=True)[0] == 403
    assert http('/session', token='中文', origin=True)[0] == 403
    assert http('/session', token=token, origin='https://example.invalid')[0] == 403
    status, headers, _ = http('/session', token=token, origin=True)
    assert status == 200
    assert 'HttpOnly' in headers['Set-Cookie'] and 'SameSite=Strict' in headers['Set-Cookie']
    cookie = headers['Set-Cookie'].split(';', 1)[0]
    assert websocket_status(origin=base) == 403
    assert websocket_status(cookie=cookie, origin='https://example.invalid') == 403
    assert http('/novnc/%2e%2e/%2e%2e/%2e%2e/remote-url')[0] == 404
    assert http('/gateway.py')[0] == 404
    record('HTTP and WebSocket authentication, origin, private token and path boundaries')

    if args.network:
        fault_proxy = FaultProxy(session['remote']['port'])
        link = fault_proxy.url(link)

    from display_lease import DisplayLease, wait_xserver
    browser_display_lease = DisplayLease(300, 400)
    browser_display = browser_display_lease.number
    browser_env = dict(os.environ, DISPLAY=f':{browser_display}', XAUTHORITY=str(run / 'browser-Xauthority'))
    subprocess.run(['xauth', '-f', browser_env['XAUTHORITY'], 'add', browser_env['DISPLAY'],
                    '.', secrets.token_hex(16)], check=True, capture_output=True)
    with (run / 'browser-xvfb.log').open('wb') as log:
        browser_display_process = subprocess.Popen(['Xvfb', browser_env['DISPLAY'], '-screen', '0',
                                                     '1600x1200x24', '-nolisten', 'tcp', '-auth', browser_env['XAUTHORITY']],
                                                    stdout=log, stderr=log, start_new_session=True,
                                                    pass_fds=(browser_display_lease.fd,))
    wait_xserver(browser_display_process, browser_display)

    def focus_browser(title):
        wait(lambda: subprocess.run(['xdotool', 'search', '--onlyvisible', '--name', '^' + title,
                                     'windowfocus', '--sync'], env=browser_env, capture_output=True).returncode == 0,
             'real browser X focus: ' + title, 5)

    def launch_browser(playwright):
        # Playwright's normal launch enables focus emulation on its own CDP
        # session, hiding real blur even from a second CDP session. Attach to
        # our own new Chromium with no_defaults to test actual browser focus.
        profile = run / f'browser-profile-{len(browser_processes)}'
        with (run / f'browser-{len(browser_processes)}.log').open('wb') as log:
            child = subprocess.Popen(['/usr/bin/chromium', '--ozone-platform=x11', '--disable-gpu',
                                      '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
                                      '--disable-component-update', '--password-store=basic',
                                      '--user-data-dir=' + str(profile), '--remote-debugging-port=0',
                                      '--window-size=1440,1040', 'about:blank'], env=browser_env,
                                     stdout=log, stderr=log, start_new_session=True)
        browser_processes.append(child)
        wait(lambda: (profile / 'DevToolsActivePort').exists(), 'new browser debug endpoint')
        port = int((profile / 'DevToolsActivePort').read_text().splitlines()[0])
        return playwright.chromium.connect_over_cdp(f'http://127.0.0.1:{port}', no_defaults=True)

    with sync_playwright() as playwright, ControlClient(session['runtime']) as control:
        browser = launch_browser(playwright)
        result['browser'] = browser.version
        context = browser.contexts[0]
        page = context.pages[0]
        page.set_viewport_size({'width': 1440, 'height': 1040})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        encodings = []
        leases = []
        output_requests = []
        input_diagnostics = {'active': False, 'frames': [], 'requests': []}
        def output_requested(request):
            if input_diagnostics['active'] and request.method == 'POST':
                input_diagnostics['requests'].append({'time': time.monotonic(), 'path': urlsplit(request.url).path})
            if request.method == 'POST' and urlsplit(request.url).path == '/output':
                output_requests.append(request.post_data_json)
        page.on('request', output_requested)

        def socket_opened(ws):
            leases.append(ws.url.split('lease=', 1)[1])
            def sent(frame):
                if input_diagnostics['active'] and isinstance(frame, bytes):
                    input_diagnostics['frames'].append({'time': time.monotonic(), 'hex': frame.hex()})
                if isinstance(frame, bytes) and len(frame) >= 4 and frame[0] == 2:
                    count = struct.unpack('>H', frame[2:4])[0]
                    if len(frame) == 4 + 4 * count:
                        encodings.append(list(struct.unpack('>' + 'i' * count, frame[4:])))
            ws.on('framesent', sent)
        page.on('websocket', socket_opened)
        page.goto(link)
        page.locator('body[data-state="connected"]').wait_for()
        page.locator('canvas').wait_for()
        focus_browser('Luma Desktop')
        result['browser_metrics'] = page.evaluate('({dpr: devicePixelRatio, width: innerWidth, height: innerHeight})')
        assert result['browser_metrics']['dpr'] == 1
        assert '#' not in page.url
        assert page.evaluate('document.cookie') == ''
        assert encodings and 7 not in encodings[-1]  # Tight may carry JPEG.
        assert websocket_status(cookie=cookie, origin=base) == 409
        record('real browser connection, lossless encoding negotiation and exclusive control', encodings=encodings[-1])

        def window():
            return next((w for w in control.state()['state']['windows'] if w['pid'] == session['demo_pid']), None)

        def point(x, y):
            canvas = page.locator('canvas')
            def sized():
                dimensions = canvas.evaluate('(c) => ({width:c.width, height:c.height})')
                box = canvas.bounding_box()
                return (dimensions, box) if dimensions['width'] and dimensions['height'] and box else None
            dimensions, box = wait(sized, 'decoded framebuffer dimensions')
            width, height = dimensions['width'], dimensions['height']
            return box['x'] + x * box['width'] / width, box['y'] + y * box['height'] / height

        def click(x, y):
            page.mouse.click(*point(x, y))

        def editor():
            w = window()
            scale = control.state()['state']['outputs'][0]['scale']
            click((w['x'] + 100) * scale, (w['y'] + 180) * scale)

        w = wait(window, 'Qt window')
        editor()
        # No added pause between first click and first key.
        page.keyboard.type('browser-ascii', delay=50)
        wait(lambda: client_state().get('text') == 'browser-ascii', 'complete first input')
        record('first click followed immediately by complete ASCII input', text=client_state()['text'])
        page.keyboard.press('Control+a')
        page.keyboard.press('Backspace')
        page.locator('#ime').click()
        page.keyboard.type('nihao', delay=100)
        wait(lambda: client_state().get('preedit', '').replace(' ', '') == 'nihao', 'remote Pinyin preedit')
        popup = wait(lambda: window()['input_popups'], 'actual candidate buffer')[0]
        page.wait_for_timeout(350)
        page.screenshot(path=str(run / '01-browser-preedit.png'))
        page.keyboard.press('Space')
        wait(lambda: client_state().get('text') == '你好' and not client_state().get('preedit'), 'remote Chinese commit')
        page.locator('#ime').click()
        page.keyboard.type('-browser', delay=30)
        wait(lambda: client_state().get('text') == '你好-browser', 'remote mixed input')
        record('remote physical keys through native Pinyin, candidates and mixed text', popup=popup, text=client_state()['text'])

        w = window()
        page.mouse.move(*point(w['x'] + 220, w['y'] + 24))
        page.mouse.down()
        page.wait_for_timeout(100)
        page.mouse.move(*point(w['x'] + 320, w['y'] + 84), steps=8)
        page.mouse.up()
        moved = wait(lambda: (g if (g := window())['x'] == w['x'] + 100 and g['y'] == w['y'] + 60 else None), 'remote window move')
        record('remote pointer move', position=[moved['x'], moved['y']])

        # Xvfb has no WM, so explicitly focus the second real browser window.
        # Playwright bring_to_front alone does not change X focus here.
        editor()
        page.keyboard.down('Control')
        page.mouse.move(*point(moved['x'] + 240, moved['y'] + 24))
        page.mouse.down()
        wait(lambda: held_input()['keys'] and held_input()['buttons'], 'server sees held input')
        other = context.new_page()
        other.set_content('<title>Luma Focus Test</title><p>Independent focus target</p>')
        other.bring_to_front()
        focus_browser('Luma Focus Test')
        try:
            wait(lambda: held_input() == {'keys': [], 'buttons': 0}, 'tab switch releases input')
        except AssertionError:
            result['focus_failure'] = {'held': held_input(), 'errors': errors,
                                      'browser': page.evaluate('({focus:document.hasFocus(), hidden:document.hidden})')}
            raise
        page.bring_to_front()
        focus_browser('Luma Desktop')
        page.keyboard.up('Control')
        page.mouse.up()
        before = window()
        page.mouse.move(*point(before['x'] + 280, before['y'] + 100))
        page.wait_for_timeout(150)
        assert (window()['x'], window()['y']) == (before['x'], before['y'])
        other.close()
        record('browser window focus loss releases remote modifiers and drag without replay')

        editor()
        page.keyboard.press('Control+End')
        page.keyboard.type('-after-focus', delay=30)
        expected = '你好-browser-after-focus'
        wait(lambda: client_state()['text'] == expected, 'typing after focus loss')
        identity = (window()['id'], window()['pid'])
        old_lease = leases[-1]
        page.locator('#reconnect').click()
        page.locator('body[data-state="connected"]').wait_for()
        assert leases[-1] != old_lease
        assert http('/release', cookie=cookie, origin=True, data={'lease': old_lease})[0] == 409
        assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
        editor()
        page.keyboard.press('Control+End')
        page.keyboard.type('-reconnected', delay=30)
        expected += '-reconnected'
        wait(lambda: client_state()['text'] == expected, 'input after reconnect')
        record('reconnect preserves application and text; previous lease rejected')

        page.set_viewport_size({'width': 900, 'height': 700})
        page.locator('#fit').check()
        page.wait_for_timeout(200)
        assert page.locator('canvas').bounding_box()['width'] < 1280
        editor()
        page.keyboard.press('Control+End')
        page.keyboard.type('-fit', delay=30)
        expected += '-fit'
        wait(lambda: client_state()['text'] == expected, 'fit viewport coordinate mapping')
        record('resized browser viewport and fitted pointer coordinates')

        page.set_viewport_size({'width': 1440, 'height': 1040})
        page.locator('#fit').uncheck()
        page.wait_for_timeout(200)
        # Remove the blinking caret without modifying application text.
        click(1200, 100)
        def same_pixels():
            source = capture(session['display'], session['xauthority'], run / '02-source.png', session['host_window'])
            data = page.locator('canvas').evaluate('(canvas) => canvas.toDataURL("image/png")')
            decoded = Image.open(io.BytesIO(base64.b64decode(data.split(',', 1)[1]))).convert('RGB')
            decoded.save(run / '03-decoded.png')
            return source.size == decoded.size and ImageChops.difference(source, decoded).getbbox() is None
        wait(same_pixels, 'exact static lossless pixels', 15)
        page.screenshot(path=str(run / '04-browser.png'))
        record('all 1280x800 static RGB pixels equal source', differing_pixels=0)

        if args.display:
            metrics = context.new_cdp_session(page)
            result['display_scope'] = 'real Chromium renderer with CDP device metrics; no physical high-DPI monitor claim'

            def device(width, height, dpr):
                metrics.send('Emulation.setDeviceMetricsOverride', {'width': width, 'height': height,
                             'deviceScaleFactor': dpr, 'mobile': False})

            def settled(dpr, dynamic=False):
                def check():
                    state = control.state()['state']
                    output = state['outputs'][0]
                    app = window()
                    view = page.evaluate('''() => {
                      const box = document.querySelector('#desktop').getBoundingClientRect();
                      const canvas = document.querySelector('canvas');
                      return {dpr:devicePixelRatio, width:box.width, height:box.height,
                        state:document.body.dataset.state, pixels:[canvas.width,canvas.height],
                        css:[canvas.getBoundingClientRect().width,canvas.getBoundingClientRect().height]};
                    }''')
                    width, height = (max(640, int(view['width']) // 4 * 4),
                                     max(480, int(view['height']) // 4 * 4)) if dynamic else (1280, 800)
                    width = min(width, int(3200 / dpr) // 4 * 4)
                    height = min(height, int(2400 / dpr) // 4 * 4)
                    physical = [int(width * dpr), int(height * dpr)]
                    result['last_display_observation'] = {'output': output, 'browser': view,
                                                          'qt_buffer': app.get('buffer'),
                                                          'expected_physical': physical}
                    if (view['dpr'] != dpr or view['state'] != 'connected' or output['pending_configuration_id'] is not None
                        or [output['width'], output['height'], output['scale']] != [width, height, dpr]
                        or [output['physical_width'], output['physical_height']] != physical
                        or view['pixels'] != physical or not app.get('buffer')):
                        return None
                    if [app['buffer']['width'], app['buffer']['height']] != [round(app['width'] * dpr), round(app['height'] * dpr)]:
                        return None
                    assert all(abs(a - b) < 1 for a, b in zip(view['css'], [width, height])), view
                    shell = next(w for w in state['windows'] if w['role'] == 'shell')
                    assert shell['x'] == (width - shell['width']) // 2
                    assert shell['y'] == height - shell['height'] - 16
                    assert (app['id'], app['pid']) == identity
                    return {'output': output, 'browser': view, 'qt_buffer': app['buffer'],
                            'shell_position': [shell['x'], shell['y']]}
                return wait(check, 'negotiated native output and browser pixels', 15)

            # Chromium CDP updates devicePixelRatio without dispatching MQL
            # changes when only deviceScaleFactor changes. A real viewport
            # change also asks its rendering pipeline to deliver that change.
            # The remote logical desktop remains fixed throughout these cases.
            for index, dpr in enumerate((1.25, 1.5, 2, 1)):
                device(1444 + index * 4, 1040, dpr)
                details = settled(dpr)
                editor()
                page.keyboard.press('Control+End')
                page.keyboard.type(f'-dpr{dpr}', delay=30)
                expected += f'-dpr{dpr}'
                wait(lambda: client_state()['text'] == expected, 'DPR pointer and text')
                click(details['output']['physical_width'] - 20, 20)
                wait(same_pixels, 'all source and decoded pixels at DPR ' + str(dpr), 15)
                record('DPR ' + str(dpr) + ': native buffers, logical size, pointer and exact pixels',
                       **details, differing_pixels=0)

            input_diagnostics['active'] = True
            page.evaluate('''() => {
              window.displayInputTrace = [];
              new MutationObserver(() => displayInputTrace.push({time:performance.now(), state:document.body.dataset.state}))
                .observe(document.body, {attributes:true, attributeFilter:['data-state']});
              for (const type of ['keydown','keyup','focus','blur']) window.addEventListener(type, e => {
                displayInputTrace.push({time:performance.now(), type, code:e.code, ctrl:e.ctrlKey});
              }, true);
            }''')
            device(1440, 1040, 2)
            settled(2)
            editor()
            page.keyboard.press('Control+End')
            page.locator('#ime').click()
            page.keyboard.type('nihao', delay=100)
            try:
                wait(lambda: client_state().get('preedit', '').replace(' ', '') == 'nihao', 'DPR 2 Pinyin')
            except AssertionError:
                result['display_input_failure'] = dict(input_diagnostics, application=client_state(),
                    browser=page.evaluate('displayInputTrace'), held=held_input(),
                    control=control.state()['state'])
                raise
            popup = wait(lambda: window()['input_popups'], 'DPR 2 candidate buffer')[0]
            click((popup['x'] + 40) * 2, (popup['y'] + 16) * 2)
            expected += '你好'
            wait(lambda: client_state()['text'] == expected and not client_state().get('preedit'), 'DPR 2 candidate pointer selection')
            page.locator('#ime').click()
            record('DPR 2 native candidate popup and pointer selection', popup=popup)
            input_diagnostics['active'] = False

            page.locator('#resize').check()
            for width, height, dpr in ((1100, 900, 2), (900, 740, 1.5), (1440, 1040, 1.25),
                                       (1000, 780, 1), (1600, 1200, 2)):
                device(width, height, dpr)
                details = settled(dpr, dynamic=True)
                editor()
                page.keyboard.press('Control+End')
                text = f'-size{width}-{dpr}'
                page.keyboard.type(text, delay=30)
                expected += text
                wait(lambda: client_state()['text'] == expected, 'dynamic output pointer and text')
                click(details['output']['physical_width'] - 20, 20)
                wait(same_pixels, 'dynamic output exact decoded pixels', 15)
                record('viewport follows ' + str([width, height, dpr]), **details, differing_pixels=0)

            request_count = len(output_requests)
            for width in (1500, 1400, 1000, 1300, 1100, 1360):
                device(width, 980, 2)
                page.wait_for_timeout(30)
            details = settled(2, dynamic=True)
            page.wait_for_timeout(700)
            assert control.state()['state']['outputs'][0] == details['output'], 'output kept oscillating after resize'
            assert client_state()['text'] == expected
            record('rapid viewport changes settle on the latest geometry without repeated resizing',
                   **details, viewport_changes=6, output_requests=len(output_requests) - request_count)

            before = control.state()['state']['outputs'][0]
            latest = output_requests[-1]
            assert http('/output', cookie=cookie, origin=True, data=latest)[0] == 409
            invalid = dict(latest, sequence=latest['sequence'] + 1, width=1604, height=1200, scale=2)
            assert http('/output', cookie=cookie, origin=True, data=invalid)[0] == 400
            invalid['scale'] = 0
            assert http('/output', cookie=cookie, origin=True, data=invalid)[0] == 400
            invalid.update(lease=leases[0], scale=1, width=1280, height=800)
            assert http('/output', cookie=cookie, origin=True, data=invalid)[0] == 409
            assert control.state()['state']['outputs'][0] == before
            record('stale lease, stale configuration and oversized output rejected without state changes')

            old_lease = leases[-1]
            page.locator('#reconnect').click()
            page.locator('body[data-state="connected"]').wait_for()
            details = settled(2, dynamic=True)
            assert leases[-1] != old_lease and client_state()['text'] == expected
            record('DPR 2 dynamic reconnect preserves app, text and negotiated geometry', **details)

            # Restore the fixed reference geometry for the remaining crash tests.
            page.locator('#resize').uncheck()
            device(1440, 1040, 1)
            settled(1)
            assert client_state()['text'] == expected
            record('return to fixed 1280x800 DPR 1 without losing application state')

        if fault_proxy:
            for directions in (('up', 'down'), ('up',), ('down',)):
                connection = fault_proxy.latest()
                # Actual per-direction relay delay; this is heartbeat RTT,
                # not a substitute for input-to-photon latency measurement.
                connection['delay'] = .04
                editor()
                page.keyboard.press('Control+End')
                page.keyboard.type('-rtt80', delay=30)
                expected += '-rtt80'
                wait(lambda: client_state()['text'] == expected, 'input through delayed relay')
                page.wait_for_timeout(2500)
                page.keyboard.down('Control')
                page.mouse.down()
                wait(lambda: held_input()['keys'] and held_input()['buttons'], 'held before blackhole')
                old_page = page
                old_lease = leases[-1]
                started = time.monotonic()
                connection['blocked'] = set(directions)
                wait(lambda: not json.loads(http('/session', cookie=cookie)[2])['busy'], 'blackhole lease deadline', 5)
                elapsed = time.monotonic() - started
                assert elapsed < 4.5, elapsed
                assert held_input() == {'keys': [], 'buttons': 0}
                stats = json.loads(http('/session', cookie=cookie)[2])['transport']['last']
                assert stats['reason'] == 'pong_timeout', stats
                assert stats['pong_count'] >= 2 and stats['max_pong_rtt_ms'] >= 70, stats
                assert page.evaluate('document.body.dataset.state') == 'connected'
                assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
                # Deliberately generate real input on the apparently connected
                # old page AFTER its server lease is gone, and retain its bytes.
                page.keyboard.up('Control')
                page.mouse.up()
                page.keyboard.type('STALE', delay=15)
                wait(lambda: connection['queued_up'] > 100 and connection['server_eof'], 'retained old input')

                page = context.new_page()
                page.on('websocket', socket_opened)
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.set_viewport_size({'width': 1440, 'height': 1040})
                page.goto(link)
                page.locator('body[data-state="connected"]').wait_for()
                focus_browser('Luma Desktop')
                assert leases[-1] != old_lease
                assert http('/release', cookie=cookie, origin=True, data={'lease': old_lease})[0] == 409
                editor()
                page.keyboard.press('Control+End')
                page.keyboard.type('-fresh', delay=30)
                expected += '-fresh'
                wait(lambda: client_state()['text'] == expected, 'new lease input')
                page.keyboard.down('Control')
                wait(lambda: held_input()['keys'], 'new lease held modifier')
                connection['blocked'] = set()
                wait(lambda: connection['closed'], 'retire old TCP relay')
                assert connection['late_write_attempted'] > 100
                page.wait_for_timeout(250)
                assert held_input()['keys'], 'old connection released new lease modifier'
                page.keyboard.up('Control')
                wait(lambda: held_input() == {'keys': [], 'buttons': 0}, 'new modifier release')
                assert client_state()['text'] == expected and 'STALE' not in expected
                old_page.close()
                record('blackhole ' + '+'.join(directions) + ': release, app preservation, new lease, late input rejected',
                       disconnect_s=round(elapsed, 4), transport=stats,
                       delayed_old_bytes_attempted=connection['late_write_attempted'], injected_one_way_delay_ms=40)

        # Abruptly kill only this new browser, with a key and mouse button held.
        editor()
        page.keyboard.down('Control')
        page.mouse.down()
        wait(lambda: held_input()['keys'] and held_input()['buttons'], 'held before browser kill')
        cdp = browser.new_browser_cdp_session()
        info = cdp.send('SystemInfo.getProcessInfo')['processInfo']
        browser_pid = next(int(item['id']) for item in info if item['type'] == 'browser')
        command = Path(f'/proc/{browser_pid}/cmdline').read_bytes()
        assert b'--remote-debugging-port=0' in command and b'--no-sandbox' not in command
        assert browser_pid == browser_processes[-1].pid
        os.kill(browser_pid, signal.SIGKILL)
        wait(lambda: held_input() == {'keys': [], 'buttons': 0}, 'abrupt browser death releases input')
        wait(lambda: not json.loads(http('/session', cookie=cookie)[2])['busy'], 'connection released')
        assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
        browser = launch_browser(playwright)
        page = browser.contexts[0].pages[0]
        page.set_viewport_size({'width': 1440, 'height': 1040})
        page.goto(link)
        page.locator('body[data-state="connected"]').wait_for()
        editor()
        page.keyboard.press('Control+End')
        page.keyboard.type('-recovered', delay=30)
        expected += '-recovered'
        wait(lambda: client_state()['text'] == expected, 'fresh browser input')
        record('abrupt browser death releases keys/buttons; fresh browser resumes same app')

        old_gateway = manifest()['remote']['pid']
        os.kill(old_gateway, signal.SIGKILL)
        fresh = wait(lambda: (m if (m := manifest())['remote']['pid'] != old_gateway else None), 'gateway supervised restart')
        assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
        link = (run / 'remote-url').read_text().strip()
        assert link.split('#token=', 1)[1] != token
        if fault_proxy:
            fault_proxy.target_port = fresh['remote']['port']
            link = fault_proxy.url(link)
        page.goto(link)
        page.locator('body[data-state="connected"]').wait_for()
        editor()
        page.keyboard.press('Control+End')
        page.keyboard.type('-transport', delay=30)
        expected += '-transport'
        wait(lambda: client_state()['text'] == expected, 'input after transport restart')
        assert not errors, errors
        record('gateway crash restarts transport with new token and preserves application')
        browser.close()
        browser = None
    result['passed'] = True
except Exception as error:
    # Playwright errors may include the authentication fragment; redact it.
    message = str(error)
    for credential in (locals().get('token'), locals().get('link', '').partition('#token=')[2]):
        if credential:
            message = message.replace(credential, '<redacted>')
    result.update(passed=False, error=message)
    raise SystemExit(message) from None
finally:
    if fault_proxy:
        try:
            fault_proxy.close()
        except Exception as error:
            result.update(passed=False, proxy_cleanup_error=str(error))
    for child in browser_processes:
        # Include orphaned descendants after the intentional browser SIGKILL.
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
    if browser_display_process and browser_display_process.poll() is None:
        browser_display_process.terminate()
        browser_display_process.wait(timeout=5)
    if browser_display_lease:
        browser_display_lease.close()
    if session:
        current = manifest()
        if process.poll() is None:
            os.kill(session['session_pid'], signal.SIGTERM)
    elif process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
    if session:
        with socket.socket() as probe:
            probe.settimeout(1)
            port_closed = probe.connect_ex(('127.0.0.1', current['remote']['port'])) != 0
        owned_pids = [current[key] for key in ('session_pid', 'compositor_pid', 'shell_pid', 'demo_pid', 'ime_pid')]
        owned_pids += current['remote_pids']
        details = {'runtime_removed': not Path(session['runtime']).exists(),
                   'credential_removed': not (run / 'remote-url').exists(), 'port_closed': port_closed,
                   'owned_processes_gone': all(not Path(f'/proc/{pid}').exists() for pid in owned_pids)}
        result['cleanup_details'] = details
        cleaned = all(details.values())
        result['cleanup'] = cleaned
        if not cleaned:
            result['passed'] = False
    if run.exists():
        (run / 'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n')
    print(run)

if not result.get('passed'):
    raise SystemExit(1)
