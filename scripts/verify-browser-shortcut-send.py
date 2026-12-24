#!/usr/bin/env python3
"""Send browser-reserved chords from the real viewer to a separate Chromium."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from validation import path_identity, wait

ROOT = Path(__file__).resolve().parents[1]
VIEWER = runpy.run_path(str(ROOT/'scripts/verify-remote-clipboard.py'))['Viewer']
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
CONTROL = 0xffe3
CANCEL = 0xffd5


def exercise(base, session, run, home, result, record, extended):
    profile = base/'remote-browser'
    env = dict(os.environ, HOME=str(home), XDG_RUNTIME_DIR=session['runtime'],
               WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'])
    env.pop('WAYLAND_SOCKET', None)
    arguments = ['/usr/bin/chromium', '--ozone-platform=wayland', '--disable-gpu', '--no-first-run',
                 '--no-default-browser-check', '--disable-background-networking', '--disable-component-update',
                 '--password-store=basic', f'--user-data-dir={profile}', '--remote-debugging-port=0',
                 '--window-size=900,560', 'about:blank']
    with (base/'remote-chromium.log').open('wb') as log:
        guest = subprocess.Popen(arguments, env=env, stdout=log, stderr=log, start_new_session=True)
    try:
        def port():
            path = profile/'DevToolsActivePort'
            if path.exists():
                lines = path.read_text().splitlines()
                if len(lines) == 2:
                    return int(lines[0])

        with sync_playwright() as p, ControlClient(session['runtime']) as control:
            remote = p.chromium.connect_over_cdp(f'http://127.0.0.1:{wait(port, "remote Chromium CDP")}',
                                                 no_defaults=True)
            remote_context = remote.contexts[0]
            original_tab = remote_context.pages[0]
            viewer = BrowserFixture(base, p)
            try:
                page = viewer.page
                desk = VIEWER(page, run, session, control)
                frames = []

                def observe(socket):
                    if urlsplit(socket.url).path == '/websocket':
                        def frame(payload):
                            if isinstance(payload, bytes) and len(payload) == 8 and payload[0] == 4:
                                frames.append((int.from_bytes(payload[4:], 'big'), bool(payload[1])))
                        socket.on('framesent', frame)

                def drive(*args):
                    subprocess.run(['xdotool', *args], env=viewer.env, check=True, timeout=5)

                def clean():
                    metrics = control.request('metrics')
                    keys = metrics['system_keys']
                    return (not keys['physical_keys'] and not keys['consumed_keys'] and not keys['pending_prefix']
                            and not metrics['keyboard_pressed_count'] and not metrics['keyboard_forwarded_pressed_count'])

                def focus():
                    page.bring_to_front()
                    viewer.focus()
                    page.locator('#desktop canvas').focus()
                    wait(lambda: page.evaluate("document.hasFocus() && document.activeElement.tagName === 'CANVAS'"),
                         'authenticated canvas has browser keyboard focus')
                    wait(lambda: guest_window()['active'], 'remote Chromium has window focus')

                def guest_window():
                    return next((w for w in control.state()['state']['windows']
                                 if w['pid'] == guest.pid and w['visible'] and w['buffer']), {})

                def sent(start, key, shift=False):
                    edges = [(sym, down) for sym, down in frames[start:] if sym != CANCEL]
                    symbol = 0xff09 if key == 'Tab' else ord(key)
                    keys = [CONTROL] + ([0xffe1] if shift else []) + [symbol]
                    assert edges == [(k, True) for k in keys] + [(k, False) for k in reversed(keys)], edges

                def shortcut(key, shift=False):
                    opener.click()
                    start = len(frames)
                    chord = ('shift+' if shift else '') + key
                    panel.locator(f'[data-shortcut="{chord}"]').click()
                    wait(clean, 'remote shortcut releases all keys')
                    sent(start, key, shift)
                    assert page.evaluate("document.activeElement.tagName === 'CANVAS'")

                page.on('websocket', observe)
                page.goto((run/'remote-url').read_text().strip())
                desk.ready()
                window = wait(guest_window, 'visible remote Chromium')
                desk.click_window(window['app_id'], window['width']//2, window['height']//2)
                focus()
                lease = desk.leases[-1]
                opener = page.locator('#shortcut-open')
                panel = page.locator('#shortcut-panel')
                result['browsers'] = dict(viewer=viewer.browser.version, remote=remote.version)
                # The real host keeps its privileged New Tab combination.
                with page.context.expect_page() as new:
                    start = len(frames)
                    drive('key', 'ctrl+t')
                host_extra = new.value
                wait(clean, 'reserved host chord releases the remote Control press')
                assert all(symbol != ord('t') for symbol, _ in frames[start:]) and len(remote_context.pages) == 1
                assert page.locator('body').get_attribute('data-state') == 'connected'
                host_extra.close()
                focus()
                record('physical Ctrl+T opens a local tab and retires remote modifiers without sending T')

                opener.focus()
                drive('key', 'Return')
                panel.wait_for(state='visible')
                assert page.evaluate("document.activeElement.textContent.trim()") == '取消'
                page.screenshot(path=base/'shortcuts.png')
                start = len(frames)
                drive('key', 'Escape')
                panel.wait_for(state='hidden')
                wait(clean, 'closing the dialog left the remote seat idle')
                assert all(x == CANCEL for x, _ in frames[start:]) and len(remote_context.pages) == 1
                record('keyboard opening and Escape are local to the viewer dialog')

                opener.click()
                start = len(frames)
                with remote_context.expect_page() as new:
                    panel.locator('[data-shortcut="t"]').click()
                remote_extra = new.value
                assert len(page.context.pages) == 1 and page.context.pages[0] == page
                wait(clean, 'remote new-tab chord releases both keys')
                sent(start, 't')
                focus()
                record('the toolbar sends exactly Ctrl+T to remote Chromium and only its tab count increases')

                if extended:
                    remote_extra.goto('data:text/html,<title>Shortcut fixture</title>Remote')
                    shortcut('Tab')
                    wait(lambda: original_tab.evaluate('!document.hidden'), 'next remote tab is visible')
                    shortcut('Tab', shift=True)
                    wait(lambda: remote_extra.evaluate('!document.hidden'), 'previous remote tab is visible')
                    record('Ctrl+Tab and Ctrl+Shift+Tab change only the remote active tab')

                opener.click()
                start = len(frames)
                with remote_extra.expect_event('close'):
                    panel.get_by_role('button', name='Ctrl+W').click()
                wait(clean, 'remote close-tab chord releases both keys')
                sent(start, 'w')
                assert remote_context.pages == [original_tab]
                assert page.context.pages == [page] and desk.owner()['browser_lease'] == lease
                assert page.evaluate("document.activeElement.tagName === 'CANVAS'") and not desk.errors
                record('the toolbar closes only the selected remote tab and returns focus on the original lease')

                if extended:
                    with remote_context.expect_page() as restored:
                        shortcut('t', shift=True)
                    tab = restored.value
                    wait(lambda: tab.title() == 'Shortcut fixture', 'closed remote document returns')
                    shortcut('l')
                    shortcut('f')
                    with tab.expect_event('load'):
                        shortcut('r')
                    with tab.expect_event('close'):
                        shortcut('w')
                    assert remote_context.pages == [original_tab] and page.context.pages == [page]
                    record('restore, address bar, find and reload chords reach the remote browser with no held modifiers')

                assert page.locator('#resize').is_checked()
                size = lambda: tuple(control.state()['state']['outputs'][0][axis] for axis in ('width', 'height'))
                opener.click()
                result['resize_focus'] = []
                for width, height in ((1210, 920), (520, 280)):
                    start = len(frames)
                    original_size = size()
                    page.set_viewport_size(dict(width=width, height=height))
                    panel.wait_for(state='hidden')
                    desk.ready()
                    wait(lambda: size() != original_size and clean(), 'real output resized with the remote seat idle')
                    assert all(x == CANCEL for x, _ in frames[start:]) and remote_context.pages == [original_tab]
                    assert desk.owner()['browser_lease'] == lease and not desk.errors
                    observed = page.evaluate('document.activeElement.id || document.activeElement.tagName')
                    result['resize_focus'].append(dict(viewport=[width, height], remote_size=size(), focus=observed))
                    expect(opener).to_be_focused()
                    expect(opener).to_be_in_viewport(ratio=1)
                    drive('key', 'Return')
                    panel.wait_for(state='visible')
                record('wide and narrow output negotiation return keyboard access to the shortcut dialog without sending keys')

                start = len(frames)
                response = page.request.post(desk.base+'/disconnect', data={'lease': lease},
                                             headers={'Origin': desk.base})
                assert response.status == 202, response.status
                expect(page.locator('body')).to_have_attribute('data-state', 'lost')
                expect(page.locator('body')).to_have_attribute('data-health-reason', 'transport_closed')
                expect(panel).to_be_hidden()
                result['loss_focus'] = page.evaluate("""() => ({
                    active: document.activeElement.id || document.activeElement.tagName,
                    has_focus: document.hasFocus(),
                    dialog_open: Boolean(document.querySelector('dialog[open]')),
                })""")
                expect(page.locator('#reconnect')).to_be_focused()
                assert opener.is_disabled()
                drive('key', 'Return')
                desk.ready()
                assert desk.owner()['browser_lease'] != lease
                assert not any(symbol in (ord('t'), ord('w')) for symbol, _ in frames[start:])
                assert remote_context.pages == [original_tab] and guest_window()['active'] and not desk.errors
                record('a closed connection dismisses the dialog and keyboard reconnect keeps the original remote tab')
            finally:
                viewer.close()
                remote.close()
    finally:
        if guest.poll() is None:
            os.killpg(guest.pid, signal.SIGTERM)
            try:
                guest.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(guest.pid, signal.SIGKILL)
                guest.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='browser-shortcut-send-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)
    files = ('remote/index.html', 'remote/style.css', 'remote/viewer.js')
    reference = (Path('/tmp/.X1-lock'), Path('/tmp/.X11-unix/X1'))
    original = tuple(map(path_identity, reference))
    result = dict(passed=False, remote_input=True, checks=[])
    launch, product = SESSION['launch'], ROOT

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        if args.installed_bundle:
            product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
            result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        result['viewer_sha256'] = {file: hashlib.sha256((product/file).read_bytes()).hexdigest() for file in files}
        with launch(run, home, None, remote=True, extra_args=('--profile', 'release')) as (process, session):
            if args.installed_bundle:
                runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_compositor'](session, product, bundle)
            result['compositor_sha256'] = session['compositor_build']['sha256']
            exercise(base, session, run, home, result, record, 'shift+Tab' in (product/'remote/index.html').read_text())
        assert process.returncode == 0 and tuple(map(path_identity, reference)) == original
        record('both isolated browsers and the session stop with the reference display intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
