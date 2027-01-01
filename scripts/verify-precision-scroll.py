#!/usr/bin/env python3
"""Local Luma precision-scroll diagnostic. Independent of peer scores and thresholds."""
import argparse
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
from queue import Queue
import re
import runpy
import subprocess
import tempfile
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
STEPS, STEP, PERIOD = 64, 24, 40
SIDEBAR = 176


class Guest:
    """Handshake over the fixture's loopback HTTP server, independent of the viewer link."""

    def __init__(self):
        self.command = None
        self.reports = Queue()

    def post(self, request):
        size = int(request.headers.get('Content-Length', 0))
        if not 0 < size < 65536:
            return request.send_error(400)
        report = json.loads(request.rfile.read(size))
        if report is not None:
            self.reports.put(report)
        reply = json.dumps(self.command).encode()
        request.send_response(200)
        request.send_header('Content-Type', 'application/json')
        request.send_header('Content-Length', str(len(reply)))
        request.end_headers()
        request.wfile.write(reply)

    def receive(self, seq, stage):
        report = self.reports.get(timeout=12)
        assert (report['seq'], report['stage']) == (seq, stage), report
        return report

    # The matched card page already records passive wheel and scroll events.
    # Slice them per gesture, independently of its debounced cumulative beacon.
    html = b"""<script>
    (async () => {
        const tick = ms => new Promise(resolve => setTimeout(resolve, ms));
        const post = async (data=null) => (await fetch('/luma/probe', {
            method:'POST', body:JSON.stringify(data), cache:'no-store'
        })).json();
        // Paint only two static marks in the gutter between the thumbnail
        // and the text. Neither the overlay nor a timer can move them. The
        // second mark enters at a different row after the 1,536 px trip.
        pane.style.position = 'relative';
        const origin = scrollPosition();
        for (const offset of [60, TRAVEL + 98]) {
            const mark = document.createElement('div');
            mark.style = 'position:absolute;left:148px;width:12px;height:18px;z-index:1;pointer-events:none;background:black';
            mark.style.top = (origin + offset - 9) + 'px';
            pane.append(mark);
        }
        let last = 0;
        while (true) {
            const command = await post();
            if (!command || command.seq === last) { await tick(90); continue; }
            const {seq, layers, phase} = command;
            last = seq;
            const overlay = document.createElement('div');
            overlay.style = 'position:fixed;inset:0;pointer-events:none;z-index:8000;background:#1a5864;opacity:.08';
            document.body.append(overlay);
            for (const opacity of [.18,.04,.21,.03]) {
                await tick(146);
                overlay.style.opacity = opacity;
            }
            await tick(148);
            overlay.remove();
            const paints = [];
            if (layers) {
                const canvas = document.createElement('canvas');
                canvas.style = 'position:fixed;inset:0;width:100%;height:100%;pointer-events:none;z-index:8400;opacity:.12';
                document.body.append(canvas);
                const g = canvas.getContext('2d', {alpha:false});
                const w = canvas.width = Math.round(innerWidth * devicePixelRatio);
                const h = canvas.height = Math.round(innerHeight * devicePixelRatio);
                const start = performance.now();
                requestAnimationFrame(function draw(t) {
                    if (performance.now() - start > 3650 + phase) { canvas.remove(); return; }
                    for (let i=0; i<layers; i++) {
                        const grad = g.createRadialGradient(w*.4,h*.4,0,w*(.52+.14*Math.cos(t/440)),h*.6,w*.8);
                        grad.addColorStop(0,'#38426e');
                        grad.addColorStop(.5,'#346f69');
                        grad.addColorStop(1,'#464969');
                        g.fillStyle = grad;
                        g.globalAlpha = 1/(1+i);
                        g.fillRect(0,0,w,h);
                    }
                    paints.push(Date.now());
                    requestAnimationFrame(draw);
                });
            }
            await tick(32);
            // Keep the page's cumulative sendBeacon payload bounded across
            // repeated trials. The preceding report has already been saved.
            if (!timer) wheel.length = positions.length = events.length = 0;
            const w0 = wheel.length, p0 = positions.length;
            let state = await post({seq,stage:'ready',at:Date.now(),start:scrollPosition(),dpr:devicePixelRatio});
            while (!state.finish) { await tick(90); state = await post(); }
            // Wait through a complete quiet beacon period after the viewer
            // reports release. A late wheel or scroll restarts this check.
            let quiet = false;
            for (let i=0; i<12 && !quiet; i++) {
                const n = positions.length, m = wheel.length;
                await tick(160);
                quiet = !timer && positions.length === n && wheel.length === m;
            }
            await post({seq,stage:'done',at:Date.now(),end:scrollPosition(),dpr:devicePixelRatio,
                        wheel:wheel.slice(w0),positions:positions.slice(p0),events:events.slice(p0),paints,quiet});
        }
    })();
    </script>""".replace(b'TRAVEL', str(STEPS * STEP).encode())


# Use the matched-pane detector installed by measure(). Keep an independent
# 650 x 304 CSS px reference for lossless return after each pair.
REFERENCE = """(canvas,[x,y]) => {
    const g = canvas.getContext('2d'), scale = canvas.width/1120;
    if (scale !== 2 || canvas.height !== 1408) throw Error('expected HD desktop');
    const read = () => new Uint32Array(g.getImageData((x-103)*scale,(y-106)*scale,650*scale,304*scale).data.buffer);
    const original = read();
    window.paneDiff = () => {
        const image = read();
        let diff = 0;
        for (let i=0; i<image.length; i++) diff += image[i] !== original[i];
        return diff;
    };
    window.watchPane = () => {
        const samples = [], detect = window.trackCardMotion(scale);
        // The crop starts at pane (10,42), within the header locator's
        // four-pixel grid. Read both mark centers from the same image.
        function brightness(image, y) {
            let total = 0;
            for (let j=-2; j<2; ++j)
                for (let i=-2; i<2; ++i)
                    total += image[4*((y*scale+j)*240*scale + 144*scale+i) + 1];
            return Math.round(total/16);
        }
        let frame, previous;
        function sample() {
            const t = Date.now();
            const pixels = g.getImageData((x-110)*scale,(y-110)*scale,240*scale,68*scale).data;
            let hash = 0;
            for (let i=0; i<pixels.length; i+=4) hash = (31*hash + pixels[i])|0;
            const peak = hash === previous ? 0 : detect(pixels);
            samples.push([t,Math.round(peak*100)/100,brightness(pixels,18),brightness(pixels,56)]);
            previous = hash;
            frame = requestAnimationFrame(sample);
        }
        sample();
        window.stopWatching = () => { cancelAnimationFrame(frame); return samples; };
    };
}"""

SCROLL = """async (canvas,[x,y,count,step,period]) => {
    const box = canvas.getBoundingClientRect(), inputs = [];
    const record = e => inputs.push([Date.now(),e.deltaMode,e.deltaY]);
    canvas.addEventListener('wheel',record,true);
    const start = performance.now();
    for (let i=0; i<count; i++) {
        const delay = start + i*period - performance.now();
        if (delay >= .5) await new Promise(resolve => setTimeout(resolve,delay));
        canvas.dispatchEvent(new WheelEvent('wheel',{bubbles:true,cancelable:true,
            clientX:box.left+x,clientY:box.top+y,deltaY:step}));
    }
    canvas.removeEventListener('wheel',record,true);
    return inputs;
}"""


def axis_events(wire):
    # Bind each vertical axis to its source on that pointer frame. Keep
    # the seat clock, not the arrival time of a buffered debug line.
    events, source = [], {}
    for pointer, op, args in re.findall(rb'wl_pointer[#@](\d+)\.(axis_source|axis|frame)\(([^)]*)\)', wire):
        if op == b'frame':
            source.pop(pointer, None)
        elif op == b'axis_source':
            source[pointer] = int(args)
        else:
            at, axis, value = args.split(b',')
            events.append([int(at), source.get(pointer), int(axis), float(value)])
    return events


def marker_change(samples, start, end, forward, failures):
    """Record a scroll-dependent change even if a previous repaint is still arriving."""
    old, new = (2, 3) if forward else (3, 2)
    before = next((s for s in reversed(samples) if s[0] < start), None)
    if not before or before[old] >= 80 or before[new] <= 160:
        failures.append('missing initial scroll mark')
        return None
    # Require two consecutive observations of the white gutter. A stale
    # frame can change image contrast without moving the black mark.
    first = next((a[0] for a, b in zip(samples, samples[1:]) if
                  a[0] >= start and a[old] > 160 and b[old] > 160), None)
    if first is None or first-start < 89:
        failures.append('missing scroll response or marker changed before a round trip')
    elif first > end:
        failures.append('scroll mark moved only after the last input')
    if not (samples[-1][old] > 160 and samples[-1][new] < 80 and samples[-1][0] >= end):
        failures.append('missing final scroll mark')
    return first-start if first is not None else None


def summarize(row, expected_start):
    seq = row['seq']
    step = STEP if seq % 2 else -STEP
    inputs, axes = row['inputs'], row['axes']
    ready, done = row['ready'], row['done']
    samples, wheels = row['samples'], done['wheel']
    failures = []
    result = dict(seq=seq, layers=row['layers'], phase_ms=row['phase_ms'], failures=failures)
    if not inputs:
        failures.append('viewer did not record any wheel events')
        return result
    start, end = inputs[0][0], inputs[-1][0]
    result['first_mark_ms'] = marker_change(samples, start, end, step > 0, failures)
    result['duration_ms'] = end - start
    result['max_input_gap_ms'] = max((b[0]-a[0] for a, b in zip(inputs, inputs[1:])), default=None)
    result['max_sample_gap_ms'] = max((b[0]-a[0] for a, b in zip(samples, samples[1:])
                                      if a[0] < end and b[0] > start), default=None)
    for threshold in (32, 72):
        changes = [t for t, peak, *_ in samples if start <= t <= end and peak > threshold]
        marks = [start, *changes, end]
        result[f'viewer{threshold}'] = dict(count=len(changes),
            first_ms=changes[0]-start if changes else None,
            max_gap_ms=max(b-a for a, b in zip(marks, marks[1:])))
    if not result['viewer32']['count']:
        failures.append('no visible motion above the primary threshold of 32')
    if [(mode, dy) for _, mode, dy in inputs] != [(0, step)] * STEPS:
        failures.append(f'expected {STEPS} viewer pixel events of {step}, got {len(inputs)} events')
    if [(src, axis, dy) for _, src, axis, dy in axes] != [(2, 0, step / 12)] * STEPS:
        failures.append(f'expected {STEPS} precise vertical Wayland events, got {len(axes)} events')
    if abs(end-start - PERIOD*(STEPS-1)) >= 250 or not ready['at'] <= start < end <= done['at']:
        failures.append('input window outside the requested cadence or guest handshake')
    if ready['dpr'] != 2 or done['dpr'] != 2 or ready['start'] != expected_start:
        failures.append(f"expected 2x and initial position {expected_start}, got {ready}")
    if not wheels or any(t < start or t > done['at'] or mode or dy*step <= 0 for t, mode, dy in wheels):
        failures.append('missing or invalid guest pixel events')
    moves = list(zip(done['events'], done['positions'], strict=True))
    first = next((t for t, y in moves if abs(y - ready['start']) > 1), None)
    if not done['quiet'] or first is None or moves[-1][1] != done['end'] or any(
            t < start or t > done['at'] for t, _ in moves):
        failures.append('guest motion missing, out of range or not settled')
    result.update(first_guest_ms=first-start if first is not None else None,
                  first_wheel_ms=wheels[0][0]-start if wheels else None,
                  travel=dict(wayland=sum(e[3] for e in axes)*12, dom=sum(w[2] for w in wheels),
                              offset=done['end']-ready['start']))
    if any(value != STEPS*step for value in result['travel'].values()) or done['end'] != expected_start + STEPS*step:
        failures.append(f'expected {STEPS*step} CSS px and final position {expected_start + STEPS*step}')
    paints = done['paints']
    if bool(paints) != bool(row['layers']) or (paints and (paints[0] >= end or paints[-1] < end)):
        failures.append('canvas activity did not match the requested load')
    for times in ([e[0] for e in inputs], [e[0] for e in axes], [e[0] for e in wheels],
                  done['events'], paints, [s[0] for s in samples]):
        if times != sorted(times):
            failures.append('non-monotonic timestamps')
    if not samples or samples[0][0] > start or samples[-1][0] < end:
        failures.append('viewer samples do not cover the gesture')
    if seq % 2 == 0:
        checks = row['restoration']
        if len(checks) < 2 or checks[-1][0] > 6000 or checks[-1][0]-checks[-2][0] < 120 or any(
                diff or queued for _, diff, queued, _ in checks[-2:]) or checks[-2][3] != checks[-1][3]:
            failures.append('paired pixels did not recover on an idle stream by 6000 ms')
        else:
            result['restored_ms'] = checks[-1][0]
    return result


def timing(seq):
    # Four rounds cover all eight phases for each load. Offset the next
    # block by one slot to exercise the same phase in the other direction.
    index = seq - 1
    return (0, 2, 6)[seq % 3], (index // 3 * 5 + seq % 3 * 3 + index // 24) % 8 * 150


def run_trials(base, guest, canvas, point, wire, proxy, rounds):
    page = canvas.page
    stream = proxy.latest()
    page.wait_for_timeout(1800)
    canvas.evaluate(REFERENCE, point)
    origin = float((base/'luma-scroll.txt').read_text().splitlines()[-1])
    results = []
    # Each round covers both directions under all three loads. Rotate the
    # input phase independently of observed transfer times.
    for seq in range(1, 6*rounds + 1):
        layers, phase = timing(seq)
        row = dict(seq=seq, layers=layers, phase_ms=phase)
        try:
            page.wait_for_timeout(220)
            page.evaluate('window.watchPane()')
            guest.command = dict(seq=seq, layers=layers, phase=phase)
            row['ready'] = guest.receive(seq, 'ready')
            page.wait_for_timeout(phase)
            wire.seek(0, 2)
            step = STEP if seq % 2 else -STEP
            row['inputs'] = canvas.evaluate(SCROLL, [*point, STEPS, step, PERIOD])
            page.wait_for_timeout(1840)
            guest.command = dict(seq=seq, finish=True)
            row['done'] = guest.receive(seq, 'done')
            row['samples'] = page.evaluate('window.stopWatching()')
            row['axes'] = axis_events(wire.read())
            if seq % 2 == 0 and row['inputs']:
                release = row['inputs'][-1][0]
                checks = row['restoration'] = []
                # Require matching pixels across an idle interval longer than
                # one RTT. Never request a forced repaint to fix the result.
                stable = None
                while True:
                    elapsed, diff = page.evaluate('t => [Date.now()-t,window.paneDiff()]', release)
                    checks.append([elapsed, diff, stream['queued_down'], stream['sent_down']])
                    if diff == 0 and not stream['queued_down']:
                        if stable == stream['sent_down'] and elapsed - checks[-2][0] >= 120:
                            break
                        stable = stream['sent_down']
                    else:
                        stable = None
                    if elapsed >= 6000:
                        break
                    page.wait_for_timeout(120)
            assert stream is proxy.latest() and not stream['closed']
            expected = origin if seq % 2 else origin + STEPS*STEP
            row['summary'] = summarize(row, expected)
            results.append(row['summary'])
            print(json.dumps(results[-1]), flush=True)
        finally:
            (base/f'gesture-{seq:02}.json').write_text(json.dumps(row, allow_nan=False)+'\n')
    assert len(results) == 6*rounds
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rounds', type=int, default=2, help='six gestures per round')
    args = parser.parse_args()
    if args.rounds < 1 or not __debug__:
        parser.error('use positive rounds and enable Python assertions')
    from network_fault import FaultProxy
    from playwright.sync_api import sync_playwright

    scroll = runpy.run_path(str(ROOT/'scripts/measure-preview-scroll.py'))
    launch = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))['launch']
    out = ROOT/'.local/verification'
    out.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='precision-scroll-', dir=out))
    print(base, flush=True)
    with ExitStack() as stack:
        private = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        home, run = private/'home', base/'live'
        home.mkdir(mode=0o700)
        _, session = stack.enter_context(launch(run, home, None, demo=False, remote=True,
            extra_args=['--headless', '--desktop-preview', '--profile', 'release']))
        url = (run/'remote-url').read_text().strip()
        log = private/'guest.log'
        output = stack.enter_context(log.open('wb'))
        wire = stack.enter_context(log.open('rb'))

        def start(command, *, isolated):
            process = subprocess.Popen(command, env=isolated, stdout=output, stderr=output)
            stack.callback(scroll['stop'], process)

        guest = Guest()
        scroll['chrome_lists'](stack, start, private, base, session, None, None, tab=True,
            chrome='/usr/bin/google-chrome-stable', sidebar=SIDEBAR, large_window=True, row_height=36,
            cards=True, scale=2, trace_pointer=True, feed=False, check_cursor=True, changing_title=False,
            two_axis=False, disable_smooth=True, matched_pane=True, local_guest=True,
            luma_only=True, guest_probe=guest)
        driver = stack.enter_context(sync_playwright())
        browser = driver.chromium.launch(executable_path=os.environ.get('LUMA_TEST_CHROMIUM', '/usr/bin/chromium'),
                                         chromium_sandbox=True)
        stack.callback(browser.close)
        viewer_version = browser.version
        proxy = stack.enter_context(closing(FaultProxy(urlsplit(url).port, path='/websocket',
            delay=.045, bits_per_second=4_000_000, backpressure=True)))
        page = browser.new_page(viewport=dict(width=1120, height=800), device_scale_factor=2)
        warmup, canvas, point = scroll['measure'](page, proxy, url, None, base/'luma.png', True, True,
            SIDEBAR, False, None, log, cards=True, scale=2, from_dock=True, matched_pane=True, pixel_notch=True)
        assert warmup['first_wheel_delivered'] and warmup['after_drain']['rgbDiff'] == 0
        (base/'warmup.json').write_text(json.dumps({
            'inputs': warmup['inputs'], 'first_wheel_delivered': warmup['first_wheel_delivered'],
            'after_drain': warmup['after_drain'], 'pane_stability': warmup['pane_stability'],
        }, indent=2)+'\n')
        rows = run_trials(base, guest, canvas, point, wire, proxy, args.rounds)
        page.close()
    result = dict(diagnostic='Luma precision scroll', rounds=args.rounds, scale=2, mbps=4, rtt_ms=90,
                  browser_version=viewer_version, guest_browser=(base/'browser.txt').read_text().strip(),
                  compositor_sha256=session['compositor_build']['sha256'],
                  steps=STEPS, step_px=STEP, period_ms=PERIOD, gestures=rows)
    failed = [r['seq'] for r in rows if r['failures']]
    result['passed'] = not failed
    (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    if failed:
        raise SystemExit(f'Failed gestures {failed}, see {base}')


if __name__ == '__main__':
    main()
