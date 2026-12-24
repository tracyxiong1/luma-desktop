"""Exercise the same GTK menu through X0tigervnc and direct Luma."""
import argparse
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


def visible_commands(trace, refs):
    """Match selected numbers against this session's stationary rows."""
    assert len(refs) == 16 and all(refs)
    # Edge rows can shift relative to the highlight. Search +/- five
    # vertical pixels, padding with the blue background's red value.
    def distance(glyph, ref):
        return min(sum(abs(a-b) for a,b in zip(glyph, ([0]*110+ref+[0]*110)[i:i+440]))
                   for i in range(0, 221, 22))

    visible = []
    for t, glyph in zip(trace['changes'], trace['glyphs'], strict=True):
        if not glyph:
            continue
        scores = sorted((distance(glyph, ref), i) for i,ref in enumerate(refs,1))
        error, command = scores[0]
        # Reject poor matches and ambiguous digits. This is a diagnostic,
        # not a proof of the compositor or viewer dropping a command.
        if error > 5000 or error >= .88 * scores[1][0]:
            continue
        if not visible or visible[-1][1] != command:
            visible.append([round(t), command, error])
    return visible


def wheel_pair(page, run, proxy, adapter, menu, window, original, box, x, y):
    socket = proxy.latest()
    sent = socket['sent_down']
    menus['start_motion'](adapter.canvas, box, x, y, False, fixed=True)
    motion = page.evaluate('window.menuMotion')
    inputs = motion['inputs']
    assert [dy for _,dy in inputs] == ([4]*48 + [-4]*48)*2 + [4]*24
    first, end = inputs[0][0], inputs[-1][0]
    times = [t for t, *_ in motion['frames'][1:] if first <= t <= end]
    gaps = sorted(b-a for a,b in zip(times,times[1:]))
    selection = menu()['selection']
    motion.update(box=box, selection=selection, received=socket['sent_down']-sent)
    (run/'motion.json').write_text(json.dumps(motion)+'\n')
    adapter.canvas.screenshot(path=run/'after.png')
    assert proxy.latest() is socket and gaps
    label = menu()['entries'][1]['children'][selection]['label']
    assert label.startswith('Command ')
    adapter.input('click', 1)
    wait(lambda: (w := window()) and w['id'] == original['id'] and
         w['title'] == 'GTK 4 command ' + label.split()[-1], 'parked click executes selected command')
    # Commands 02 onward are consecutive 32 px rows. The highlighted
    # row's shift on the screen accounts for partial travel between rows.
    initial, final = motion['frames'][0], motion['frames'][-1]
    assert selection >= 4 and all(22 <= f[2] <= 32 for f in (initial, final))
    travel = (selection-4)*32 + initial[1] - final[1]
    if run.name == 'luma':
        assert selection == 7 and abs(travel-96) <= 1, (selection, travel)
    return dict(command=label, travel_px=travel, first=times[0]-first, changes=len(times), longest=max(gaps),
                p95=gaps[int(.95*len(gaps))], duration=end-first, bytes=motion['received'],
                last_pixels=motion['frames'][-1][0]-end)


def measure(base, browser, name, wheel):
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
        adapter, menu, window, original, box, x, y = menus['open_menu'](page, run, control)
        if wheel:
            return wheel_pair(page, run, proxy, adapter, menu, window, original, box, x, y)
        page.keyboard.press('Home')
        wait(lambda: menu()['selection'] == 2, 'first command')
        page.wait_for_timeout(900)
        adapter.canvas.screenshot(path=run/'before.png')
        socket = proxy.latest()
        socket["delivery_trace"] = []
        sent = socket['sent_down']
        adapter.canvas.evaluate("""(c,b) => {
            const ctx = c.getContext('2d'), start = performance.now();
            let last;
            window.trace = {changes:[],keys:[],glyphs:[],epoch:Date.now()};
            // Sample the white command number inside the blue selection.
            window.commandGlyph = () => {
                const col = ctx.getImageData(b.x+b.width-42,b.y+50,1,b.height-57).data;
                const rows = [];
                for (let i=0;i<col.length;i+=4)
                    if (col[i+2]-col[i]>100 && col[i+2]>140) rows.push(i/4);
                if (rows.length<22 || rows.length>32 || rows.at(-1)-rows[0]>31) return null;
                const y = b.y+50+Math.round((rows[0]+rows.at(-1))/2);
                const data = ctx.getImageData(b.x+76,y-10,22,20).data;
                return Array.from(data.filter((v,i) => i%4===0));
            };
            addEventListener('keydown', e => trace.keys.push([performance.now()-start,e.key]), true);
            function sample() {
                const pixels = ctx.getImageData(b.x+24,b.y+50,122,b.height-57).data;
                let hash = 0;
                for (let i=0;i<pixels.length;i+=16) hash = (31*hash+pixels[i])|0;
                if (last !== undefined && hash !== last) {
                    trace.changes.push(performance.now()-start);
                    trace.glyphs.push(commandGlyph());
                }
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
        trace['delivery'] = [[round(us/1000-trace['epoch']), size]
                             for us,size in socket.pop('delivery_trace')]
        trace.update(selections=selections, box=box, received=socket['sent_down']-sent)
        (run/'motion.json').write_text(json.dumps(trace)+'\n')
        adapter.canvas.screenshot(path=run/'after.png')
        assert proxy.latest() is socket and len(trace['keys']) == 60
        expected = [*range(4,19), *range(17,3,-1), 2] * 2
        assert selections == expected, selections
        assert menu()['selection'] == 2, selections
        refs = [page.evaluate('commandGlyph()')]
        for selection in range(4,19):
            page.keyboard.press('ArrowDown')
            wait(lambda: menu()['selection'] == selection, 'reference selection')
            page.wait_for_timeout(320)
            refs.append(page.evaluate('commandGlyph()'))
        (run/'refs.json').write_text(json.dumps(refs)+'\n')
        visible = visible_commands(trace, refs)
        (run/'visible.json').write_text(json.dumps(visible)+'\n')
        page.keyboard.press('Home')
        wait(lambda: menu()['selection'] == 2, 'return to first command')
        page.keyboard.press('Enter')
        wait(lambda: (w := window()) and w['id'] == original['id'] and w['title'] == 'GTK 4 command 01', 'command')
        first, end = trace['keys'][0][0], trace['keys'][-1][0]
        active = [t for t in trace['changes'] if first <= t <= end]
        gaps = sorted(b-a for a,b in zip(active,active[1:]))
        ordered = [n for _, n, _ in visible] == [*range(2,17), *range(15,0,-1)] * 2
        return dict(recognized=len(visible), ordered=ordered, first=round(active[0]-first), changes=len(active), longest=round(max(gaps)),
                    p95=round(gaps[int(.95*len(gaps))]), duration=round(end-first), bytes=trace['received'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wheel', action='store_true', help='send identical four-pixel wheel steps')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='menu-pair-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
        results = {}
        for name in ('tiger','luma'):
            results[name] = measure(base, browser, name, args.wheel)
            print(name, results[name], flush=True)
        browser.close()
        assert abs(results['luma']['duration'] - results['tiger']['duration']) <= .05 * results['tiger']['duration']
        (base/'result.json').write_text(json.dumps(results,indent=2)+'\n')
