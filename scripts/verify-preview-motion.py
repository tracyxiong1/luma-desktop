#!/usr/bin/env python3
"""Measure visible changes during Dock hover, launcher and settings scrolling over delayed RFB."""
from contextlib import closing
import json
from pathlib import Path
import runpy
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from network_fault import FaultProxy

ROOT = Path(__file__).resolve().parents[1]
launch = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))['launch']


def measure(page, proxy, action):
    ws = proxy.latest()
    start = ws['sent_down']
    result = page.locator('#desktop canvas').first.evaluate("""(canvas, action) => new Promise(resolve => {
        const dock = action === 'dock', ctx = canvas.getContext('2d');
        const box = canvas.getBoundingClientRect(), start = performance.now();
        let previous, last = 0, next = 0, inputs = 0;
        const gaps = [];
        function tick() {
            const elapsed = performance.now() - start;
            if (elapsed >= 4000) {
                gaps.push(Math.round(elapsed - last));
                gaps.sort((a,b) => a-b);
                resolve({inputs, changes:gaps.length-1, p95_ms:gaps[Math.floor(gaps.length*.95)],
                         max_ms:gaps.at(-1)});
                return;
            }
            if (elapsed >= next) {
                next = elapsed + 22;
                inputs++;
                const options = {bubbles:true, clientX:box.x+310, clientY:box.y+370};
                if (dock) {
                    options.clientX = box.x + 60 + Math.abs(elapsed%2000 - 1000)*.51;
                    options.clientY = box.bottom - 35;
                    canvas.dispatchEvent(new MouseEvent('mousemove', options));
                } else {
                    options.deltaY = elapsed%1600 < 800 ? 18 : -18;
                    canvas.dispatchEvent(new WheelEvent('wheel', options));
                }
            }
            const row = dock ? ctx.getImageData(80,canvas.height-70,1100,1)
                             : ctx.getImageData(600,300,1,650);
            let hash = 0;
            for (let i=0; i<row.data.length; i+=4) hash = (31*hash + row.data[i]) | 0;
            if (previous !== undefined && previous !== hash) {
                gaps.push(Math.round(elapsed-last));
                last = elapsed;
            }
            previous = hash;
            requestAnimationFrame(tick);
        }
        tick();
    })""", action)
    result['bytes'] = ws['sent_down'] - start
    assert proxy.latest() is ws and result['changes'] > 5, result
    return result


def main():
    base = Path(tempfile.mkdtemp(prefix='preview-motion-', dir=ROOT/'.local/verification'))
    home, run = base/'home', base/'live'
    home.mkdir(mode=0o700)
    print(base, flush=True)
    with launch(run, home, None, demo=False, remote=True,
                extra_args=['--headless', '--desktop-preview', '--profile', 'release']):
        url = (run/'remote-url').read_text().strip()
        with closing(FaultProxy(urlsplit(url).port, delay=.045, bits_per_second=30000000,
                                path='/websocket')) as proxy, sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
            page = browser.new_page(viewport={'width': 640, 'height': 854}, device_scale_factor=2)
            page.goto(proxy.url(url).replace('/#', '/?lite=1&hd=1#'))
            page.locator('body[data-state=connected]').wait_for(timeout=25000)
            page.wait_for_timeout(1000)
            canvas = page.locator('#desktop canvas').first
            assert canvas.evaluate('c => c.width') == 1280
            box = canvas.bounding_box()
            results = {'dock': measure(page, proxy, 'dock')}
            page.wait_for_timeout(700)
            page.mouse.click(294, box['y'] + box['height'] - 35)
            page.mouse.move(310, box['y'] + 370)
            page.wait_for_timeout(1500)
            results['launcher'] = measure(page, proxy, 'launcher')
            page.keyboard.press('Escape')
            page.wait_for_timeout(800)
            page.mouse.click(232, box['y'] + box['height'] - 42)

            def settings_ready(section):
                for _ in range(100):
                    state = run/'display-settings.json'
                    if state.exists():
                        ui = json.loads(state.read_text()).get('ui', {})
                        if ui.get('native_focused') and ui.get('section') == section:
                            return ui
                    page.wait_for_timeout(100)
                raise AssertionError(f'Settings did not open {section}')

            settings_ready('displays')
            page.mouse.click(78, box['y'] + 167)
            settings_ready('appearance')
            page.mouse.move(310, box['y'] + 370)
            page.wait_for_timeout(900)
            results['appearance'] = measure(page, proxy, 'appearance')
            page.wait_for_timeout(1100)
            offset = settings_ready('appearance')['content_y']
            assert offset > 0, offset
            results['appearance']['final_offset'] = offset
            print(results)
            (base/'result.json').write_text(json.dumps(results, indent=2)+'\n')
            browser.close()


if __name__ == '__main__':
    main()
