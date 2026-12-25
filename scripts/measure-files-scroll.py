#!/usr/bin/env python3
"""Sample Files list movement in the browser over a rate-limited desktop socket."""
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
from network_fault import FaultProxy
from validation import wait
from validation_remote import ViewerInput

ROOT = Path(__file__).resolve().parents[1]
session = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def exercise(page, live, run, control, report, link):
    adapter = ViewerInput(page)
    canvas = adapter.canvas
    page.wait_for_function("""width => {
        const c = document.querySelector('#desktop canvas');
        return c?.width === width && c.height === 712;
    }""", arg=report['width'])
    desk = session['Desktop'](run, live, control, adapter)
    dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock' and w['visible'])
    buttons = session['read'](run/'shell-state.json')['switcher_ui']['dock_buttons']
    desk.click(dock, next(b['geometry'] for b in buttons if b['desktop_id'] == 'org.luma.Files.desktop'))
    window = wait(lambda: desk.window('org.luma.Files'), 'Files opens from Dock')

    def layout():
        return session['read'](run/'files-state.json')['ui']

    box = wait(lambda: (ui := layout()).get('visibleRows') and ui['listing'], 'Files listing')
    x, y = desk.hit_point(window, box)
    desk.send('mousemove', x, y)
    page.wait_for_timeout(2500)
    if report['probe_after_input']:
        assert page.evaluate("typeof window.probeAfterInput === 'function'")

    def clock_pixels():
        # Sample the minute digits on the settled 1x canvas, outside Files.
        return canvas.evaluate("""c => Array.from(c.getContext('2d')
            .getImageData(c.width-48, 8, 40, 24).data)""")

    if report["minute_rollover"]:
        page.wait_for_timeout(round((59 - time.time() % 60) % 60 * 1000))
        before_clock = clock_pixels()
    start = layout()['contentY']
    for delta in (12, -12):
        skipped = layout()["skippedScrollSnapshots"]
        if report["probe_after_input"]:
            for _ in range(100):
                if page.evaluate("window.probeReady()"):
                    break
                page.wait_for_timeout(50)
        link['uplink_trace'] = []
        link['delivery_trace'] = []
        before = control.request('metrics')['remote_pointer_redraw_requests']
        assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
        canvas.evaluate("""(c,[x,y,delta]) => { window.scrollResult = (async () => {
            const ctx = c.getContext('2d'), rect = c.getBoundingClientRect();
            const tail = [], inputs = [], changes = [], start = performance.now();
            let last, epoch;
            if (window.pullTrace) { window.pullTrace = []; window.decodedTrace = []; }
            for (;;) {
                await new Promise(requestAnimationFrame);
                const t = performance.now()-start;
                if (inputs.length < 120 && t >= inputs.length*17) {
                    if (!inputs.length) epoch = Date.now();
                    c.dispatchEvent(new WheelEvent('wheel',{bubbles:true,deltaY:delta,
                        clientX:rect.left+x*rect.width/c.width,clientY:rect.top+y*rect.height/c.height}));
                    if (!inputs.length && window.probeAfterInput) window.probeAfterInput();
                    inputs.push(t);
                }
                const data = ctx.getImageData(x-145,y-80,290,160).data;
                let hash = 0;
                for (let i=0;i<data.length;i+=16) hash = Math.imul(31,hash)+data[i]|0;
                if (last !== undefined && hash !== last) {
                    changes.push(t);
                    if (inputs.length===120) tail.push([t, data]);
                }
                last = hash;
                if (inputs.length===120 && t-inputs.at(-1)>1500) {
                    // The light fixture has dark glyphs on light rows. Compare
                    // ink independently of changes to hover fill or JPEG noise.
                    const ink = [];
                    for (let i=0;i<data.length;i+=4) if (data[i]<100) ink.push(i);
                    const matches = tail.map(([at, pixels]) => [
                        Math.round(at-inputs.at(-1)),
                        ink.filter(i => pixels[i]<140).length/ink.length
                    ]);
                    return {decoded:window.decodedTrace,pulls:window.pullTrace,epoch,inputs,changes,matches,ink:ink.length};
                }
            }
        })(); }""", [x,y,delta])
        page.wait_for_timeout(1800 if report["trace_pulls"] else 500)
        metrics = control.request('metrics')
        control.request('trace_frames', enabled=False)
        trace = page.evaluate('window.scrollResult')
        trace['early_redraws'] = metrics['remote_pointer_redraw_requests'] - before
        trace['frames'] = metrics['frame_trace']
        samples = trace['frames']['samples']
        # Only count the first exported application commit after an empty
        # redraw. Backpressure skips belong to a different scheduling path.
        trace['after_empty_wait_us'] = [
            frame['oldest_commit_wait_us'] for previous, frame in zip(samples, samples[1:])
            if previous.get('headless_skip') == 'no_damage' and frame.get('headless_export')
            and frame['surface_commits'].get('application')
            and frame.get('oldest_commit_wait_us') is not None
        ]
        inputs, changes = trace['inputs'], trace['changes']
        for key in ('uplink_trace', 'delivery_trace'):
            trace[key] = [[round(t/1000-trace['epoch'], 2), size]
                          for t, size in link.pop(key) if 0 <= t/1000-trace['epoch'] < inputs[-1]-inputs[0]+500]
        active = [t for t in changes if t <= inputs[-1]]
        gaps = sorted(b-a for a,b in zip(active, active[1:]))
        # Count downstream bytes after the gateway's image cache. Include
        # the last input's response but exclude the later idle refinement.
        cutoff = inputs[-1] - inputs[0] + 300
        trace['delivery'] = dict(
            window_ms=round(cutoff, 2),
            bytes=sum(size for at, size in trace['delivery_trace'] if at < cutoff),
            active_changes=len(active),
            gaps_over_50ms=sum(gap > 50 for gap in gaps),
        )
        settled_ui = layout()
        trace.update(delta=delta, offset=settled_ui["contentY"]-start,
                     skipped_snapshots=settled_ui["skippedScrollSnapshots"]-skipped)
        report['runs'].append(trace)
        assert (trace["skipped_snapshots"] > 0) == report["settled_log"], "unexpected snapshot mode"
        if report['minute_rollover'] and delta > 0:
            after_clock = clock_pixels()
            trace['clock_changed_pixels'] = sum(
                abs(a - b) > 32 for a, b in zip(before_clock[::4], after_clock[::4]))
            assert trace['clock_changed_pixels'] >= 5, 'minute digits did not visibly update'
        assert trace['ink'] > 100, 'sample missed the list text'
        matches = trace['matches']
        settled = next(at for i,(at,_) in enumerate(matches)
                       if all(score >= .95 for _,score in matches[i:]))
        assert gaps, 'no visible scrolling'
        trace['ms'] = dict(ink_settle=settled, first=round(active[0]-inputs[0]), p95=round(gaps[int(.95*len(gaps))]),
                           longest=round(gaps[-1]), tail=round(changes[-1]-inputs[-1]))
        print(delta, trace['offset'], trace['ms'], trace['delivery'], flush=True)
        assert abs(trace['offset'] - (1440 if delta > 0 else 0)) <= 1

    # Keep pushing past the first row. The visible text must return while
    # the wheel is still sending outward momentum, not only after release.
    edge_probe = """async (c,[x,y,step]) => {
        const ctx = c.getContext('2d'), rect = c.getBoundingClientRect();
        const read = () => ctx.getImageData(x-145,y-80,290,160).data;
        const before = read(), ink = [], samples = [];
        for (let i=0; i<before.length; i+=4) if (before[i]<100) ink.push(i);
        if (ink.length<100) throw Error('missing reference text');
        // Match the original glyphs anywhere within the Files stretch
        // limit. Exact-position overlap can fall to zero during a bounce.
        const frames = [], stride = 290 * 4;
        const inner = ink.filter(i => i >= 10*stride && i < 150*stride);
        if (inner.length < 100) throw Error('missing inner reference text');
        let frame;
        const track = at => {
            const pixels = read();
            let matched = 0, shift = 0;
            for (let dy=-10; dy<=10; dy++) {
                let count = 0;
                for (const i of inner) if (pixels[i+dy*stride] < 140) count++;
                if (count > matched) { matched = count; shift = dy; }
            }
            frames.push([at, shift, matched/inner.length]);
            frame = requestAnimationFrame(track);
        };
        frame = requestAnimationFrame(track);
        for (let n=0; n<48; n++) {
            c.dispatchEvent(new WheelEvent('wheel',{bubbles:true,deltaY:-step,
                clientX:rect.left+x*rect.width/c.width,clientY:rect.top+y*rect.height/c.height}));
            await new Promise(resolve=>setTimeout(resolve,24));
            const pixels = read();
            samples.push(ink.filter(i=>pixels[i]<140).length/ink.length);
        }
        const after = [];
        for (let n=0; n<12; n++) {
            await new Promise(resolve=>setTimeout(resolve,100));
            const pixels = read();
            after.push(ink.filter(i=>pixels[i]<140).length/ink.length);
        }
        cancelAnimationFrame(frame);
        return {samples, after, frames};
    }"""
    for key, step in (("edge_ink", 12), ("fine_edge_ink", 2), ("bottom_edge_ink", -2)):
        if step < 0:
            desk.click(window, box)
            desk.send("key", "End")
            wait(lambda: layout()["contentY"] > 1440, "End reaches the last page")
            page.wait_for_timeout(700)
            report["bottom_offset"] = layout()["contentY"]
        if key == "fine_edge_ink":
            time.sleep(.2)  # Start a new gesture after the momentum tail.
        link['delivery_trace'] = []
        result = canvas.evaluate(edge_probe, [x, y, step])
        frames = report[key + '_frames'] = result['frames']
        samples = report[key] = result['samples']
        report[key + '_after'] = result['after']
        report[key + '_bytes'] = sum(size for _, size in link['delivery_trace'])
        print(key, min(samples), min(samples[-5:]), result['after'][-1], flush=True)
        assert frames and min(score for _, _, score in frames) >= .90, (key, 'missing or displaced text')
        assert min(samples) < .9 and min(samples[-5:]) >= .95, (key, samples)
        assert min(result['after'][-5:]) >= .95, (key, result['after'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minute-rollover", action="store_true", help="scroll across a panel clock change")
    parser.add_argument('--fixed-scroll-timer', action='store_true',
                        help='compare a 16 ms active pixel scroll timer in the isolated viewer')
    parser.add_argument('--trace-pulls', action='store_true', help='record viewer pull scheduling during input')
    parser.add_argument('--settled-log', action='store_true',
                        help='skip periodic Files snapshots while the listing offset changes')
    parser.add_argument('--mbps', type=float, default=2)
    parser.add_argument('--probe-after-input', action='store_true',
                        help='make an idle graphics check due just after the first wheel event')
    parser.add_argument('--width', type=int, choices=(700,804), default=804)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'),
                        help='launch a validated release with its unmodified viewer')
    args = parser.parse_args()
    if args.fixed_scroll_timer:
        args.trace_pulls = True
    if args.installed_bundle and (args.trace_pulls or args.probe_after_input):
        parser.error('viewer instrumentation requires a workspace run')
    base = Path(tempfile.mkdtemp(prefix='files-scroll-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir()
    for n in range(160):
        (home/f'Project review {n:03d}.txt').touch()
    report = dict(passed=False, settled_log=args.settled_log, minute_rollover=args.minute_rollover, width=args.width, trace_pulls=args.trace_pulls,
                  fixed_scroll_timer=args.fixed_scroll_timer, probe_after_input=args.probe_after_input, mbps=args.mbps, runs=[])
    try:
        launch = session['launch']
        if args.installed_bundle:
            product, bundle, launch = session['installed_launch'](*args.installed_bundle)
            report['installed_bundle'] = {k: bundle[k] for k in ('name', 'commit', 'profile')}
        with (launch(run, home, None, demo=False, remote=True,
                     extra_env={'LUMA_FILES_SETTLED_SCROLL_LOG': '1' if args.settled_log else '0'},
                     extra_args=['--headless', '--desktop-preview', '--profile', 'release']) as (_,live),
              ControlClient(live['runtime']) as control):
            if args.installed_bundle:
                assert Path('/proc', str(live['shell_pid']), 'cwd').resolve(strict=True) == product
            url = (run/'remote-url').read_text().strip()
            with closing(FaultProxy(urlsplit(url).port, delay=.045, bits_per_second=round(args.mbps*1e6),
                                    path='/websocket')) as proxy, sync_playwright() as driver:
                browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
                page = browser.new_page(viewport=dict(width=args.width, height=852))
                if args.trace_pulls or args.probe_after_input:
                    source = (ROOT/'remote/viewer.js').read_text()
                if args.fixed_scroll_timer:
                    timer = 'fastScroll ? 16 : 32'
                    assert source.count(timer) == 1
                    source = source.replace(timer,
                        '(fastScroll || carry?.scrolling && now - carry.time < 120) ? 16 : 32')
                if args.trace_pulls:
                    decoded = 'this.health?.frameDecoded(fullFrame);'
                    assert source.count(decoded) == 1
                    source = source.replace(decoded, '''
                        window.decodedTrace?.push({at:Date.now(), bytes:this.health?.receivedBytes,
                            fragmentMs:this.lastFragmentMs});
                    ''' + decoded)
                    marker = 'this.motionTimer = setTimeout(pull, delay);'
                    assert source.count(marker) == 1
                    source = 'window.pullTrace = [];\n' + source.replace(marker, '''
                        window.pullTrace.push({at:Date.now(), delay, draining:!!draining,
                            pending:!!this._display.pending(), decoding:!!this.frameStart,
                            slow:now < this.slowFrameUntil});
                    ''' + marker)
                if args.probe_after_input:
                    source += """
                        window.probeReady = () => rfb.health.framePending === null;
                        window.probeAfterInput = () => {
                            const health = rfb.health;
                            if (health.framePending !== null) throw Error('probe already pending');
                            health.nextFrameProbe = performance.now();
                            health.tick();
                        };
                    """
                if args.trace_pulls or args.probe_after_input:
                    page.route('**/viewer.js*', lambda route: route.fulfill(
                        content_type='application/javascript', body=source))
                page.goto(urlsplit(proxy.url(url))._replace(query='lite=1').geturl())
                page.locator('body[data-state=connected]').wait_for(timeout=25000)
                exercise(page, live, run, control, report, proxy.latest())
                assert sum(c['websocket'] for c in proxy.connections) == 1
                browser.close()
        report['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')


if __name__ == '__main__':
    main()
