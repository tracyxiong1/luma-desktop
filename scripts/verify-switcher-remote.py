#!/usr/bin/env python3
"""Healthy RFB cancellation order, real browser focus, and native app outcomes.

This does not certify cancellation after a broken stream or exporter backlog.
"""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import struct
import subprocess
import time
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from control_client import ControlClient
from display_lease import DisplayLease, wait_xserver
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def main():
    run = ROOT / '.local/verification' / f'switcher-remote-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources = [Path(__file__), ROOT / 'scripts/run-session.py', ROOT / 'scripts/control_client.py',
               ROOT / 'shell/main.py', ROOT / 'shell/Shell.qml', ROOT / 'shell/Probe.qml',
               ROOT / 'tests/clients/gtk_probe.py', ROOT / 'dependencies/smithay/source.json',
               *sorted((ROOT / 'remote').glob('*.py')), *sorted((ROOT / 'remote').glob('*.js')),
               *sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs')),
               *sorted((ROOT / 'dependencies/smithay').glob('*.patch'))]
    result = dict(scope='healthy, continuously connected RFB cancellation before synthetic keyup',
                  command=['.local/venv/bin/python', 'scripts/verify-switcher-remote.py'],
                  gpu_validation=False, checks=[],
                  unverified=['broken stream cancellation', 'old input already in exporter/kernel queues',
                              'cross-stream drain', 'browser reserved shortcuts and non-US layouts'],
                  source_sha256={str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                                 for p in sources},
                  git_head=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip())
    process = session = browser = browser_lease = control = None
    owned = []
    frames, requests, leases, errors = [], [], [], []

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    def child(argv, name, env, pass_fds=()):
        with (run / (name + '.log')).open('wb') as log:
            item = subprocess.Popen(argv, env=env, stdout=log, stderr=log,
                                    start_new_session=True, pass_fds=pass_fds)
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
        process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-demo', '--with-gtk',
                                    '--with-ime', '--with-remote', '--output-dir', str(run)], cwd=ROOT,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run / 'session.json').exists()
        wait(ready, 'private session manifest', 40)
        session = json.loads((run / 'session.json').read_text())
        result['session'] = {key: session[key] for key in ('display', 'compositor_pid', 'demo_pid', 'gtk_pid')}
        result['binary'] = session['compositor_build']
        with Path(f"/proc/{session['compositor_pid']}/exe").open('rb') as exe:
            result['running_binary_sha256'] = hashlib.file_digest(exe, 'sha256').hexdigest()
        assert result['running_binary_sha256'] == result['binary']['sha256']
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
        profile = run / 'browser-profile'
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
            browser = playwright.chromium.connect_over_cdp(f'http://127.0.0.1:{wait(endpoint, "complete browser endpoint")}', no_defaults=True)
            result['browser'] = browser.version
            context = browser.contexts[0]
            page = context.pages[0] if context.pages else context.wait_for_event('page', timeout=15000)
            page.set_viewport_size({'width': 1440, 'height': 1040})
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.on('request', lambda request: requests.append(dict(path=urlsplit(request.url).path, time=time.monotonic()))
                    if request.method == 'POST' else None)
            def connected(ws):
                leases.append(ws.url.split('lease=', 1)[1])
                ws.on('framesent', lambda frame: frames.append(dict(hex=frame.hex(), time=time.monotonic()))
                      if isinstance(frame, bytes) else None)
            page.on('websocket', connected)
            page.goto((run / 'remote-url').read_text().strip())
            page.locator('body[data-state="connected"]').wait_for()
            focus('Luma Desktop')
            page.evaluate('''() => {
              window.inputLifecycle = [];
              for (const type of ['blur','focus','visibilitychange','keydown','keyup']) {
                window.addEventListener(type, e => inputLifecycle.push({type, code:e.code,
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
                assert control.request('activate', window=target['id'])['status'] == 'accepted'
                page.mouse.click(*point(target['x'] + 100, target['y'] + 180))
                wait(lambda: qt().get('focused') and window(session['demo_pid'])['active'], 'actual Qt editor focus')
            def preview():
                start = len(frames)
                before = state()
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
            def cancellation(start, before, before_text, request_start, reason):
                observed_browser = wait(lambda: (s if not (s := page.evaluate('({focus:document.hasFocus(),hidden:document.hidden})'))['focus'] else None),
                                        reason + ' real browser focus loss')
                wait(lambda: not state()['switcher']['active'], reason + ' cancels preview')
                metrics = clean()
                after = state()
                assert [w['id'] for w in after['windows'] if w['active']] == [w['id'] for w in before['windows'] if w['active']]
                # Preview/cancel must preserve window order and app activity.
                assert [(w['id'], w['minimized']) for w in after['windows']] == [(w['id'], w['minimized']) for w in before['windows']]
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
                assert marker_down < marker_up < super_up, events
                assert all(r['path'] != '/release' for r in requests[request_start:])
                assert page.locator('body').get_attribute('data-state') == 'connected'
                page.screenshot(path=str(run / (reason + '.png')))
                record(reason + ': F24 precedes synthetic Super release; focus, text and preview state are preserved',
                       keys=events, metrics=metrics, browser=observed_browser,
                       before=before_text, after=qt())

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
            cancellation(start, before, before_text, request_start, 'hidden-tab')

            editor()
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

            # Missing core acknowledgement must not produce XTest releases.
            editor(); preview()
            held = x_state()['keys']; assert 133 in held
            rejected = subprocess.run(['/usr/bin/python3', 'remote/input_state.py'], cwd=ROOT,
                env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'],
                         XDG_RUNTIME_DIR=str(run / 'absent-control-runtime')), capture_output=True, timeout=5)
            assert rejected.returncode != 0 and x_state()['keys'] == held and state()['switcher']['active']
            active_lease = leases[-1]
            def post(path, connection_lease):
                return page.evaluate('''async ({path,lease}) => {
                  const r = await fetch(path, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({lease})});
                  return {status:r.status,body:await r.json()};
                }''', dict(path=path, lease=connection_lease))
            reply = post('/release', active_lease)
            assert reply['status'] == 200
            wait(lambda: not state()['switcher']['active'], 'acknowledged core cancellation')
            assert window(session['demo_pid'])['active']
            record('XTest releases require accepted core cancellation; this does not certify cross-stream draining',
                   rejected_returncode=rejected.returncode, held_before_ack=held, reply=reply, metrics=clean())
            page.keyboard.up('Meta')

            page.locator('#reconnect').click()
            page.locator('body[data-state="connected"]').wait_for()
            assert leases[-1] != active_lease
            editor(); _, _, current_preview = preview()
            stale = [post(path, active_lease) for path in ('/release', '/disconnect')]
            assert all(reply['status'] == 409 for reply in stale)
            assert state()['switcher']['active'] and state()['switcher']['generation'] == current_preview['generation']
            page.keyboard.press('Escape'); page.keyboard.up('Meta')
            wait(lambda: not state()['switcher']['active'], 'current generation explicit Escape')
            record('stale lease release/disconnect requests cannot cancel a new preview', responses=stale, metrics=clean())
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
                os.killpg(item.pid, signal.SIGKILL); item.wait()
        if browser_lease:
            browser_lease.close()
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'], signal.SIGTERM) if session else os.killpg(process.pid, signal.SIGTERM)
            try:
                process.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL); process.communicate()
        details = {'owned_browser_processes_gone': all(not Path(f'/proc/{p.pid}').exists() for p in owned)}
        if session:
            pids = [session[key] for key in ('session_pid', 'compositor_pid', 'shell_pid', 'demo_pid', 'gtk_pid', 'ime_pid')]
            pids += session['remote_pids']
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
        result['passed'] = result.get('passed', False) and result['cleanup'] and result['sources_unchanged']
        if run.exists():
            (run / 'input-frames.json').write_text(json.dumps(frames, indent=2) + '\n')
            (run / 'http-requests.json').write_text(json.dumps(requests, indent=2) + '\n')
            (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        print(run, flush=True)
    return 0 if result.get('passed') else 1


if __name__ == '__main__':
    raise SystemExit(main())
