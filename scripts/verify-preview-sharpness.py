#!/usr/bin/env python3
"""Check a lossless refresh when the physical output cannot grow on a HiDPI screen."""
import json
from pathlib import Path
import runpy
import struct
import subprocess
import sys
from control_client import ControlClient
from validation import wait
import tempfile

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
launch = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))['launch']


def check(page, run, result, scale):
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
    url = (run/'remote-url').read_text().strip()
    page.goto(url.replace('?lite=1&hd=1#', '?lite=1#'))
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


def main():
    base = Path(tempfile.mkdtemp(prefix='preview-sharpness-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'live'
    home.mkdir()
    result = dict(passed=False)
    try:
        with launch(run, home, None, demo=False, remote=True,
                    extra_args=['--headless', '--desktop-preview', '--profile', 'release']) as (_, session), sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
            try:
                # Open the exact user-facing link before any test overrides.
                page = browser.new_page(viewport=dict(width=1120, height=800), device_scale_factor=2)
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
                check_cursor(page, canvas, session, run, home, result)
                page.close()
                for width, ratio, scale in [(2680, 2, 1), (1120, 1, 1), (1120, 2, 2)]:
                    page = browser.new_page(viewport=dict(width=width, height=800), device_scale_factor=ratio)
                    case = result[f'{width}@{ratio}'] = {}
                    check(page, run, case, scale)
                    page.close()
            finally:
                browser.close()
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
