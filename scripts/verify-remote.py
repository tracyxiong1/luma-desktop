#!/usr/bin/env python3
"""Real isolated Chromium -> authenticated RFB -> Smithay -> native Qt."""
import argparse
import base64
from contextlib import ExitStack, contextmanager
import ctypes
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import signal
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlsplit
import uuid

from PIL import Image, ImageChops
from playwright.sync_api import Error as PlaywrightError, expect, sync_playwright

from browser_fixture import (
    apply_short_preview_size, chromium_profile, focus_window_menu_action, pan_native_preview, return_from_window_menu,
    scroll_toolbar_with_wheel,
)
from capture import capture
from control_client import ControlClient
from releasectl import CHROMIUM_RUNTIME, Releases
from validation import wait
from validation_remote import _transport, supports_remote_fixed_size, verify_frame_encoding
from network_fault import FaultProxy

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
scope = parser.add_mutually_exclusive_group()
scope.add_argument('--network', action='store_true', help='also inject delay and directional blackholes')
scope.add_argument('--display', action='store_true', help='also negotiate DPR and dynamic output geometry')
scope.add_argument('--follow-window', action='store_true', help='verify starting the viewer in follow-window mode')
parser.add_argument('--max-layout', action='store_true',
                    help='with --display, exercise a 3200x2400 same-size layout change on a narrow link')
parser.add_argument('--max-layout-rate', type=int,
                    help='bit rate in each direction for the maximum-size layout check')
parser.add_argument('--continuous-updates-control', action='store_true',
                    help='exercise switching a continuous-update-capable connection to pull mode and back')
parser.add_argument('--encoding-preferences-reload', action='store_true',
                    help='verify the browser restores encoding choices after reloading and can return to automatic')
parser.add_argument('--expect-desynchronized-canvas', action='store_true',
                    help='require an opaque low-latency context on the visible canvas')
parser.add_argument('--renderer-task-stall', action='store_true',
                    help='with --network, let real probe replies arrive while the browser main thread is busy')
parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
parser.add_argument('--bundled-viewer', action='store_true',
                    help='open the viewer in the installed bundle’s Chromium')
parser.add_argument('--report-dir', type=Path, help='new directory for the isolated session and results')
args = parser.parse_args()
if args.max_layout and not args.display:
    parser.error('--max-layout requires --display')
if args.max_layout_rate is not None and (not args.max_layout or args.max_layout_rate <= 0):
    parser.error('--max-layout-rate requires --max-layout and a positive bit rate')
if args.continuous_updates_control and not args.display:
    parser.error('--continuous-updates-control requires --display')
if args.encoding_preferences_reload and not args.display:
    parser.error('--encoding-preferences-reload requires --display')
if args.renderer_task_stall and not args.network:
    parser.error('--renderer-task-stall requires --network')
kind = ('remote-network' if args.network else 'remote-display' if args.display else
        'remote-follow-window' if args.follow_window else 'remote')
run = args.report_dir.resolve() if args.report_dir else (
    ROOT / '.local/verification' / f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}")
if run.exists():
    parser.error('report directory already exists')
result = {'scope': 'sandboxed Chromium on a second private Xvfb, private Luma output, lossless RFB',
          'gpu_validation': False, 'user_pc_browser': 'not_tested', 'checks': []}
product_root, bundle = ROOT, None
launcher = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
profile = args.profile
if args.installed_bundle:
    store, bundle_name = args.installed_bundle
    releases = Releases(Path(store))
    product_root, bundle = releases.validate(bundle_name)
    profile = bundle['profile']
    launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                'launch', '--bundle', bundle_name, '--']
    result['installed_bundle'] = dict(name=bundle_name, commit=bundle['commit'], profile=profile)
viewer_executable = Path('/usr/bin/chromium')
if args.bundled_viewer:
    if not bundle or 'chromium' not in bundle:
        parser.error('--bundled-viewer requires an installed bundle with Chromium')
    viewer_executable = product_root/CHROMIUM_RUNTIME/'chrome'
result['reference_processes'] = _transport.reference_processes()
result['remote_directory_files'] = sorted(path.name for path in (product_root/'remote').iterdir() if path.is_file())
# Enumerate product sources within the selected checkout or sealed release.
# The current verifier checkout can have a different dependency patch set.
product_paths = [*sorted((product_root / 'remote').glob('*.py')),
                 *sorted((product_root / 'remote').glob('*.js')),
                 *sorted((product_root / 'dependencies/smithay').glob('*.patch')),
                 *sorted((product_root / 'crates/luma-compositor/src').rglob('*.rs'))]
product_paths.extend(product_root / name for name in (
    'remote/index.html', 'remote/style.css', 'scripts/run-session.py', 'scripts/application_model.py',
    'scripts/remote_exporter.py', 'dependencies/remote-exporter/source.json',
    'shell/main.py', 'shell/Shell.qml', 'dependencies/smithay/source.json',
))
product_paths.extend(path for name in ('desktop_catalog.py', 'application_service.py')
                     if (path := product_root / 'scripts' / name).is_file())
source_files = {str(path.relative_to(product_root)): path for path in product_paths}
source_files.update({name: ROOT / name for name in (
    'scripts/browser_fixture.py', 'scripts/capture.py', 'scripts/control_client.py',
    'scripts/network_fault.py', 'scripts/releasectl.py', 'scripts/validation.py',
    'scripts/validation_remote.py', 'scripts/verify-transport.py',
    'scripts/verify-remote-input-integration.py', 'scripts/verify-x11vnc-reconnect.py',
    'scripts/verify-shell-accessibility.py', 'tests/clients/atspi_probe.py',
)})
source_files[str(Path(__file__).resolve().relative_to(ROOT))] = Path(__file__).resolve()
result['sources'] = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in source_files.items()}
result['git_head'] = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
result['command'] = ['.local/venv/bin/python', 'scripts/verify-remote.py', *sys.argv[1:]]
session = browser = None
browser_display_process = None
browser_display_lease = None
browser_processes = []
browser_profiles = ExitStack()
fault_proxy = None
suspended_exporter = None
lease_watchers = []
interrupted = None
acquiring = False
cleaning_up = False


class VerificationInterrupted(BaseException):
    """Leave the verification without running further browser assertions."""


def interrupt(signum, _frame):
    global interrupted
    if cleaning_up or interrupted is not None:
        return
    interrupted = signum
    if not acquiring:
        raise VerificationInterrupted


@contextmanager
def acquire_owned_resource():
    global acquiring
    previous = acquiring
    acquiring = True
    try:
        yield
    finally:
        acquiring = previous
    if interrupted is not None and not acquiring:
        raise VerificationInterrupted


def retire_process_group(child):
    # The owned Chromium group may outlive its leader after the crash check.
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()


def record(name, **details):
    result['checks'].append(dict(name=name, passed=True, **details))
    print(name, flush=True)


def hide_during_final_reconnect_wait(page):
    page.evaluate("""() => {
        const schedule = window.setTimeout;
        window.reconnectPageHide = null;
        let count = 0;
        window.setTimeout = (callback, delay, ...args) => {
            if (delay !== 100 || document.body.dataset.state !== 'draining' || ++count !== 50) {
                return schedule(callback, delay, ...args);
            }
            window.setTimeout = schedule;
            return schedule(() => {
                const snapshot = () => ({state: document.body.dataset.state,
                    retry: !document.querySelector('#reconnect').disabled});
                window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}));
                const afterHide = snapshot();
                callback(...args);
                schedule(() => { window.reconnectPageHide = {count, afterHide, afterDelay: snapshot()}; }, 0);
            }, delay);
        };
    }""")
    page.locator('#reconnect').click()
    return wait(lambda: page.evaluate('() => window.reconnectPageHide'),
                'browser pagehide and the last draining retry delay', 12)


def manifest():
    return json.loads((run / 'session.json').read_text())


def client_state():
    path = run / 'qt-ime.json'
    return json.loads(path.read_text()) if path.exists() else {}


def http(path, *, token=None, origin=None, cookie=None, data=None, extra_headers=None):
    base = manifest()['remote']['url'].rstrip('/')
    headers = dict(extra_headers or {})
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


def watch_lease_retirement(started, cookie):
    """Observe the server deadline independently of subsequent browser assertions."""
    stopped = threading.Event()
    observation = {'fault_started_monotonic_s': started,
                   'observation_url': manifest()['remote']['url'].rstrip('/') + '/session',
                   'route': 'direct private gateway; bypasses the injected browser HTTP/WS proxy'}

    def observe():
        observation['observer_started_monotonic_s'] = time.monotonic()
        observation['observer_started_unix_s'] = time.time()
        while not stopped.is_set() and time.monotonic() < started + 5:
            try:
                status, _, body = http('/session', cookie=cookie)
                if status != 200:
                    raise AssertionError(f'lease observer status {status}')
                if not json.loads(body)['busy']:
                    confirmed = time.monotonic()
                    observation['first_confirmed_monotonic_s'] = confirmed
                    observation['first_confirmed_unix_s'] = time.time()
                    observation['disconnect_s'] = confirmed - started
                    return
            except Exception as error:
                observation['error'] = str(error)
                return
            stopped.wait(.02)

    thread = threading.Thread(target=observe, name='lease-deadline-observer', daemon=True)
    with acquire_owned_resource():
        thread.start()
        lease_watchers.append((stopped, thread))
    return observation, stopped, thread


def held_input():
    if stock_capture:
        metrics = control.request('metrics')
        modifiers = metrics['keyboard_modifiers']
        keys = [name for name in ('ctrl', 'alt', 'shift', 'logo') if modifiers[name]]
        keys.extend(['ordinary'] * (metrics['keyboard_pressed_count'] - len(keys)))
        return {'keys': keys, 'buttons': metrics['pointer_buttons_pressed']}

    # The legacy exporter uses the private X11 seat, instead of Luma's input API.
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


remote_options = ['--with-remote-clipboard'] if args.display else []
has_fixed_option = supports_remote_fixed_size(product_root)
if args.follow_window and not has_fixed_option:
    remote_options.append('--remote-follow-window')
elif not args.follow_window and has_fixed_option:
    remote_options.append('--remote-fixed-size')
process = None
signal.signal(signal.SIGTERM, interrupt)
signal.signal(signal.SIGINT, interrupt)
try:
    result['stage'] = 'session-startup'
    session_environment = os.environ.copy()
    if args.display and (bundle is None or bundle['remote'].get('capture') == 'stock'):
        session_environment['QT_LINUX_ACCESSIBILITY_ALWAYS_ON'] = '1'
    with acquire_owned_resource():
        process = subprocess.Popen([*launcher, '--with-demo', '--with-ime', '--with-remote', *remote_options,
                                    '--output-dir', str(run)], cwd=ROOT, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, start_new_session=True, env=session_environment)

    def ready():
        if process.poll() is not None:
            raise AssertionError(process.communicate())
        return (run / 'session.json').exists()
    wait(ready, 'session startup', 40)
    session = manifest()
    result['binary'] = session.get('compositor_build')
    running_binary = Path(f"/proc/{session['compositor_pid']}/exe")
    core_artifact = product_root/'target'/profile/'luma-compositor'
    if bundle:
        assert running_binary.resolve(strict=True) == core_artifact
    with running_binary.open('rb') as executable:
        result['running_binary_sha256'] = hashlib.file_digest(executable, 'sha256').hexdigest()
    assert result['running_binary_sha256'] == result['binary']['sha256']
    exporter_identity = session['remote_exporter']
    exporter_pid = exporter_identity['pid']
    assert exporter_pid in session['remote_pids']
    assert exporter_identity['source_epoch'] == session['remote_input_source']
    assert Path(f'/proc/{exporter_pid}/stat').read_text().rsplit(') ', 1)[1].split()[19] == exporter_identity['start_ticks']
    exporter_argv = Path(f'/proc/{exporter_pid}/cmdline').read_bytes().decode().rstrip('\0').split('\0')
    assert exporter_argv[exporter_argv.index('-speeds') + 1] == '0,100000,1'
    stock_capture = '-viewonly' in exporter_argv
    if bundle:
        assert stock_capture == (bundle['remote'].get('capture') == 'stock')
    if stock_capture:
        assert exporter_argv[exporter_argv.index('-rfbversion') + 1] == '3.8'
        defer_policy = 'Debian capture defaults'
        if '-defer' in exporter_argv:
            defer_ms = int(exporter_argv[exporter_argv.index('-defer') + 1])
            poll_ms = int(exporter_argv[exporter_argv.index('-wait') + 1])
            defer_policy = f'{defer_ms} ms frame deferral, {poll_ms} ms screen polling'
    else:
        assert exporter_argv[exporter_argv.index('-setdefer') + 1] == '-1'
        defer_policy = 'zero during the recent-input wait_ui window'
    assert not any(value.startswith(b'SET_DEFER=') for value in Path(f'/proc/{exporter_pid}/environ').read_bytes().split(b'\0'))
    with Path(f'/proc/{exporter_pid}/exe').open('rb') as executable:
        exporter_sha = hashlib.file_digest(executable, 'sha256').hexdigest()
    assert exporter_sha == exporter_identity['binary_sha256']
    if bundle:
        assert Path(exporter_identity['binary']).is_relative_to(product_root)
    loaded_vnc = {str(Path(line.split()[-1]).resolve()) for line in Path(f'/proc/{exporter_pid}/maps').read_text().splitlines()
                  if '/' in line and 'libvnc' in line}
    assert loaded_vnc == set(exporter_identity['loaded_libraries'])
    assert all(hashlib.sha256(Path(path).read_bytes()).hexdigest() == expected
               for path, expected in exporter_identity['loaded_libraries'].items())
    result['exporter'] = {'pid': exporter_pid, 'argv': exporter_argv,
                          'running_binary_sha256': exporter_sha,
                          'source_identity': exporter_identity,
                          'interactive_defer_policy': defer_policy,
                          'speeds_are_scheduling_hints_not_measurements': True}
    os.environ['XAUTHORITY'] = session['xauthority']
    base = session['remote']['url'].rstrip('/')
    link = (run / 'remote-url').read_text().strip()
    token = link.split('#token=', 1)[1]
    assert (run / 'remote-url').stat().st_mode & 0o777 == 0o600
    unauthorized = http('/session')
    assert unauthorized[0] == 401 and 'follow_window' not in json.loads(unauthorized[2])
    assert http('/session', token='wrong', origin=True)[0] == 403
    assert http('/session', token='中文', origin=True)[0] == 403
    assert http('/session', token=token, origin='https://example.invalid')[0] == 403
    status, headers, _ = http('/session', token=token, origin=True)
    assert status == 200
    assert 'HttpOnly' in headers['Set-Cookie'] and 'SameSite=Strict' in headers['Set-Cookie']
    cookie = headers['Set-Cookie'].split(';', 1)[0]
    assert json.loads(http('/session', cookie=cookie)[2]).get('follow_window', False) is args.follow_window
    assert websocket_status(origin=base) == 403
    assert websocket_status(cookie=cookie, origin='https://example.invalid') == 403
    assert http('/novnc/%2e%2e/%2e%2e/%2e%2e/remote-url')[0] == 404
    assert http('/gateway.py')[0] == 404
    record('HTTP and WebSocket authentication, origin, private token and path boundaries')
    if b'def gzip_asset(' in (product_root/'remote/gateway.py').read_bytes():
        received_assets = {}
        for path in ('/viewer.js', '/i18n.js', '/style.css', '/novnc/core/rfb.js'):
            raw_status, raw_headers, raw = http(path)
            compressed_status, headers, body = http(path, extra_headers={'Accept-Encoding': 'gzip'})
            assert raw_status == compressed_status == 200
            assert headers['Content-Encoding'] == 'gzip'
            assert headers['Vary'] == raw_headers['Vary'] == 'Accept-Encoding'
            assert int(headers['Content-Length']) == len(body) < len(raw) and gzip.decompress(body) == raw
            raw_type = next(value for key, value in raw_headers.items() if key.lower() == 'content-type')
            assert headers['Content-Type'] == raw_type
            received_assets[path] = {'identity_bytes': len(raw), 'gzip_bytes': len(body)}
        denied_headers = {'Accept-Encoding': 'gzip;q=0, *;q=1'}
        status, headers, body = http('/viewer.js', extra_headers=denied_headers)
        assert status == 200 and 'Content-Encoding' not in headers
        assert len(body) == received_assets['/viewer.js']['identity_bytes']
        conditional = {'Accept-Encoding': 'gzip', 'If-Modified-Since': headers['Last-Modified']}
        status, headers, body = http('/viewer.js', extra_headers=conditional)
        assert status == 304 and not body and headers['Vary'] == 'Accept-Encoding'
        status, headers, _ = http('/session', cookie=cookie, extra_headers={'Accept-Encoding': 'gzip'})
        assert status == 200 and 'Content-Encoding' not in headers
        record('static viewer assets negotiate gzip and retain their identity and conditional responses',
               assets=received_assets)

    if args.network or args.display:
        with acquire_owned_resource():
            fault_proxy = FaultProxy(session['remote']['port'])
        link = fault_proxy.url(link)

    from display_lease import DisplayLease, wait_xserver
    with acquire_owned_resource():
        browser_display_lease = DisplayLease(300, 400)
    browser_display = browser_display_lease.number
    browser_env = dict(os.environ, DISPLAY=f':{browser_display}', XAUTHORITY=str(run / 'browser-Xauthority'))
    subprocess.run(['xauth', '-f', browser_env['XAUTHORITY'], 'add', browser_env['DISPLAY'],
                    '.', secrets.token_hex(16)], check=True, capture_output=True)
    with acquire_owned_resource(), (run / 'browser-xvfb.log').open('wb') as log:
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
        with acquire_owned_resource(), (run / f'browser-{len(browser_processes)}.log').open('wb') as log:
            profile = browser_profiles.enter_context(chromium_profile(run / f'browser-profile-{len(browser_processes)}'))
            child = subprocess.Popen([str(viewer_executable), '--ozone-platform=x11', '--disable-gpu',
                                      '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
                                      '--disable-component-update', '--password-store=basic', '--accept-lang=zh-CN',
                                      '--user-data-dir=' + str(profile), '--remote-debugging-port=0',
                                      '--window-size=1440,1040', 'about:blank'], env=browser_env,
                                     stdout=log, stderr=log, start_new_session=True)
            browser_processes.append(child)
        def debug_endpoint():
            assert child.poll() is None, f'owned browser exited: {child.returncode}'
            try:
                lines = (profile / 'DevToolsActivePort').read_text().splitlines()
            except FileNotFoundError:
                return None
            if len(lines) < 2 or not lines[0].isdigit() or not lines[1].startswith('/devtools/browser/'):
                return None
            return int(lines[0])
        port = wait(debug_endpoint, 'complete new browser debug endpoint')
        if args.bundled_viewer:
            assert Path('/proc', str(child.pid), 'exe').resolve(strict=True) == viewer_executable
        return playwright.chromium.connect_over_cdp(f'http://127.0.0.1:{port}', no_defaults=True)

    with ExitStack() as services:
        with acquire_owned_resource():
            playwright = services.enter_context(sync_playwright())
            control = services.enter_context(ControlClient(session['runtime']))
        result['stage'] = 'browser-startup'
        browser = launch_browser(playwright)
        result['browser'] = browser.version
        if args.bundled_viewer:
            assert result['browser'] == bundle['chromium']['version']
        context = browser.contexts[0]
        if args.network or args.display:
            context.add_init_script("""(() => {
              const sockets = [];
              window.__lumaTestSockets = sockets;
              window.__lumaPageShows = [];
              window.addEventListener('pageshow', event => window.__lumaPageShows.push(event.persisted));
              window.WebSocket = new Proxy(WebSocket, {
                construct(Target, args) {
                  const socket = new Target(...args);
                  sockets.push(socket);
                  return socket;
                }
              });
            })();""")
        page = context.pages[0] if context.pages else context.wait_for_event('page', timeout=15000)
        verify_default_fit = not (args.follow_window or args.display or args.network)
        if not args.follow_window:
            page.set_viewport_size({'width': 900, 'height': 700} if verify_default_fit else
                                   {'width': 1440, 'height': 1040})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        encodings = []
        leases = []
        rfb_sockets = []
        health_frames = {'sent': 0, 'received': 0, 'requests': 0}
        output_requests = []
        initial_updates = []
        watching_initial_updates = True
        input_diagnostics = {'active': False, 'frames': [], 'requests': []}
        def output_requested(request):
            if input_diagnostics['active'] and request.method == 'POST':
                input_diagnostics['requests'].append({'time': time.monotonic(), 'path': urlsplit(request.url).path})
            if request.method == 'POST' and urlsplit(request.url).path == '/output':
                output_requests.append(request.post_data_json)
        page.on('request', output_requested)

        def socket_opened(ws):
            url = urlsplit(ws.url)
            if url.path != '/websocket':
                return
            leases.append(parse_qs(url.query)['lease'][0])
            rfb_sockets.append(ws)
            def sent(frame):
                if isinstance(frame, str) and frame.startswith(('luma-health:', 'h:')):
                    health_frames['sent'] += 1
                if isinstance(frame, bytes) and frame == b'\x03\x00\x00\x00\x00\x00\x00\x01\x00\x01':
                    health_frames['requests'] += 1
                if watching_initial_updates and isinstance(frame, bytes) and len(frame) == 10 and frame[0] == 3:
                    initial_updates.append((bool(frame[1]), *struct.unpack('>HH', frame[6:])))
                if input_diagnostics['active'] and isinstance(frame, bytes):
                    input_diagnostics['frames'].append({'time': time.monotonic(), 'hex': frame.hex()})
                if isinstance(frame, bytes) and len(frame) >= 4 and frame[0] == 2:
                    count = struct.unpack('>H', frame[2:4])[0]
                    if len(frame) == 4 + 4 * count:
                        encodings.append(list(struct.unpack('>' + 'i' * count, frame[4:])))
            ws.on('framesent', sent)
            ws.on('framereceived', lambda frame: health_frames.__setitem__('received', health_frames['received'] + 1)
                  if isinstance(frame, str) and frame.startswith(('luma-health:', 'h:')) else None)
        page.on('websocket', socket_opened)
        result['stage'] = 'browser-first-connection'
        page.goto(link)
        page.locator('body[data-state="connected"]').wait_for()
        page.locator('canvas').wait_for()
        watching_initial_updates = False
        geometry = page.locator('canvas').evaluate('(canvas) => [canvas.width, canvas.height]')
        assert initial_updates and initial_updates[0] == (False, 1, 1), initial_updates
        assert [(w, h) for incremental, w, h in initial_updates
                if not incremental and (w, h) != (1, 1)] == [tuple(geometry)], initial_updates
        record('initial RFB setup requests only one full frame at the presented output size',
               geometry=geometry, requests=initial_updates)
        assert page.locator('#secondary-display').is_hidden()
        assert page.locator('#secondary-rotation').is_hidden()
        assert page.locator('#resize').is_checked() is args.follow_window
        result['stage'] = 'display-controls-accessible-distinction'
        expect(page.locator('#fit')).to_have_accessible_name('缩放预览', timeout=2000)
        expect(page.locator('#fit')).to_have_accessible_description(
            re.compile(r'^窗口空间不足时，等比缩小预览画面。(当前预览为原尺寸的 \d+(?:\.\d)?%。)?$'), timeout=2000)
        expect(page.locator('#resize')).to_have_accessible_name('桌面随窗口调整', timeout=2000)
        expect(page.locator('#resize')).to_have_accessible_description('按预览区域调整远端桌面的宽度和高度。', timeout=2000)
        record('display controls distinguish scaling the preview from changing the remote desktop size')
        focus_browser('Luma Desktop')
        result['browser_metrics'] = page.evaluate('({dpr: devicePixelRatio, width: innerWidth, height: innerHeight})')
        assert result['browser_metrics']['dpr'] == 1
        assert '#' not in page.url
        assert page.evaluate('document.cookie') == ''
        exporter_log = run / 'remote-exporter-1.log'
        offered = verify_frame_encoding(encodings, exporter_log)
        assert websocket_status(cookie=cookie, origin=base) == 409
        record('real browser connection, default Hextile negotiation and exclusive control', encodings=offered)

        def preview_geometry():
            return page.evaluate("""() => {
              const desktop = document.querySelector('#desktop').getBoundingClientRect();
              const canvas = document.querySelector('canvas');
              if (!canvas) return null;
              const frame = canvas.getBoundingClientRect();
              return {state: document.body.dataset.state, area: [desktop.width, desktop.height],
                      pixels: [canvas.width, canvas.height], fitted: [frame.width, frame.height]};
            }""")

        if verify_default_fit:
            result['stage'] = 'default-fit-on-first-connection'
            output = control.state()['state']['outputs'][0]
            default_lease = leases[-1]
            resize_requests = len(output_requests)
            views = result['default_fit_views'] = [preview_geometry()]
            assert page.locator('#fit').is_checked(), views

            def fixed_fit():
                view = preview_geometry()
                if not view or view['state'] != 'connected' or view['pixels'] != [1280, 800]:
                    return None
                factor = min(1, view['area'][0] / 1280, view['area'][1] / 800)
                if all(abs(axis * factor - actual) <= 1
                       for axis, actual in zip(view['pixels'], view['fitted'])):
                    return view

            for width, height in ((900, 700), (520, 520), (1440, 1040)):
                page.set_viewport_size({'width': width, 'height': height})
                views.append(wait(fixed_fit, 'whole fixed desktop fits the browser without enlarging'))
                percent = page.locator('#preview-scale').text_content()
                width_ratio = views[-1]['fitted'][0] / 1280
                if width_ratio < 1:
                    assert percent.endswith('%') and abs(float(percent[:-1]) - width_ratio * 100) < .06, percent
                    assert percent in page.locator('#fit').get_attribute('aria-description')
                else:
                    assert not percent
            assert views[-1]['fitted'] == [1280, 800]
            assert leases[-1] == default_lease and len(output_requests) == resize_requests
            current = control.state()['state']['outputs'][0]
            assert current['configuration_id'] == output['configuration_id']
            assert (current['width'], current['height'], current['scale']) == (1280, 800, 1)
            resolution = page.locator('#desktop-size').inner_text(timeout=1000)
            assert resolution == '桌面 1280×800', resolution
            record('first connection fits the whole fixed desktop in narrow views and keeps native size in a wide view',
                   views=views, resolution=resolution)

            result['stage'] = 'manual-fit-opt-out'
            page.set_viewport_size({'width': 900, 'height': 700})
            wait(fixed_fit, 'fixed desktop fits before switching to native size')
            fit = page.locator('#fit')
            focus_browser('Luma Desktop')
            page.locator('canvas').click(position={'x': 350, 'y': 270})
            assert page.evaluate("document.hasFocus() && document.activeElement.matches('canvas')")
            subprocess.run(['xdotool', 'key', 'ctrl+alt+shift+p'], env=browser_env,
                           check=True, capture_output=True, timeout=5)
            wait(lambda: page.evaluate('document.activeElement.id') == 'fit', 'native browser shortcut focuses Fit')
            page.keyboard.press('Space')
            assert not fit.is_checked()
            assert not page.locator('#preview-scale').text_content()
            native = preview_geometry()
            assert native['fitted'] == [1280, 800] and native['fitted'][0] > native['area'][0], native
            original_window = next(w['id'] for w in control.state()['state']['windows']
                                   if w['pid'] == session['demo_pid'])

            screen = page.locator('#desktop > div')
            def preview_scroll():
                return screen.evaluate('screen => [screen.scrollLeft, screen.scrollTop]')

            panned = pan_native_preview(screen, 224, 160)
            assert panned == [224, 160], panned

            result['stage'] = 'native-pan-during-viewport-resize'
            page.set_viewport_size({'width': 1440, 'height': 1040})
            wait(lambda: preview_scroll() == [0, 0], 'the enlarged viewport shows the whole desktop')
            page.set_viewport_size({'width': 900, 'height': 700})
            result['native_pan_after_viewport_resize'] = preview_scroll()
            wait(lambda: preview_scroll() == panned, 'original pan restored when the viewport narrows')
            page.set_viewport_size({'width': 1440, 'height': 700})
            wait(lambda: preview_scroll() == [0, 160], 'the widened viewport clamps only the horizontal offset')
            assert pan_native_preview(screen, 0, 112) == [0, 112]
            page.set_viewport_size({'width': 900, 'height': 700})
            panned = [224, 112]
            wait(lambda: preview_scroll() == panned, 'the new vertical offset and old horizontal offset are kept')
            assert leases[-1] == default_lease and len(output_requests) == resize_requests
            record('native preview preserves pan through viewport expansion and updates the separately panned axis',
                   restored=preview_scroll(), output_configuration_id=output['configuration_id'])

            fit.check()
            wait(fixed_fit, 'whole desktop fits after viewing a panned native-size frame')
            assert preview_scroll() == [0, 0]
            fit.uncheck()
            returned = result['native_size_scroll'] = dict(panned=panned, toggled=preview_scroll())
            assert returned['toggled'] == panned, returned
            assert leases[-1] == default_lease

            page.locator('#reconnect').click()
            page.locator('body[data-state="connected"]').wait_for(timeout=15000)
            returned['reconnected'] = preview_scroll()
            assert returned['reconnected'] == panned and leases[-1] != default_lease, returned
            reconnected = leases[-1]
            assert pan_native_preview(screen, 192, 140) == [192, 140]
            page.set_viewport_size({'width': 1440, 'height': 1040})
            wait(lambda: preview_scroll() == [0, 0], 'the current offsets are clamped before reloading')
            page.reload(wait_until='domcontentloaded')
            page.locator('body[data-state="connected"]').wait_for(timeout=15000)
            assert leases[-1] != reconnected
            assert not fit.is_checked() and not page.locator('#resize').is_checked()
            assert preview_geometry()['fitted'] == [1280, 800]
            assert preview_scroll() == [0, 0]
            page.set_viewport_size({'width': 900, 'height': 700})
            wait(lambda: preview_scroll() == [192, 140], 'reload while clamped retains the pan for the next narrow view')
            returned['reloaded'] = preview_scroll()
            assert returned['reloaded'] == [192, 140], returned
            focus_browser('Luma Desktop')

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

        def desktop_point():
            snapshot = control.state()['state']
            output = snapshot['outputs'][0]
            scale, area = output['scale'], output['work_area']
            # Notes may reach either edge after a viewport change. Stay in
            # the work area and clear of the window, including resize grips.
            windows = [w for w in snapshot['windows'] if w['mapped'] and w['role'] != 'background']
            for y in (100, area['y'] + 16, area['y'] + area['height'] - 16):
                if not area['y'] <= y < area['y'] + area['height']:
                    continue
                for x in (area['x'] + area['width'] - 20, area['x'] + 20):
                    if not any(w['x'] - 8 <= x < w['x'] + w['width'] + 8
                               and w['y'] - 8 <= y < w['y'] + w['height'] + 8 for w in windows):
                        return round(x * scale), round(y * scale)
            return None

        def blur_editor():
            click(*wait(desktop_point, 'uncovered desktop point outside the panel and Notes'))
            wait(lambda: client_state().get('focused') is False and not window()['active'],
                 'Notes loses keyboard focus before the static pixel comparison')

        def editor(x=100):
            w = window()
            scale = control.state()['state']['outputs'][0]['scale']
            click((w['x'] + x) * scale, (w['y'] + 180) * scale)

        if verify_default_fit:
            assert window()['id'] == original_window
            editor(x=220)
            page.keyboard.type('panned')
            wait(lambda: client_state().get('text') == 'panned', 'mouse and keys reach Notes in restored native preview')

            result['stage'] = 'keyboard-pan-native-preview'
            start = preview_scroll()
            active_lease, request_count = leases[-1], len(output_requests)
            page.keyboard.press('Control+Alt+Shift+P')
            assert page.evaluate('document.activeElement.id') == 'fit'
            wait(lambda: not held_input()['keys'], 'preview shortcut releases the remote modifiers')
            page.keyboard.press('Tab')
            assert page.evaluate('document.activeElement.id') == 'resize'
            page.keyboard.press('Tab')
            assert page.evaluate('document.activeElement.id') == 'fixed-size-open'
            page.keyboard.press('Tab')
            result['keyboard_pan_entry'] = page.evaluate('document.activeElement.id')
            assert result['keyboard_pan_entry'] == 'preview-pan', result['keyboard_pan_entry']
            input_diagnostics['active'] = True
            try:
                page.keyboard.press('Enter')
                assert screen.evaluate('element => document.activeElement === element')
                page.keyboard.press('ArrowLeft')
                wait(lambda: preview_scroll()[0] < start[0], 'Left scrolls the local preview')
                page.keyboard.press('ArrowUp')
                wait(lambda: preview_scroll()[1] < start[1], 'Up scrolls the local preview')
                local_pan = preview_scroll()
                page.keyboard.down('ArrowDown')
                page.keyboard.down('Enter')
                page.keyboard.down('Enter')
                assert screen.evaluate('element => document.activeElement === element')
                page.keyboard.up('Enter')
                assert screen.evaluate('element => document.activeElement === element')
                page.keyboard.down('ArrowDown')
                page.keyboard.up('ArrowDown')
                assert page.locator('canvas').evaluate('element => document.activeElement === element')
                frames = [frame['hex'] for frame in input_diagnostics['frames'] if frame['hex'].startswith(('04', 'ff'))]
                cancel = {_transport.key(0xffd5, pressed).hex() for pressed in (True, False)}
                assert set(frames) <= cancel, frames
            finally:
                input_diagnostics['active'] = False
                input_diagnostics['frames'].clear()
            assert leases[-1] == active_lease and len(output_requests) == request_count
            record('keyboard-only native panning consumes local keys and returns to the canvas after release',
                   initial=start, panned=local_pan)

            page.keyboard.press('ArrowLeft')
            page.keyboard.press('x')
            wait(lambda: client_state().get('text') == 'pannexd', 'Left moves the caret in the original Notes')
            page.keyboard.press('Control+a')
            page.keyboard.press('Backspace')
            wait(lambda: client_state().get('text') == '', 'clear restored preview fixture input')
            record('native-size preview restores its scroll after fit, reconnect and reload', view=native, scroll=returned)
            fit.check()
            page.set_viewport_size({'width': 1440, 'height': 1040})
            wait(fixed_fit, 're-enabled fit is stable in the wide browser view')

            result['stage'] = 'custom-fixed-desktop-size'
            opener = page.get_by_role('button', name='桌面尺寸')
            panel = page.get_by_role('dialog', name='固定桌面尺寸')
            width, height = panel.get_by_label('宽度'), panel.get_by_label('高度')
            apply = panel.get_by_role('button', name='应用')
            resize = page.locator('#resize')
            request_count, active_lease = len(output_requests), leases[-1]

            def output_ready(extent):
                view = preview_geometry()
                output = control.state()['state']['outputs'][0]
                if (view['state'] == 'connected' and view['pixels'] == extent and
                        output['pending_configuration_id'] is None and
                        [output['width'], output['height'], output['scale']] == [*extent, 1] and
                        page.locator('#desktop-size').inner_text() == f'桌面 {extent[0]}×{extent[1]}'):
                    return view

            opener.click()
            assert [width.input_value(), height.input_value()] == ['1280', '800']
            assert [width.get_attribute(key) for key in ('min', 'max', 'step')] == ['640', '3200', '4']
            assert [height.get_attribute(key) for key in ('min', 'max')] == ['480', '2400']
            width.fill('1601')
            apply.click()
            assert panel.is_visible() and not width.evaluate('node => node.checkValidity()')
            assert len(output_requests) == request_count
            width.fill('1600')
            page.keyboard.press('Escape')
            assert panel.is_hidden() and len(output_requests) == request_count

            opener.click()
            assert width.input_value() == '1280'
            width.fill('1600')
            height.fill('920')
            height.press('Enter')
            custom = [1600, 920]
            view = wait(lambda: output_ready(custom), 'the custom desktop and rendered canvas settle')
            assert panel.is_hidden() and fit.is_checked() and not resize.is_checked()
            assert len(output_requests) == request_count + 1 and leases[-1] == active_lease
            assert all(visible <= area for visible, area in zip(view['fitted'], view['area']))
            resize.check()
            follow_extent = [int(axis)//4*4 for axis in view['area']]
            wait(lambda: output_ready(follow_extent), 'the preview can still follow the browser')
            resize.uncheck()
            wait(lambda: output_ready(custom), 'fixed mode retains the custom dimensions')
            assert leases[-1] == active_lease

            page.reload(wait_until='domcontentloaded')
            page.locator('body[data-state="connected"]').wait_for(timeout=15000)
            wait(lambda: output_ready(custom), 'reloading remembers the custom dimensions')
            assert leases[-1] != active_lease and window()['id'] == original_window
            assert not resize.is_checked() and fit.is_checked()
            focus_browser('Luma Desktop')
            editor()
            page.keyboard.type('custom')
            wait(lambda: client_state().get('text') == 'custom', 'the original Notes still accepts remote input')
            page.keyboard.press('Control+a')
            page.keyboard.press('Backspace')
            wait(lambda: client_state().get('text') == '', 'clear custom-size fixture input')
            opener.click()
            assert [width.input_value(), height.input_value()] == ['1600', '920']
            panel.get_by_role('button', name='恢复默认').click()
            apply.click()
            wait(lambda: output_ready([1280, 800]), 'restore the default fixed desktop')
            record('manual fixed size validates drafts, survives follow mode and reload, and keeps original Notes',
                   custom=custom, followed=follow_extent, restored=[1280, 800])

            result['stage'] = 'fixed-size-in-short-preview'
            page.set_viewport_size({'width': 220, 'height': 125})
            active_lease = leases[-1]
            short = apply_short_preview_size(page, 760, 548)
            view = wait(lambda: output_ready([760, 548]), 'short preview applies the entered dimensions')
            assert panel.is_hidden() and leases[-1] == active_lease and window()['id'] == original_window
            expect(opener).to_be_focused()
            record('the short preview scrolls to each dimension and applies it in the same connection',
                   layout=short, view=view)

            page.set_viewport_size({'width': 1440, 'height': 1040})
            opener.click()
            panel.get_by_role('button', name='恢复默认').click()
            apply.click()
            wait(lambda: output_ready([1280, 800]), 'restore the default after the short preview')
        assert page.locator('#fit').is_checked()

        if args.follow_window:
            def follow_layout(follow=True, scale=1):
                def observe():
                    view = preview_geometry()
                    if not view or view['state'] != 'connected':
                        return None
                    output = control.state()['state']['outputs'][0]
                    size = [max(minimum, int(axis) // 4 * 4)
                            for minimum, axis in zip((640, 480), view['area'])] if follow else [1280, 800]
                    if output['pending_configuration_id'] is not None or view['pixels'] != [axis * scale for axis in size]:
                        return None
                    if [output['width'], output['height'], output['scale']] != [*size, scale]:
                        return None
                    view['resolution'] = page.locator('#desktop-size').inner_text()
                    assert view['resolution'] == f'桌面 {size[0]}×{size[1]}', view
                    return view
                return wait(observe, 'browser and compositor settle on the requested preview layout', 15)

            record('first connection follows the browser without manual controls', view=follow_layout())

            result['stage'] = 'stale-link-keeps-current-connection'
            active_lease = leases[-1]
            desktop_area = follow_layout()['area']
            page.evaluate("""() => {
              window.linkStates = [];
              new MutationObserver(() => linkStates.push(document.body.dataset.state))
                .observe(document.body, { attributeFilter: ['data-state'] });
            }""")
            with page.expect_response(lambda response: response.request.method == 'POST' and
                                      urlsplit(response.url).path == '/session') as invalid:
                page.evaluate("location.hash = 'token=expired-test-link'")
            assert invalid.value.status == 403
            page.wait_for_timeout(650)
            retained = dict(states=page.evaluate('window.linkStates'),
                            original_lease=http('/output?lease=' + active_lease, cookie=cookie)[0],
                            current_state=page.locator('body').get_attribute('data-state'),
                            fragment_removed=not urlsplit(page.url).fragment)
            result['stale_link'] = retained
            assert retained == dict(states=[], original_lease=200, current_state='connected',
                                    fragment_removed=True), retained
            assert leases[-1] == active_lease
            assert '连接链接无效' in page.locator('#link-status').inner_text()
            assert follow_layout()['area'] == desktop_area
            editor()
            assert not page.locator('#link-status').inner_text()
            page.keyboard.type('kept', delay=30)
            wait(lambda: client_state().get('text') == 'kept', 'same connection still sends input after rejected link')
            page.keyboard.press('Control+a')
            page.keyboard.press('Backspace')
            wait(lambda: client_state().get('text') == '', 'clear stale link fixture input')
            record('a rejected same-page link keeps the authenticated connection and original window', **retained)

            page.evaluate("location.hash = 'local-anchor'")
            page.wait_for_timeout(350)
            assert urlsplit(page.url).fragment == 'local-anchor'
            assert page.evaluate('window.linkStates') == [] and leases[-1] == active_lease
            page.evaluate("history.replaceState(history.state, '', location.pathname)")
            inactive = context.new_page()
            try:
                inactive.goto(link.partition('#')[0] + '#token=expired-test-link')
                inactive.locator('body[data-state="unauthorized"]').wait_for(timeout=5000)
                assert not urlsplit(inactive.url).fragment
                assert inactive.request.get(base + '/session').status == 200
                assert http('/output?lease=' + active_lease, cookie=cookie)[0] == 200
            finally:
                inactive.close()
            page.bring_to_front()
            focus_browser('Luma Desktop')
            record('ordinary fragments keep the connection and a new page rejects an explicit stale credential')

            result['stage'] = 'follow-window-with-keys-down'
            # Use a real headed window and held keys. CDP viewport emulation can
            # send a pointermove at its old emulated position without modifiers.
            browser_window = subprocess.check_output(['xdotool', 'getwindowfocus'], env=browser_env, text=True).strip()

            def resize_browser(width, height):
                subprocess.run(['xdotool', 'windowsize', '--sync', browser_window, str(width), str(height)],
                               env=browser_env, check=True, capture_output=True, timeout=5)
                page.wait_for_function('size => innerWidth === size[0] && outerWidth === size[0] && outerHeight === size[1]',
                                       arg=[width, height])

            resize_browser(800, 700)
            follow_layout()
            original = (window()['id'], window()['pid'])
            original_output = control.state()['state']['outputs'][0]['configuration_id']
            request_count = len(output_requests)
            trace = result['follow_window_held_keys'] = {}

            def browser_input(*actions):
                subprocess.run(['xdotool', *actions], env=browser_env, check=True, capture_output=True, timeout=5)

            notes = window()
            x, y = point(notes['x'] + 100, notes['y'] + 180)
            left, top = page.evaluate('[screenX + (outerWidth - innerWidth) / 2, screenY + outerHeight - innerHeight]')
            browser_input('mousemove', str(round(left + x)), str(round(top + y)), 'click', '1')
            wait(lambda: client_state().get('focused'), 'the native browser click focuses Notes')
            page.evaluate('''() => {
              window.resizeKeyEvents = [];
              window.resizeKeyProbe = new AbortController();
              for (const type of ['focus', 'blur', 'keydown', 'keyup', 'pointermove']) {
                window.addEventListener(type, event => resizeKeyEvents.push({
                  type, target: event.target.tagName, key: event.code,
                  ctrl: event.ctrlKey, alt: event.altKey, trusted: event.isTrusted,
                  movement: type === 'pointermove' ? [event.movementX, event.movementY] : undefined,
                }), {capture:true, signal:resizeKeyProbe.signal});
              }
            }''')
            browser_input('keydown', 'Control_L')
            control_held = wait(lambda: (keys if len(keys := held_input()['keys']) == 1 else None),
                                'remote Ctrl is down')
            browser_input('keydown', 'Alt_L')
            try:
                both_held = wait(lambda: (keys if len(keys := held_input()['keys']) == 2 else None),
                                 'remote Ctrl and Alt are down')
                resize_browser(820, 740)
                page.wait_for_timeout(600)
                trace['both'] = dict(keys=held_input()['keys'], posts=len(output_requests) - request_count,
                                     output=control.state()['state']['outputs'][0]['configuration_id'])
                assert trace['both'] == dict(keys=both_held, posts=0, output=original_output), trace
                browser_input('keyup', 'Alt_L')
                wait(lambda: held_input()['keys'] == control_held, 'Alt releases while Ctrl stays down')
                resize_browser(900, 770)
                page.wait_for_timeout(600)
                trace['single'] = dict(keys=held_input()['keys'], posts=len(output_requests) - request_count,
                                       output=control.state()['state']['outputs'][0]['configuration_id'])
                assert trace['single'] == dict(keys=control_held, posts=0, output=original_output), trace
            finally:
                browser_input('keyup', 'Alt_L', 'Control_L')
                trace['events'] = page.evaluate('() => { resizeKeyProbe.abort(); return resizeKeyEvents; }')
            wait(lambda: not held_input()['keys'], 'the final modifier releases normally')
            trace['settled'] = follow_layout()
            assert len(output_requests) == request_count + 1 and trace['settled']['pixels'][0] == 900, trace
            assert leases[-1] == active_lease and (window()['id'], window()['pid']) == original
            assert page.locator('canvas').evaluate('canvas => document.activeElement === canvas')
            trace['notes_focus_resumed'] = client_state().get('focused')
            browser_input('type', '--delay', '25', 'afterresize')
            wait(lambda: client_state().get('text') == 'afterresize', 'current Notes accepts input after the resize')
            browser_input('key', 'ctrl+a', 'BackSpace')
            wait(lambda: client_state().get('text') == '', 'clear deferred resize fixture input')
            record('real viewport changes wait for the last held remote key and use the latest size', **trace)

            result['stage'] = 'follow-window-after-keyboard-blur'
            request_count = len(output_requests)
            browser_input('keydown', 'Control_L')
            try:
                wait(lambda: held_input()['keys'] == control_held, 'Ctrl is down before focus leaves the canvas')
                resize_browser(840, 740)
                page.wait_for_timeout(600)
                assert len(output_requests) == request_count and held_input()['keys'] == control_held
                page.locator('#fit').focus()
                wait(lambda: not held_input()['keys'], 'canvas blur releases Ctrl')
                blurred = follow_layout()
                assert len(output_requests) == request_count + 1 and blurred['pixels'][0] == 840, blurred
                assert page.evaluate('document.activeElement.id') == 'fit'
                assert leases[-1] == active_lease and (window()['id'], window()['pid']) == original
            finally:
                browser_input('keyup', 'Control_L')
            record('canvas blur releases the held remote key and applies the queued size without taking toolbar focus',
                   view=blurred)

            page.set_viewport_size({'width': 520, 'height': 520})
            narrow = follow_layout()
            assert narrow['pixels'] == [640, 480]
            assert all(rendered <= available for rendered, available in zip(narrow['fitted'], narrow['area']))
            editor()
            page.keyboard.type('preview', delay=30)
            wait(lambda: client_state().get('text') == 'preview', 'input in fitted narrow preview')
            page.keyboard.press('Control+a')
            page.keyboard.press('Backspace')
            wait(lambda: client_state().get('text') == '', 'clear fixture input')
            record('narrow preview fits the minimum desktop and accepts input at scaled coordinates', view=narrow)

            result['stage'] = 'keyboard-pan-during-output-change'
            page.locator('#fit').uncheck()
            page.locator('#resize').focus()
            page.keyboard.press('Tab')
            assert page.evaluate('document.activeElement.id') == 'fixed-size-open'
            page.keyboard.press('Tab')
            assert page.evaluate('document.activeElement.id') == 'preview-pan'
            page.keyboard.press('Enter')
            pan_view = page.get_by_role('region', name='预览视野')
            assert pan_view.evaluate('element => document.activeElement === element')
            original_config = control.state()['state']['outputs'][0]['configuration_id']
            original_window = window()['id']
            page.set_viewport_size({'width': 520, 'height': 740})
            changed = follow_layout()
            assert changed['pixels'][0] == 640 and changed['pixels'][1] > 480, changed
            assert control.state()['state']['outputs'][0]['configuration_id'] != original_config
            assert pan_view.evaluate('element => document.activeElement === element')
            page.keyboard.press('ArrowRight')
            wait(lambda: pan_view.evaluate('element => element.scrollLeft') > 0,
                 'the same keyboard panning view scrolls after output reconfiguration')
            page.keyboard.press('Escape')
            assert page.locator('canvas').evaluate('element => document.activeElement === element')
            assert leases[-1] == active_lease and window()['id'] == original_window
            page.locator('#fit').check()
            assert page.locator('#preview-pan').is_hidden()
            page.set_viewport_size({'width': 520, 'height': 520})
            follow_layout()
            record('a live output change keeps keyboard panning focused and usable', view=changed)

            result['stage'] = 'minimum-output-local-resize'
            # The browser quantizes CSS pixels before converting back to
            # framebuffer coordinates. Across different fit scales the two
            # endpoints can round differently. Check each on the wire and
            # require an exact match between that delta and the window.
            def drag_point(x, y, *, press=False, steps=1):
                def at_target(frame):
                    if not isinstance(frame, bytes) or len(frame) != 6 or frame[:2] != b'\x05\x01':
                        return False
                    px, py = struct.unpack('>HH', frame[2:])
                    return abs(px - x) <= 2 and abs(py - y) <= 2

                with rfb_sockets[-1].expect_event('framesent', at_target, timeout=3000) as sent:
                    page.mouse.move(*point(x, y), steps=steps)
                    if press:
                        page.mouse.down()
                return struct.unpack('>HH', sent.value[2:])

            original = window()
            original_output = control.state()['state']['outputs'][0]['configuration_id']
            request_count = len(output_requests)
            active_lease = leases[-1]
            editor()
            page.keyboard.down('Control')
            start_x, start_y = drag_point(original['x'] + 210, original['y'] + 24, press=True)
            try:
                held = wait(lambda: (actual if (actual := held_input())['keys'] and actual['buttons'] else None),
                            'mouse and modifier reach the server before resizing')
                with page.expect_response(lambda response: response.request.method == 'GET' and
                                          urlsplit(response.url).path == '/output'):
                    page.set_viewport_size({'width': 500, 'height': 470})
                page.wait_for_timeout(450)
                resized = follow_layout()
                trace = dict(before=narrow, after=resized, held_before=held, held_after=held_input(),
                             output_before=original_output,
                             output_after=control.state()['state']['outputs'][0]['configuration_id'],
                             output_posts=len(output_requests) - request_count,
                             lease_unchanged=leases[-1] == active_lease)
                result['minimum_output_resize'] = trace
                assert trace['held_after'] == held, trace
                assert resized['fitted'] != narrow['fitted'] and resized['pixels'] == narrow['pixels'], trace
                assert trace['output_before'] == trace['output_after'] and trace['output_posts'] == 0, trace
                assert trace['lease_unchanged'], trace
                end_x, end_y = drag_point(original['x'] + 240, original['y'] + 44, steps=6)
                trace.update(press=[start_x, start_y], motion=[end_x, end_y])
                wait(lambda: window()['x'] == original['x'] + end_x - start_x and
                     window()['y'] == original['y'] + end_y - start_y,
                     'the held pointer continues moving the original window at its new scale')
            finally:
                page.mouse.up()
                page.keyboard.up('Control')
            wait(lambda: held_input() == {'keys': [], 'buttons': 0}, 'normal release after local fit')
            record('resizing at the minimum output preserves held input and the original drag', **trace)

            result['stage'] = 'single-motion-after-modifier'
            original = window()
            start_x, start_y = drag_point(original['x'] + 210, original['y'] + 24, press=True)
            try:
                wait(lambda: held_input()['buttons'], 'the title press precedes the modifier')
                page.keyboard.down('Control')
                wait(lambda: held_input()['keys'], 'Ctrl is held before the drag threshold')
                # The window must reach the endpoint without another motion
                # even if the client requests its move only after this event.
                end_x, end_y = drag_point(original['x'] + 274, original['y'] + 56)
                wait(lambda: window()['x'] == original['x'] + end_x - start_x and
                     window()['y'] == original['y'] + end_y - start_y,
                     'a single motion starts the drag using the held pointer press')
            finally:
                page.mouse.up()
                page.keyboard.up('Control')
            wait(lambda: held_input() == {'keys': [], 'buttons': 0}, 'normal release after a single drag motion')
            record('a modifier between press and drag preserves the pointer grab and its final position')

            result['stage'] = 'compact-toolbar'
            page.set_viewport_size({'width': 320, 'height': 240})
            short = follow_layout()
            assert short['area'][1] >= 80, short
            page.wait_for_function("""() => {
              const area = document.querySelector('#desktop').getBoundingClientRect();
              const frame = document.querySelector('canvas')?.getBoundingClientRect();
              return frame && frame.height > 0 && frame.width <= area.width && frame.height <= area.height;
            }""")
            original_output = control.state()['state']['outputs'][0]['configuration_id']
            input_diagnostics['frames'].clear()
            input_diagnostics['active'] = True
            def wheel_packets():
                return [frame['hex'] for frame in input_diagnostics['frames']
                        if len(frame['hex']) == 12 and frame['hex'].startswith('0510')]
            try:
                wheel = scroll_toolbar_with_wheel(page)
                assert not wheel_packets()
                page.locator('canvas').hover()
                # Wheel dispatch can finish after mouse.wheel() returns. Keep processing
                # browser events while waiting for the actual outgoing input packet.
                with rfb_sockets[-1].expect_event(
                        'framesent', lambda frame: isinstance(frame, bytes) and
                        len(frame) == 6 and frame.startswith(b'\x05\x10'), timeout=3000) as sent:
                    page.mouse.wheel(0, 120)
                canvas_packets = [sent.value.hex()]
            finally:
                input_diagnostics['active'] = False
            assert control.state()['state']['outputs'][0]['configuration_id'] == original_output
            record('Disconnect stays visible through local toolbar scrolling and the canvas keeps wheel input',
                   toolbar=wheel, canvas_wheel_packets=canvas_packets)
            page.locator('#fit').focus()
            for _ in range(page.locator('header :enabled').count()):
                page.keyboard.press('Tab')
                if page.evaluate('document.activeElement?.id') == 'disconnect':
                    break
            toolbar = page.locator('header .actions').evaluate("""element => {
              const disconnect = document.querySelector('#disconnect').getBoundingClientRect();
              const controls = element.getBoundingClientRect();
              return { focused: document.activeElement?.id, scroll: element.scrollLeft,
                       visible: disconnect.left >= controls.right && disconnect.right <= innerWidth,
                       document_size: [document.body.scrollWidth, document.body.scrollHeight] };
            }""")
            assert toolbar['focused'] == 'disconnect' and toolbar['scroll'] > 0 and toolbar['visible'], toolbar
            assert toolbar['document_size'] == [320, 240], toolbar
            assert follow_layout()['area'] == short['area']
            record('compact preview fits the desktop and scrolls to keyboard-focused toolbar actions',
                   view=follow_layout(), toolbar=toolbar)

            result['stage'] = 'short-landscape-preview'
            original = window()
            active_lease = leases[-1]
            page.locator('#fit').focus()

            def fitted_to_short_viewport():
                view = preview_geometry()
                if not view or view['state'] != 'connected':
                    return None
                factor = min(1, *(space / extent for space, extent in zip(view['area'], view['pixels'])))
                if all(abs(actual - extent * factor) <= 1 for actual, extent in zip(view['fitted'], view['pixels'])):
                    return view

            samples = []
            for width, height in ((640, 180), (960, 240)):
                page.set_viewport_size({'width': width, 'height': height})
                view = follow_layout()
                result['short_landscape'] = dict(viewport=[width, height], view=view)
                assert view['area'][1] >= height - 90, view
                view = wait(fitted_to_short_viewport, 'the fitted canvas uses the available short viewport height')
                assert all(0 < rendered <= available
                           for rendered, available in zip(view['fitted'], view['area'])), view
                controls = page.evaluate("""() => {
                  const bounds = (selector) => document.querySelector(selector).getBoundingClientRect();
                  const tools = bounds('.actions');
                  const fullscreen = bounds('#preview-fullscreen');
                  const resize = bounds('#resize');
                  return { rowsOverlap: fullscreen.top < tools.bottom && tools.top < fullscreen.bottom,
                           resizeVisible: resize.left >= tools.left && resize.right <= tools.right,
                           documentSize: [document.body.scrollWidth, document.body.scrollHeight] };
                }""")
                assert controls == dict(rowsOverlap=True, resizeVisible=True,
                                        documentSize=[width, height]), controls
                samples.append(dict(viewport=[width, height], view=view, controls=controls))
            editor()
            page.keyboard.type('short')
            wait(lambda: client_state().get('text') == 'short', 'input in fitted short landscape preview')
            page.keyboard.press('Control+a')
            page.keyboard.press('Backspace')
            wait(lambda: client_state().get('text') == '', 'clear short landscape fixture input')
            assert leases[-1] == active_lease and window()['id'] == original['id']
            record('short landscape preview leaves room for the desktop and keeps its toolbar and input usable',
                   samples=samples)

            result['stage'] = 'short-narrow-preview'
            samples = []
            for width, height in ((360, 150), (320, 180)):
                page.set_viewport_size({'width': width, 'height': height})
                view = follow_layout()
                result['short_narrow'] = dict(viewport=[width, height], view=view)
                assert view['area'][1] >= height - 100, view
                view = wait(fitted_to_short_viewport, 'the fitted canvas uses the narrow viewport height')
                page.locator('#fit').focus()
                page.keyboard.press('Tab')
                controls = page.evaluate("""() => {
                  const bounds = selector => document.querySelector(selector).getBoundingClientRect();
                  const toolbar = bounds('.actions');
                  const fullscreen = bounds('#preview-fullscreen');
                  const resize = document.querySelector('#resize').closest('label').getBoundingClientRect();
                  return { focused: document.activeElement.id,
                           oneRow: toolbar.top < fullscreen.bottom && fullscreen.top < toolbar.bottom,
                           resizeVisible: resize.left >= toolbar.left && resize.right <= toolbar.right,
                           documentSize: [document.body.scrollWidth, document.body.scrollHeight] };
                }""")
                assert controls == dict(focused='resize', oneRow=True, resizeVisible=True,
                                        documentSize=[width, height]), controls
                samples.append(dict(viewport=[width, height], view=view, controls=controls))
            page.keyboard.press('Space')
            follow_layout(follow=False)
            assert not page.locator('#resize').is_checked()
            page.keyboard.press('Space')
            follow_layout()
            assert page.locator('#resize').is_checked()
            editor()
            page.keyboard.type('narrow')
            wait(lambda: client_state().get('text') == 'narrow', 'input after toggling output in a short narrow viewport')
            page.keyboard.press('Control+a')
            page.keyboard.press('Backspace')
            wait(lambda: client_state().get('text') == '', 'clear short narrow fixture input')
            assert leases[-1] == active_lease and window()['id'] == original['id']
            record('short narrow preview fits the desktop and keeps keyboard resize controls and Notes input usable',
                   samples=samples)

            result['stage'] = 'extra-narrow-preview'
            page.set_viewport_size({'width': 960, 'height': 540})
            follow_layout()
            page.locator('#fit').focus()
            page.keyboard.press('Tab')
            assert page.evaluate('document.activeElement.id') == 'resize'
            samples = []
            for width, height in ((256, 150), (240, 180)):
                page.set_viewport_size({'width': width, 'height': height})
                view = follow_layout()
                result['extra_narrow_preview'] = dict(viewport=[width, height], view=view)
                assert view['area'][1] >= height - 100, view
                view = wait(fitted_to_short_viewport, 'complete desktop in the extra-narrow viewport')
                controls = page.evaluate("""() => {
                  const toolbar = document.querySelector('.actions').getBoundingClientRect();
                  const fullscreen = document.querySelector('#preview-fullscreen').getBoundingClientRect();
                  const label = document.querySelector('#resize').closest('label').getBoundingClientRect();
                  return {focused: document.activeElement.id,
                          visible: label.left >= toolbar.left && label.right <= toolbar.right,
                          fullscreenVisible: fullscreen.right <= innerWidth && fullscreen.left >= toolbar.right,
                          documentSize: [document.body.scrollWidth, document.body.scrollHeight]};
                }""")
                assert controls == dict(focused='resize', visible=True, fullscreenVisible=True,
                                        documentSize=[width, height]), controls
                samples.append(dict(viewport=[width, height], view=view, controls=controls))
            page.keyboard.press('Space')
            follow_layout(follow=False)
            assert not page.locator('#resize').is_checked()
            page.keyboard.press('Space')
            follow_layout()
            assert page.locator('#resize').is_checked()
            editor()
            page.keyboard.type('compact')
            wait(lambda: client_state().get('text') == 'compact', 'input in the same editor after live viewport narrowing')
            page.keyboard.press('Control+a')
            page.keyboard.press('Backspace')
            wait(lambda: client_state().get('text') == '', 'clear extra-narrow viewport fixture input')
            assert leases[-1] == active_lease and window()['id'] == original['id']
            record('a sub-280-pixel short preview keeps the desktop and focused resize label visible through a live change',
                   samples=samples)

            result['stage'] = 'resize-preserves-viewer-toolbar-focus'
            fit = page.locator('#fit')
            fit.focus()
            page.set_viewport_size({'width': 1080, 'height': 780})
            view = follow_layout()
            focused = page.evaluate('document.activeElement?.id')
            page.keyboard.press('Space')
            result['resize_focus'] = dict(focused=focused, fit_checked=fit.is_checked(), view=view,
                                          editor_text=client_state().get('text'))
            assert focused == 'fit' and not fit.is_checked(), result['resize_focus']
            assert client_state().get('text') == ''
            page.keyboard.press('Space')
            assert fit.is_checked()
            record('browser resize preserves the toolbar checkbox and its keyboard input', view=view)

            result['stage'] = 'resize-restores-viewer-canvas-focus'
            editor()
            canvas = page.locator('canvas')
            assert canvas.evaluate('(element) => document.activeElement === element')
            page.set_viewport_size({'width': 1200, 'height': 820})
            view = follow_layout()
            assert canvas.evaluate('(element) => document.activeElement === element')
            page.keyboard.press('q')
            wait(lambda: client_state().get('text') == 'q', 'restored canvas sends input without another click')
            page.keyboard.press('Backspace')
            wait(lambda: client_state().get('text') == '', 'clear restored canvas input')
            record('browser resize returns focus to the previously active canvas', view=view)

            result['stage'] = 'wide-toolbar-stable-layout'
            page.evaluate("""() => {
              const desktop = document.querySelector('#desktop');
              const heights = [];
              const observer = new MutationObserver(() => {
                heights.push({ state: document.body.dataset.state, height: desktop.clientHeight });
              });
              observer.observe(document.body, { attributeFilter: ['data-state'] });
              window.stopToolbarTrace = () => { observer.disconnect(); return heights; };
            }""")
            request_count = len(output_requests)
            page.set_viewport_size({'width': 1152, 'height': 760})
            view = follow_layout()
            page.wait_for_timeout(450)
            heights = page.evaluate('window.stopToolbarTrace()')
            assert {entry['state'] for entry in heights} == {'connected', 'resizing'}, heights
            assert all(entry['height'] == view['area'][1] for entry in heights), heights
            assert len(output_requests) == request_count + 1, output_requests[request_count:]
            record('wide preview status changes preserve desktop height and send one output request',
                   view=view, transitions=heights)

            result['stage'] = 'narrow-render-scale-boundary'
            metrics = context.new_cdp_session(page)
            try:
                page.set_viewport_size({'width': 310, 'height': 1280})
                metrics.send('Emulation.setDeviceMetricsOverride',
                             {'width': 310, 'height': 1280, 'deviceScaleFactor': 2, 'mobile': False})
                narrow = follow_layout(scale=2)
                chrome_height = 1280 - narrow['area'][1]
                samples = []
                for height, scale in ((1208, 1.5), (1184, 2), (1208, 1.5)):
                    start = len(output_requests)
                    metrics.send('Emulation.setDeviceMetricsOverride',
                                 {'width': 310, 'height': chrome_height + height,
                                  'deviceScaleFactor': 2, 'mobile': False})
                    view = follow_layout(scale=scale)
                    page.wait_for_timeout(550)
                    assert follow_layout(scale=scale) == view
                    assert view['area'] == [310, height], view
                    requests = output_requests[start:]
                    assert [(r['width'], r['height'], r['scale']) for r in requests] == [(640, height, scale)], requests
                    assert page.locator('#render-scale').inner_text() == f'{scale}×'
                    samples.append(dict(view=view, scale=scale))
                record('narrow preview crosses the render scale limit without repeated resizing', samples=samples)
            finally:
                metrics.send('Emulation.clearDeviceMetricsOverride')
                metrics.detach()

            page.set_viewport_size({'width': 1440, 'height': 1040})
            page.locator('#resize').uncheck()
            page.locator('#fit').uncheck()
            follow_layout(follow=False)
            old_lease = leases[-1]
            page.locator('#reconnect').click()
            page.locator('body[data-state="connected"]').wait_for()
            assert leases[-1] != old_lease
            assert not page.locator('#resize').is_checked() and not page.locator('#fit').is_checked()
            record('manual display choices survive reconnect in the same viewer', view=follow_layout(follow=False))

            result['stage'] = 'reload-viewer-display-preferences'
            original = window()
            fit.check()
            old_lease = leases[-1]
            page.reload(wait_until='domcontentloaded')
            page.locator('body:is([data-state="connected"], [data-state="busy"])').wait_for(timeout=15000)
            preserved = dict(state=page.locator('body').get_attribute('data-state'), fit=fit.is_checked(),
                             follow=page.locator('#resize').is_checked())
            result['reload_display_preferences'] = preserved
            assert preserved == dict(state='connected', fit=True, follow=False), preserved
            assert leases[-1] != old_lease
            assert (window()['id'], window()['pid']) == (original['id'], original['pid'])
            record('reloading the viewer preserves independent display preferences and the original Notes window',
                   view=follow_layout(follow=False))

            result['stage'] = 'reload-before-old-browser-release'
            fit.uncheck()
            page.locator('#resize').check()
            follow_layout()
            old_lease = leases[-1]
            status, _, busy_reply = http('/session', cookie=cookie)
            busy_sample = json.loads(busy_reply)
            assert status == 200 and busy_sample['busy'] and busy_sample['input_state'] == 'active'
            # The first status may have been observed while the previous page's
            # disconnect was still in flight. Every subsequent request is live.
            page.route('**/session', lambda route: route.fulfill(status=200, content_type='application/json',
                                                                body=busy_reply), times=1)
            page.reload(wait_until='domcontentloaded')
            page.locator('body:is([data-state="connected"], [data-state="busy"])').wait_for(timeout=15000)
            reloaded = dict(state=page.locator('body').get_attribute('data-state'), fit=fit.is_checked(),
                            follow=page.locator('#resize').is_checked(), new_lease=leases[-1] != old_lease)
            result['reload_previous_busy'] = reloaded
            assert reloaded == dict(state='connected', fit=False, follow=True, new_lease=True), reloaded
            assert http('/output?lease=' + old_lease, cookie=cookie)[0] == 409
            assert (window()['id'], window()['pid']) == (original['id'], original['pid'])
            record('a reloading viewer waits out an initially busy status and only takes a new lease after release',
                   view=follow_layout())

            result['stage'] = 'reload-then-open-separate-tab'
            peer = context.new_page()
            active_lease = leases[-1]
            try:
                peer.goto(base)
                peer.locator('body[data-state="busy"]').wait_for(timeout=10000)
                assert http('/output?lease=' + active_lease, cookie=cookie)[0] == 200
                page.bring_to_front()
                page.locator('#disconnect').click()

                def available():
                    state = json.loads(http('/session', cookie=cookie)[2])
                    return state['input_ready'] and not state['busy']

                wait(available, 'the viewer explicitly releases its lease before handing the desktop to the new tab')
                peer.bring_to_front()
                peer.locator('#reconnect').click()
                peer.locator('body[data-state="connected"]').wait_for()
                assert peer.locator('#fit').is_checked() and peer.locator('#resize').is_checked()
                peer.locator('#disconnect').click()
                wait(available, 'the fresh tab releases its own lease')
            finally:
                peer.close()
            page.bring_to_front()
            page.locator('#reconnect').click()
            follow_layout()
            assert not fit.is_checked() and page.locator('#resize').is_checked()
            focus_browser('Luma Desktop')
            editor()
            page.keyboard.type('reload', delay=30)
            wait(lambda: client_state().get('text') == 'reload', 'fresh input reaches original Notes after reload')
            page.keyboard.press('Control+a')
            page.keyboard.press('Backspace')
            wait(lambda: client_state().get('text') == '', 'clear the reload input fixture')
            record('a separate tab respects the active lease and uses defaults when explicitly connected')

            result['stage'] = 'keep-the-current-desktop-size'
            fit.check()
            page.set_viewport_size({'width': 1200, 'height': 820})
            current_view = follow_layout()
            current_size = current_view['pixels']
            assert current_size != [1280, 800]
            original_id = window()['id']
            active_lease = leases[-1]
            request_count = len(output_requests)
            configuration = control.state()['state']['outputs'][0]['configuration_id']
            opener = page.locator('#fixed-size-open')
            panel = page.locator('#fixed-size-panel')
            use_current = panel.get_by_role('button', name='使用当前尺寸')
            apply = panel.get_by_role('button', name='应用')
            width, height = panel.get_by_label('宽度'), panel.get_by_label('高度')

            def draft():
                return [int(field.input_value()) for field in (width, height)]

            opener.click()
            use_current.click()
            assert draft() == current_size
            page.keyboard.press('Escape')
            assert panel.is_hidden() and page.locator('#resize').is_checked()
            opener.click()
            assert draft() == [1280, 800]
            use_current.click()
            apply.click()
            assert panel.is_hidden() and not page.locator('#resize').is_checked() and fit.is_checked()
            page.wait_for_timeout(450)
            assert len(output_requests) == request_count and leases[-1] == active_lease
            assert control.state()['state']['outputs'][0]['configuration_id'] == configuration
            record('the current desktop can become fixed without another output change',
                   size=current_size, output_requests=0, configuration=configuration)

            page.set_viewport_size({'width': 256, 'height': 150})
            view = wait(fitted_to_short_viewport, 'the current fixed desktop fits the short preview')
            assert view['pixels'] == current_size
            opener.click()
            use_current.click()
            assert draft() == current_size
            apply.click()
            assert panel.is_hidden()
            page.reload(wait_until='domcontentloaded')
            page.locator('body[data-state="connected"]').wait_for(timeout=15000)
            view = wait(fitted_to_short_viewport, 'the viewer reload fits the same custom desktop')
            assert view['pixels'] == current_size and not page.locator('#resize').is_checked()
            assert leases[-1] != active_lease and window()['id'] == original_id
            page.set_viewport_size({'width': 1200, 'height': 820})
            editor()
            page.keyboard.type('fixed')
            wait(lambda: client_state().get('text') == 'fixed', 'the original Notes accepts input after restoring the size')
            page.keyboard.press('Control+a')
            page.keyboard.press('Backspace')
            wait(lambda: client_state().get('text') == '', 'clear the fixed-size fixture input')
            record('the selected current size survives a tiny viewport and reload with the original Notes', view=view)

            opener.click()
            panel.get_by_role('button', name='恢复默认').click()
            apply.click()
            follow_layout(follow=False)
            page.locator('#resize').check()
            follow_layout()
            page.locator('#resize').uncheck()
            follow_layout(follow=False)

        @contextmanager
        def trace_pinyin(name):
            result['stage'] = name
            ime_log = run / 'ime.log'
            offset = ime_log.stat().st_size
            input_diagnostics['frames'].clear()
            input_diagnostics['requests'].clear()
            page.evaluate("""() => {
              const controller = new AbortController();
              const events = [];
              const record = event => events.push({
                type:event.type, code:event.code, repeat:event.repeat, time:performance.now()
              });
              for (const type of ['keydown', 'keyup'])
                window.addEventListener(type, record, {capture:true, signal:controller.signal});
              window.finishPinyinTrace = () => {
                controller.abort();
                delete window.finishPinyinTrace;
                return events;
              };
            }""")
            input_diagnostics['active'] = True
            trace = result.setdefault('pinyin_traces', {})[name] = {}
            try:
                yield trace
            finally:
                application = client_state()
                trace['application'] = {name: application.get(name) for name in ('text', 'preedit', 'focused')}
                try:
                    trace['browser_keys'] = page.evaluate('window.finishPinyinTrace?.() ?? []')
                except PlaywrightError:
                    trace['browser_keys'] = None
                input_diagnostics['active'] = False
                trace['rfb_frames'] = input_diagnostics['frames'].copy()
                input_diagnostics['frames'].clear()
                input_diagnostics['requests'].clear()
                with ime_log.open('rb') as stream:
                    stream.seek(offset)
                    protocol = stream.read().decode(errors='replace')
                trace['fcitx_keys'] = [
                    dict(time_ms=int(time_ms), key=int(key), pressed=state == '1')
                    for time_ms, key, state in re.findall(
                        r'zwp_input_method_keyboard_grab_v2@\d+\.key\(\d+, (\d+), (\d+), ([01])\)', protocol)
                ]
                trace['fcitx_debug'] = os.environ.get('LUMA_IME_WAYLAND_DEBUG') in ('1', 'client')

        def type_pinyin():
            # Playwright type(delay=...) waits with each key held. Separate
            # inter-key pacing from dwell on the key delivered to Fcitx.
            for index, key in enumerate('nihao'):
                if index:
                    page.wait_for_timeout(100)
                page.keyboard.press(key)

        w = wait(window, 'Qt window')
        editor()
        # No added pause between first click and first key.
        page.keyboard.type('browser-ascii', delay=50)
        wait(lambda: client_state().get('text') == 'browser-ascii', 'complete first input')
        record('first click followed immediately by complete ASCII input', text=client_state()['text'])
        page.keyboard.press('Control+a')
        page.keyboard.press('Backspace')
        with trace_pinyin('pinyin-tapped'):
            page.locator('#ime').click()
            type_pinyin()
            wait(lambda: client_state().get('preedit', '').replace(' ', '') == 'nihao', 'remote Pinyin preedit')
        popup = wait(lambda: window()['input_popups'], 'actual candidate buffer')[0]
        page.wait_for_timeout(350)
        page.screenshot(path=str(run / '01-browser-preedit.png'))
        page.keyboard.press('Space')
        wait(lambda: client_state().get('text') == '你好' and not client_state().get('preedit'), 'remote Chinese commit')
        if args.network:
            with trace_pinyin('pinyin-held') as held:
                page.keyboard.down('n')
                try:
                    held['repeated'] = wait(
                        lambda: (value if len(value := client_state().get('preedit', '').replace(' ', '')) > 1 else None),
                        'remote Fcitx repeats one held Pinyin key', timeout=4)
                finally:
                    page.keyboard.up('n')
                wait(lambda: not held_input()['keys'], 'held Pinyin key released on the private host')
                page.keyboard.press('Escape')
                wait(lambda: client_state().get('text') == '你好' and not client_state().get('preedit'),
                     'repeated preedit can be discarded without writing into Notes')
            assert held['browser_keys'] is not None
            assert [event['type'] for event in held['browser_keys'] if event['code'] == 'KeyN'] == ['keydown', 'keyup']
            pair = [_transport.key(ord('n'), pressed).hex() for pressed in (True, False)]
            assert [frame['hex'] for frame in held['rfb_frames'] if frame['hex'] in pair] == pair
            record('remote Fcitx repeats a held key with one browser and RFB press and release')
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
        blur_editor()
        def same_pixels():
            source = capture(session['display'], session['xauthority'], run / '02-source.png', session['host_window'])
            data = page.locator('canvas').evaluate('(canvas) => canvas.toDataURL("image/png")')
            decoded = Image.open(io.BytesIO(base64.b64decode(data.split(',', 1)[1]))).convert('RGB')
            decoded.save(run / '03-decoded.png')
            return source.size == decoded.size and ImageChops.difference(source, decoded).getbbox() is None
        wait(same_pixels, 'exact static lossless pixels', 15)
        page.screenshot(path=str(run / '04-browser.png'))
        record('all 1280x800 static RGB pixels equal source', differing_pixels=0)

        if args.expect_desynchronized_canvas:
            attributes = page.locator('canvas').evaluate('node => node.getContext("2d").getContextAttributes()')
            assert not attributes['alpha'] and attributes['desynchronized'], attributes
            record('the visible canvas uses an opaque low-latency context', attributes=attributes)

        def select_viewer_tab(other, hidden):
            (other if hidden else page).bring_to_front()
            page.wait_for_function('hidden => document.hidden === hidden', arg=hidden, polling=50, timeout=5000)
            if not hidden:
                focus_browser('Luma Desktop')

        notes_accessibility = None
        if stock_capture and args.display:
            accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
            notes_accessibility = accessibility(dict(session, shell_pid=session['demo_pid']), run)
            services.callback(notes_accessibility.close)

        def edit_hidden_notes(expected, suffix):
            if notes_accessibility is not None:
                # The stock capture seat ignores native host input. Use the
                # actual editor's public accessibility interface for this edit.
                entry = notes_accessibility.node('Note text')
                expected += suffix
                assert notes_accessibility.request('set_text', path=entry['path'], text=expected) is True
                wait(lambda: client_state()['text'] == expected, 'the hidden editor reflects the accessible edit')
                return expected
            w = window()
            display = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])
            host = ['xdotool', 'mousemove', '--window', str(session['host_window'])]
            subprocess.run([*host, str(w['x'] + 100), str(w['y'] + 180), 'click', '1', 'key', 'ctrl+End',
                            'type', '--clearmodifiers', '--', suffix], env=display, check=True, timeout=5)
            expected += suffix
            wait(lambda: client_state()['text'] == expected, 'local input changes Notes while the viewer is hidden')
            output = control.state()['state']['outputs'][0]
            subprocess.run([*host, str(output['physical_width'] - 20), '100', 'click', '1'],
                           env=display, check=True, timeout=5)
            wait(lambda: not client_state().get('focused') and not window()['active'],
                 'the modified desktop is static before restoring the viewer')
            return expected

        if args.display:
            prior_lease = leases[-1]
            connection = fault_proxy.latest()
            connection['downstream_limit'] = connection['sent_down']
            other = context.new_page()
            try:
                select_viewer_tab(other, hidden=True)
                expected = edit_hidden_notes(expected, '-quick-tab')
                select_viewer_tab(other, hidden=False)
                w = window()
                click(w['x'] + 100, w['y'] + 180)
                page.keyboard.press('Control+End')
                page.keyboard.press('z')
                try:
                    expect(page.locator('body')).to_have_attribute('data-state', 'resizing', timeout=2000)
                except AssertionError:
                    result['foreground_without_reply'] = {'notes': client_state()['text'], 'expected': expected}
                    raise
                assert page.locator('#desktop').evaluate('node => node.inert')
                assert client_state()['text'] == expected
            finally:
                connection['downstream_limit'] = None
                other.close()
            page.locator('body[data-state="connected"]').wait_for(timeout=15000)
            wait(same_pixels, 'quick foreground return presents the edited desktop', 15)
            assert leases[-1] == prior_lease and (window()['id'], window()['pid']) == identity
            record('a quick foreground return fences input even before any hidden-tab response')

            output_poll = re.compile(r'/output\?lease=')
            settlement = dict(requests=0, held=None)

            def defer_first_refresh_settlement(route):
                settlement['requests'] += 1
                if settlement['requests'] == 2:
                    # The capabilities read starts the refresh. Hold the next poll so
                    # its decoded pixels cannot yet enable input.
                    settlement['held'] = route
                else:
                    route.continue_()

            other = context.new_page()
            page.route(output_poll, defer_first_refresh_settlement)
            try:
                select_viewer_tab(other, hidden=True)
                expected = edit_hidden_notes(expected, '-first-return')
                select_viewer_tab(other, hidden=False)
                wait(lambda: page.evaluate('document.hidden') is False and settlement['held'] is not None,
                     'first foreground refresh waits to settle', 12)
                wait(same_pixels, 'first foreground refresh decodes the first edit', 4)
                connection['downstream_limit'] = connection['sent_down']
                select_viewer_tab(other, hidden=True)
                expected = edit_hidden_notes(expected, '-second-return')
                select_viewer_tab(other, hidden=False)
                settlement['held'].continue_()
                settlement['held'] = None

                def second_return():
                    state = page.locator('body').get_attribute('data-state')
                    return state if state != 'resizing' or settlement['requests'] > 2 else None

                state = wait(second_return, 'second foreground refresh starts or the old frame reopens input', 5)
                result['second_foreground_return'] = dict(state=state, output_requests=settlement['requests'])
                assert state == 'resizing' and page.locator('#desktop').evaluate('node => node.inert'), (
                    'the first foreground frame reopened input after another hidden-tab edit'
                )
                w = window()
                click(w['x'] + 100, w['y'] + 180)
                page.keyboard.press('z')
                assert client_state()['text'] == expected
            finally:
                connection['downstream_limit'] = None
                if settlement['held'] is not None:
                    settlement['held'].continue_()
                page.unroute(output_poll, defer_first_refresh_settlement)
                other.close()
            page.locator('body[data-state="connected"]').wait_for(timeout=15000)
            wait(same_pixels, 'the second foreground return presents the second edit', 15)
            assert leases[-1] == prior_lease and (window()['id'], window()['pid']) == identity
            editor()
            page.keyboard.press('Control+End')
            page.keyboard.press('r')
            expected += 'r'
            wait(lambda: client_state()['text'] == expected, 'the original Notes accepts input after the second refresh')
            blur_editor()
            record('a second foreground return waits for its own fresh pixels before reopening input')

        if args.continuous_updates_control:
            result['stage'] = 'continuous-updates-control'
            continuous = page.get_by_role('checkbox', name='连续更新')
            expect(continuous).to_be_checked()
            expect(continuous).to_be_enabled()

            def has_frame(prefix):
                return any(frame['hex'].startswith(prefix) for frame in input_diagnostics['frames'])

            prior_lease = leases[-1]
            saved_encoding = page.evaluate("sessionStorage.getItem('luma.viewer.encoding')")
            input_diagnostics['frames'].clear()
            input_diagnostics['active'] = True
            other = context.new_page()
            try:
                select_viewer_tab(other, hidden=True)
                wait(lambda: has_frame('9600'), 'hidden viewer stops continuous updates')
                expect(continuous).not_to_be_checked()
                stopped_at = next(i for i, frame in enumerate(input_diagnostics['frames'])
                                  if frame['hex'].startswith('9600'))

                def hidden_frame_requests():
                    page.evaluate('document.hidden')
                    return [frame['hex'] for frame in input_diagnostics['frames'][stopped_at:]
                            if frame['hex'].startswith('03')]

                health_frame = '03000000000000010001'
                wait(lambda: hidden_frame_requests().count(health_frame) >= 2,
                     'the hidden viewer keeps making small graphics probes')
                assert set(hidden_frame_requests()) == {health_frame}, hidden_frame_requests()

                # Change the real desktop while the browser has no desktop-sized
                # request in flight. Returning to the tab must present this edit
                # before it can send input from the formerly hidden canvas.
                expected = edit_hidden_notes(expected, '-background')
                w = window()
                input_diagnostics['frames'].clear()
                connection = fault_proxy.latest()
                connection['downstream_limit'] = connection['sent_down']
                try:
                    select_viewer_tab(other, hidden=False)
                    expect(page.locator('body')).to_have_attribute('data-state', 'resizing')
                    assert page.locator('#desktop').evaluate('node => node.inert')
                    click(w['x']+100, w['y']+180)
                    page.keyboard.press('z')
                    assert client_state()['text'] == expected
                finally:
                    connection['downstream_limit'] = None
                page.locator('body[data-state="connected"]').wait_for(timeout=15000)
                expect(continuous).to_be_checked()
                wait(lambda: has_frame('9601'), 'foreground viewer restores continuous updates')
                assert leases[-1] == prior_lease
                assert page.evaluate("sessionStorage.getItem('luma.viewer.encoding')") == saved_encoding
                wait(same_pixels, 'foreground viewer presents the desktop edited while hidden', 15)
                editor()
                page.keyboard.press('Control+End')
                page.keyboard.type('-foreground', delay=25)
                expected += '-foreground'
                wait(lambda: client_state()['text'] == expected, 'fresh pixels restore input to the original editor')
                record('hidden tab only probes graphics and foreground presents fresh pixels before accepting input')

                input_diagnostics['frames'].clear()
                connection = fault_proxy.latest()
                connection['downstream_limit'] = connection['sent_down']
                try:
                    select_viewer_tab(other, hidden=True)
                    wait(lambda: has_frame('9600'), 'hidden viewer sends stop with its acknowledgement delayed')
                    select_viewer_tab(other, hidden=False)
                    expect(continuous).to_be_disabled()
                    assert not has_frame('9601') and not has_frame('0301')
                finally:
                    connection['downstream_limit'] = None
                expect(continuous).to_be_enabled()
                expect(continuous).to_be_checked()
                wait(lambda: has_frame('9601'), 'foreground viewer resubscribes once the stop is acknowledged')
                assert leases[-1] == prior_lease
                record('foreground return during a pending stop restores continuous updates after acknowledgement')
            finally:
                other.close()
                page.bring_to_front()

            input_diagnostics['frames'].clear()
            connection = fault_proxy.latest()
            connection['downstream_limit'] = connection['sent_down']
            try:
                continuous.click()
                expect(continuous).to_be_disabled()
                expect(continuous).to_be_checked()
                wait(lambda: any(frame['hex'].startswith('9600') for frame in input_diagnostics['frames']),
                     'viewer sends continuous update stop')
                assert not any(frame['hex'].startswith('0301') for frame in input_diagnostics['frames'])
            finally:
                connection['downstream_limit'] = None
            expect(continuous).not_to_be_checked()
            expect(continuous).to_be_enabled()
            wait(lambda: any(frame['hex'].startswith('0301') for frame in input_diagnostics['frames']),
                 'viewer resumes incremental pull after the acknowledgement')
            record('continuous update stop waits for the acknowledgement before requesting pixels')

            input_diagnostics['frames'].clear()
            other = context.new_page()
            try:
                select_viewer_tab(other, hidden=True)
                select_viewer_tab(other, hidden=False)
                expect(continuous).not_to_be_checked()
                expect(continuous).to_be_enabled()
                assert not has_frame('9601') and leases[-1] == prior_lease
                record('tab visibility never overrides a manually selected pull mode')
            finally:
                other.close()
                page.bring_to_front()

            editor()
            page.keyboard.press('Control+End')
            page.keyboard.type('-pull', delay=25)
            expected += '-pull'
            wait(lambda: client_state()['text'] == expected, 'editor input resumes in pull mode')
            blur_editor()
            wait(same_pixels, 'pull mode paints new input', 15)

            input_diagnostics['frames'].clear()
            prior_lease = leases[-1]
            page.locator('#reconnect').click()
            page.locator('body[data-state="connected"]').wait_for(timeout=15000)
            expect(continuous).to_be_enabled()
            expect(continuous).not_to_be_checked()
            assert leases[-1] != prior_lease and (window()['id'], window()['pid']) == identity
            assert client_state()['text'] == expected
            assert not any(frame['hex'].startswith('9601') for frame in input_diagnostics['frames'])
            record('a reconnect retains pull mode and the original editor')

            if args.encoding_preferences_reload:
                prior_lease = leases[-1]
                input_diagnostics['frames'].clear()
                page.reload(wait_until='domcontentloaded')
                page.locator('body[data-state="connected"]').wait_for(timeout=15000)
                expect(continuous).to_be_enabled()
                expect(continuous).not_to_be_checked()
                wait(lambda: any(frame['hex'].startswith('0301') for frame in input_diagnostics['frames']),
                     'reloaded viewer requests incremental frames')
                assert not any(frame['hex'].startswith('9601') for frame in input_diagnostics['frames'])
                assert leases[-1] != prior_lease and (window()['id'], window()['pid']) == identity
                assert client_state()['text'] == expected
                record('a reload retains pull mode and the original editor without enabling a subscription')

            input_diagnostics['frames'].clear()
            prior_lease = leases[-1]
            continuous.check()
            expect(continuous).to_be_enabled()
            wait(lambda: any(frame['hex'].startswith('9601') for frame in input_diagnostics['frames']),
                 'viewer sends continuous update enable')
            editor()
            page.keyboard.press('Control+End')
            page.keyboard.type('-continuous', delay=25)
            expected += '-continuous'
            wait(lambda: client_state()['text'] == expected, 'original editor accepts input in continuous mode')
            blur_editor()
            wait(same_pixels, 'resumed continuous updates paint new input', 15)
            assert leases[-1] == prior_lease and (window()['id'], window()['pid']) == identity
            input_diagnostics['active'] = False
            record('continuous updates resume on the same lease with exact pixels and live input')

        # Switch on the existing socket, paint new text with each encoding, and
        # keep the original window and lease through both transitions.
        connected_lease = leases[-1]
        socket_count = len(leases)
        for saving in (True, False, True):
            offset = exporter_log.stat().st_size
            offer_count = len(encodings)
            page.locator('#bandwidth-saving').set_checked(saving)
            observed = wait(lambda: encodings[offer_count:] or None, 'browser updates encoding list')
            verify_frame_encoding(observed, exporter_log, bandwidth_saving=saving, offset=offset)
            editor()
            page.keyboard.press('Control+End')
            page.keyboard.type('x', delay=25)
            expected += 'x'
            wait(lambda: client_state()['text'] == expected, 'original editor accepts input after encoding change')
            blur_editor()
            wait(same_pixels, 'new text is decoded pixel for pixel after encoding change', 15)
        assert len(leases) == socket_count and leases[-1] == connected_lease
        assert (window()['id'], window()['pid']) == identity
        record('the same browser lease switches between Hextile and lossless Tight with exact pixels and live input')

        if args.encoding_preferences_reload:
            result['stage'] = 'reload-encoding-preferences'
            bandwidth = page.locator('#bandwidth-saving')
            automatic = page.get_by_role('button', name='恢复自动省流量')
            for saving in (False, True):
                bandwidth.set_checked(saving)
                first_offer = len(encodings)
                offset = exporter_log.stat().st_size
                prior_lease = leases[-1]
                page.reload(wait_until='domcontentloaded')
                page.locator('body[data-state="connected"]').wait_for(timeout=15000)
                expect(bandwidth).to_have_attribute('data-mode', 'manual')
                assert bandwidth.is_checked() == saving
                verify_frame_encoding(encodings[first_offer:first_offer + 1], exporter_log,
                                      bandwidth_saving=saving, offset=offset)
                assert leases[-1] != prior_lease and (window()['id'], window()['pid']) == identity
                assert client_state()['text'] == expected
                record('the first encoding offer after reload follows the manual lossless preference',
                       bandwidth_saving=saving)
            prior_lease = leases[-1]
            first_offer = len(encodings)
            offset = exporter_log.stat().st_size
            automatic.click()
            expect(bandwidth).to_have_attribute('data-mode', 'automatic')
            expect(bandwidth).to_be_focused()
            expect(automatic).to_be_hidden()
            observed = wait(lambda: encodings[first_offer:] or None, 'automatic encoding is offered on the same socket')
            verify_frame_encoding(observed, exporter_log, bandwidth_saving=bandwidth.is_checked(), offset=offset)
            assert leases[-1] == prior_lease
            page.reload(wait_until='domcontentloaded')
            page.locator('body[data-state="connected"]').wait_for(timeout=15000)
            expect(bandwidth).to_have_attribute('data-mode', 'automatic')
            expect(automatic).to_be_hidden()
            assert leases[-1] != prior_lease and (window()['id'], window()['pid']) == identity
            assert client_state()['text'] == expected
            record('restoring automatic encoding preserves the editor, the current connection and the next reload')
            # The layout queue check below bounds a held full frame in Tight.
            if bandwidth.is_checked():
                bandwidth.uncheck()
            first_offer = len(encodings)
            offset = exporter_log.stat().st_size
            bandwidth.check()
            observed = wait(lambda: encodings[first_offer:] or None, 'restore Tight for the layout exercise')
            verify_frame_encoding(observed, exporter_log, bandwidth_saving=True, offset=offset)

        if args.display:
            metrics = context.new_cdp_session(page)
            result['display_scope'] = 'real Chromium renderer with CDP device metrics; no physical high-DPI monitor claim'

            def device(width, height, dpr):
                metrics.send('Emulation.setDeviceMetricsOverride', {'width': width, 'height': height,
                             'deviceScaleFactor': dpr, 'mobile': False})

            def settled(dpr, dynamic=False, render_scale=None):
                scale = dpr if render_scale is None else render_scale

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
                    width = min(width, int(3200 / scale) // 4 * 4)
                    height = min(height, int(2400 / scale) // 4 * 4)
                    physical = [int(width * scale), int(height * scale)]
                    result['last_display_observation'] = {'output': output, 'browser': view,
                                                          'qt_buffer': app.get('buffer'),
                                                          'expected_physical': physical}
                    if (view['dpr'] != dpr or view['state'] != 'connected' or output['pending_configuration_id'] is not None
                        or [output['width'], output['height'], output['scale']] != [width, height, scale]
                        or [output['physical_width'], output['physical_height']] != physical
                        or view['pixels'] != physical or not app.get('buffer')):
                        return None
                    # Qt rounds positive half pixels up (354 × 1.25 becomes 443).
                    expected_buffer = [int(app[axis] * scale + 0.5) for axis in ('width', 'height')]
                    if [app['buffer']['width'], app['buffer']['height']] != expected_buffer:
                        return None
                    assert all(abs(a - b) < 1 for a, b in zip(view['css'], [width, height])), view
                    shell = next((w for w in state['windows'] if w['role'] == 'shell'
                                  and w['shell_panel'] == 'dock' and w['mapped'] and w['visible']), None)
                    if shell is None:
                        return None
                    assert shell['x'] == (width - shell['width']) // 2
                    assert shell['y'] == height - shell['height'] - 6, shell  # BOTTOM_EDGE_INSET
                    assert (app['id'], app['pid']) == identity
                    return {'output': output, 'browser': view, 'qt_buffer': app['buffer'],
                            'shell_position': [shell['x'], shell['y']]}
                return wait(check, 'negotiated native output and browser pixels', 15)

            def toolbar_height():
                return round(page.evaluate("innerHeight - document.querySelector('#desktop').getBoundingClientRect().height"))

            if args.max_layout:
                result['stage'] = 'paced-max-same-extent'
                # Measure the toolbar at the viewport that will request 2×.
                # Its layout can wrap when going from 3204 to 1600 CSS pixels.
                device(1600, 1200, 2)
                settled(2)
                scaled_view_height = 1200 + toolbar_height()
                device(3204, 2600, 1)
                page.locator('#resize').check()
                before = settled(1, dynamic=True)
                assert before['browser']['pixels'] == [3200, 2400], before
                blur_editor()
                wait(same_pixels, 'original full-size canvas matches the source', 15)
                connection = fault_proxy.latest()
                rate = args.max_layout_rate or 2_000_000
                connection.update(delay=.075, bits_per_second=rate)
                trace = result['max_same_extent'] = {'bits_per_second': rate, 'round_trip_ms': 150}
                bytes_before = connection['sent_down']
                previous_lease = leases[-1]
                full_refresh = struct.pack('>BBHHHH', 3, 0, 0, 0, 3200, 2400).hex()
                page.evaluate('''() => {
                  window.maxLayoutTrace = [];
                  new MutationObserver(() => maxLayoutTrace.push({at: performance.now(),
                      state: document.body.dataset.state, reason: document.body.dataset.healthReason ?? null}))
                    .observe(document.body, {attributes: true, attributeFilter: ['data-state']});
                }''')
                input_diagnostics['frames'].clear()
                input_diagnostics['active'] = True
                begin = time.monotonic()
                device(1600, scaled_view_height, 2)
                try:
                    def layout_finished():
                        states = page.evaluate('maxLayoutTrace')
                        if states and states[-1]['state'] in ('connected', 'failed', 'lost', 'disconnected'):
                            return states
                    transitions = wait(layout_finished, 'maximum same-size layout restores input or reports loss', 30)
                    assert transitions[-1]['state'] == 'connected', transitions
                    after = settled(2, dynamic=True)
                    assert after['browser']['pixels'] == [3200, 2400], after
                    assert after['output']['presented_configuration_id'] == after['output']['configuration_id']
                    assert leases[-1] == previous_lease
                finally:
                    trace['browser_states'] = page.evaluate('maxLayoutTrace')
                    trace['relayed_bytes'] = connection['sent_down'] - bytes_before
                    trace['queued_bytes'] = connection['queued_down']
                    trace['requests'] = [
                        {'since_resize_s': round(frame['time'] - begin, 3),
                         'kind': 'full_refresh' if frame['hex'] == full_refresh else 'marker_offer'}
                        for frame in input_diagnostics['frames']
                        if frame['hex'] == full_refresh or
                            (frame['hex'].startswith('0200') and frame['hex'].endswith('fffe0001'))
                    ]
                    input_diagnostics['active'] = False
                    connection.update(delay=0, bits_per_second=None)
                assert [entry['kind'] for entry in trace['requests']] == ['marker_offer', 'full_refresh'], trace
                blur_editor()
                wait(same_pixels, 'final maximum-size frame is pixel-identical', 15)
                editor()
                page.keyboard.press('Control+End')
                page.keyboard.type('x', delay=25)
                expected += 'x'
                wait(lambda: client_state()['text'] == expected, 'original Notes accepts input after the maximum-size refresh')
                assert leases[-1] == previous_lease and (window()['id'], window()['pid']) == identity
                trace['original_input_restored'] = True
                record('3200x2400 same-size layout restores input over the narrow link',
                       **trace, differing_pixels=0)
                page.locator('#resize').uncheck()
                device(1440, 1040, 1)
                settled(1)

            result['stage'] = 'queued-old-layout-frame'
            device(640, 680, 1.25)
            settled(1.25)
            narrow_toolbar = toolbar_height()
            device(800, 760, 1)
            settled(1)
            device(800, 600 + toolbar_height(), 1)
            page.locator('#resize').check()
            original = settled(1, dynamic=True)
            assert original['browser']['pixels'] == [800, 600], original
            click(10, 350)
            wait(same_pixels, 'static framebuffer before the equal-size resize', 15)
            old_canvas = page.locator('canvas').evaluate('(canvas) => canvas.toDataURL()')
            lease_before = leases[-1]
            connection = fault_proxy.latest()
            sent_before = connection['sent_down']
            full_refresh = struct.pack('>BBHHHH', 3, 0, 0, 0, 800, 600)
            trace = result['queued_old_layout'] = {}
            input_diagnostics['frames'].clear()
            input_diagnostics['active'] = True
            try:
                connection['downstream_limit'] = sent_before
                page.evaluate('''bytes => {
                  const socket = __lumaTestSockets.findLast(item => item.url.includes('/websocket?lease='));
                  socket.send(Uint8Array.from(bytes));
                }''', list(full_refresh))
                wait(lambda: connection['queued_down'] >= 32 * 1024, 'old full update reaches the relay', 2)
                page.wait_for_timeout(180)
                old_limit = sent_before + connection['queued_down']
                assert sent_before < old_limit < sent_before + 220 * 1024
                assert connection['sent_down'] == sent_before
                offer_start = len(encodings)
                device(640, 480 + narrow_toolbar, 1.25)

                def presented_same_extent():
                    output = control.state()['state']['outputs'][0]
                    if [output['width'], output['height'], output['scale']] == [640, 480, 1.25] and (
                            output['presented_configuration_id'] == output['configuration_id']):
                        return output

                def full_refresh_count():
                    return sum(frame['hex'] == full_refresh.hex() for frame in input_diagnostics['frames'])

                def refresh_started():
                    page.evaluate('document.body.dataset.state')
                    return any(-131071 in offer for offer in encodings[offer_start:]) or full_refresh_count() > 1

                output = wait(presented_same_extent, 'new layout presented at 800 by 600 physical pixels', 1.5)
                assert [output['physical_width'], output['physical_height']] == [800, 600], output
                # The older implementation asks for its full refresh immediately.
                # In either version, only bytes already held before resize are released here.
                wait(refresh_started, 'browser initiates the layout refresh', 1.5)
                connection['downstream_limit'] = old_limit
                wait(lambda: connection['sent_down'] == old_limit, 'only the old queued bytes arrive', 1)
                page.wait_for_timeout(350)
                trace.update(state=page.evaluate('document.body.dataset.state'),
                             inert=page.locator('#desktop').evaluate('(node) => node.inert'),
                             old_pixels=page.locator('canvas').evaluate('(canvas) => canvas.toDataURL()') == old_canvas,
                             old_bytes_delivered=old_limit - sent_before,
                             later_bytes_queued=connection['queued_down'],
                             full_refresh_requests=full_refresh_count())
                assert trace['later_bytes_queued'] > 0 and trace['old_pixels'], trace
                assert trace['state'] == 'resizing' and trace['inert'] and trace['full_refresh_requests'] == 1, trace
                assert len(encodings) == offer_start + 1 and -131071 in encodings[-1], encodings[offer_start:]
                page.locator('#bandwidth-saving').uncheck()
                page.wait_for_timeout(80)
                assert len(encodings) == offer_start + 1, 'an encoding change replaced the pending marker'
                input_diagnostics['frames'].clear()
                editor()
                page.keyboard.type('STALE', delay=15)
                assert not any(frame['hex'] and bytes.fromhex(frame['hex'])[0] in (4, 5, 255)
                               for frame in input_diagnostics['frames']), input_diagnostics['frames']
                assert client_state()['text'] == expected
            finally:
                connection['downstream_limit'] = None
            details = settled(1.25, dynamic=True)
            assert details['output']['presented_configuration_id'] == output['configuration_id'], details
            assert len(encodings) == offer_start + 2
            verify_frame_encoding(encodings[offer_start + 1:], exporter_log, bandwidth_saving=False)
            assert full_refresh_count() == 1, input_diagnostics['frames']
            input_diagnostics['active'] = False
            assert leases[-1] == lease_before
            editor()
            page.keyboard.press('Control+End')
            page.keyboard.type('-layout', delay=20)
            expected += '-layout'
            wait(lambda: client_state()['text'] == expected, 'same Notes accepts input after the refreshed layout')
            click(10, 350)
            wait(same_pixels, 'equal-size resize retains full pixel accuracy', 15)
            record('queued old full update keeps input disabled until the fresh layout is drawn',
                   held=trace, configuration=output['configuration_id'], differing_pixels=0)
            page.locator('#resize').uncheck()
            device(1440, 1040, 1)
            settled(1)

            result['stage'] = 'superseded-resize-returns-to-browser-extent'
            device(800, 760, 1)
            settled(1)
            device(800, 600 + toolbar_height(), 1)
            page.locator('#resize').check()
            initial = settled(1, dynamic=True)
            assert initial['browser']['pixels'] == [800, 600], initial
            blur_editor()
            wait(same_pixels, 'original canvas before the superseded layout', 15)
            old_canvas = page.locator('canvas').evaluate('(canvas) => canvas.toDataURL()')
            active_lease = leases[-1]
            socket_count = len(leases)
            connection = fault_proxy.latest()
            sent_before = connection['sent_down']
            transition = result['superseded_layout_return'] = {'initial': initial['output']}

            def presented(width, scale):
                output = control.state()['state']['outputs'][0]
                if (output['width'] == width and output['scale'] == scale
                        and output['presented_configuration_id'] == output['configuration_id']):
                    return output

            input_diagnostics['frames'].clear()
            input_diagnostics['active'] = True
            try:
                connection['downstream_limit'] = sent_before
                device(1000, 760, 1)
                intermediate = wait(lambda: presented(1000, 1), 'undelivered intermediate output', 5)
                transition['intermediate'] = intermediate
                assert intermediate['physical_width'] == 1000
                assert page.evaluate('document.body.dataset.state') == 'resizing'
                device(640, 480 + narrow_toolbar, 1.25)
                final = wait(lambda: presented(640, 1.25), 'latest output returns to the browser extent', 5)
                transition['final'] = final
                assert [final['physical_width'], final['physical_height']] == [800, 600], final
                assert final['configuration_id'] != initial['output']['configuration_id']
                # Keep the relay blocked across several browser output polls.
                page.wait_for_timeout(350)
                transition.update(state=page.evaluate('document.body.dataset.state'),
                                  inert=page.locator('#desktop').evaluate('(node) => node.inert'),
                                  old_pixels=page.locator('canvas').evaluate('(canvas) => canvas.toDataURL()') == old_canvas,
                                  bytes_delivered=connection['sent_down'] - sent_before)
                assert transition['old_pixels'] and transition['bytes_delivered'] == 0, transition
                assert transition['state'] == 'resizing' and transition['inert'], transition
                frame_start = len(input_diagnostics['frames'])
                editor()
                page.keyboard.type('STALE', delay=15)
                premature_input = [frame for frame in input_diagnostics['frames'][frame_start:]
                                   if frame['hex'] and bytes.fromhex(frame['hex'])[0] in (4, 5, 255)]
                assert not premature_input and client_state()['text'] == expected, premature_input
                connection['downstream_limit'] = None
                details = settled(1.25, dynamic=True)
                assert details['output']['configuration_id'] == final['configuration_id']
                assert len(leases) == socket_count and leases[-1] == active_lease
                frames = [frame['hex'] for frame in input_diagnostics['frames']]
                transition['marker_offers'] = sum(frame.startswith('0200') and frame.endswith('fffe0001')
                                                  for frame in frames)
                refresh = struct.pack('>BBHHHH', 3, 0, 0, 0, 800, 600).hex()
                transition['full_refresh_requests'] = frames.count(refresh)
                assert transition['marker_offers'] == 1 and transition['full_refresh_requests'] >= 1, transition
            finally:
                connection['downstream_limit'] = None
                input_diagnostics['active'] = False
            wait(same_pixels, 'latest layout pixels after skipping the intermediate framebuffer', 15)
            assert page.locator('canvas').evaluate('(canvas) => canvas.toDataURL()') != old_canvas
            editor()
            page.keyboard.press('Control+End')
            page.keyboard.type('-returned', delay=20)
            expected += '-returned'
            wait(lambda: client_state()['text'] == expected, 'original Qt editor accepts input after the fresh frame')
            record('superseded resize returning to the same browser extent waits for fresh pixels',
                   configuration=final['configuration_id'], differing_pixels=0)
            page.locator('#resize').uncheck()
            device(1440, 1040, 1)
            settled(1)

            result['stage'] = 'apply-fixed-size-during-follow-resize'
            device(1280, 800 + toolbar_height(), 1)
            page.locator('#resize').check()
            initial = settled(1, dynamic=True)
            assert initial['browser']['pixels'] == [1280, 800], initial
            opener, dialog = page.locator('#fixed-size-open'), page.locator('#fixed-size-panel')
            opener.click()
            active_lease = leases[-1]
            connection = fault_proxy.latest()
            sent_before = connection['sent_down']
            try:
                connection['downstream_limit'] = sent_before
                device(1000, 760, 1)
                pending = wait(lambda: presented(1000, 1), 'follow output applies while the size dialog is open', 5)
                assert page.locator('#desktop-size').inner_text() == '桌面 1280×800'
                assert page.locator('body').get_attribute('data-state') == 'resizing'
                current = dialog.get_by_role('button', name='使用当前尺寸')
                apply = dialog.get_by_role('button', name='应用')
                trace = result['fixed_during_resize'] = {
                    'pending_configuration': pending['configuration_id'],
                    'open_enabled': opener.is_enabled(), 'current_enabled': current.is_enabled(),
                    'apply_enabled': apply.is_enabled(),
                }
                assert trace['open_enabled'] and trace['current_enabled'] and trace['apply_enabled'], trace
                dialog.get_by_role('button', name='取消').click()
                expect(opener).to_be_focused()
                opener.click()
                current.click()
                assert [field.input_value() for field in (dialog.get_by_label('宽度'), dialog.get_by_label('高度'))] == ['1280', '800']
                apply.click()
                restored = wait(lambda: presented(1280, 1), 'fixed size replaces the in-flight follow size', 5)
                trace.update(fixed_configuration=restored['configuration_id'],
                             bytes_delivered=connection['sent_down'] - sent_before)
                assert trace['bytes_delivered'] == 0 and restored['configuration_id'] != pending['configuration_id']
                assert dialog.is_hidden() and not page.locator('#resize').is_checked()
                assert page.locator('#desktop').evaluate('node => node.inert')
            finally:
                connection['downstream_limit'] = None
            settled(1)
            trace['focus'] = page.evaluate('document.activeElement?.id')
            assert trace['focus'] == 'fixed-size-open', trace
            assert leases[-1] == active_lease and client_state()['text'] == expected
            editor()
            page.keyboard.press('Control+End')
            page.keyboard.type('-fixed', delay=20)
            expected += '-fixed'
            wait(lambda: client_state()['text'] == expected, 'original editor accepts input after overriding follow size')
            record('a fixed-size draft can replace a follow resize without reconnecting or losing toolbar focus', **trace)
            device(1440, 1040, 1)

            # Resize through real RFB while delivery is still in progress.
            # These samples lie outside the previous 1280x800 framebuffer.
            result['stage'] = 'paced-dpr-resize'
            page.locator('#bandwidth-saving').check()
            connection = fault_proxy.latest()
            connection.update(delay=.075, bits_per_second=2_000_000)
            try:
                page.evaluate('''() => {
                  const trace = window.pacedResize = {};
                  const observer = new MutationObserver(() => {
                    const canvas = document.querySelector('canvas');
                    const root = document.body;
                    if (root.dataset.state === 'resizing') trace.resizing = performance.now();
                    if (root.dataset.state !== 'connected' || !trace.resizing ||
                        canvas?.width !== 2560 || canvas.height !== 1600) return;
                    const context = canvas.getContext('2d');
                    trace.restored = performance.now();
                    trace.inert = document.querySelector('#desktop').inert;
                    trace.samples = [[2500, 500], [500, 1500], [2500, 1500]]
                      .map(([x, y]) => [...context.getImageData(x, y, 1, 1).data]);
                    observer.disconnect();
                  });
                  observer.observe(document.body, {attributes: true, attributeFilter: ['data-state']});
                }''')
                device(1448, 1040, 2)
                trace = wait(lambda: page.evaluate('pacedResize.samples ? pacedResize : null'),
                             '2x framebuffer is interactive', 18)
                assert not trace['inert'] and all(pixel[3] == 255 for pixel in trace['samples']), trace
            finally:
                connection.update(delay=0, bits_per_second=None)
                result['paced_resize'] = page.evaluate('window.pacedResize')
            settled(2)
            blur_editor()
            wait(same_pixels, 'paced resize displays the full static framebuffer', 15)
            record('paced 1x to 2x resize presents the new framebuffer before restoring input',
                   resize_s=round((trace['restored'] - trace['resizing']) / 1000, 4),
                   samples=trace['samples'], differing_pixels=0)
            page.locator('#bandwidth-saving').uncheck()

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
                blur_editor()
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
            type_pinyin()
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
            for width, height, dpr, scale in ((1100, 900, 2, 2), (900, 740, 1.5, 1.5),
                                               (1440, 1040, 1.25, 1.25), (1000, 780, 1, 1),
                                               (1920, 1080, 2, 1.5), (1000, 1660, 2, 1.5),
                                               (2300, 1000, 2, 1.25), (1600, 1200, 2, 2)):
                result['stage'] = f'follow-viewport-{width}x{height}-{dpr}'
                device(width, height, dpr)
                details = settled(dpr, dynamic=True, render_scale=scale)
                editor()
                page.keyboard.press('Control+End')
                text = f'-size{width}-{dpr}'
                page.keyboard.type(text, delay=30)
                expected += text
                wait(lambda: client_state()['text'] == expected, 'dynamic output pointer and text')
                blur_editor()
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

            def output_lease_retired():
                session_status = json.loads(http('/session', cookie=cookie)[2])
                return not session_status['busy'] and session_status['input_ready']

            result['stage'] = 'explicit-disconnect-during-withheld-resize'
            disconnect = page.locator('#disconnect')
            former = leases[-1]
            connection = fault_proxy.latest()
            sent_before = connection['sent_down']
            try:
                connection['downstream_limit'] = sent_before
                device(1000, 820, 1)
                page.locator('#resize').check()
                page.locator('body[data-state="resizing"]').wait_for()
                output = wait(lambda: presented(1000, 1), 'new output applies even though the old RFB frame is withheld')
                trace = result['disconnect_during_resize'] = dict(configuration=output['configuration_id'],
                    inert=page.locator('#desktop').evaluate('node => node.inert'),
                    disconnect_enabled=disconnect.is_enabled(), delivered_bytes=connection['sent_down'] - sent_before,
                    old_pixels=page.locator('canvas').evaluate('canvas => [canvas.width, canvas.height]'),
                    old_resolution=page.locator('#desktop-size').inner_text())
                assert trace['inert'] and trace['disconnect_enabled'] and trace['old_pixels'] == [1280, 800], trace
                assert trace['old_resolution'] == '桌面 1280×800', trace
                assert trace['delivered_bytes'] == 0, trace
                disconnect.focus()
                page.keyboard.press('Enter')
                page.locator('body[data-state="disconnected"]').wait_for()
                wait(output_lease_retired, 'explicit Disconnect releases the old lease during resize', 5)
                assert held_input() == {'keys': [], 'buttons': 0}
                assert page.evaluate('document.activeElement?.id') == 'reconnect'
            finally:
                connection['downstream_limit'] = None
            assert page.locator('body').get_attribute('data-state') == 'disconnected'
            assert page.locator('canvas').count() == 0
            assert page.locator('#desktop-size').text_content() == ''
            assert page.locator('#render-scale').text_content() == ''
            page.keyboard.press('Enter')
            page.locator('body[data-state="connected"]').wait_for()
            details = settled(1, dynamic=True)
            trace['reconnected_resolution'] = page.locator('#desktop-size').inner_text()
            assert trace['reconnected_resolution'] == f"桌面 1000×{details['output']['height']}", trace
            assert leases[-1] != former and http('/output?lease=' + former, cookie=cookie)[0] == 409
            assert details['output']['width'] == 1000 and (window()['id'], window()['pid']) == identity
            assert client_state()['text'] == expected
            editor()
            page.keyboard.press('Control+End')
            page.keyboard.type('-disconnect', delay=20)
            expected += '-disconnect'
            wait(lambda: client_state()['text'] == expected, 'keyboard reconnect resumes the original editor')
            record('keyboard Disconnect cancels a withheld resize and reconnects to the original editor', **trace)
            page.locator('#resize').uncheck()
            device(1440, 1040, 1)
            settled(1)

            failed_lease = leases[-1]
            page.route('**/output', lambda route: route.fulfill(status=503, body='fixture unavailable'), times=1)
            page.locator('#resize').check()
            page.locator('body[data-state="failed"]').wait_for()
            assert page.locator('#desktop').evaluate('desktop => desktop.inert')
            assert page.locator('#reconnect').is_enabled()

            wait(output_lease_retired, 'failed output releases the browser lease', 5)
            assert http('/output?lease=' + failed_lease, cookie=cookie)[0] == 409
            assert held_input() == {'keys': [], 'buttons': 0}
            assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
            page.locator('#reconnect').click()
            page.locator('body[data-state="connected"]').wait_for()
            assert leases[-1] != failed_lease
            assert http('/disconnect', cookie=cookie, origin=True, data={'lease':failed_lease})[0] == 409
            page.locator('#resize').uncheck()
            settled(1)
            assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
            record('output negotiation failure retires the browser lease and reconnects to the original window')

            def interrupt_input_release(caller, *, expire_write=False):
                # Report loss inside the synchronous release, before the initiating handler resumes.
                page.evaluate('''async ({caller, expireWrite}) => {
                  const { ConnectionHealth } = await import('/connection-health.js');
                  const check = ConnectionHealth.prototype.check;
                  window.releaseLossTriggered = false;
                  ConnectionHealth.prototype.check = function () {
                    const stack = new Error().stack;
                    if (stack.includes('releaseInput') && stack.includes(caller)) {
                      ConnectionHealth.prototype.check = check;
                      window.releaseLossTriggered = true;
                      if (expireWrite) {
                        // Place the synthetic write after the bytes already sent on this connection.
                        this.sentBytes += 8;
                        this.sendQueue = [{end: this.sentBytes, size: 8, kind: 'rfb', started: performance.now() - 1200}];
                        Object.defineProperty(this.socket, 'bufferedAmount', {value: 4});
                      } else {
                        this.fail('send_timeout');
                      }
                    }
                    return check.call(this);
                  };
                }''', {'caller': caller, 'expireWrite': expire_write})

            for action, selector, caller in (('resize', '#resize', 'updateOutput'),
                                             ('clipboard', '#clipboard-open', 'release ('),
                                             ('local text input', '#local-text-open', 'release (')):
                interrupt_input_release(caller, expire_write=selector == '#resize')
                failed_lease = leases[-1]
                button = page.locator(selector)
                assert button.is_enabled()
                # Do not move browser focus first, which would release input in a different handler.
                button.evaluate('button => button.click()')
                wait(output_lease_retired, f'loss during {action} releases the browser lease', 5)
                after_loss = page.evaluate('''() => ({state: document.body.dataset.state,
                    reason: document.body.dataset.healthReason, inert: document.querySelector('#desktop').inert,
                    reconnect: !document.querySelector('#reconnect').disabled,
                    modal: Boolean(document.querySelector('dialog[open]'))})''')
                assert after_loss == {'state':'lost','reason':'send_timeout','inert':True,
                                      'reconnect':True,'modal':False}, after_loss
                health_details = page.evaluate("JSON.parse(document.body.dataset.healthDetails || 'null')")
                if selector == '#resize':
                    assert health_details['bufferedBytes'] == 4 and health_details['pendingWrites'] == 1
                    oldest = health_details['oldestWrite']
                    assert oldest['kind'] == 'rfb' and oldest['size'] == 8 and oldest['remainingBytes'] == 4
                    assert oldest['ageMs'] >= 1200
                else:
                    assert health_details is None
                assert held_input() == {'keys': [], 'buttons': 0}
                page.locator('#reconnect').click()
                page.locator('body[data-state="connected"]').wait_for()
                assert leases[-1] != failed_lease
                assert page.locator('body').get_attribute('data-health-details') is None
                if selector == '#resize':
                    button.uncheck()
                    settled(1)
                assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
                record(f'synchronous loss during {action} leaves reconnect available and preserves the original window',
                       after_loss=after_loss, health_details=health_details)

            page.evaluate('''() => {
              window.reconnectStates = [];
              new MutationObserver(() => window.reconnectStates.push(document.body.dataset.state))
                .observe(document.body, {attributeFilter: ['data-state']});
            }''')
            failed_lease = leases[-1]
            interrupt_input_release('connect (', expire_write=True)
            page.locator('#reconnect').evaluate('button => button.click()')
            page.locator('body[data-state="connected"]').wait_for()
            assert page.evaluate('window.releaseLossTriggered'), 'old client expired during release'
            assert leases[-1] != failed_lease
            transitions = page.evaluate('window.reconnectStates')
            diagnostics = page.evaluate('''() => ({reason: document.body.dataset.healthReason ?? null,
                details: document.body.dataset.healthDetails ?? null})''')
            assert 'lost' not in transitions and diagnostics == {'reason':None,'details':None}, (transitions, diagnostics)
            assert http('/output?lease=' + failed_lease, cookie=cookie)[0] == 409
            assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
            record('replacement connection ignores synchronous loss from the old client',
                   states=transitions, diagnostics=diagnostics)

        if args.network:
            before = dict(health_frames)
            # A static desktop must remain connected; forced 1-pixel updates
            # keep the graphics check independent of damage or caret blinking.
            page.locator('header strong').click()
            if args.renderer_task_stall:
                blur_editor()
            page.wait_for_timeout(4500)
            assert page.evaluate('document.body.dataset.state') == 'connected'
            static_probes = {key: health_frames[key] - before[key] for key in before}
            assert all(value >= 3 for value in static_probes.values()), static_probes
            assert client_state()['text'] == expected
            record('static desktop stays connected with actual WebSocket echo and forced framebuffer requests',
                   probes=static_probes)

            if args.renderer_task_stall:
                result['stage'] = 'browser-task-delays-probe-dispatch'
                original_lease = leases[-1]
                connection = fault_proxy.latest()
                timeout = page.evaluate("fetch('/session').then(r => r.json()).then(s => s.transport.browser.probe_timeout_s)")
                replies_before = health_frames['received']
                relay_timing = {}

                def finish_probe_delay(started):
                    connection['delay'] = 0
                    relay_timing['delay_released_ms'] = (time.monotonic() - started) * 1000

                def renderer_task_probe_sent():
                    # Delay the probe and forced frame until the task is busy,
                    # then let the real receipt travel promptly after it ends.
                    relay_timing['timer'] = threading.Timer(.60, finish_probe_delay, args=(time.monotonic(),))
                    relay_timing['timer'].start()

                page.expose_function('rendererTaskProbeSent', renderer_task_probe_sent)
                try:
                    connection['delay'] = .20
                    observation = page.evaluate('''async probeTimeout => {
                      const {ConnectionHealth} = await import('/connection-health.js');
                      const socket = window.__lumaTestSockets.at(-1);
                      const send = socket.send;
                      const check = ConnectionHealth.prototype.check;
                      const checks = [];
                      let resumeAt = Infinity;
                      ConnectionHealth.prototype.check = function (...args) {
                        const now = performance.now();
                        if (this.socket === socket && now >= resumeAt && checks.length < 12) {
                          checks.push({purpose: args[1] ?? 'strict', gap_ms: now - this.lastCheck,
                            probe_ms: this.pending ? now - this.pending.started : null,
                            frame_ms: this.framePending === null ? null : now - this.framePending});
                        }
                        return check.apply(this, args);
                      };
                      window.finishRendererTaskStall = () => {
                        ConnectionHealth.prototype.check = check;
                        socket.send = send;
                        delete window.finishRendererTaskStall;
                        return checks;
                      };
                      return await new Promise((resolve, reject) => {
                        const armed = setTimeout(() => {
                          window.finishRendererTaskStall();
                          reject(new Error('Browser did not send a health probe'));
                        }, 5000);
                        socket.send = function (packet) {
                          if (typeof packet !== 'string' || !(packet.startsWith('luma-health:') || packet.startsWith('h:'))) {
                            return send.call(this, packet);
                          }
                          socket.send = send;
                          clearTimeout(armed);
                          const requestedAt = performance.now();
                          resumeAt = requestedAt + probeTimeout * 1000 + 35;
                          setTimeout(() => {
                            const stalledAt = performance.now();
                            while (performance.now() < resumeAt) { /* Delay browser event dispatch only. */ }
                            resolve({task_ms: performance.now() - stalledAt,
                              age_ms: performance.now() - requestedAt});
                          }, 150);
                          const result = send.call(this, packet);
                          void window.rendererTaskProbeSent();
                          return result;
                        };
                      });
                    }''', timeout)
                    result['renderer_task_stall'] = observation
                finally:
                    relay_release = relay_timing.pop('timer', None)
                    if relay_release is not None:
                        relay_release.cancel()
                        relay_release.join()
                    connection['delay'] = 0

                def task_outcome():
                    state = page.evaluate('''() => ({state: document.body.dataset.state,
                        reason: document.body.dataset.healthReason ?? null})''')
                    if state['state'] != 'connected' or health_frames['received'] >= replies_before + 2:
                        return state

                try:
                    observation.update(wait(task_outcome, 'the stalled browser processes its next live reply', 8))
                finally:
                    observation['checks'] = page.evaluate('window.finishRendererTaskStall?.() ?? []')
                observation.update(relay_timing)
                assert timeout * 1000 <= observation['age_ms'] and observation['task_ms'] > 2500, observation
                assert 400 <= observation.get('delay_released_ms', 0) < observation['task_ms'], observation
                assert any(check['purpose'] == 'response' and check['probe_ms'] is not None
                           and check['probe_ms'] >= timeout * 1000 for check in observation['checks']), observation
                assert observation['state'] == 'connected' and observation['reason'] is None, observation
                assert fault_proxy.latest() is connection and leases[-1] == original_lease
                editor()
                page.keyboard.press('Control+End')
                page.keyboard.type('-task-resumed', delay=25)
                expected += '-task-resumed'
                wait(lambda: client_state()['text'] == expected, 'the original Notes accepts input after the browser task')
                assert (window()['id'], window()['pid']) == identity
                blur_editor()
                record('a long browser task preserves the original lease and input while queued replies are dispatched',
                       **observation)

            result['stage'] = 'automatic-bandwidth-recovery'
            bandwidth = page.locator('#bandwidth-saving')
            exporter_log = run / 'remote-exporter-1.log'
            # The shared encoding checks above last selected Tight manually.
            page.locator('#bandwidth-automatic').click()
            expect(bandwidth).to_have_attribute('data-mode', 'automatic')
            expect(bandwidth).not_to_be_checked(timeout=12000)
            connection = fault_proxy.latest()
            unchanged_lease = leases[-1]

            def wait_for_socket_events(predicate, description):
                def observed():
                    page.wait_for_timeout(50)
                    return predicate()
                wait(observed, description)

            def collect_echoes(count):
                received = health_frames['received']
                wait_for_socket_events(lambda: health_frames['received'] - received >= count,
                                       f'{count} actual RFB probe echoes')

            try:
                offset, start = exporter_log.stat().st_size, len(encodings)
                connection['delay'] = .085
                expect(bandwidth).to_be_checked(timeout=12000)
                wait_for_socket_events(lambda: len(encodings) > start, 'offer lossless Tight on the slower link')
                verify_frame_encoding(encodings[start:], exporter_log, bandwidth_saving=True, offset=offset)

                connection['delay'] = .05
                collect_echoes(6)
                expect(bandwidth).to_be_checked()

                offset, start = exporter_log.stat().st_size, len(encodings)
                connection['delay'] = 0
                collect_echoes(2)
                expect(bandwidth).to_be_checked()
                expect(bandwidth).not_to_be_checked(timeout=12000)
                wait_for_socket_events(lambda: len(encodings) > start, 'offer Hextile again on the recovered link')
                verify_frame_encoding(encodings[start:], exporter_log, offset=offset)

                bandwidth.check()
                expect(bandwidth).to_have_attribute('data-mode', 'manual')
                collect_echoes(6)
                expect(bandwidth).to_be_checked()
                page.locator('#bandwidth-automatic').click()
                expect(bandwidth).to_have_attribute('data-mode', 'automatic')
                expect(bandwidth).not_to_be_checked()
                assert fault_proxy.latest() is connection and leases[-1] == unchanged_lease
                assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
                wait(same_pixels, 'recovered Hextile preserves exact desktop pixels', 15)
            finally:
                connection['delay'] = 0
            record('automatic encoding returns to Hextile on sustained recovery, with hysteresis and manual override')

            result['stage'] = 'browser-background-tab'
            editor()
            page.keyboard.down('Control')
            page.mouse.down()
            wait(lambda: held_input()['keys'] and held_input()['buttons'],
                 'remote Ctrl and pointer held before switching tabs')
            old_lease = leases[-1]
            connection = fault_proxy.latest()
            connection['delay'] = .20
            try:
                page.evaluate('''() => window.__lumaTestSockets.at(-1)
                  .send(Uint8Array.of(3, 0, 0, 0, 0, 0, 5, 0, 3, 32))''')
                other = context.new_page()
                try:
                    other.bring_to_front()
                    wait(lambda: page.evaluate('document.hidden'), 'original lease is on a background tab')
                    started = time.monotonic()
                    wait(lambda: held_input() == {'keys': [], 'buttons': 0},
                         'background tab releases remote Ctrl and pointer')
                    released_s = time.monotonic() - started
                    before = dict(health_frames)
                    other.wait_for_timeout(4000)
                    hidden_s = time.monotonic() - started
                    background_probes = {key: health_frames[key] - before[key] for key in before}
                    assert all(count >= 1 for count in background_probes.values()), background_probes
                    assert page.evaluate('document.hidden && document.body.dataset.state === "connected"')
                    assert fault_proxy.latest() is connection and leases[-1] == old_lease
                    assert http('/output?lease=' + old_lease, cookie=cookie)[0] == 200
                finally:
                    page.bring_to_front()
                    focus_browser('Luma Desktop')
                    other.close()
            finally:
                connection['delay'] = 0
            wait(lambda: page.evaluate('!document.hidden && document.hasFocus()'), 'original tab is in front')
            page.locator('body[data-state="connected"] #desktop:not([inert])').wait_for()
            page.keyboard.up('Control')
            page.mouse.up()
            editor()
            page.keyboard.press('Control+End')
            page.keyboard.type('-foreground', delay=25)
            expected += '-foreground'
            wait(lambda: client_state()['text'] == expected, 'original Notes accepts input after switching tabs')
            assert (window()['id'], window()['pid']) == identity and held_input() == {'keys': [], 'buttons': 0}
            assert fault_proxy.latest() is connection and leases[-1] == old_lease
            blur_editor()
            wait(same_pixels, 'original lease draws Notes after switching tabs', 15)
            record('ordinary background tab releases held input and retains the original desktop lease',
                   hidden_s=round(hidden_s, 4), released_s=round(released_s, 4),
                   probes=background_probes, one_way_delay_ms=200)

            result['stage'] = 'browser-renderer-frozen'
            page.evaluate('''() => {
              window.rendererLifecycle = [];
              for (const event of ['freeze', 'resume']) document.addEventListener(event,
                () => rendererLifecycle.push({event, at:performance.now()}), true);
            }''')
            editor()
            page.keyboard.down('Control')
            page.mouse.down()
            pressed = wait(lambda: (held if (held := held_input())['keys'] and held['buttons'] else None),
                           'old lease holds a real key and button before freeze')
            old_lease = leases[-1]
            connection = fault_proxy.latest()
            connection['delay'] = .20
            tab = context.new_cdp_session(page)
            started = time.monotonic()
            observation = result['renderer_freeze'] = {'held': pressed}
            try:
                # A delayed full update reaches the renderer after it freezes.
                page.evaluate('''() => {
                  const socket = window.__lumaTestSockets.at(-1);
                  socket.send(Uint8Array.of(3, 0, 0, 0, 0, 0, 5, 0, 3, 32));
                }''')
                tab.send('Page.setWebLifecycleState', {'state': 'frozen'})

                def frozen_lease_retired():
                    info = json.loads(http('/session', cookie=cookie)[2])
                    if not info['busy'] and info['transport']['last']:
                        return info['transport']['last']

                terminal = wait(frozen_lease_retired, 'frozen renderer retires its gateway lease', 5)
                observation.update(retired_s=round(time.monotonic() - started, 4), reason=terminal['reason'],
                                   receipts=terminal['browser_receipt_count'], pongs=terminal['pong_count'],
                                   unconfirmed=terminal['peak_unconfirmed_bytes'],
                                   retire_acknowledged=terminal['retire_acknowledged'], released=held_input())
                assert terminal['reason'] == 'output_timeout' and terminal['retire_acknowledged'], observation
                assert observation['retired_s'] < 4.5 and 0 < observation['unconfirmed'] <= 256 * 1024, observation
                assert observation['released'] == {'keys': [], 'buttons': 0}, observation
                assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
            finally:
                tab.send('Page.setWebLifecycleState', {'state': 'active'})
                tab.detach()
            page.locator('body[data-state="disconnected"],body[data-state="lost"]').wait_for(timeout=5000)
            lifecycle = page.evaluate('rendererLifecycle')
            observation['events'] = lifecycle
            assert [event['event'] for event in lifecycle] == ['freeze', 'resume'], lifecycle

            def browser_visibility():
                return page.evaluate('''() => ({
                  visibility: document.visibilityState, focused: document.hasFocus(),
                  state: document.body.dataset.state, reconnect: !document.querySelector('#reconnect').disabled
                })''')

            # CDP can resume the renderer while the browser still considers
            # the page hidden. Select a real tab to restore foreground input.
            observation['after_lifecycle_resume'] = browser_visibility()
            sibling = context.new_page()
            try:
                page.bring_to_front()
                focus_browser('Luma Desktop')
                page.wait_for_function("document.visibilityState === 'visible'", timeout=4000)
                observation['after_foreground'] = browser_visibility()
            finally:
                sibling.close()
            assert page.locator('#desktop').evaluate('(node) => node.inert') and page.locator('#reconnect').is_enabled()
            input_diagnostics['frames'].clear()
            input_diagnostics['active'] = True
            try:
                page.keyboard.up('Control')
                page.mouse.up()
                page.keyboard.type('RETIRED', delay=15)
            finally:
                input_diagnostics['active'] = False
            assert not input_diagnostics['frames'] and client_state()['text'] == expected
            page.locator('#reconnect').click()
            page.locator('body[data-state="connected"]').wait_for()
            assert leases[-1] != old_lease
            assert http('/disconnect', origin=True, cookie=cookie, data={'lease': old_lease})[0] == 409
            editor()
            page.keyboard.press('Control+End')
            page.keyboard.type('-resumed', delay=25)
            expected += '-resumed'
            wait(lambda: client_state()['text'] == expected, 'same Notes accepts input after renderer resume')
            assert (window()['id'], window()['pid']) == identity and held_input() == {'keys': [], 'buttons': 0}
            record('Chromium renderer freeze releases held input and resumes the original app on a new lease',
                   **observation)

            # A second tab does not own the lease and must not disconnect it
            # on navigation/close. Its reconnect button cannot steal control.
            active_lease = leases[-1]
            busy_page = context.new_page()
            busy_page.goto(link)
            busy_page.locator('body[data-state="busy"]').wait_for()
            busy_page.locator('#reconnect').click()
            busy_page.locator('body[data-state="busy"]').wait_for()
            busy_page.close()
            page.bring_to_front()
            focus_browser('Luma Desktop')
            page.locator('body[data-state="connected"] #desktop:not([inert])').wait_for()
            assert leases[-1] == active_lease
            record('second tab remains busy and closing it preserves the existing control lease')

            def shell_state():
                return json.loads((run/'shell-state.json').read_text())

            def window_menu():
                return shell_state()['top_panel']['menu']

            def focus_window_action(label):
                editor()
                return focus_window_menu_action(page, shell_state, identity[0], label)

            def hold_window_fill(key):
                opening = focus_window_action('Fill')
                page.keyboard.down(key)
                held = wait(lambda: actions if (actions := shell_state()['window_actions'])['pending'] == 1
                            and held_input()['keys'] else None, f'{key} reaches the original Fill control')
                return opening, held['last']

            def observe_cancelled_fill(previous):
                wait(lambda: held_input() == {'keys': [], 'buttons': 0}
                     and not window_menu()['visible'] and shell_state()['window_actions']['pending'] == 0,
                     'disconnect clears the held browser key and its original desktop menu')
                assert shell_state()['window_actions']['last'] == previous
                assert not window()['maximized'] and not window()['layout_pending']
                assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected

            def leave_window_menu():
                return_from_window_menu(page, shell_state, lambda: window()['active'] and client_state()['focused'])

            result['stage'] = 'window-menu-browser-blur'
            blur_lease = leases[-1]
            opening, previous = hold_window_fill('Enter')
            page.locator('#fit').focus()
            wait(lambda: held_input() == {'keys': [], 'buttons': 0}
                 and shell_state()['window_actions']['pending'] == 0,
                 'browser toolbar focus clears the held key and the pending confirmation')
            assert shell_state()['window_actions']['last'] == previous, shell_state()['window_actions']['last']
            assert window_menu()['visible'] and window_menu()['opening'] == opening
            assert leases[-1] == blur_lease and not window()['maximized'] and not window()['layout_pending']
            assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
            page.keyboard.up('Enter')
            page.locator('canvas').focus()
            leave_window_menu()
            record('browser toolbar focus cancels the held Window menu Enter on the same lease')

            result['stage'] = 'window-menu-toolbar-disconnect'
            old_lease = leases[-1]
            opening, previous = hold_window_fill('Enter')
            page.locator('#disconnect').click()
            page.locator('body[data-state="disconnected"]').wait_for()
            observe_cancelled_fill(previous)
            page.locator('#reconnect').click()
            page.locator('body[data-state="connected"]').wait_for()
            assert leases[-1] != old_lease
            assert focus_window_action('Fill') != opening
            page.keyboard.up('Enter')
            assert window_menu()['visible'] and shell_state()['window_actions']['pending'] == 0
            assert shell_state()['window_actions']['last'] == previous and not window()['maximized']
            leave_window_menu()
            record('browser toolbar disconnect cancels the held Window menu Enter and reconnect keeps the original app')

            result['stage'] = 'window-menu-websocket-close'
            closed_lease = leases[-1]
            opening, previous = hold_window_fill('NumpadEnter')
            page.evaluate("window.__lumaTestSockets.at(-1).close(1000, 'fixture close text')")
            page.locator('body[data-state="disconnected"]').wait_for()

            def retired_transport():
                session_status = json.loads(http('/session', cookie=cookie)[2])
                last = session_status['transport']['last']
                if not session_status['busy'] and last and last.get('peer_close', {}).get('code') == 1000:
                    return last

            terminal = wait(retired_transport, 'browser WebSocket close recorded and lease retired')
            assert terminal['reason'] == 'peer_closed' and terminal['retire_acknowledged']
            assert terminal['peer_close'] == {'frame_received': True, 'code': 1000}
            journal = [json.loads(line) for line in (run/'remote-input.jsonl').read_text().splitlines()]
            stop = next(row for row in journal if row['event'] == 'pump_stopped'
                        and row['browser_lease'] == closed_lease)
            assert stop['peer_close'] == terminal['peer_close']
            assert 'fixture close text' not in json.dumps([terminal, stop])
            observe_cancelled_fill(previous)
            page.locator('#reconnect').click()
            page.locator('body[data-state="connected"]').wait_for()
            assert leases[-1] != closed_lease
            assert focus_window_action('Fill') != opening
            page.keyboard.up('NumpadEnter')
            assert window_menu()['visible'] and shell_state()['window_actions']['last'] == previous
            assert not window()['maximized'] and shell_state()['window_actions']['pending'] == 0
            page.keyboard.press('NumpadEnter')
            wait(lambda: window()['maximized'] and not window()['layout_pending'] and not window_menu()['visible'],
                 'a fresh numeric Enter fills the same window after transport close')
            leave_window_menu()
            focus_window_action('Restore from Fill')
            page.keyboard.press('Enter')
            wait(lambda: not window()['maximized'] and not window()['layout_pending'] and not window_menu()['visible'],
                 'the original window restores its floating layout after reconnect')
            leave_window_menu()
            assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
            record('actual browser socket close retires the held numeric Enter and a new confirmation fills the same window',
                   peer_close=terminal['peer_close'])

            old_lease = leases[-1]
            cache_reasons = set()

            def cache_miss(event):
                cache_reasons.update(row['reason'] for row in event.get('notRestoredExplanations', []))

            tab = context.new_cdp_session(page)
            try:
                tab.send('Page.enable')
                tab.on('Page.backForwardCacheNotUsed', cache_miss)
                page.goto('about:blank')
                wait(lambda: not json.loads(http('/session', cookie=cookie)[2])['busy'],
                     'navigation retires old lease')
                page.go_back(wait_until='commit')
                page.wait_for_function("""() => window.__lumaPageShows.length > 0
                    && ['connected', 'disconnected'].includes(document.body.dataset.state)""")
                restored = page.evaluate('window.__lumaPageShows.includes(true)')
            finally:
                tab.detach()
            if restored:
                assert page.evaluate('document.body.dataset.state') == 'disconnected'
                assert page.locator('#reconnect').is_enabled()
                page.locator('#reconnect').click()
            page.locator('body[data-state="connected"]').wait_for()
            focus_browser('Luma Desktop')
            assert leases[-1] != old_lease
            assert http('/disconnect', cookie=cookie, origin=True, data={'lease': old_lease})[0] == 409
            assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
            record('real navigation retires the old lease and browser back reconnects to the same application',
                   bfcache_restored=restored, bfcache_miss_reasons=sorted(cache_reasons))

            editor()
            input_diagnostics['frames'].clear()
            input_diagnostics['active'] = True
            page.evaluate('window.__lumaTestSockets.at(-1).send(new Uint8Array(65537))')
            page.locator('body[data-state="lost"]').wait_for()
            input_diagnostics['active'] = False
            assert page.evaluate('document.body.dataset.healthReason') == 'send_limit'
            assert all(len(frame['hex']) < 65537 * 2 for frame in input_diagnostics['frames'])
            wait(lambda: not json.loads(http('/session', cookie=cookie)[2])['busy'], 'oversized send retires lease')
            assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
            assert page.evaluate('document.activeElement?.id') == 'reconnect'
            page.keyboard.press('Enter')
            page.locator('body[data-state="connected"]').wait_for()
            record('browser rejects an oversized send and reconnects to the same application by keyboard')

            for directions, http_blackhole in ((('up', 'down'), False), (('up',), False),
                                                (('down',), False), (('up', 'down'), True)):
                result['stage'] = 'blackhole-' + ('http-' if http_blackhole else '') + '-'.join(directions)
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
                old_lease = leases[-1]
                started = time.monotonic()
                started_unix = time.time()
                connection['blocked'] = set(directions)
                fault_proxy.block_http = http_blackhole
                retirement, stop_retirement, retirement_thread = watch_lease_retirement(started, cookie)
                observation = {'stage': result['stage'], 'fault_started_unix_s': started_unix,
                               'retirement': retirement}
                result.setdefault('fault_observations', []).append(observation)
                # Only queue old text when upstream is blocked. Downstream
                # loss alone does not prevent input reaching the application
                # during the as-yet-undetected failure window.
                if 'up' in directions:
                    page.keyboard.up('Control')
                    page.mouse.up()
                    page.keyboard.type('STALE', delay=15)
                    wait(lambda: connection['queued_up'] > 100, 'retained pre-deadline input')
                if not http_blackhole:
                    assert page.evaluate("fetch('/session').then(response => response.status)") == 200
                page.locator('body[data-state="lost"]').wait_for(timeout=4500)
                browser_elapsed = time.monotonic() - started
                reason = page.evaluate('document.body.dataset.healthReason')
                observation.update(browser_loss_s=browser_elapsed, browser_reason=reason)
                assert reason in ('probe_timeout', 'graphics_timeout'), reason
                # Keep the original 4.5 s budget. UI/Playwright assertion time
                # after loss must not be charged to server lease retirement.
                retirement_thread.join(max(0, started + 5 - time.monotonic()))
                stop_retirement.set()
                assert 'disconnect_s' in retirement, retirement
                elapsed = retirement['disconnect_s']
                assert elapsed < 4.5, elapsed
                assert page.locator('#reconnect').is_enabled()
                assert page.locator('#disconnect').is_disabled() and page.locator('#ime').is_disabled()
                assert page.locator('#desktop').evaluate('(node) => node.inert')
                assert held_input() == {'keys': [], 'buttons': 0}
                stats = json.loads(http('/session', cookie=cookie)[2])['transport']['last']
                network_timeouts = ('pong_timeout', 'output_timeout')
                assert stats['reason'] in (*network_timeouts, 'peer_closed', 'socket_error', 'client_disconnect'), stats
                if stats['reason'] == 'output_timeout':
                    assert stats['peak_unconfirmed_bytes'] > 0 and stats['browser_receipt_count'] > 0, stats
                assert stats['retire_acknowledged'] is True, stats
                assert stats['pong_count'] >= 2 and stats['max_pong_rtt_ms'] >= 70, stats
                assert stats['browser_probe_count'] >= 2, stats
                if http_blackhole:
                    wait(lambda: any(item.get('http_blocked') for item in fault_proxy.connections),
                         'browser control cancellation also blackholed', 2)
                    assert stats['reason'] in network_timeouts, stats
                assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
                input_diagnostics['frames'].clear()
                input_diagnostics['active'] = True
                page.keyboard.up('Control')
                page.mouse.up()
                page.locator('#desktop').click(force=True)
                page.keyboard.type('AFTER_LOSS', delay=15)
                page.wait_for_timeout(200)
                input_diagnostics['active'] = False
                assert not input_diagnostics['frames'], input_diagnostics['frames']
                fault_proxy.block_http = False
                fault_name = ('http-' if http_blackhole else '') + '-'.join(directions)
                page.screenshot(path=str(run / ('lost-' + fault_name + '.png')))
                result['stage'] += '-reconnect'
                page.locator('#reconnect').click()
                page.locator('body[data-state="connected"]').wait_for()
                focus_browser('Luma Desktop')
                assert leases[-1] != old_lease
                assert http('/release', cookie=cookie, origin=True, data={'lease': old_lease})[0] == 409
                assert http('/disconnect', cookie=cookie, origin=True, data={'lease': old_lease})[0] == 409
                editor()
                page.keyboard.press('Control+End')
                page.keyboard.type('-fresh', delay=30)
                expected += '-fresh'
                wait(lambda: client_state()['text'] == expected, 'new lease input')
                page.keyboard.down('Control')
                wait(lambda: held_input()['keys'], 'new lease held modifier')
                connection['blocked'] = set()
                wait(lambda: connection['closed'], 'retire old TCP relay')
                if 'up' in directions:
                    assert connection['late_write_attempted'] > 100
                page.wait_for_timeout(250)
                assert held_input()['keys'], 'old connection released new lease modifier'
                page.keyboard.up('Control')
                wait(lambda: held_input() == {'keys': [], 'buttons': 0}, 'new modifier release')
                assert client_state()['text'] == expected and 'STALE' not in expected
                record('blackhole ' + fault_name + ': visible loss, blocked browser input, same-page reconnect and retired input rejected',
                       browser_loss_s=round(browser_elapsed, 4), browser_reason=reason,
                       disconnect_s=round(elapsed, 4), transport=stats, post_loss_binary_messages=0,
                       http_control_blackholed=http_blackhole,
                       delayed_old_bytes_attempted=connection['late_write_attempted'], injected_one_way_delay_ms=40)

            exporter = manifest()['remote_exporter']['pid']
            assert exporter == exporter_pid
            result['stage'] = 'frozen-exporter'
            editor()
            page.keyboard.press('Control+End')
            page.locator('header strong').click()
            page.wait_for_timeout(1000)
            before = dict(health_frames)
            suspended_exporter = exporter
            started = time.monotonic()
            os.kill(exporter, signal.SIGSTOP)
            wait(lambda: Path(f'/proc/{exporter}/stat').read_text().split(') ', 1)[1].startswith('T'),
                 'private exporter stopped')
            assert page.evaluate("fetch('/session').then(response => response.status)") == 200
            page.locator('body[data-state="lost"]').wait_for(timeout=5000)
            elapsed = time.monotonic() - started
            assert page.evaluate('document.body.dataset.healthReason') == 'graphics_timeout'
            echoes = health_frames['received'] - before['received']
            assert echoes >= 2, (echoes, health_frames, before)
            assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
            page.screenshot(path=str(run / 'lost-exporter.png'))
            wait(lambda: not json.loads(http('/session', cookie=cookie)[2])['busy'], 'frozen exporter lease retired')
            draining = json.loads(http('/session', cookie=cookie)[2])
            if stock_capture:
                # The capture process owns no input, so the core can finish
                # fencing the old lease even while capture stays frozen.
                assert draining['input_ready'] and draining['input_state'] == 'fenced', draining
                old_input = draining['remote_input']
                assert old_input['phase'] == 'fenced'
                assert old_input['terminal_count'] == old_input['expected_terminal']
                assert held_input() == {'keys': [], 'buttons': 0}
                stopped = http('/release', cookie=cookie, origin=True, data={'lease': old_input['browser_lease']})
                assert stopped[0] == 202, stopped[0]
                repeated_fence = json.loads(stopped[2])['remote_input']
                assert repeated_fence['terminal_count'] == old_input['terminal_count']
                stale_input = http('/text-input', cookie=cookie, origin=True,
                                   data={'lease': old_input['browser_lease'], 'operation': 'prepare'})
                assert stale_input[0] == 409, stale_input[0]
                wait_elapsed = 0
            else:
                assert draining['input_state'] == 'draining' and draining['input_ready'] is False, draining
                old_generation = draining['remote_input']['lease_generation']
                reconnect_started = time.monotonic()
                page.locator('#reconnect').click()
                page.locator('body[data-state="draining"]').wait_for(timeout=3000)
                wait(lambda: page.locator('#reconnect').is_enabled(), 'draining wait offers reconnect', 7.5)
                wait_elapsed = time.monotonic() - reconnect_started
                assert page.evaluate('document.body.dataset.state') == 'draining'
                still_draining = json.loads(http('/session', cookie=cookie)[2])
                assert not still_draining['busy'] and not still_draining['input_ready'], still_draining
                assert still_draining['remote_input']['phase'] == 'draining', still_draining
                assert still_draining['remote_input']['lease_generation'] == old_generation, still_draining
                assert still_draining['remote_input']['terminal_count'] < still_draining['remote_input']['expected_terminal']
                assert websocket_status(cookie=cookie, origin=base) == 409
                result['stage'] = 'pagehide-on-final-reconnect-wait'
                before_pagehide = list(leases)
                hidden = hide_during_final_reconnect_wait(page)
                result['reconnect_pagehide'] = hidden
                disconnected = dict(state='disconnected', retry=True)
                assert hidden == dict(count=50, afterHide=disconnected, afterDelay=disconnected), hidden
                assert leases == before_pagehide
                record('pagehide cancels the final reconnect wait without replacing the disconnected state',
                       observation=hidden)
            os.kill(exporter, signal.SIGCONT)
            suspended_exporter = None
            ready_input = wait(lambda: (value if (value := json.loads(http('/session', cookie=cookie)[2]))['input_ready']
                                       and not value['busy'] else None), 'resumed exporter terminal acknowledged')
            assert ready_input['remote_input']['phase'] == 'fenced'
            assert ready_input['remote_input']['terminal_count'] == draining['remote_input']['expected_terminal']
            page.locator('#reconnect').click()
            page.locator('body[data-state="connected"]').wait_for()
            editor()
            page.keyboard.press('Control+End')
            page.keyboard.type('-exporter', delay=30)
            expected += '-exporter'
            wait(lambda: client_state()['text'] == expected, 'input after exporter resume and explicit reconnect')
            record('frozen exporter detected despite healthy HTTP and WebSocket echo; same app resumes after explicit reconnect',
                   browser_loss_s=round(elapsed, 4), websocket_echoes_while_exporter_stopped=echoes,
                   blocked_reconnect_wait_s=round(wait_elapsed, 4),
                   retired_while_capture_stopped=stock_capture,
                   no_new_lease_before_terminal=True,
                   already_delivered_downstream_input='not_covered')

        # Abruptly kill only this new browser, with a key and mouse button held.
        result['stage'] = 'browser-crash'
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
        if args.follow_window:
            assert page.locator('#resize').is_checked() and page.locator('#fit').is_checked()
            record('a fresh browser page applies the session display defaults again', view=follow_layout())
        editor()
        page.keyboard.press('Control+End')
        page.keyboard.type('-recovered', delay=30)
        expected += '-recovered'
        wait(lambda: client_state()['text'] == expected, 'fresh browser input')
        record('abrupt browser death releases keys/buttons; fresh browser resumes same app')

        focus_browser('Luma Desktop')
        assert page.evaluate('document.hasFocus() && document.activeElement?.tagName === "CANVAS"')
        old_gateway = manifest()['remote']['pid']
        result['stage'] = 'gateway-crash'
        os.kill(old_gateway, signal.SIGKILL)
        page.locator('body[data-state="lost"], body[data-state="disconnected"]').wait_for(timeout=5000)
        loss = page.evaluate("""() => ({
          state: document.body.dataset.state, reason: document.body.dataset.healthReason ?? null,
          details: JSON.parse(document.body.dataset.healthDetails || 'null'),
          inert: document.querySelector('#desktop').inert,
          reconnect: !document.querySelector('#reconnect').disabled,
          focus: document.activeElement?.id
        })""")
        result['gateway_browser_loss'] = loss
        assert loss == dict(state='lost', reason='transport_closed', details={'closeCode':1006, 'cleanClose':False},
                            inert=True, reconnect=True, focus='reconnect'), loss
        fresh = wait(lambda: (m if (m := manifest())['remote']['pid'] != old_gateway else None), 'gateway supervised restart')
        assert fresh['remote_exporter'] == exporter_identity
        assert (window()['id'], window()['pid']) == identity and client_state()['text'] == expected
        link = (run / 'remote-url').read_text().strip()
        assert link.split('#token=', 1)[1] != token
        if fault_proxy:
            fault_proxy.target_port = fresh['remote']['port']
            link = fault_proxy.url(link)
        page.goto(link)
        page.locator('body[data-state="connected"]').wait_for()
        if args.follow_window:
            assert page.locator('#resize').is_checked() and page.locator('#fit').is_checked()
            record('gateway recovery keeps the session display defaults', view=follow_layout())
        editor()
        page.keyboard.press('Control+End')
        page.keyboard.type('-transport', delay=30)
        expected += '-transport'
        wait(lambda: client_state()['text'] == expected, 'input after transport restart')
        assert not errors, errors
        record('gateway crash reports transport loss and reconnects the original application', browser_loss=loss)
        browser.close()
        browser = None
    result['passed'] = True
    result.pop('stage', None)
except VerificationInterrupted:
    pass
except Exception as error:
    # Playwright errors may include the authentication fragment; redact it.
    message = str(error)
    error_traceback = traceback.format_exc()
    for credential in (locals().get('token'), locals().get('link', '').partition('#token=')[2]):
        if credential:
            message = message.replace(credential, '<redacted>')
            error_traceback = error_traceback.replace(credential, '<redacted>')
    result.update(passed=False, error=message, error_traceback=error_traceback)
    if 'page' in locals():
        try:
            result['browser_failure'] = page.evaluate("""() => ({
              state: document.body.dataset.state, reason: document.body.dataset.healthReason,
              health_details: JSON.parse(document.body.dataset.healthDetails || 'null'),
              status: document.querySelector('#status')?.textContent,
              focused: document.hasFocus(), hidden: document.hidden,
              sockets: (window.__lumaTestSockets || []).map(socket => ({
                state: socket.readyState, buffered: socket.bufferedAmount
              }))
            })""")
            page.screenshot(path=str(run / 'failure.png'))
        except Exception:
            pass
    if fault_proxy:
        result['fault_connections'] = [{**item, 'blocked': sorted(item['blocked'])}
                                       for item in fault_proxy.connections]
    if (run / 'remote-transport.json').exists():
        result['last_transport'] = json.loads((run / 'remote-transport.json').read_text())
    if session:
        result['remote_process_states'] = []
        for pid in manifest()['remote_pids']:
            try:
                result['remote_process_states'].append({'pid': pid,
                    'state': Path(f'/proc/{pid}/stat').read_text().split(') ', 1)[1].split()[0],
                    'wchan': Path(f'/proc/{pid}/wchan').read_text()})
            except OSError:
                pass
    raise SystemExit(message) from None
finally:
    cleaning_up = True
    for stopped, thread in lease_watchers:
        stopped.set()
        thread.join(timeout=3.5)
    if suspended_exporter:
        try:
            os.kill(suspended_exporter, signal.SIGCONT)
        except ProcessLookupError:
            pass
    if fault_proxy:
        try:
            fault_proxy.close()
        except Exception as error:
            result.update(passed=False, proxy_cleanup_error=str(error))
    for child in browser_processes:
        retire_process_group(child)
    try:
        browser_profiles.close()
    except OSError as error:
        result.update(passed=False, browser_profile_cleanup_error=str(error))
    result['browser_profiles_removed'] = 'browser_profile_cleanup_error' not in result
    if browser_display_process:
        retire_process_group(browser_display_process)
    if browser_display_lease:
        browser_display_lease.close()
    if session:
        current = manifest()
    if process is not None:
        if process.poll() is None:
            if session:
                process.terminate()
            else:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        try:
            process.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
    if session:
        with socket.socket() as probe:
            probe.settimeout(1)
            remote_metadata = current.get('remote') or session.get('remote')
            port_closed = remote_metadata is None or probe.connect_ex(('127.0.0.1', remote_metadata['port'])) != 0
        owned_pids = [current[key] for key in ('session_pid', 'compositor_pid', 'shell_pid', 'demo_pid', 'ime_pid')]
        owned_pids += current['remote_pids']
        details = {'runtime_removed': not Path(session['runtime']).exists(),
                   'credential_removed': not (run / 'remote-url').exists(), 'port_closed': port_closed,
                   'browser_profiles_removed': result['browser_profiles_removed'],
                   'owned_processes_gone': all(not Path(f'/proc/{pid}').exists() for pid in owned_pids)}
        result['cleanup_details'] = details
        result['session_exit_code'] = process.returncode
        cleaned = all(details.values())
        result['cleanup'] = cleaned
        if not cleaned:
            result['passed'] = False
    elif interrupted is not None:
        details = {'launcher_exited': process is None or process.poll() is not None,
                   'credential_removed': not (run / 'remote-url').exists(),
                   'browser_profiles_removed': result['browser_profiles_removed']}
        result.update(cleanup_details=details, cleanup=all(details.values()))
    if interrupted is not None:
        result.update(passed=False, status='interrupted', interrupted=signal.Signals(interrupted).name)
        run.mkdir(parents=True, exist_ok=True)
    if run.exists():
        result['source_changes'] = [name for name, digest in result['sources'].items()
                                    if hashlib.sha256(source_files[name].read_bytes()).hexdigest() != digest]
        result['sources_unchanged'] = not result['source_changes']
        result['reference_processes_unchanged'] = all(
            (_transport.identity(int(pid)) or {}).get('start_ticks') == original['start_ticks']
            for pid, original in result['reference_processes'].items())
        result['remote_directory_files_end'] = sorted(path.name for path in (product_root/'remote').iterdir() if path.is_file())
        result['remote_directory_unchanged'] = result['remote_directory_files'] == result['remote_directory_files_end']
        if session:
            with (product_root/'target'/profile/'luma-compositor').open('rb') as artifact:
                digest = hashlib.file_digest(artifact, 'sha256').hexdigest()
            result['core_artifact_unchanged'] = digest == result.get('running_binary_sha256')
        if 'exporter_identity' in locals():
            paths = {exporter_identity['binary']: exporter_identity['binary_sha256'],
                     exporter_identity['build_manifest']: exporter_identity['build_manifest_sha256'],
                     **exporter_identity['loaded_libraries']}
            result['exporter_artifacts_unchanged'] = all(Path(path).is_file() and
                hashlib.sha256(Path(path).read_bytes()).hexdigest() == expected for path, expected in paths.items())
        result['passed'] = bool(result.get('passed') and result['sources_unchanged'] and
            result['remote_directory_unchanged'] and
            result['reference_processes_unchanged'] and result.get('core_artifact_unchanged') and
            result.get('exporter_artifacts_unchanged') and process.returncode == 0)
        if bundle:
            try:
                sealed = releases.validate(bundle_name)[1] == bundle
            except (ValueError, OSError) as error:
                result['installed_bundle']['seal_error'] = str(error)
                sealed = False
            result['installed_bundle']['sealed_after_run'] = sealed
            result['passed'] = result['passed'] and sealed
        (run / 'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n')
    print(run)

if interrupted is not None:
    raise SystemExit(128 + interrupted)
if not result.get('passed'):
    raise SystemExit(1)
