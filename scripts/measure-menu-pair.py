"""Exercise the same GTK menu through X0tigervnc and direct Luma."""
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import runpy
import secrets
import subprocess
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from control_client import ControlClient
from network_fault import FaultProxy
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
helpers = runpy.run_path(str(ROOT/'scripts/measure-preview-scroll.py'))
menus = runpy.run_path(str(ROOT/'scripts/verify-viewer-menu-scroll.py'))


def connect(stack, page, live, run, tiger):
    if tiger:
        path = '/websockify'
        subprocess.run(['xdotool','windowfocus','--sync',str(live['host_window'])], check=True,
                       env=dict(os.environ, DISPLAY=live['display'], XAUTHORITY=live['xauthority']))
        private = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        password = secrets.token_hex(4)
        secret = private/'pwd'
        secret.write_bytes(subprocess.check_output(['tigervncpasswd', '-f'], input=(password+'\n').encode()))
        log = stack.enter_context((run/'tiger.log').open('w'))
        vnc, web = helpers['port'](), helpers['port']()
        while web == vnc:
            web = helpers['port']()
        for cmd in [
            [ROOT/'.local/tiger-scrape/usr/bin/X0tigervnc', '-localhost', '-rfbport', str(vnc),
             '-SecurityTypes', 'VncAuth', '-PasswordFile', secret],
            ['/usr/bin/websockify', '--web=/usr/share/novnc', f'127.0.0.1:{web}', f'127.0.0.1:{vnc}']
        ]:
            proc = subprocess.Popen(cmd, stdout=log, stderr=log,
                env=dict(os.environ, DISPLAY=live['display'], XAUTHORITY=live['xauthority']))
            stack.callback(helpers['stop'], proc)
        page.wait_for_timeout(1000)
    else:
        path = '/websocket'
        url = (run/'remote-url').read_text().strip()
        web = urlsplit(url).port
    proxy = stack.enter_context(closing(FaultProxy(web, delay=.045, bits_per_second=4000000, path=path)))
    if tiger:
        page.goto(proxy.url('')+'core/')
        page.evaluate("""async password => {
            const RFB = (await import('/core/rfb.js')).default;
            const viewer = document.createElement('div');
            viewer.id = 'desktop';
            viewer.style.cssText = 'width:1280px;height:800px';
            document.body.replaceChildren(viewer);
            window.client = new RFB(viewer, 'ws://' + location.host + '/websockify',
                                    {credentials:{password}});
        }""", password)
    else:
        page.goto(proxy.url(url).replace('/#','/?lite=1&hd=1#'))
        page.locator('body[data-state=connected]').wait_for(timeout=25000)
    page.wait_for_function("document.querySelector('#desktop canvas')?.width === 1280")
    page.wait_for_timeout(3500)
    return proxy


def measure(base, browser, name):
    tiger = name == 'tiger'
    home, run = base/(name+'-home'), base/name
    home.mkdir()
    with ExitStack() as stack:
        _, live = stack.enter_context(menus['session']['launch'](run, home, None, demo=False, remote=not tiger,
            extra_args=([] if tiger else ['--headless']) + ['--desktop-preview','--with-gtk4','--profile','release']))
        control = stack.enter_context(ControlClient(live['runtime']))
        page = browser.new_page(viewport=dict(width=1280,height=896))
        stack.callback(page.close)
        proxy = connect(stack, page, live, run, tiger)
        adapter, menu, window, original, box, _, _ = menus['open_menu'](page, run, control)
        page.keyboard.press('Home')
        wait(lambda: menu()['selection'] == 2, 'first command')
        page.wait_for_timeout(900)
        adapter.canvas.screenshot(path=run/'before.png')
        socket = proxy.latest()
        sent = socket['sent_down']
        adapter.canvas.evaluate("""(c,b) => {
            const ctx = c.getContext('2d'), start = performance.now();
            let last;
            window.trace = {changes:[],keys:[]};
            addEventListener('keydown', e => trace.keys.push([performance.now()-start,e.key]), true);
            function sample() {
                const pixels = ctx.getImageData(b.x+24,b.y+50,122,b.height-57).data;
                let hash = 0;
                for (let i=0;i<pixels.length;i+=16) hash = (31*hash+pixels[i])|0;
                if (last !== undefined && hash !== last) trace.changes.push(performance.now()-start);
                last = hash;
                window.requestId = requestAnimationFrame(sample);
            }
            sample();
        }""", box)
        selections = []
        for key, count in [('ArrowDown', 15), ('ArrowUp', 15)]*2:
            for _ in range(count):
                page.keyboard.press(key)
                page.wait_for_timeout(80)
                selections.append(menu()['selection'])
        page.wait_for_timeout(2500)
        trace = page.evaluate('() => {cancelAnimationFrame(requestId);return trace}')
        trace.update(selections=selections, box=box, received=socket['sent_down']-sent)
        (run/'motion.json').write_text(json.dumps(trace)+'\n')
        adapter.canvas.screenshot(path=run/'after.png')
        assert proxy.latest() is socket and len(trace['keys']) == 60
        expected = [*range(4,19), *range(17,3,-1), 2] * 2
        assert selections == expected, selections
        assert menu()['selection'] == 2, selections
        page.keyboard.press('Enter')
        wait(lambda: (w := window()) and w['id'] == original['id'] and w['title'] == 'GTK 4 command 01', 'command')
        first, end = trace['keys'][0][0], trace['keys'][-1][0]
        active = [t for t in trace['changes'] if first <= t <= end]
        gaps = sorted(b-a for a,b in zip(active,active[1:]))
        return dict(first=round(active[0]-first), changes=len(active), longest=round(max(gaps)),
                    p95=round(gaps[int(.95*len(gaps))]), duration=round(end-first), bytes=trace['received'])


if __name__ == '__main__':
    base = Path(tempfile.mkdtemp(prefix='menu-pair-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
        results = {}
        for name in ('tiger','luma'):
            results[name] = measure(base, browser, name)
            print(name, results[name], flush=True)
        browser.close()
        assert abs(results['luma']['duration'] - results['tiger']['duration']) <= .05 * results['tiger']['duration']
        (base/'result.json').write_text(json.dumps(results,indent=2)+'\n')
