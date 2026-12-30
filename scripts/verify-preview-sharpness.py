#!/usr/bin/env python3
"""Check a lossless refresh when the physical output cannot grow on a HiDPI screen."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import runpy
import struct
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from control_client import ControlClient
from network_fault import FaultProxy, viewer_url
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
launch = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))['launch']


def check(page, url, result, scale):
    pulls = []
    encodings = []

    def sent(frame):
        if not isinstance(frame, bytes):
            return
        if frame[:2] == b'\x02\x00' and len(frame) >= 4:
            count = int.from_bytes(frame[2:4], 'big')
            if len(frame) == 4 + 4 * count:
                encodings.append(struct.unpack(f'!{count}i', frame[4:]))
        if len(frame) == 10 and frame[:2] == b'\x03\x00':
            pulls.append(struct.unpack('!4H', frame[2:]))

    page.on('websocket', lambda ws: ws.on('framesent', sent) if ws.url.split('?')[0].endswith('/websocket') else None)
    page.goto(viewer_url(url, 'low-bandwidth'))
    connected = page.locator('body[data-state=connected]')
    connected.wait_for(timeout=25000)
    canvas = page.locator('#desktop canvas').first
    size = canvas.evaluate('c => [c.width, c.height]')
    result['size'] = size
    expected = [value * scale for value in size]
    assert encodings and -25 in encodings[-1], encodings

    def wallpaper():
        # Sample static pixels away from the menu, Dock and pointer.
        return canvas.evaluate("""c => {
            const pixels = c.getContext('2d').getImageData(240,180,240,160).data;
            return pixels.reduce((hash, v) => (31*hash + v) | 0, 0);
        }""")

    before = wallpaper()
    pulls.clear()
    page.locator('#preview-hd').check()
    for _ in range(60):
        page.wait_for_timeout(100)
        if scale > 1:
            if connected.is_visible() and canvas.evaluate('c => [c.width, c.height]') == expected:
                break
        elif (0, 0, *size) in pulls and before != wallpaper():
            break
    result['pulls'] = pulls
    result['wallpaper'] = [before, wallpaper()]
    assert not any(-32 <= value <= -23 for value in encodings[-1]), encodings
    result['after'] = canvas.evaluate('c => [c.width, c.height]')
    assert result['after'] == expected, result
    assert pulls.count((0, 0, *size)) == (1 if scale == 1 else 0), result
    assert before != wallpaper(), 'stale lossy wallpaper'
    assert connected.is_visible()


def check_cursor(page, canvas, session, run, home, result):
    env = runpy.run_path(str(ROOT/'scripts/verify-cursor.py'))['probe_environment'](session, run, home)
    with (run/'cursor-client.log').open('wb') as log, ControlClient(session['runtime']) as control:
        probe = subprocess.Popen([sys.executable, str(ROOT/'tests/clients/cursor_probe.py'), '--named'],
                                 env=env, stdout=log, stderr=log)
        try:
            window = wait(lambda: next((w for w in control.state()['state']['windows']
                          if w['pid'] == probe.pid and w['mapped'] and w['buffer']), None), 'cursor probe')
            box = canvas.bounding_box()
            shapes = result['cursors'] = []
            for x, shape in [(50, 'default'), (150, 'wait'), (250, 'text'), (350, 'pointer'),
                             (450, 'ew-resize'), (550, 'default'), (250, 'text'), (50, 'default')]:
                page.mouse.move(box['x'] + window['x'] - window['geometry_offset']['x'] + x,
                                box['y'] + window['y'] - window['geometry_offset']['y'] + 55)
                page.wait_for_function("""expected =>
                    getComputedStyle(document.querySelector('#desktop canvas')).cursor === expected""",
                    arg=shape, timeout=3000)
                shapes.append(shape)
        finally:
            probe.terminate()
            probe.wait(timeout=5)


def check_xwayland(page, session, home, result):
    # Use a real X11 client on the private display, with input from the
    # same browser canvas that just exercised native Wayland cursors.
    assert session['xwayland_status'] == session['ime_status'] == 'running'
    env = dict(HOME=str(home), PATH='/usr/bin:/bin', LANG='C.UTF-8',
               DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
    title = 'Luma X11 input check'
    with ControlClient(session['runtime']) as control:
        app = subprocess.Popen(['/usr/bin/xmessage', '-title', title, '-buttons', 'Close:0',
                                '-default', 'Close', 'Press Return to close'], env=env)
        try:
            window = wait(lambda: next((w for w in control.state()['state']['windows']
                          if w['backend'] == 'x11' and w['mapped'] and w['visible'] and w['buffer']),
                          None), 'visible X11 client')
            result['x11_window'] = {k:window[k] for k in ('title','active','app_id','id','backend')}
            assert window['title'] == title
            if not window['active']:
                box = page.locator('#desktop canvas').first.bounding_box()
                page.mouse.click(box['x'] + window['x'] + window['width']/2,
                                 box['y'] + window['y'] + 10)
                wait(lambda: any(w['id'] == window['id'] and w['active']
                                 for w in control.state()['state']['windows']), 'focus X11 by mouse')
            page.keyboard.press('Enter')
            assert app.wait(timeout=5) == 0
            result['x11_enter'] = window['id']
        finally:
            if app.poll() is None:
                app.terminate()
                app.wait(timeout=5)


def check_fullscreen(page, canvas, result, base):
    button = page.locator('#preview-fullscreen')
    before = canvas.evaluate('c => c.height')
    button.click()
    page.mouse.move(540, 400)
    page.wait_for_function("""() => document.fullscreenElement &&
        document.body.dataset.state === 'connected' &&
        document.querySelector('#desktop canvas').height === 1600 &&
        getComputedStyle(document.querySelector('header')).opacity === '0'""", timeout=15000)
    assert canvas.bounding_box() == dict(x=0, y=0, width=1120, height=800)
    page.screenshot(path=base/'fullscreen.png', scale='css')
    page.keyboard.press('Control+Alt+Shift+p')
    page.wait_for_function("""() => document.activeElement.id === 'fit' &&
        getComputedStyle(document.querySelector('header')).opacity === '1'""", timeout=3000)
    canvas.focus()
    page.wait_for_function("""() => document.activeElement.tagName === 'CANVAS' &&
        getComputedStyle(document.querySelector('header')).opacity === '0'""", timeout=3000)
    page.mouse.move(560, 2)
    page.wait_for_function("""() => document.body.classList.contains('show-tools') &&
        getComputedStyle(document.querySelector('header')).opacity === '1'""", timeout=3000)
    page.mouse.move(560, 180)
    page.wait_for_function("() => getComputedStyle(document.querySelector('header')).opacity === '0'", timeout=3000)
    page.mouse.move(560, 2)
    page.wait_for_function("() => document.body.classList.contains('show-tools')", timeout=3000)
    page.mouse.move(660, 30)
    assert button.evaluate("b => document.elementFromPoint(b.offsetWidth/2 + b.getBoundingClientRect().x, 32) === b")
    assert canvas.evaluate('c => c.height') == 1600
    button.click()
    page.wait_for_function("""h => !document.fullscreenElement &&
        document.body.dataset.state === 'connected' &&
        document.querySelector('#desktop canvas').height === h""", arg=before, timeout=15000)
    result['fullscreen'] = dict(before=before, during=1600, after=canvas.evaluate('c => c.height'))


def check_display_tools(page, result, base):
    """Compare negotiated pixels, not just the browser's available height."""
    outputs, requests = {}, []
    result['display_tools'] = outputs

    def request_seen(request):
        if urlsplit(request.url).path == '/output':
            requests.append(request.method)

    def presented(w, h, scale):
        page.wait_for_function("""([w,h,scale]) => {
            const c = document.querySelector('#desktop canvas');
            return document.body.dataset.state === 'connected' &&
                document.querySelector('#desktop-size').textContent === '桌面 ' + w + '×' + h &&
                document.querySelector('#render-scale').textContent === scale + '×' &&
                c.width === w * scale && c.height === h * scale;
        }""", arg=[w, h, scale], timeout=15000)
        outputs[f'{w}x{h}'] = scale

    page.on('request', request_seen)
    page.set_viewport_size(dict(width=940, height=984))
    presented(940, 940, 2)
    assert page.locator('header').bounding_box()['height'] == 44
    assert not page.locator('footer').is_visible()
    page.screenshot(path=base/'toolbar.png', scale='css', clip=dict(x=0, y=0, width=940, height=88))
    for height, expected in [(1240, 1196), (1244, 1200), (1248, 1200), (1280, 1200)]:
        page.set_viewport_size(dict(width=940, height=height))
        # At the ceiling two consecutive resizes can produce the same output.
        page.wait_for_function('h => innerHeight === h', arg=height)
        page.wait_for_timeout(350)
        presented(940, expected, 2)
    fill = page.locator('#fill-viewport')
    fill.click()
    presented(940, 1236, 1.5)
    fill.click()
    presented(940, 1200, 2)
    for width, scale in [(1596, 2), (1600, 2), (1604, 1.5)]:
        page.set_viewport_size(dict(width=width, height=800))
        presented(width, 756, scale)
        assert not fill.is_visible()
    page.set_viewport_size(dict(width=640, height=600))
    presented(640, 556, 2)
    page.wait_for_timeout(350)
    requests.clear()
    page.locator('#display-options').click()
    page.locator('#display-tools:popover-open').wait_for()
    assert page.locator('#display-tools').evaluate("""menu =>
        menu.scrollWidth <= menu.clientWidth && ['fit', 'resize', 'fixed-size-open'].every(id => {
            const rect = document.getElementById(id).getBoundingClientRect();
            return document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2)?.id === id;
        })""")
    page.screenshot(path=base/'display-menu.png', scale='css', clip=dict(x=0, y=0, width=640, height=190))
    page.keyboard.press('Escape')
    page.locator('#desktop canvas').first.focus()
    page.keyboard.press('Control+Alt+Shift+p')
    page.wait_for_function("() => document.activeElement.id === 'fit'")
    page.keyboard.press('Escape')
    page.locator('#display-tools').wait_for(state='hidden')
    page.wait_for_timeout(350)
    assert not requests, requests
    outputs['menu_output_requests'] = len(requests)
    page.locator('#display-options').click()
    page.locator('#fixed-size-open').click()
    page.locator('#fixed-width').fill('940')
    page.locator('#fixed-height').fill('888')
    page.locator('#fixed-size-apply').click()
    presented(940, 888, 2)
    assert not page.locator('#resize').is_checked()
    page.wait_for_timeout(350)
    requests.clear()
    page.set_viewport_size(dict(width=940, height=1280))
    page.wait_for_function('() => innerHeight === 1280 && innerWidth === 940')
    page.wait_for_timeout(500)
    presented(940, 888, 2)
    assert not fill.is_visible() and not requests, requests
    outputs['fixed_output_requests'] = len(requests)
    page.locator('#resize').check()
    presented(940, 1200, 2)
    page.remove_listener('request', request_seen)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--with-apps', action='store_true', help='enable XWayland and Fcitx and exercise X11 input')
    args = parser.parse_args()
    flags = ['--headless', '--desktop-preview', '--profile', 'release']
    if args.with_apps:
        flags.extend(['--with-xwayland', '--with-ime', '--with-x11-ime'])
    base = Path(tempfile.mkdtemp(prefix='preview-sharpness-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'live'
    home.mkdir()
    result = dict(passed=False)
    try:
        with launch(run, home, None, demo=False, remote=True,
                    extra_args=flags) as (_, session), sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
            try:
                # Open the exact user-facing link before any test overrides.
                page = browser.new_page(locale='zh-CN', viewport=dict(width=1120, height=800), device_scale_factor=2)
                link = run/'remote-url'
                assert link.stat().st_mode & 0o777 == 0o600
                page.goto(link.read_text().strip())
                page.locator('body.interactive-preview[data-state=connected]').wait_for(timeout=25000)
                assert page.locator('#preview-hd').is_checked()
                assert page.evaluate("!location.hash && !location.search.includes('token')")
                canvas = page.locator('#desktop canvas').first
                assert canvas.evaluate("c => getComputedStyle(c).cursor === 'default' && c.width === 2240")
                toolbar = page.locator('.actions').evaluate('''el => {
                    const bounds = el.getBoundingClientRect();
                    const end = document.querySelector('#disconnect').getBoundingClientRect();
                    return {width: el.clientWidth, content: el.scrollWidth,
                            disconnectVisible: end.width > 0 && end.left >= bounds.left && end.right <= bounds.right};
                }''')
                result['direct_toolbar'] = toolbar
                assert toolbar['disconnectVisible'] and toolbar['content'] == toolbar['width'], toolbar
                result['direct_hd'] = True
                check_fullscreen(page, canvas, result, base)
                check_cursor(page, canvas, session, run, home, result)
                if args.with_apps:
                    check_xwayland(page, session, home, result)
                    widths = result['toolbar_widths'] = {}
                    for width in (1081, 1120, 1200, 1280, 1366, 1440, 1499, 1500):
                        page.set_viewport_size(dict(width=width, height=800))
                        available, content = page.locator('.actions').evaluate(
                            'el => [el.clientWidth, el.scrollWidth]')
                        widths[width] = [available, content]
                        assert available == content, widths
                check_display_tools(page, result, base)
                page.close()
                for width, ratio, scale in [(2680, 2, 1), (1120, 1, 1), (1120, 2, 2)]:
                    page = browser.new_page(locale='zh-CN', viewport=dict(width=width, height=800), device_scale_factor=ratio)
                    case = result[f'{width}@{ratio}'] = {}
                    # A fast loopback connection is already lossless at 1x.
                    # Exercise the actual JPEG-to-lossless transition over a delayed socket.
                    url = link.read_text().strip()
                    with closing(FaultProxy(urlsplit(url).port, delay=.045, path='/websocket')) as proxy:
                        check(page, proxy.url(url), case, scale)
                        page.close()
            finally:
                browser.close()
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
