#!/usr/bin/env python3
"""Sample GTK menu movement in the browser over a rate-limited desktop socket."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import runpy
import tempfile
import time
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from control_client import ControlClient
from network_fault import FaultProxy, viewer_url
from validation import wait
from validation_dock import activate_window
from validation_remote import ViewerInput

ROOT = Path(__file__).resolve().parents[1]
session = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def motion_gaps(motion, timeline):
    # Browser samples start before the first wheel event. The relay and
    # exporter clocks, by contrast, are relative to the first wheel event.
    origin = motion['inputs'][0][0]
    end = motion['inputs'][-1][0]
    times = [t for t, *_ in motion['frames'][1:] if t <= end]
    gaps = []
    for a, b in zip(times, times[1:]):
        start, stop = a - origin, b - origin
        samples = [(t, cost) for t, cost in motion['samples'] if a <= t <= b]
        exports = [t for t in timeline['exports'] if start < t <= stop]
        deliveries = [(t, n) for t, n in timeline['deliveries'] if start < t <= stop]
        gaps.append(dict(start_ms=start, duration_ms=b-a,
                         callback_gap_ms=max(y-x for (x, _), (y, _) in zip(samples, samples[1:])),
                         sample_cost_ms=max(cost for _, cost in samples),
                         unchanged_samples=len(samples)-2,
                         exports=len(exports),
                         delivery_bytes=sum(n for _, n in deliveries),
                         first_delivery_ms=round(deliveries[0][0]-start, 2) if deliveries else None))
    return sorted(gaps, key=lambda gap: gap['duration_ms'], reverse=True)[:5]


def open_menu(page, run, control, timing=None):
    def menu():
        return session['read'](run/'shell-state.json')['top_panel']['application_menu']

    def window():
        return next((w for w in control.state()['state']['windows']
                     if w['app_id'] == 'org.luma.Gtk4MenuProbe' and w['active']), None)

    adapter = ViewerInput(page)
    canvas = adapter.canvas
    page.wait_for_function("""() => {
        const c = document.querySelector('#desktop canvas');
        return c.width === 1280 && c.height === 800;
    }""")
    if not window():
        target = wait(lambda: next((w for w in control.state()['state']['windows']
                                    if w['app_id'] == 'org.luma.Gtk4MenuProbe'), None), 'mapped probe')
        activate_window(control, run, target['id'], adapter.input)
    original = wait(window, 'active GTK 4 menu probe')
    button = wait(lambda: menu()['visible'] and menu()['button'], 'exported menu button')
    if timing is not None:
        canvas.evaluate("""c => {
            window.menuOpen = {};
            c.addEventListener('mousedown', () => menuOpen.click = performance.now(),
                               {once:true, capture:true});
        }""")
    adapter.input('mousemove', button['x'] + button['width']/2, button['y'] + button['height']/2, 'click', 1)
    wait(lambda: menu()['opened'] and menu()['focused'], 'menu receives focus')
    page.keyboard.press('ArrowDown')
    wait(lambda: menu()['selection'] == 1, 'Commands selected')
    page.keyboard.press('ArrowRight')
    wait(lambda: menu()['title'] == 'Commands' and not menu()['preparing'], 'long submenu')
    box = wait(lambda: (b if (b := control.request('metrics').get('shell_popup_geometry'))
                        and b['height'] == 330 else None), 'scrollable popup')
    x, y = box['x'] + box['width']//2, box['y'] + 189
    if timing is not None:
        canvas.evaluate("""(c,b) => {
            const ctx = c.getContext('2d');
            const selected = () => {
                const column = ctx.getImageData(b.x+b.width-42,b.y+50,1,b.height-57).data;
                let n=0, sum=0;
                for (let i=0;i<column.length;i+=4) {
                    if (column[i+2]-column[i]>100 && column[i+2]>140) {
                        sum+=50+i/4; n++;
                    }
                }
                return n>=22 && n<=32 && Math.abs(sum/n-186)<2;
            };
            c.addEventListener('mousemove', () => {
                menuOpen.move = performance.now();
                menuOpen.preselected = selected();
                function sample() {
                    const now = performance.now();
                    if (selected()) menuOpen.shown = now;
                    else if (now-menuOpen.move < 6000) requestAnimationFrame(sample);
                }
                requestAnimationFrame(sample);
            }, {once:true, capture:true});
        }""", box)
    adapter.input('mousemove', x, y)
    wait(lambda: menu()['selection'] == 4, 'Command 02 selected')
    page.wait_for_timeout(900)
    if timing is not None:
        started = time.monotonic()
        page.wait_for_function('() => Number.isFinite(menuOpen.shown)', timeout=5000)
        timing['extra_open_ms'] = round((time.monotonic()-started)*1000)
        events = page.evaluate('menuOpen')
        assert not events['preselected'] and events['click'] < events['move'] <= events['shown'], events
        timing['click_to_highlight_ms'] = round(events['shown']-events['click'])
        timing['move_to_highlight_ms'] = round(events['shown']-events['move'])
    return adapter, menu, window, original, box, x, y


def start_motion(canvas, box, x, y, stall, fixed=False):
    canvas.evaluate("""(c, [box,x,y,stall,fixed]) => { window.menuMotion = (async () => {
        const ctx = c.getContext('2d'), rect = c.getBoundingClientRect();
        window.openingText = ctx.getImageData(box.x+24,box.y+50,122,box.height-57).data;
        const frames = [], inputs = [], samples = [];
        const start = performance.now(), epoch = Date.now();
        let prior = 0, previousHash;
        while (true) {
            await new Promise(requestAnimationFrame);
            const sampled = performance.now(), t = Math.round(sampled-start);
            // Two full round trips followed by a 96 px move to Command 05.
            const target = t < 3200 ? Math.round((800-Math.abs(t%1600-800))*.24)
                                    : Math.min(96,Math.round((t-3200)*.24));
            // Fixed mode preserves identical deltas across different render cadences.
            const dy = fixed ? (inputs.length >= 216 ? 0 : Math.floor(inputs.length/48)%2 ? -4 : 4)
                             : target-prior;
            if (dy) {
                c.dispatchEvent(new WheelEvent('wheel', {bubbles:true, deltaY:dy,
                    clientX:rect.x+x*rect.width/c.width, clientY:rect.y+y*rect.height/c.height}));
                inputs.push([t,dy]);
                prior += dy;
            }
            const column = ctx.getImageData(box.x+box.width-42,box.y+50,1,box.height-57).data;
            let sum=0, n=0;
            for (let i=0;i<column.length;i+=4) {
                if (column[i+2]-column[i]>100 && column[i+2]>140) {
                    sum += box.y+50+i/4-y;
                    n++;
                }
            }
            // Include text as well as the highlight to distinguish adjacent rows.
            const pixels = ctx.getImageData(box.x+24,box.y+50,122,box.height-57).data;
            let hash=0;
            for (let i=0;i<pixels.length;i+=16) hash = (31*hash+pixels[i])|0;
            if (hash !== previousHash) frames.push([t,n ? Math.round(sum/n) : null,n]);
            previousHash = hash;
            samples.push([t, Math.round((performance.now()-sampled)*10)/10]);
            // Observe the backlog beyond the last input. A fixed 4600 ms
            // cutoff can truncate a queue that takes over a second to drain.
            // Before a stall test, also observe a late launch repaint.
            if ((!fixed || inputs.length === 216) && t >= (stall ? 6200 : 4600) && (t - frames.at(-1)[0] >= 350 || t >= 8000))
                return {inputs,frames,samples,epoch,observed:t};
        }
    })(); }""", [box, x, y, stall, fixed])


def exercise(page, run, control, result, proxy):
    adapter, menu, window, original, box, x, y = open_menu(page, run, control)
    canvas = adapter.canvas
    assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
    socket = proxy.latest()
    socket['packet_times'] = []
    socket['delivery_trace'] = []
    result['popup'] = box
    start_motion(canvas, box, x, y, result['stall'])
    # Drain the 128-frame ring throughout the sweep, including reversals.
    samples = {}
    for _ in range(5):
        page.wait_for_timeout(900)
        trace = control.request('metrics')['frame_trace']
        samples.update((f['index'], f) for f in trace['samples'])
    assert sorted(samples) == list(range(1, trace['total'] + 1)), 'lost menu frames'
    trace['samples'] = [samples[i] for i in sorted(samples)]
    control.request('trace_frames', enabled=False)
    result['motion'] = page.evaluate('window.menuMotion')
    frames = result['motion']['frames']
    inputs = result['motion']['inputs']
    # Local clocks share a wall time. Relay reads/writes are TCP chunks,
    # not individual RFB frames. Keep only sizes and relative timestamps.
    origin = result['motion'].pop('epoch') + inputs[0][0]
    result['timeline'] = dict(
        packets=[[ms-origin, direction, size] for ms, direction, size in socket.pop('packet_times')],
        deliveries=[[round(us/1000-origin, 2), size] for us, size in socket.pop('delivery_trace')],
        exports=[round((trace['session_epoch_us']+f['start_us']+f['total_us'])/1000-origin, 2)
                 for f in trace['samples'] if 'headless_export' in f])
    result['largest_gaps'] = motion_gaps(result['motion'], result['timeline'])
    result['scroll_bytes'] = sum(size for _, size in result['timeline']['deliveries'])
    # Include the final repaint. Re-encoding the entire translucent menu
    # on each move previously cost more than a megabyte at this viewport.
    assert result['scroll_bytes'] < 768 * 1024, 'excessive menu traffic'
    assert sum(dy for _, dy in inputs) == 96
    assert sum(abs(dy) for _, dy in inputs) >= 800
    assert all(offset is not None and abs(offset) <= 17 and 22 <= rows <= 32
               for _, offset, rows in frames), 'highlight outside the parked pointer row'
    # The first sample is the stationary baseline. Report the initial round
    # trip separately and exclude any later JPEG refinement from motion.
    times = [t for t, _, _ in frames[1:] if t <= inputs[-1][0]]
    assert len(times) >= 10, 'too few distinct updates'
    gaps = sorted(b-a for a, b in zip(times, times[1:]))
    result['interval_ms'] = dict(first=times[0]-inputs[0][0], p95=gaps[int(.95*len(gaps))],
                                 longest=max(gaps), tail=inputs[-1][0]-times[-1])
    # HD refinement can change glyph pixels after the highlight stops.
    # The final 96 px displacement is exactly three rows, so the selected
    # command must end at the original screen offset under the pointer.
    assert abs(frames[-1][1] - frames[0][1]) <= 1, frames[-1]
    moved = [b[0] for a, b in zip(frames, frames[1:]) if a[1] != b[1]]
    result['interval_ms']['highlight_settle'] = max(0, moved[-1] - inputs[-1][0])
    result['interval_ms']['last_pixels'] = max(0, frames[-1][0] - inputs[-1][0])
    assert result['motion']['observed'] - frames[-1][0] >= 350, 'menu did not settle'
    assert result['interval_ms']['highlight_settle'] < 500, 'queued motion after wheel release'
    wait(lambda: menu()['selection'] == 7, 'Command 05 after reversing scroll')
    adapter.canvas.screenshot(path=run/'settled-menu.png')
    if result['stall']:
        check_menu_stall(page, canvas, run, result, menu, proxy, socket, box, x, y)
    # Reverse by one row and click before a display round trip.
    if result['reverse_click']:
        result['click_delay_ms'] = canvas.evaluate("""(c, [x,y]) => {
            const rect = c.getBoundingClientRect();
            const pos = {bubbles:true, clientX:rect.x+x*rect.width/c.width,
                         clientY:rect.y+y*rect.height/c.height};
            const start = performance.now();
            c.dispatchEvent(new WheelEvent('wheel', {...pos, deltaY:-32}));
            c.dispatchEvent(new MouseEvent('mousedown', {...pos, buttons:1}));
            c.dispatchEvent(new MouseEvent('mouseup', pos));
            return performance.now()-start;
        }""", [x,y])
        command = '04'
    else:
        adapter.input('click', 1)
        command = '05'
    wait(lambda: (w := window()) and w['id'] == original['id'] and w['title'] == f'GTK 4 command {command}',
         f'parked pointer activates Command {command}')


def check_menu_stall(page, canvas, run, result, menu, proxy, socket, box, x, y):
    def scroll(dy):
        canvas.evaluate("""async (c,[x,y,dy]) => {
            const b = c.getBoundingClientRect();
            for (let i=0; i<24; i++) {
                c.dispatchEvent(new WheelEvent('wheel',{bubbles:true,deltaY:dy,
                    clientX:b.x+x*b.width/c.width,clientY:b.y+y*b.height/c.height}));
                await new Promise(done => setTimeout(done,20));
            }
        }""", [x,y,dy])

    # The initial launch preview can still contain JPEG pixels. Capture
    # both references after the timed sweep, with normal delivery.
    canvas.evaluate("""(c,b) => {
        const ctx = c.getContext('2d');
        window.menuText = () => ctx.getImageData(b.x+24,b.y+50,122,b.height-57).data;
        window.distance = (a,b) => a.reduce((s,v,i) => s+Math.abs(v-b[i]),0);
        window.menuEnd = menuText();
    }""", box)
    scroll(-4)
    page.wait_for_timeout(1000)
    assert menu()['selection'] == 4
    canvas.screenshot(path=run/'reference-menu.png')
    page.evaluate("""() => {
        window.menuStart = menuText();
        window.separation = distance(menuStart,menuEnd);
    }""")
    scroll(4)
    page.wait_for_timeout(1000)
    assert menu()['selection'] == 7
    # The highlight has the same height after three rows. Check the text
    # as well as the selection, before and after the link resumes.
    result['opening_diff'] = page.evaluate('distance(openingText,menuStart)')
    if result['mbps'] <= 2 or (not result['standard'] and result['mbps'] <= 4):
        assert result['opening_diff'] == 0, 'panel text still differs after 900 ms'
    result['text_distance'] = page.evaluate('separation')
    assert result['text_distance'] > 0
    for dy, selection, reference in [(-4, 4, 'menuStart'), (4, 7, 'menuEnd')]:
        if dy < 0:
            page.evaluate('window.beforeStall = menuText()')
            socket['delivery_trace'] = []
            socket['uplink_trace'] = []
            socket['blocked'].add('down')
        try:
            sent = socket['sent_down']
            scroll(dy)
            if dy < 0:
                page.wait_for_timeout(1000)
                result['queued_bytes'] = socket['queued_down']
                assert page.evaluate('distance(menuText(),beforeStall) === 0')
                assert result['queued_bytes'] and socket['sent_down'] == sent
                assert page.evaluate('distance(menuText(),menuEnd) < separation / 3')
                assert menu()['selection'] == selection
        finally:
            origin = time.time_ns() // 1000
            started = time.monotonic()
            socket['blocked'].discard('down')
        try:
            page.wait_for_function('ref => distance(menuText(),window[ref]) < separation / 3',
                                   arg=reference, timeout=4000)
        except Exception:
            result['actual'] = page.evaluate('''() => [document.body.dataset.state,
                distance(menuText(),menuStart), distance(menuText(),menuEnd)]''')
            result['selection'] = menu()['selection']
            canvas.screenshot(path=run/'failed-menu.png', timeout=2000)
            raise
        result[reference + '_catchup_ms'] = round((time.monotonic() - started) * 1000)
        assert menu()['selection'] == selection
        assert proxy.latest() is socket
        if dy < 0:
            result['resume'] = dict(origin_us=origin, **{
                key: [[round((t-origin)/1000, 2), size] for t, size in socket.pop(key)]
                for key in ('uplink_trace', 'delivery_trace')})
        # A recognizable row can still contain blurred glyphs or an old
        # preview. Compare with the same row under uninterrupted delivery.
        # Standard JPEG can differ across rectangle boundaries.
        if not result['standard']:
            page.wait_for_function('ref => distance(menuText(),window[ref]) === 0',
                                   arg=reference, timeout=4000)
            result[reference + '_exact_ms'] = round((time.monotonic() - started) * 1000)
        page.wait_for_timeout(800)
        diff = page.evaluate('ref => distance(menuText(),window[ref])', reference)
        result[reference + '_settled_diff'] = diff
        assert diff < result['text_distance'] / 3
        if not result['standard']:
            assert diff == 0, 'HD menu text changed after exact recovery'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mbps', type=int, default=4)
    parser.add_argument('--stall', action='store_true', help='pause the downlink during a three-row scroll')
    parser.add_argument('--standard', action='store_true')
    parser.add_argument('--reverse-click', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='viewer-menu-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir()
    result = dict(passed=False, stall=args.stall, mbps=args.mbps, standard=args.standard, reverse_click=args.reverse_click)
    try:
        with (session['launch'](run, home, None, demo=False, remote=True,
                               extra_args=['--headless', '--remote-fixed-size', '--desktop-preview',
                                           '--with-gtk4', '--profile', 'release']) as (_, live),
              ControlClient(live['runtime']) as control):
            url = (run/'remote-url').read_text().strip()
            with closing(FaultProxy(urlsplit(url).port, delay=.045, bits_per_second=args.mbps * 1000000,
                                    path='/websocket')) as proxy, sync_playwright() as driver:
                browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
                page = browser.new_page(viewport=dict(width=1280, height=896))
                sockets = []
                page.on('websocket', lambda ws: sockets.append(ws) if urlsplit(ws.url).path == '/websocket' else None)
                mode = 'low-bandwidth' if args.standard else 'hd'
                page.goto(viewer_url(proxy.url(url), mode))
                page.locator('body[data-state=connected]').wait_for(timeout=25000)
                exercise(page, run, control, result, proxy)
                assert len(sockets) == 1 and not sockets[0].is_closed()
                browser.close()
        transport = json.loads((run/'remote-transport.json').read_text())
        # Compare menu reuse against literal cache packets, excluding savings
        # from graphics probes that can run even when the menu is stationary.
        result['image_cache_saved'] = transport['image_cache_saved'] - transport['image_cache_pixel_saved']
        assert result['image_cache_saved'] > 0, 'repeated menu images did not reduce wire traffic'
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
