#!/usr/bin/env python3
"""Exercise a constrained direct preview and force connection loss on loopback."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import runpy
import tempfile
import time
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from network_fault import FaultProxy

ROOT = Path(__file__).resolve().parents[1]
launch = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))['launch']


def exercise(run, page, proxy, results):
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    url = (run/'remote-url').read_text().strip()
    started = time.monotonic()
    page.goto(proxy.url(url).replace('/#', '/?lite=1#'))
    connected = page.locator('body[data-state=connected]')
    connected.wait_for(timeout=20000)
    results['startup_s'] = time.monotonic() - started
    canvas = page.locator('#desktop canvas').first
    assert canvas.evaluate("c=>getComputedStyle(c).cursor === 'default' && c.width <= innerWidth")
    first = proxy.latest()
    results['initial_bytes'] = first['sent_down']
    assert 'tight' in (run/'remote-exporter-1.log').read_text().lower()
    box = canvas.bounding_box()
    for i in range(120):
        page.mouse.move(box['x'] + 300 + abs(i % 60 - 30)*17, box['y'] + box['height'] - 36)
        page.wait_for_timeout(30)
    page.wait_for_timeout(700)
    assert first is proxy.latest() and connected.is_visible()
    results['motion_bytes'] = first['sent_down'] - results['initial_bytes']
    deadline = time.monotonic() + results['soak_seconds']
    sweeps = 0
    while time.monotonic() < deadline:
        for i in range(32):
            page.mouse.move(box['x'] + 300 + i*16, box['y'] + box['height'] - 36)
            page.wait_for_timeout(30)
        page.wait_for_timeout(1200)
        assert connected.is_visible() and first is proxy.latest()
        sweeps += 1
        if sweeps % 10 == 0:
            print('Dock sweeps on the same connection:', sweeps, flush=True)
    results['sweeps'] = sweeps
    page.locator('#preview-hd').check()
    page.wait_for_function('''() => {
        const c = document.querySelector('#desktop canvas');
        return document.body.dataset.state === 'connected' && c?.width === 2*innerWidth
            && getComputedStyle(c).cursor === 'default';
    }''', timeout=20000)
    results['hd_width'] = canvas.evaluate('c=>c.width')
    assert proxy.latest() is first
    # Blackhole the active connection. A fresh connection is allowed through.
    started = time.monotonic()
    first['blocked'].add('down')
    page.locator('body[data-state=retrying]').wait_for(timeout=9000)
    assert page.locator('#desktop').evaluate('el=>el.inert')
    connected.wait_for(timeout=12000)
    results['recovery_s'] = time.monotonic() - started
    first['blocked'].clear()
    assert page.locator('#preview-hd').is_checked()
    assert canvas.evaluate('c=>c.width') == results['hd_width']
    box = canvas.bounding_box()
    second = proxy.latest()
    assert second is not first
    # A click after recovery must affect the actual desktop.
    page.mouse.click(box['x']+26, box['y']+14)
    page.wait_for_function("""() => {
        const c = document.querySelector('#desktop canvas');
        return c.getContext('2d').getImageData(76, 110, 1, 1).data[0] > 135;
    }""", timeout=5000)
    page.keyboard.press('Escape')
    second['blocked'].add('down')
    page.locator('body[data-state=retrying]').wait_for(timeout=9000)
    page.locator('#disconnect').click()
    second['blocked'].clear()
    page.wait_for_timeout(2500)
    assert page.locator('body[data-state=disconnected]').is_visible()
    assert len([c for c in proxy.connections if c['websocket']]) == 2
    assert not errors, errors
    results['cancelled'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--soak-seconds', type=int, default=0)
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='preview-recovery-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'live'
    home.mkdir(mode=0o700)
    results = dict(passed=False, soak_seconds=args.soak_seconds, rtt_ms=90, bits_per_second=4000000)
    try:
        with launch(run, home, None, demo=False, remote=True,
                    extra_args=['--headless', '--desktop-preview', '--profile', 'release']) as (_, session):
            results['core'] = session['compositor_build']['sha256']
            port = urlsplit((run/'remote-url').read_text().strip()).port
            with closing(FaultProxy(port, delay=.045, bits_per_second=4000000,
                                    path='/websocket')) as proxy, sync_playwright() as driver:
                browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
                try:
                    exercise(run, browser.new_page(viewport={'width': 1120, 'height': 800},
                                                   device_scale_factor=2), proxy, results)
                finally:
                    browser.close()
        results['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(results, indent=2)+'\n')
        print(results)


if __name__ == '__main__':
    main()
