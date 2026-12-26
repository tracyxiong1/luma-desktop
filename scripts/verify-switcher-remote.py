#!/usr/bin/env python3
"""Verify RFB switcher cancellation and keyboard layout reconnection.

This does not certify cancellation after a broken stream or exporter backlog.
"""
import argparse
from contextlib import closing
import ctypes
import hashlib
import json
import os
from pathlib import Path
import runpy
import secrets
import signal
import socket
import struct
import subprocess
import sys
import time
import traceback
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

from control_client import ControlClient
from display_lease import DisplayLease, wait_xserver
from keyboard_profile import catalog
from releasectl import Releases
from validation import wait
from validation_launch import launch_fifo_fixture
from validation_remote import _transport
from validation_switcher import cross_workspace_focus

ROOT = Path(__file__).resolve().parents[1]


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def process_start(pid):
    try:
        return Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()[19]
    except FileNotFoundError:
        return None


def path_identity(path):
    try:
        value = path.stat()
        return [value.st_dev, value.st_ino, value.st_uid]
    except FileNotFoundError:
        return None


def remote_directory(root):
    return {path.name: digest(path) for path in sorted((root / 'remote').iterdir()) if path.is_file()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--layout-reconnect', action='store_true',
                       help='also change layouts in Chromium and type after reconnecting')
    modes.add_argument('--firefox-layout-reconnect', action='store_true',
                       help='verify layout changes and reconnection in headed Firefox')
    args = parser.parse_args()
    product = ROOT
    profile = args.profile
    launcher = [str(ROOT / 'scripts/run-session.sh'), '--profile', profile]
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, manifest = releases.validate(name)
        profile = manifest['profile']
        launcher = [sys.executable, '-B', str(ROOT / 'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
    compositor = product / 'target' / profile / 'luma-compositor'
    run = ROOT / '.local/verification' / f'switcher-remote-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    build = ROOT / '.local' / ('build-' + run.name)
    sources = [Path(__file__), ROOT / 'scripts/run-session.py', ROOT / 'scripts/control_client.py',
               ROOT / 'Cargo.toml', ROOT / 'Cargo.lock', ROOT / 'scripts/run-session.sh',
               ROOT / 'scripts/env.sh', ROOT / 'scripts/remote_exporter.py', ROOT / 'scripts/qt_runtime.py',
               ROOT / 'scripts/application_model.py', ROOT / 'scripts/application_service.py',
               ROOT / 'scripts/application_process.py', ROOT / 'scripts/desktop_catalog.py',
               ROOT / 'scripts/display_lease.py', ROOT / 'scripts/validation.py',
               ROOT / 'scripts/validation_remote.py', ROOT / 'scripts/verify-remote-input-integration.py',
               ROOT / 'scripts/validation_launch.py', ROOT / 'scripts/validation_shell_supervision.py',
               ROOT / 'tests/clients/stdin_fixture.py',
               ROOT / 'scripts/validation_switcher.py', ROOT / 'scripts/verify-window-overview.py',
               ROOT / 'scripts/verify-session-profile.py',
               ROOT / 'scripts/verify-switcher-input.py', ROOT / 'scripts/x11_test_client.py',
               ROOT / 'scripts/keyboard_profile.py', ROOT / 'scripts/verify-remote-input.py',
               ROOT / 'settings/Keyboard.qml', ROOT / 'settings/keyboard_settings.py',
               ROOT / 'scripts/capture.py', ROOT / 'tests/clients/modal_protocol.c',
               ROOT / 'scripts/bootstrap-remote-exporter.sh',
               ROOT / 'shell/main.py', ROOT / 'shell/Shell.qml', ROOT / 'shell/Probe.qml',
               ROOT / 'tests/clients/gtk_probe.py', ROOT / 'dependencies/smithay/source.json',
               *sorted((ROOT / 'remote').glob('*.py')), *sorted((ROOT / 'remote').glob('*.js')),
               *sorted((ROOT / 'remote').glob('*.html')), *sorted((ROOT / 'remote').glob('*.css')),
               *sorted((ROOT / 'dependencies/remote-exporter').rglob('*.json')),
               *sorted((ROOT / 'dependencies/remote-exporter').rglob('*.py')),
               *sorted((ROOT / 'dependencies/remote-exporter').rglob('*.patch')),
               *sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs')),
               *sorted((ROOT / 'dependencies/smithay').glob('*.patch'))]
    scope = 'browser keyboard input across supervised RFB layout changes'
    if not args.firefox_layout_reconnect:
        scope = 'healthy, continuously connected RFB cancellation before synthetic keyup'
        if args.layout_reconnect:
            scope += '. Browser keyboard input across supervised layout changes'
    result = dict(scope=scope,
                  command=['.local/venv/bin/python', 'scripts/verify-switcher-remote.py', *sys.argv[1:]],
                  gpu_validation=False, checks=[],
                  unverified=['broken stream cancellation', 'old input already in exporter/kernel queues',
                              'cross-stream drain', 'browser reserved shortcuts'],
                  source_sha256={str(p.relative_to(ROOT)): digest(p)
                                 for p in sources},
                  reference_processes=_transport.reference_processes(),
                  remote_directory_before=remote_directory(product),
                  git_head=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip())
    if args.installed_bundle:
        result['installed_bundle'] = dict(name=name, commit=manifest['commit'], profile=profile,
                                          payload_sha256=manifest['payload']['sha256'])
    if args.firefox_layout_reconnect:
        result['unverified'].append('Firefox cancellation after native external window blur')
    elif not args.layout_reconnect:
        result['unverified'].append('non-US layouts')
    process = session = browser = browser_lease = control = fixture = None
    exporter_identity = None
    display_paths = {}
    forced_kills = []
    owned = []
    frames, requests, leases, errors = [], [], [], []

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    def child(argv, name, env, pass_fds=(), stdin=None):
        with (run / (name + '.log')).open('wb') as log:
            item = subprocess.Popen(argv, env=env, stdout=log, stderr=log,
                                    start_new_session=True, pass_fds=pass_fds, stdin=stdin)
        owned.append(item)
        return item

    def x_state():
        x11 = ctypes.CDLL('libX11.so.6')
        pointer = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = pointer
        x11.XKeysymToKeycode.argtypes = [pointer, ctypes.c_ulong]
        x11.XKeysymToKeycode.restype = ctypes.c_ubyte
        x11.XQueryKeymap.argtypes = [pointer, ctypes.c_void_p]
        x11.XCloseDisplay.argtypes = [pointer]
        display = x11.XOpenDisplay(session['display'].encode())
        assert display
        try:
            keys = (ctypes.c_ubyte * 32)()
            x11.XQueryKeymap(display, keys)
            return dict(f24=x11.XKeysymToKeycode(display, 0xffd5),
                        keys=[key for key in range(8, 256) if keys[key // 8] & (1 << (key % 8))])
        finally:
            x11.XCloseDisplay(display)

    try:
        if not args.firefox_layout_reconnect:
            build_fixture = runpy.run_path(str(ROOT / 'scripts/verify-switcher-input.py'))['build_fixture']
            fixture_binary, protocol_sources = build_fixture(build)
            result.update(fixture_binary_sha256=digest(fixture_binary), protocol_sha256=protocol_sources)
        process = subprocess.Popen([*launcher, '--with-demo', '--with-gtk', '--with-ime',
                                    '--with-remote', '--output-dir', str(run)], cwd=ROOT,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run / 'session.json').exists()
        wait(ready, 'private session manifest', 40)
        session = json.loads((run / 'session.json').read_text())
        (run / 'verification-script.py').write_bytes(Path(__file__).read_bytes())
        assert session['display'] != ':1'
        core_number = session['display'].split(':', 1)[1].split('.', 1)[0]
        for path in (Path('/tmp/.X11-unix', 'X' + core_number), Path('/tmp', '.X' + core_number + '-lock')):
            if (identity := path_identity(path)) is not None:
                display_paths[path] = identity
        result['session'] = {key: session[key] for key in ('display', 'compositor_pid', 'demo_pid', 'gtk_pid')}
        result['binary'] = session['compositor_build']
        running_exe = Path(f"/proc/{session['compositor_pid']}/exe")
        assert running_exe.resolve(strict=True) == compositor.resolve(strict=True)
        with running_exe.open('rb') as exe:
            result['running_binary_sha256'] = hashlib.file_digest(exe, 'sha256').hexdigest()
        assert result['running_binary_sha256'] == result['binary']['sha256']
        exporter_identity = session['remote_exporter']
        exporter_pid = exporter_identity['pid']
        assert exporter_pid in session['remote_pids']
        assert exporter_identity['source_epoch'] == session['remote_input_source']
        assert process_start(exporter_pid) == exporter_identity['start_ticks']
        exporter_sha = digest(Path(f'/proc/{exporter_pid}/exe'))
        assert exporter_sha == exporter_identity['binary_sha256']
        loaded_vnc = {str(Path(line.split()[-1]).resolve())
                      for line in Path(f'/proc/{exporter_pid}/maps').read_text().splitlines()
                      if '/' in line and 'libvnc' in line}
        assert loaded_vnc == set(exporter_identity['loaded_libraries'])
        assert all(digest(path) == expected for path, expected in exporter_identity['loaded_libraries'].items())
        result['exporter'] = dict(source_identity=exporter_identity, running_binary_sha256=exporter_sha,
                                 loaded_libraries=sorted(loaded_vnc))
        os.environ['XAUTHORITY'] = session['xauthority']
        assert x_state()['f24'] == 202
        core_env = Path(f"/proc/{session['compositor_pid']}/environ").read_bytes().split(b'\0')
        assert b'LUMA_REMOTE_CANCEL_KEY=202' in core_env
        record('private F24 resolves to keycode 202 and the running core opts into that marker')

        browser_lease = DisplayLease(300, 400)
        browser_env = dict(os.environ, DISPLAY=f':{browser_lease.number}', XAUTHORITY=str(run / 'browser-Xauthority'))
        subprocess.run(['xauth', '-f', browser_env['XAUTHORITY'], 'add', browser_env['DISPLAY'],
                        '.', secrets.token_hex(16)], check=True, capture_output=True)
        xvfb = child(['Xvfb', browser_env['DISPLAY'], '-screen', '0', '1600x1200x24', '-nolisten',
                      'tcp', '-auth', browser_env['XAUTHORITY']], 'browser-xvfb', browser_env,
                     pass_fds=(browser_lease.fd,))
        wait_xserver(xvfb, browser_lease.number)
        for path in (Path('/tmp/.X11-unix', 'X' + str(browser_lease.number)),
                     Path('/tmp', '.X' + str(browser_lease.number) + '-lock')):
            if (identity := path_identity(path)) is not None:
                display_paths[path] = identity
        profile = run / 'browser-profile'
        if not args.firefox_layout_reconnect:
            chromium = child(['/usr/bin/chromium', '--ozone-platform=x11', '--disable-gpu', '--no-first-run',
                              '--no-default-browser-check', '--disable-background-networking', '--disable-component-update',
                              '--password-store=basic', '--user-data-dir=' + str(profile), '--remote-debugging-port=0',
                              '--window-size=1440,1040', 'about:blank'], 'browser', browser_env)
            child(['/usr/bin/xmessage', '-title', 'Luma Switcher Focus Target', 'Independent focus target'],
                  'focus-target', browser_env)

        def focus(title):
            def focused():
                observed = subprocess.run(['xdotool', 'search', '--onlyvisible', '--name', '^' + title,
                                           'windowfocus', '--sync', 'getwindowname'], env=browser_env,
                                          capture_output=True, text=True)
                if observed.returncode == 0:
                    result.setdefault('focus_window_titles', []).append(observed.stdout.strip())
                    return True
                return False
            wait(focused, 'real X focus ' + title)

        def endpoint():
            assert chromium.poll() is None
            try:
                lines = (profile / 'DevToolsActivePort').read_text().splitlines()
                return int(lines[0]) if len(lines) >= 2 and lines[0].isdigit() and lines[1].startswith('/devtools/browser/') else None
            except (OSError, ValueError):
                return None

        with sync_playwright() as playwright:
            viewport = {'width': 1440, 'height': 1040}
            if args.firefox_layout_reconnect:
                browser = playwright.firefox.launch(headless=False, env=browser_env | dict(
                    MOZ_ENABLE_WAYLAND='0', GDK_BACKEND='x11'))
                context = browser.new_context(viewport=viewport)
                page = context.new_page()
            else:
                browser = playwright.chromium.connect_over_cdp(
                    f'http://127.0.0.1:{wait(endpoint, "complete browser endpoint")}', no_defaults=True)
                context = browser.contexts[0]
                page = context.pages[0] if context.pages else context.wait_for_event('page', timeout=15000)
                page.set_viewport_size(viewport)
            result['browser'] = browser.version
            result['browser_engine'] = browser.browser_type.name
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.on('request', lambda request: requests.append(dict(path=urlsplit(request.url).path, time=time.monotonic()))
                    if request.method == 'POST' else None)
            def connected(ws):
                url = urlsplit(ws.url)
                if url.path != '/websocket':
                    return
                leases.append(parse_qs(url.query)['lease'][0])
                ws.on('framesent', lambda frame: frames.append(dict(hex=frame.hex(), time=time.monotonic()))
                      if isinstance(frame, bytes) else None)
            page.on('websocket', connected)
            page.goto((run / 'remote-url').read_text().strip())
            page.locator('body[data-state="connected"]').wait_for()
            focus('Luma Desktop')
            page.evaluate('''() => {
              window.inputLifecycle = [];
              for (const type of ['blur','focus','visibilitychange','keydown','keyup']) {
                window.addEventListener(type, e => inputLifecycle.push({type, code:e.code, key:e.key,
                  hidden:document.hidden, focus:document.hasFocus(), time:performance.now()}), true);
              }
            }''')
            control = ControlClient(session['runtime'])
            state = lambda: control.state()['state']
            qt = lambda: json.loads((run / 'qt-ime.json').read_text())
            gtk = lambda: json.loads((run / 'gtk-state.json').read_text())
            def window(pid):
                return next((w for w in state()['windows'] if w['pid'] == pid and w['mapped']), None)
            def clean():
                def check():
                    metrics = control.request('metrics')
                    if metrics['ime_gate']['pending_keys'] or metrics['ime_gate']['suppressed_keys'] or metrics['keyboard_pressed_count'] or x_state()['keys']:
                        return None
                    system = metrics['system_keys']
                    if any(system[key] for key in ('physical_keys', 'consumed_keys', 'pending_prefix', 'gesture', 'passthrough')):
                        return None
                    assert system['remote_cancel_key'] == 202
                    return metrics
                return wait(check, 'no held, queued or suppressed keys')
            def point(x, y):
                canvas = page.locator('canvas')
                box = canvas.bounding_box()
                size = canvas.evaluate('(c) => [c.width,c.height]')
                return box['x'] + x * box['width'] / size[0], box['y'] + y * box['height'] / size[1]
            def editor():
                page.bring_to_front(); focus('Luma Desktop')
                page.keyboard.up('Meta')
                target = wait(lambda: window(session['demo_pid']), 'Qt window')
                if not target['active']:
                    def dock_button():
                        view = json.loads((run / 'shell-state.json').read_text()).get('switcher_ui', {})
                        return next((row['geometry'] for row in view.get('dock_buttons', [])
                                     if row['application'] == target['application']
                                     and row['geometry']['visible'] and row['geometry']['enabled']), None)

                    button = wait(dock_button, 'presented Notes Dock button')
                    desktop = state()
                    dock = next(window for window in desktop['windows'] if window.get('shell_panel') == 'dock')
                    scale = desktop['outputs'][0]['scale']
                    page.mouse.click(*point((dock['x'] + button['x'] + button['width']/2)*scale,
                                            (dock['y'] + button['y'] + button['height']/2)*scale))
                    wait(lambda: window(session['demo_pid'])['active'], 'Dock restores Notes focus')
                page.mouse.click(*point(target['x'] + 100, target['y'] + 180))
                wait(lambda: qt().get('focused') and window(session['demo_pid'])['active'], 'actual Qt editor focus')
            def without_preview():
                current = state()
                if not current['switcher']['active'] and not any(
                        w.get('shell_panel') == 'switcher_preview' for w in current['windows']):
                    return current

            def preview():
                start = len(frames)
                before = wait(without_preview, 'the previous switcher surface retires')
                page.keyboard.down('Meta')
                page.keyboard.press('Tab')
                preview_state = wait(lambda: (s if (s := state()['switcher'])['active'] else None), 'keyboard switcher preview')
                assert preview_state['keyboard'] and len(preview_state['entries']) >= 2
                selected = next(entry for entry in preview_state['entries'] if entry['id'] == preview_state['selected'])
                assert selected['window'] != window(session['demo_pid'])['id']
                assert window(session['demo_pid'])['active']
                return start, before, preview_state
            def key_sequence(start):
                events = []
                for frame in frames[start:]:
                    data = bytes.fromhex(frame['hex'])
                    # Pinned noVNC flushes each complete standard key message.
                    if len(data) == 8 and data[0] == 4:
                        events.append(dict(down=bool(data[1]), keysym=struct.unpack('>I', data[4:])[0], time=frame['time']))
                return events
            def cancellation(start, before, before_text, request_start, reason, *, foreground=None):
                observed_browser = wait(lambda: (s if not (s := page.evaluate('({focus:document.hasFocus(),hidden:document.hidden})'))['focus'] else None),
                                        reason + ' real browser focus loss')
                wait(lambda: not state()['switcher']['active'], reason + ' cancels preview')
                metrics = clean()
                # The Shell unmaps its transient surface after the Core cancels.
                # Check the applications immediately and the entire stack on retirement.
                def applications(view):
                    return [(w['id'], w['minimized'], w['active']) for w in view['windows']
                            if w['role'] == 'application']
                assert applications(state()) == applications(before)
                after = wait(without_preview, reason + ' retires the switcher surface')
                assert [w['id'] for w in after['windows'] if w['active']] == [w['id'] for w in before['windows'] if w['active']]
                # Preview/cancel must preserve window order and app activity.
                def order(view):
                    return [(w['id'], w['role'], w['minimized']) for w in view['windows']]
                assert order(after) == order(before), (reason, order(before), order(after))
                assert [(a['id'], a['active']) for a in after['applications']] == [(a['id'], a['active']) for a in before['applications']]
                assert qt()['text'] == before_text['text'] and qt()['preedit'] == before_text['preedit'] and qt()['focused']
                def observed_releases():
                    # Native control/X11 reads do not dispatch Playwright's
                    # pending CDP notifications. Pump it before reading frames.
                    page.evaluate('0')
                    events = key_sequence(start)
                    return events if any(e['keysym'] in (0xffeb, 0xffec) and not e['down'] for e in events) else None
                events = wait(observed_releases, reason + ' observed WebSocket releases')
                result['lifecycle'] = page.evaluate('inputLifecycle')
                marker_down = next(i for i, e in enumerate(events) if e['keysym'] == 0xffd5 and e['down'])
                marker_up = next(i for i, e in enumerate(events) if e['keysym'] == 0xffd5 and not e['down'])
                super_up = next(i for i, e in enumerate(events) if e['keysym'] in (0xffeb, 0xffec) and not e['down'])
                assert marker_down < super_up < marker_up, events
                assert all(r['path'] != '/release' for r in requests[request_start:])
                assert page.locator('body').get_attribute('data-state') == 'connected'
                assert observed_browser['hidden'] == (foreground is not None)
                if foreground is not None:
                    # A hidden tab cannot produce a compositor frame. Record
                    # the foreground tab without refocusing the remote viewer.
                    foreground.screenshot(path=str(run / (reason + '-foreground.png')))
                    assert page.evaluate('document.hidden')
                else:
                    page.screenshot(path=str(run / (reason + '.png')))
                record(reason + ': F24 encloses synthetic Super release; focus, text and preview state are preserved',
                       keys=events, metrics=metrics, browser=observed_browser,
                       before=before_text, after=qt())

            def workspace_click(window, box):
                scale = state()['outputs'][0]['scale']
                x = window['x'] - window['geometry_offset']['x'] + box['x'] + box['width']/2
                y = window['y'] - window['geometry_offset']['y'] + box['y'] + box['height']/2
                page.mouse.click(*point(x*scale, y*scale))

            def exercise_switcher():
                nonlocal fixture
                editor()
                page.keyboard.type('remote-switcher', delay=35)
                wait(lambda: qt()['text'] == 'remote-switcher', 'initial actual editor input')
                start, _, preview_state = preview()
                page.keyboard.up('Meta')
                wait(lambda: not state()['switcher']['active'] and window(session['gtk_pid'])['active'], 'normal Super release confirms GTK')
                page.keyboard.type('confirmed', delay=35)
                wait(lambda: gtk()['text'] == 'confirmed', 'confirmed application receives actual text')
                assert not any(e['keysym'] == 0xffd5 for e in key_sequence(start))
                record('normal physical Super keyup confirms the preview and routes text to GTK', keys=key_sequence(start), gtk=gtk(), metrics=clean())

                editor()
                before_text = qt(); request_start = len(requests)
                start, before, _ = preview()
                focus('Luma Switcher Focus Target')
                wait(lambda: page.evaluate('!document.hasFocus() && !document.hidden'), 'visible real browser blur')
                cancellation(start, before, before_text, request_start, 'external-window-blur')

                other = context.new_page()
                other.set_content('<title>Luma Switcher Hidden Target</title><p>Independent browser tab</p>')
                editor()
                before_text = qt(); request_start = len(requests)
                start, before, _ = preview()
                other.bring_to_front(); focus('Luma Switcher Hidden Target')
                wait(lambda: page.evaluate('document.hidden'), 'real hidden tab')
                cancellation(start, before, before_text, request_start, 'hidden-tab', foreground=other)

                editor()
                page.screenshot(path=str(run / 'hidden-tab-return.png'))
                page.locator('#ime').click()
                page.keyboard.type('nihao', delay=90)
                wait(lambda: qt()['preedit'].replace(' ', '') == 'nihao', 'native Chinese preedit')
                before_text = qt(); request_start = len(requests)
                start, before, _ = preview()
                focus('Luma Switcher Focus Target')
                cancellation(start, before, before_text, request_start, 'preedit-blur')
                page.bring_to_front(); focus('Luma Desktop'); page.keyboard.up('Meta')
                page.keyboard.press('Space')
                wait(lambda: qt()['text'] == 'remote-switcher你好' and not qt()['preedit'], 'preedit remains usable after cancellation')
                page.locator('#ime').click()
                record('cancelled preview leaves Chinese preedit usable for the original Qt editor', qt=qt())

                editor()
                start, _, _ = preview()
                page.keyboard.up('Meta')
                wait(lambda: window(session['gtk_pid'])['active'], 'normal confirmation still works after cancellation')
                page.keyboard.type('-again', delay=35)
                wait(lambda: gtk()['text'] == 'confirmed-again', 'normal new target text after repeated cancellations')
                record('normal keyup still confirms after blur/hidden cancellations', keys=key_sequence(start), gtk=gtk(), metrics=clean())

                # Current /release retires the whole producer lease. It must not
                # use an independent XTest writer to synthesize old key releases.
                editor()
                start, _, _ = preview()
                def held_super():
                    page.evaluate('0')
                    keys = key_sequence(start)
                    super_events = [k['down'] for k in keys if k['keysym'] in (0xffeb, 0xffec)]
                    system = control.request('metrics')['system_keys']
                    if super_events == [True] and system['gesture'] and system['physical_keys'] == 1:
                        return system
                system = wait(held_super, 'the remote seat holds Super alone during preview')
                held = x_state()['keys']
                active_lease = leases[-1]
                before_retire = control.request('metrics')['remote_input']
                assert before_retire['phase'] == 'active' and before_retire['browser_lease'] == active_lease
                if before_retire.get('delivery') == 'control':
                    assert not held, 'direct seat input leaked to the X11 host'
                else:
                    assert 133 in held
                before_retire_text = qt()['text']
                def post(path, connection_lease):
                    return page.evaluate('''async ({path,lease}) => {
                      const r = await fetch(path, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({lease})});
                      return {status:r.status,body:await r.json()};
                    }''', dict(path=path, lease=connection_lease))
                reply = post('/release', active_lease)
                assert reply['status'] == 202
                def retired():
                    remote = control.request('metrics')['remote_input']
                    return remote if remote['phase'] == 'fenced' else None
                after_retire = wait(retired, 'actual exporter terminal fences the released lease')
                assert after_retire['browser_lease'] == active_lease
                assert after_retire['lease_generation'] == before_retire['lease_generation']
                assert after_retire['terminal_count'] == before_retire['expected_terminal']
                assert not after_retire['marker_down'] and not after_retire['allows_input']
                assert not state()['switcher']['active'] and not any(w['active'] for w in state()['windows'])
                assert qt()['text'] == before_retire_text
                record('release retires the held-Super lease and real exporter terminal fences it before reconnect',
                       held_before_retire=held, system_before_retire=system, reply=reply, before=before_retire,
                       after=after_retire, metrics=clean())
                page.keyboard.up('Meta')

                page.locator('#reconnect').click()
                page.locator('body[data-state="connected"]').wait_for()
                assert leases[-1] != active_lease
                new_remote = control.request('metrics')['remote_input']
                assert new_remote['browser_lease'] == leases[-1] and new_remote['phase'] == 'active'
                assert new_remote['previous_terminal'] == after_retire['terminal_count']
                assert new_remote['lease_generation'] > after_retire['lease_generation']
                editor(); _, _, current_preview = preview()
                stale = [post(path, active_lease) for path in ('/release', '/disconnect')]
                assert all(reply['status'] == 409 for reply in stale)
                assert state()['switcher']['active'] and state()['switcher']['generation'] == current_preview['generation']
                page.keyboard.press('Escape'); page.keyboard.up('Meta')
                wait(lambda: not state()['switcher']['active'], 'current generation explicit Escape')
                record('stale lease release/disconnect requests cannot cancel a new preview',
                       responses=stale, remote_input=new_remote, metrics=clean())

                # The existing native protocol fixture creates two independent
                # roots under one app_id. Actual browser events choose the second;
                # its wl_keyboard listener records the resulting native focus.
                def launch_input(command, *args):
                    if command == 'mousemove':
                        page.mouse.move(*point(*args))
                    elif command == 'click':
                        assert args == (1,)
                        page.mouse.down()
                        page.mouse.up()
                    elif command == 'key':
                        key, = args
                        page.keyboard.press({'ctrl+a': 'Control+a', 'Return': 'Enter'}[key])
                    elif command == 'type':
                        flag, value = args
                        assert flag == '--clearmodifiers'
                        page.keyboard.type(value)
                    else:
                        raise AssertionError(f'Unexpected fixture input {command}')

                fixture = launch_fifo_fixture(control, session, run, launch_input,
                                              desktop_id='org.luma.SwitcherProbe.desktop', name='Switcher Probe',
                                              argv=[fixture_binary], app_ids=['org.luma.ModalProtocol'],
                                              environment={'LUMA_MODAL_PROTOCOL_LOG': run/'protocol.json'})
                result['fixture_launch'] = fixture.launch
                result['running_fixture_sha256'] = digest(Path(f'/proc/{fixture.pid}/exe'))
                assert result['running_fixture_sha256'] == result['fixture_binary_sha256']
                def native():
                    assert fixture.poll() is None, 'Native fixture has exited'
                    try:
                        return json.loads((run / 'protocol.json').read_text())
                    except FileNotFoundError:
                        return {}
                def root(index):
                    return next((w for w in state()['windows'] if w['pid'] == fixture.pid and
                                 w['title'] == f'Luma Protocol {index}' and w['mapped']), None)
                wait(lambda: root(0) and native().get('windows'), 'first native root')
                fixture.stdin.write(b'create 1 -1 0\n'); fixture.stdin.flush()
                wait(lambda: native().get('sequence') == 1 and root(1), 'second native root')
                fixture.wait_for_claims(control)
                wait(lambda: root(0)['application'] == root(1)['application'], 'session-owned two-root application')
                first, second = root(0), root(1)
                exposed_left = max(second['x'], first['x'] + first['width'])
                second_right = second['x'] + second['width']
                assert exposed_left < second_right, 'the second window has an exposed right edge'
                page.mouse.click(*point((exposed_left + second_right)/2, second['y'] + second['height']/2))
                wait(lambda: root(1)['active'] and native()['keyboard'] == 1, 'actual second native root focus')
                before_native = native()
                start = len(frames)
                page.keyboard.down('Meta'); page.keyboard.down('Backquote')
                grave_preview = wait(lambda: (s if (s := state()['switcher'])['active'] else None),
                                     'browser same-application preview')
                assert grave_preview['mode'] == 'windows'
                assert {entry['window'] for entry in grave_preview['entries']} == {root(0)['id'], root(1)['id']}
                chosen = next(entry for entry in grave_preview['entries'] if entry['id'] == grave_preview['selected'])
                assert chosen['window'] == root(0)['id']
                assert root(1)['active'] and native()['keyboard'] == 1
                page.keyboard.up('Meta')
                wait(lambda: not state()['switcher']['active'] and root(0)['active'] and native()['keyboard'] == 0,
                     'browser Meta release confirms the other native root')
                page.keyboard.up('Backquote')
                grave_metrics = clean()
                assert [w['keys'] for w in native()['windows']] == [w['keys'] for w in before_native['windows']]
                page.evaluate('0')
                events = key_sequence(start)
                assert any(event['keysym'] == 0x60 and event['down'] for event in events), events
                assert not any(event['keysym'] == 0xffd5 for event in events), events
                record('real browser Super+grave selects only same-app roots and late grave keyup stays consumed',
                       preview=grave_preview, before=before_native, after=native(), keys=events, metrics=grave_metrics)

                before_native = native()
                start = len(frames)
                page.keyboard.down('Shift'); page.keyboard.down('Meta'); page.keyboard.press('Tab')
                reverse_preview = wait(lambda: (s if (s := state()['switcher'])['active'] else None),
                                       'browser Shift-first application preview')
                entries = reverse_preview['entries']
                assert len(entries) >= 3 and reverse_preview['selected'] == entries[-1]['id'], reverse_preview
                assert entries[0]['application'] == root(0)['application'] and root(0)['active']
                page.keyboard.up('Shift')
                wait(lambda: native()['windows'][0]['key_releases'] == before_native['windows'][0]['key_releases'] + 1,
                     'the original native root receives the browser Shift release during preview')
                assert state()['switcher']['active'] and root(0)['active']
                page.keyboard.press('Escape'); page.keyboard.up('Meta')
                wait(lambda: not state()['switcher']['active'], 'cancel the browser reverse preview')
                assert root(0)['active'] and native()['keyboard'] == 0
                assert native()['windows'][0]['keys'] == before_native['windows'][0]['keys'] + 1
                record('real browser Shift before Super+Tab reverses MRU and pairs Shift at the original root',
                       preview=reverse_preview, keys=key_sequence(start), metrics=clean())

                before_native = native()
                start = len(frames)
                page.keyboard.down('Shift'); page.keyboard.down('Meta'); page.keyboard.press('Backquote')
                reverse_preview = wait(lambda: (s if (s := state()['switcher'])['active'] else None),
                                       'browser Shift-first same-application preview')
                assert reverse_preview['mode'] == 'windows' and reverse_preview['selected'] == root(1)['id']
                page.keyboard.up('Meta')
                wait(lambda: root(1)['active'] and native()['keyboard'] == 1 and not state()['switcher']['active'],
                     'browser confirms the other root while holding Shift')
                assert control.request('metrics')['keyboard_pressed_count'] == 1
                page.keyboard.up('Shift')
                wait(lambda: native()['windows'][1]['key_releases'] == before_native['windows'][1]['key_releases'] + 1,
                     'the new native root receives the still-held Shift release')
                assert native()['windows'][0]['keys'] == before_native['windows'][0]['keys'] + 1
                assert native()['windows'][1]['keys'] == before_native['windows'][1]['keys']
                record('real browser Shift before Super+grave changes roots without losing the held modifier',
                       preview=reverse_preview, keys=key_sequence(start), metrics=clean())

                first_id, second_id = root(0)['id'], root(1)['id']
                page.keyboard.down('Meta'); page.keyboard.press('Backquote')
                original = wait(lambda: model if (model := state()['switcher'])['active'] else None,
                                'browser preview before the real title update')
                assert original['selected'] == first_id and root(1)['active'], original
                title = 'Browser-draft-renamed'
                fixture.stdin.write(f'title 0 {title}\n'.encode()); fixture.stdin.flush()
                wait(lambda: any(w['id'] == first_id and w['title'] == title for w in state()['windows']),
                     'the real Wayland root publishes its new title')
                renamed = wait(lambda: model if (model := state()['switcher'])['active']
                               and any(entry['window'] == first_id and entry['name'] == title for entry in model['entries'])
                               else None, 'the browser-invoked switcher updates its selection label')
                assert renamed['selected'] == first_id and renamed['generation'] == original['generation']
                assert [entry['id'] for entry in renamed['entries']] == [entry['id'] for entry in original['entries']]
                assert any(w['id'] == second_id and w['active'] for w in state()['windows'])

                def presented_title():
                    layout = json.loads((run/'shell-state.json').read_text()).get('switcher_ui', {})
                    return (layout.get('generation'), layout.get('selected'), layout.get('name')) == (
                        original['generation'], first_id, title)

                wait(presented_title, 'the real Shell presents the updated label during the remote preview')
                page.keyboard.up('Meta')
                wait(lambda: not state()['switcher']['active'] and native()['keyboard'] == 0
                     and any(w['id'] == first_id and w['active'] for w in state()['windows']),
                     'the same renamed window receives the confirmed browser focus')
                record('browser window cycling keeps the same selected window when its title changes',
                       before=original, renamed=renamed, metrics=clean())

                def workspace_keys(command, chord):
                    names = dict(Super_L='Meta', Shift_L='Shift', Left='ArrowLeft', Right='ArrowRight', grave='Backquote')
                    key = '+'.join(names.get(part, part) for part in chord.split('+'))
                    {'key': page.keyboard.press, 'keydown': page.keyboard.down, 'keyup': page.keyboard.up}[command](key)

                def workspace_fixture(command):
                    fixture.stdin.write((command+'\n').encode()); fixture.stdin.flush()

                desktop = SimpleNamespace(run=run, control=control, state=state,
                                          send=workspace_keys, click=workspace_click)
                workspace = cross_workspace_focus(desktop, workspace_fixture, native, first_id, second_id)
                record('browser cross-desktop confirmation sends focus and real keyboard input only to the selected root',
                       **workspace, metrics=clean())

                fixture.stdin.write(b'quit\n'); fixture.stdin.flush()
                assert fixture.wait(timeout=5) == 0

            def exercise_layout_reconnect():
                nonlocal session
                native_input = runpy.run_path(str(ROOT / 'scripts/verify-remote-input.py'))['Input']

                def shell_ui():
                    return json.loads((run/'shell-state.json').read_text())

                def settings_ui():
                    path = run/'display-settings.json'
                    return json.loads(path.read_text())['ui'] if path.exists() else {}

                def keyboard_ui():
                    return settings_ui().get('keyboard', {})

                def choose(control_name, index, selection):
                    choice = wait(lambda: box if (box := keyboard_ui()[control_name])['enabled'] else None,
                                  control_name + ' selector enabled')
                    workspace_click(window(settings['pid']), choice)
                    wait(lambda: keyboard_ui()[control_name + '_popup'], control_name + ' popup')
                    # Keep the pointer out of rows that scroll during keyboard navigation.
                    page.mouse.move(*point(8, 30))
                    page.keyboard.press('Home')
                    wait(lambda: keyboard_ui()[control_name + '_highlight'] == 0, 'first row highlighted')
                    for row in range(1, index + 1):
                        page.keyboard.press('ArrowDown')
                        wait(lambda: keyboard_ui()[control_name + '_highlight'] == row, f'{control_name} row {row} highlighted')
                    page.keyboard.press('Enter')
                    wait(lambda: keyboard_ui()['selection'] == list(selection), f'{selection} selected in Settings')

                def type_from_browser(host_layout, host_variant, chords, codes, suffix):
                    editor()
                    page.keyboard.press('Control+End')
                    before = qt()['text']
                    subprocess.run(['setxkbmap', '-layout', host_layout, '-variant', host_variant, '-option', ''],
                                   env=browser_env, check=True, capture_output=True)
                    event_start = page.evaluate('inputLifecycle.length')
                    frame_start = len(frames)
                    with closing(native_input(browser_env['DISPLAY'], browser_env['XAUTHORITY'],
                                              lambda *_args, **_values: None)) as keyboard:
                        for chord in chords:
                            for code in chord:
                                keyboard.raw_key(code, True)
                            for code in reversed(chord):
                                keyboard.raw_key(code, False)
                    wait(lambda: qt()['text'] == before + suffix and not qt()['preedit'],
                         f'original Notes receives {suffix!r} from the browser')
                    events = page.evaluate('(start) => inputLifecycle.slice(start)', event_start)
                    assert [event['code'] for event in events if event['type'] == 'keydown'] == codes, events
                    assert len(frames) > frame_start
                    return dict(host_layout=host_layout, host_variant=host_variant, dom_keydown=[
                        dict(code=event['code'], key=event['key']) for event in events if event['type'] == 'keydown'
                    ], first_frame=frame_start, last_frame=len(frames) - 1, notes_id=window(session['demo_pid'])['id'],
                                before=before, after=qt()['text'], metrics=clean())

                layouts = catalog()
                layout_rows = {'': 0, **{entry['value']: index for index, entry in enumerate(layouts, 1)}}
                us = layouts[layout_rows['us'] - 1]
                dvorak = next(index for index, entry in enumerate(us['variants'], 1) if entry['value'] == 'dvorak')
                pids = (session['demo_pid'], session['gtk_pid'])
                original_ids = {pid: wait(lambda: window(pid), 'mapped original application')['id'] for pid in pids}
                base_keys = [(29,), (52,), (34,)]
                base_codes = ['KeyY', 'KeyZ', 'BracketLeft']
                initial = type_from_browser('us', '', base_keys, base_codes, 'yz[')
                record('physical US keys in the browser reach the original Notes before changing layout', **initial)

                launch = wait(lambda: shell_ui().get('switcher_ui', {}).get('buttons', {}).get('launcher'),
                              'presented application launcher')
                dock = next(row for row in state()['windows'] if row.get('shell_panel') == 'dock' and row['visible'])
                workspace_click(dock, launch)
                wait(lambda: shell_ui()['switcher_ui'].get('catalog_popup_native_focused'), 'launcher input focus')
                page.keyboard.press('Control+a')
                page.keyboard.type('org.luma.Settings.desktop')
                wait(lambda: any(entry['desktop_id']=='org.luma.Settings.desktop'
                                 for entry in shell_ui().get('filtered_catalog', [])), 'Settings search result')
                page.keyboard.press('Enter')
                settings = wait(lambda: next((row for row in state()['windows']
                                              if row['app_id']=='org.luma.Settings' and row['active']), None),
                                'original Settings window')
                navigation = wait(lambda: settings_ui().get('keyboard_navigation'), 'Keyboard category')
                workspace_click(settings, navigation)
                wait(lambda: settings_ui().get('section') == 'keyboard' and keyboard_ui().get('ready'),
                     'keyboard layout selector ready')
                old_url = page.url
                old_cookie = context.cookies(old_url)
                assert old_cookie
                transitions = (
                    ('de', '', base_keys + [(108, 24)], base_codes + ['AltRight', 'KeyQ'], 'zyü@'),
                    ('us', 'dvorak', base_keys, base_codes, 'f;/'),
                    ('', '', base_keys, base_codes, 'yz['),
                )
                for revision, (layout, variant, keys, codes, suffix) in enumerate(transitions, 1):
                    if not window(settings['pid'])['active']:
                        _, _, switcher = preview()
                        selected = next(entry for entry in switcher['entries'] if entry['id'] == switcher['selected'])
                        page.keyboard.up('Meta')
                        assert selected['window'] == settings['id'], selected
                        wait(lambda: window(settings['pid'])['active'], 'switcher restores original Settings')
                    choose('layout', layout_rows[layout], (layout, ''))
                    if variant:
                        choose('variant', dvorak, (layout, variant))
                    apply_button = wait(lambda: box if (box := keyboard_ui()['apply_now'])['enabled'] else None,
                                        'Apply and Reconnect enabled')
                    clean()
                    before = control.request('remote_input_status')['remote_input']
                    previous_lease_count = len(leases)
                    workspace_click(window(settings['pid']), apply_button)
                    page.locator('body:not([data-state="connected"])').wait_for(timeout=10000)
                    next_session = wait(lambda: data if (data := json.loads((run/'session.json').read_text())).get(
                        'remote_keyboard_layout', {}).get('revision') == revision and data.get('remote_status') == 'running'
                        else None, 'replacement gateway is ready', 18)
                    assert next_session['compositor_pid'] == session['compositor_pid']
                    assert next_session['remote']['url'] == session['remote']['url']
                    assert next_session['remote_input_source'] != before['source_epoch']
                    assert all(not Path(f'/proc/{pid}').exists() for pid in session['remote_pids'])
                    applied = next_session['remote_keyboard_layout']
                    assert applied['layout'] == layout and applied['variant'] == variant and not applied['reverted'], applied
                    page.locator('#reconnect').click()
                    page.locator('body[data-state="connected"]').wait_for()
                    after = control.request('remote_input_status')['remote_input']
                    assert after['source_epoch'] == next_session['remote_input_source']
                    assert len(leases) == previous_lease_count + 1
                    assert after['browser_lease'] == leases[-1] and after['browser_lease'] != before['browser_lease']
                    assert after['terminal_count'] == before['expected_terminal'] and page.url == old_url
                    assert context.cookies(old_url) == old_cookie
                    assert {pid: window(pid)['id'] for pid in original_ids} == original_ids
                    assert window(settings['pid'])['id'] == settings['id']
                    session = next_session
                    typed = type_from_browser(layout or 'us', variant, keys, codes, suffix)
                    record('Settings applies layout and the original browser page reconnects and types in Notes',
                           revision=revision, layout=layout, variant=variant, terminal_count=after['terminal_count'],
                           same_page=True, same_cookie=True, same_compositor=True, **typed)
                    if layout == 'de':
                        mixed = type_from_browser('us', '', base_keys + [(50, 11)],
                                                  base_codes + ['ShiftLeft', 'Digit2'], 'yz[@')
                        record('the US browser keyboard types through the German remote layout',
                               revision=revision, layout=layout, variant=variant, **mixed)

            if not args.firefox_layout_reconnect:
                exercise_switcher()
            if args.layout_reconnect or args.firefox_layout_reconnect:
                exercise_layout_reconnect()
            result['lifecycle'] = page.evaluate('inputLifecycle')
            result['errors'] = errors
            assert not errors
            result['passed'] = True
            control.close(); control = None
            browser.close(); browser = None
    except Exception:
        result['passed'] = False
        result['traceback'] = traceback.format_exc()
        if control:
            try:
                result['failure_state'] = control.state()['state']
                result['failure_metrics'] = control.request('metrics')
                result['failure_x_state'] = x_state()
            except Exception as error:
                result['failure_observation_error'] = str(error)
        if browser:
            try:
                result['lifecycle'] = page.evaluate('inputLifecycle')
                result['failure_browser'] = page.evaluate('({focus:document.hasFocus(),hidden:document.hidden,state:document.body.dataset.state})')
                page.screenshot(path=str(run / 'failure.png'))
            except Exception:
                pass
        print(result['traceback'], flush=True)
    finally:
        if fixture:
            fixture.close()
        if control:
            control.close()
        for item in reversed(owned):
            try:
                os.killpg(item.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                item.wait(timeout=5)
            except subprocess.TimeoutExpired:
                forced_kills.append(item.pid)
                os.killpg(item.pid, signal.SIGKILL); item.wait()
        if browser_lease:
            browser_lease.close()
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'], signal.SIGTERM) if session else os.killpg(process.pid, signal.SIGTERM)
            try:
                process.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                forced_kills.append(process.pid)
                os.killpg(process.pid, signal.SIGKILL); process.communicate()
        result['session_exit_code'] = process.returncode if process else None
        result['forced_kills'] = forced_kills
        details = {'owned_client_processes_gone': all(not Path(f'/proc/{p.pid}').exists() for p in owned),
                   'display_paths_removed': all(path_identity(path) != old for path, old in display_paths.items()),
                   'no_forced_kills': not forced_kills}
        if session:
            pids = [session[key] for key in ('session_pid', 'compositor_pid', 'shell_pid', 'demo_pid', 'gtk_pid', 'ime_pid')]
            pids += session['remote_pids']
            if fixture:
                pids.append(fixture.pid)
            with socket.socket() as probe:
                probe.settimeout(1)
                details['port_closed'] = probe.connect_ex(('127.0.0.1', session['remote']['port'])) != 0
            details.update(runtime_removed=not Path(session['runtime']).exists(),
                           credential_removed=not (run / 'remote-url').exists(),
                           session_processes_gone=all(not Path(f'/proc/{pid}').exists() for pid in pids if pid))
        result['cleanup_details'] = details
        result['cleanup'] = all(details.values())
        result['source_changes'] = [name for name, digest in result['source_sha256'].items()
                                    if hashlib.sha256((ROOT / name).read_bytes()).hexdigest() != digest]
        result['sources_unchanged'] = not result['source_changes']
        result['reference_processes_unchanged'] = all(
            (_transport.identity(int(pid)) or {}).get('start_ticks') == original['start_ticks']
            for pid, original in result['reference_processes'].items())
        result['protocol_sources_unchanged'] = all(digest(ROOT / name) == expected
                                                 for name, expected in result.get('protocol_sha256', {}).items())
        result['core_artifact_unchanged'] = digest(compositor) == result.get('running_binary_sha256')
        result['remote_directory_after'] = remote_directory(product)
        result['remote_directory_unchanged'] = result['remote_directory_before'] == result['remote_directory_after']
        if exporter_identity:
            paths = {exporter_identity['binary']: exporter_identity['binary_sha256'],
                     exporter_identity['build_manifest']: exporter_identity['build_manifest_sha256'],
                     **exporter_identity['loaded_libraries']}
            result['exporter_artifacts_unchanged'] = all(Path(path).is_file() and digest(path) == expected
                                                        for path, expected in paths.items())
        result['passed'] = bool(result.get('passed', False) and result['cleanup'] and result['sources_unchanged'] and
                                result['reference_processes_unchanged'] and result['protocol_sources_unchanged'] and
                                result['remote_directory_unchanged'] and
                                result['core_artifact_unchanged'] and result.get('exporter_artifacts_unchanged') and
                                result['session_exit_code'] == 0)
        if run.exists():
            (run / 'input-frames.json').write_text(json.dumps(frames, indent=2) + '\n')
            (run / 'http-requests.json').write_text(json.dumps(requests, indent=2) + '\n')
            (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        print(run, flush=True)
    return 0 if result.get('passed') else 1


if __name__ == '__main__':
    raise SystemExit(main())
