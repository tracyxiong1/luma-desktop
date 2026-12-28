"""Exercise the same GTK menu or Dock through X0tigervnc and direct Luma."""
import argparse
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import runpy
import secrets
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from control_client import ControlClient
from network_fault import FaultProxy, viewer_url
from validation import wait
from validation_remote import ViewerInput

ROOT = Path(__file__).resolve().parents[1]
helpers = runpy.run_path(str(ROOT/'scripts/measure-preview-scroll.py'))
menus = runpy.run_path(str(ROOT/'scripts/verify-viewer-menu-scroll.py'))


def connect(stack, page, live, run, tiger, bps):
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
    proxy = stack.enter_context(closing(FaultProxy(web, delay=.045, bits_per_second=bps, path=path)))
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
            client.addEventListener('connect', () => document.body.dataset.state = 'connected');
            client.addEventListener('disconnect', () => document.body.dataset.state = 'disconnected');
        }""", password)
    else:
        page.goto(viewer_url(proxy.url(url), 'hd'))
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


def first_highlight_shift(motion):
    # Refinement can change the text hash without moving the selection.
    # A whole-row jump can also leave the center unchanged, so keep both metrics.
    first, end = motion['inputs'][0][0], motion['inputs'][-1][0]
    center = motion['frames'][0][1]
    return next((t-first for t, offset, rows in motion['frames'][1:]
                 if first <= t <= end and 22 <= rows <= 32 and abs(offset-center) >= 3), None)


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
    wait(lambda: not menu()['opened'] and (w := window()) and w['id'] == original['id'] and
         w['title'] == 'GTK 4 command ' + label.split()[-1], 'parked click executes selected command')
    # Commands 02 onward are consecutive 32 px rows. The highlighted
    # row's shift on the screen accounts for partial travel between rows.
    initial, final = motion['frames'][0], motion['frames'][-1]
    assert selection >= 4 and all(22 <= f[2] <= 32 for f in (initial, final))
    travel = (selection-4)*32 + initial[1] - final[1]
    if run.name == 'luma':
        assert selection == 7 and abs(travel-96) <= 1, (selection, travel)
    return dict(command=label, travel_px=travel, first=times[0]-first,
                first_highlight_shift_ms=first_highlight_shift(motion), changes=len(times), longest=max(gaps),
                p95=gaps[int(.95*len(gaps))], duration=end-first, bytes=motion['received'],
                last_pixels=motion['frames'][-1][0]-end)


def dock_pair(page, run, proxy, control):
    def ui():
        return menus['session']['read'](run/'shell-state.json')['switcher_ui']

    adapter = ViewerInput(page)
    panel = next(w for w in control.state()['state']['windows'] if w['shell_panel'] == 'dock' and w['visible'])
    view = ui()
    assert view['dock_magnification']
    offset = panel['geometry_offset']

    def center(app):
        box = next(b['geometry'] for b in view['dock_buttons'] if b['desktop_id'] == f'org.luma.{app}.desktop')
        return round(panel['x'] - offset['x'] + box['x'] + box['width']/2), round(panel['y'] - offset['y'] + box['y'] + box['height']/2)
    left, y = center('Files')
    right, _ = center('Settings')
    adapter.input('mousemove', left, y-180)
    page.wait_for_timeout(700)
    socket = proxy.latest()
    sent = socket['sent_down']
    adapter.canvas.evaluate("""(c,[left,right,y]) => {
        const ctx = c.getContext('2d'), start = performance.now();
        const rect = c.getBoundingClientRect();
        window.trace = {changes:[],moves:[],labels:[]};
        const move = e => trace.moves.push([performance.now()-start,
            Math.round((e.clientX-rect.x)*c.width/rect.width)]);
        c.addEventListener('mousemove',move,true);
        function hash(top,height) {
            const data = ctx.getImageData(left-40,top,right-left+80,height).data;
            let value=0;
            for (let i=0;i<data.length;i+=16)
                value = Math.imul(31,value)+(data[i]<<16|data[i+1]<<8|data[i+2])|0;
            return value;
        }
        // Compare the final label with earlier samples on this same canvas.
        // JPEG refinement can change a label that is already readable.
        const patches = [];
        const patch = () => ctx.getImageData(right-52,y-77,104,20).data;
        window.finishDock = () => {
            c.removeEventListener('mousemove',move,true);
            delete window.finishDock;
            cancelAnimationFrame(requestId);
            const ref = patch();
            let ink=0, paper=0;
            for (let i=0;i<ref.length;i+=4) {
                if (ref[i]<90) ink++;
                if (ref[i]>170) paper++;
            }
            trace.hintContrast = {ink,paper};
            trace.hintErrors = patches.map(([t,p]) => {
                let error=0;
                for (let i=0;i<p.length;i+=4) error+=Math.abs(ref[i]-p[i]);
                return [t,error/(p.length/4)];
            });
            return trace;
        };
        let icon, hint;
        function sample() {
            const t=performance.now()-start, a=hash(y-20,36), b=hash(y-92,30);
            if (icon !== undefined && icon !== a) trace.changes.push(t);
            if (hint !== undefined && hint !== b) trace.labels.push(t);
            if (trace.moves.length && trace.moves.at(-1)[1] >= right-50)
                patches.push([t,patch()]);
            icon=a; hint=b;
            window.requestId=requestAnimationFrame(sample);
        }
        sample();
    }""", [left,right,y])
    path = [round(left+(right-left)*i/36) for i in range(37)]
    points = path + path[-2::-1] + path[1:] + path[-2::-1] + path[1:]
    rect = adapter.canvas.bounding_box()
    start = time.monotonic()
    for i, x in enumerate(points):
        time.sleep(max(0, start + i/30 - time.monotonic()))
        page.mouse.move(rect['x'] + x*rect['width']/1280, rect['y'] + y*rect['height']/800)
    page.wait_for_timeout(2000)
    trace = page.evaluate('finishDock()')
    hint = ui()['dock_name_hint']
    trace.update(hint=hint, received=socket['sent_down']-sent, y=y)
    (run/'motion.json').write_text(json.dumps(trace)+'\n')
    adapter.canvas.screenshot(path=run/'after.png')
    assert proxy.latest() is socket and hint.get('text') == 'System Settings' and hint.get('name_presented'), hint
    assert [x for _,x in trace['moves']] == points
    assert trace['hintContrast']['ink'] > 100 and trace['hintContrast']['paper'] > 1000
    first, end = trace['moves'][0][0], trace['moves'][-1][0]
    active = [t for t in trace['changes'] if first <= t <= end]
    gaps = sorted(b-a for a,b in zip(active,active[1:]))
    # Keep the first two seconds visible even when later sweeps are smooth.
    early = [t for t in active if t < first + 2000]
    early_gaps = [b-a for a,b in zip(early, early[1:])]
    turns = [trace['moves'][i][0] for i in range(37, len(points), 36)]
    # An update coinciding with a turn is still from the preceding sweep.
    # Measure gaps around the expected response, not latency of an individual input.
    turn_gaps = [round(max(b-a for a,b in zip(active,active[1:])
                           if a < turn+300 and b >= turn+90)) for turn in turns]
    # Require a sustained match, including the last 350 ms of observation.
    errors = [(t,e) for t,e in trace['hintErrors'] if t >= end]
    last_miss = max((i for i,(_,e) in enumerate(errors) if e > 12), default=-1)
    matched = errors[last_miss+1][0]
    assert errors[-1][0]-matched >= 350
    return dict(first_2s_changes=len(early), first_2s_max_gap_ms=round(max(early_gaps)) if early_gaps else None,
                path=[left,right,y], turn_gaps=turn_gaps, hint_match=round(matched-end), first=round(active[0]-first), changes=len(active),
                longest=round(max(gaps)), p95=round(gaps[int(.95*len(gaps))]),
                duration=round(end-first), bytes=trace['received'],
                hint_tail=round(trace['labels'][-1]-end))


def mixed_session(page, run, proxy, control, cycles):
    recovery = runpy.run_path(str(ROOT/'scripts/verify-preview-recovery.py'))
    first = proxy.latest()
    started = time.monotonic()
    report = dict(cycles=[], idle_s=30, passed=False)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))

    def checkpoint(phase):
        if run.name == 'luma':
            recovery['sample_preview'](run, report, phase)
        report['seconds'] = round(time.monotonic()-started, 2)
        report['sockets'] = sum(c['websocket'] for c in proxy.connections)
        assert report['sockets'] == 1 and proxy.latest() is first
        assert page.locator('body[data-state=connected]').is_visible() and not errors, errors

    try:
        checkpoint('connected')
        for i in range(cycles):
            recovery['vary_link'](first, i)
            row = dict(bps=first['bits_per_second'])
            report['cycles'].append(row)
            for action in ('dock','wheel'):
                folder = run/f'{i+1}-{action}'
                folder.mkdir()
                if action == 'dock':
                    row[action] = dock_pair(page, run, proxy, control)
                else:
                    before = first['sent_down']
                    target = menus['open_menu'](page, run, control, timing=row)
                    row['open_bytes'] = first['sent_down']-before
                    row[action] = wheel_pair(page, run, proxy, *target)
                for file in ('motion.json', 'after.png'):
                    (run/file).rename(folder/file)
                checkpoint(folder.name)
                if action == 'dock' and i == cycles-1:
                    page.wait_for_timeout(report['idle_s']*1000)
                    checkpoint('after_idle')
            print(i+1, row, flush=True)
        report['passed'] = True
        return report
    finally:
        (run/'mixed.json').write_text(json.dumps(report, indent=2)+'\n')


def measure(base, browser, name, wheel, dock, cycles, bps):
    tiger = name == 'tiger'
    home, run = base/(name+'-home'), base/name
    home.mkdir()
    with ExitStack() as stack:
        _, live = stack.enter_context(menus['session']['launch'](run, home, None, demo=False, remote=not tiger,
            extra_args=([] if tiger else ['--headless', '--remote-fixed-size'])
                       + ['--desktop-preview','--with-gtk4','--profile','release']))
        control = stack.enter_context(ControlClient(live['runtime']))
        page = browser.new_page(viewport=dict(width=1280,height=896))
        stack.callback(page.close)
        proxy = connect(stack, page, live, run, tiger, bps)
        if cycles:
            return mixed_session(page, run, proxy, control, cycles)
        if dock:
            return dock_pair(page, run, proxy, control)
        opening = dict(bps=bps)
        adapter, menu, window, original, box, x, y = menus['open_menu'](page, run, control, timing=opening)
        if wheel:
            return dict(opening=opening, **wheel_pair(page, run, proxy, adapter, menu, window, original, box, x, y))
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
        return dict(opening=opening, recognized=len(visible), ordered=ordered, first=round(active[0]-first), changes=len(active), longest=round(max(gaps)),
                    p95=round(gaps[int(.95*len(gaps))]), duration=round(end-first), bytes=trace['received'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dock', action='store_true', help='sweep from Files to Settings and back')
    mode.add_argument('--wheel', action='store_true', help='send identical four-pixel wheel steps')
    mode.add_argument('--mixed-cycles', type=int, default=0, help='repeat Dock and menu gestures on one direct connection')
    parser.add_argument('--compare-mixed', action='store_true', help='also run the mixed cycles through TigerVNC')
    parser.add_argument('--kbps', type=int, default=4000, help='initial downstream bandwidth in kbit/s')
    args = parser.parse_args()
    if args.compare_mixed and not args.mixed_cycles:
        parser.error('--compare-mixed requires --mixed-cycles')
    if args.kbps <= 0:
        parser.error('expected positive bandwidth')
    if args.mixed_cycles < 0:
        parser.error('expected a positive cycle count')
    base = Path(tempfile.mkdtemp(prefix='menu-pair-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
        results = {}
        for name in (('luma',) if args.mixed_cycles and not args.compare_mixed else ('tiger','luma')):
            results[name] = measure(base, browser, name, args.wheel, args.dock, args.mixed_cycles, args.kbps * 1000)
            if not args.mixed_cycles:
                print(name, results[name], flush=True)
        browser.close()
        if args.compare_mixed:
            for tiger, luma in zip(results['tiger']['cycles'], results['luma']['cycles'], strict=True):
                assert tiger['bps'] == luma['bps'] and tiger['dock']['path'] == luma['dock']['path']
                for action in ('dock', 'wheel'):
                    duration = tiger[action]['duration']
                    assert abs(luma[action]['duration'] - duration) <= .05 * duration
        if args.dock:
            assert results['luma']['path'] == results['tiger']['path']
        if not args.mixed_cycles:
            assert abs(results['luma']['duration'] - results['tiger']['duration']) <= .05 * results['tiger']['duration']
        (base/'result.json').write_text(json.dumps(results,indent=2)+'\n')
