#!/usr/bin/env python3
"""Exercise a constrained direct preview and force connection loss on loopback."""
import argparse
from bisect import bisect_left
from contextlib import closing
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import runpy
import tempfile
import time
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from control_client import ControlClient
from network_fault import FaultProxy, viewer_url
from remote_measurement import (IdleRecoveryPhase, check_capture, compact_echo, grid_motion,
                                health_reply, wait_connected)
from validation import record_bundle_seal

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


@cache
def resource_helpers():
    return runpy.run_path(str(ROOT/'scripts/measure-idle-resources.py'))


def sample_preview(run, results, phase):
    """Track server process continuity and memory without retaining session URLs."""
    session = json.loads((run/'session.json').read_bytes())
    assert session['shell_restarts'] == session['remote_restarts'] == 0
    remote = session['remote']
    pids = dict(compositor=session['compositor_pid'], shell=session['shell_pid'],
                gateway=remote['pid'], exporter=remote['exporter_pid'])
    resource = resource_helpers()
    samples = results.setdefault('resources', [])
    rows = {}
    for role, pid in pids.items():
        before = resource['process_stat'](pid)
        assert before, role
        memory = resource['process_memory'](pid)
        fds = len(list(Path(f'/proc/{pid}/fd').iterdir()))
        after = resource['process_stat'](pid)
        assert after and after['start_ticks'] == before['start_ticks'], role
        identity = [pid, after['start_ticks']]
        if samples:
            assert samples[0]['processes'][role]['identity'] == identity, role
        rows[role] = dict(identity=identity, pss_kib=memory.get('Pss:'), fds=fds,
                          cpu_ticks=after['cpu_ticks'])
    samples.append(dict(phase=phase, monotonic_s=round(time.monotonic(), 3), processes=rows))


def dock_intervals(probe):
    """Report canvas gaps and the portion after motion, without inferring frame causality."""
    frames, moves = probe['frames'], probe['moves']
    stamps = [row[0] for row in frames]
    delivery = probe.get('delivery')
    changes = [b[0] for a, b in zip(frames, frames[1:]) if a[1] != b[1]]
    motion = [b[0] for a, b in zip(moves, moves[1:]) if a[1:] != b[1:]]
    for start, end in zip(probe['starts'], probe['starts'][1:] + [frames[-1][0]]):
        # A bandwidth change at a reversal can straddle a long pause.
        # Report the portion inside this sweep as well as complete intervals.
        inside = [t for t in changes if start <= t < end]
        edges = [start, *inside, end]
        longest = round(max(b-a for a, b in zip(edges, edges[1:])))
        # Ignore stationary endpoint samples. Each distinct move belongs to
        # one half-open gap. The last gap ends at a cutoff, not a repaint.
        waits = []
        for i, (a, b) in enumerate(zip(edges, edges[1:])):
            first, stop = bisect_left(motion, a), bisect_left(motion, b)
            if first < stop:
                waits.append((b-motion[first], motion[first]-start, stop-first, i == len(inside)))
        def describe(sample):
            if sample is None:
                return None
            duration, offset, count, truncated = sample
            return dict(ms=round(duration), start_ms=round(offset), moves=count, truncated=truncated)
        # Separate the first movement after a pause from later stalls.
        timing = dict(motion_wait=describe(max(waits, default=None)),
                      first_motion_wait=describe(waits[0] if waits else None))
        # Count lossless samples only between distinct moves. A normal
        # stationary refinement after the final point is not a dropout.
        first, stop = bisect_left(motion, start), bisect_left(motion, end)
        if delivery and stop - first >= 2:
            left = bisect_left(stamps, motion[first])
            second = bisect_left(stamps, motion[first+1])
            right = bisect_left(stamps, motion[stop-1])
            samples = delivery[left:right]
            timing['motion_delivery'] = dict(
                step_ms=round(motion[first+1] - motion[first]),
                entry_samples=second-left,
                entry_lossless=sum(d['quality'] == 0 for d in delivery[left:second]),
                samples=len(samples),
                lossless=sum(d['quality'] == 0 for d in samples),
                first_rate=samples[0]['rate'] if samples else None,
                last_rate=samples[-1]['rate'] if samples else None)
        gaps = [(b-a, a, b) for a, b in zip(changes, changes[1:]) if start <= a < b < end]
        if not gaps:
            yield dict(max_ms=None, including_edges_ms=longest, **timing)
            continue
        duration, left, right = max(gaps)
        yield dict(max_ms=round(duration), including_edges_ms=longest, start_ms=round(left-start),
                   **timing, moves=sum(left < t <= right for t in motion),
                   after_300_ms=max((round(d) for d, a, _ in gaps if a-start >= 300), default=None))


def vary_link(connection, index):
    # Limit both directions on the existing socket without dropping packets.
    connection['bits_per_second'] = (30_000_000, 1_500_000, 4_000_000)[index % 3]


def scroll_grid(run, runtime, page, canvas, proxy, connection, results, errors, mode):
    def ui():
        return json.loads((run/'shell-state.json').read_text())['switcher_ui']

    box = canvas.bounding_box()
    page.mouse.move(100, 100)
    page.wait_for_timeout(500)
    with ControlClient(runtime) as control:
        dock = next(w for w in control.state()['state']['windows'] if w['shell_panel'] == 'dock')
        button = ui()['buttons']['launcher']
        tracing = results['trace_grid'] and mode == 'hd'
        if tracing:
            page.evaluate('window.gridTrace = []; window.gridMark("launch")')
        page.mouse.click(*(box[k] + dock[k] - dock['geometry_offset'][k] + button[k] + button[size]/2
                           for k, size in [('x', 'width'), ('y', 'height')]))
        page.wait_for_timeout(1500)
        grid = ui()['catalog_actions']
        assert grid['grid_columns'] and grid['result_scroll_limit'] > 0, grid
        if results['fixture_grid']:
            # Each leg below sends 25 consecutive 12-pixel wheel inputs.
            travel = grid['result_scroll_limit'] - grid['result_offset']
            results[mode + '_available_px'] = travel
            assert travel >= 300, travel
        popup = control.request('metrics')['shell_popup_geometry']
        tile = grid['result_popup_geometry']
        x = popup['x'] + tile['x'] + tile['width'] * 1.5
        y = popup['y'] + tile['y'] + tile['height'] * 1.5
    page.mouse.move(box['x'] + x, box['y'] + y)
    page.wait_for_timeout(500)
    samples = results[mode + '_grid'] = []
    last_input = None
    start = time.monotonic()
    while (time.monotonic() - start < results['grid_seconds'] or
           (results['vary_link'] and len(samples) < 3)):
        settled = tracing and results.get('settle_grid', False)
        if results['vary_link']:
            sample_preview(run, results, mode + '_grid')
            if settled:
                # Finish the previous scroll at its original link rate. A
                # fixed delay alone can land in the middle of a late repaint.
                page.wait_for_timeout(1250)
                deadline = time.monotonic() + 5
                while connection['queued_down'] and time.monotonic() < deadline:
                    page.wait_for_timeout(10)
                assert not connection['queued_down'], 'previous grid round is still in flight'
            vary_link(connection, len(samples))
            connection['downlink_trace'] = []
        before = connection['sent_down']
        initial_queue = connection['queued_down']
        if tracing:
            if samples:
                page.evaluate('window.gridTrace = []')
            connection['delivery_trace'] = []
        if tracing and not samples:
            with ControlClient(runtime) as control:
                assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
            frames = {}

            def capture_onset():
                with ControlClient(runtime) as control:
                    frames.update(control.request('metrics')['frame_trace'])
                    control.request('trace_frames', enabled=False)

            page.expose_function('captureGridOnset', capture_onset)
        changes, gap, p95, gap_start, pauses, rgb, probe = canvas.evaluate("""async (c, [x, y, capture, settle]) => {
            const box = c.getBoundingClientRect(), scale = c.width / box.width;
            const ctx = c.getContext('2d');
            // Compare a patch spanning both sides of the original probe.
            // Capture its baseline before dispatch to retain the first response.
            const patch = () => {
                const data = ctx.getImageData((x-64)*scale, (y-75)*scale, 128*scale, 150*scale).data;
                let hash = 0;
                for (let j=0; j<data.length; j+=4*7)
                    hash = Math.imul(31,hash) + (data[j]<<16 | data[j+1]<<8 | data[j+2]) | 0;
                return hash;
            };
            const column = () => {
                const data = ctx.getImageData(x*scale, (y-75)*scale, 1, 150*scale).data;
                let hash = 0;
                for (let j=0; j<data.length; j+=4) hash = (31*hash + data[j])|0;
                return hash;
            };
            if (settle) {
                const baseline = patch(), until = performance.now() + 250;
                do {
                    await new Promise(requestAnimationFrame);
                    if (patch() !== baseline) throw Error('Grid still changing before first input');
                } while (performance.now() < until);
            }
            // Read the same column independently of the input timer. A browser
            // animation callback observes canvas contents before presentation.
            const probe = window.gridTrace ? {frames: [], timers: [], inputs: []} : null;
            let frameId;
            const sample = () => {
                probe.frames.push([Date.now(), column()]);
                frameId = requestAnimationFrame(sample);
            };
            if (probe) sample();
            let previous = patch();
            window.gridMark?.('wheel');
            const started = performance.now(), gaps = [];
            let firstRGB = null, lastRGB = started, maxRGB = 0, rgbChanges = 0;
            let last, changes = 0, maxGap = 0, lastChange = started, gapStart = 0;
            for (let i = 0; i < 100; i++) {
                probe?.inputs.push(Date.now());
                c.dispatchEvent(new WheelEvent('wheel', {bubbles:true, cancelable:true,
                    clientX:box.x+x, clientY:box.y+y, deltaY:i%50 < 25 ? 12 : -12}));
                await new Promise(resolve => setTimeout(resolve, 40));
                if (i === 25 && capture) window.captureGridOnset();
                const hash = column();
                probe?.timers.push([Date.now(), hash]);
                const now = performance.now();
                const current = patch();
                maxRGB = Math.max(maxRGB, now - lastRGB);
                if (current !== previous) {
                    firstRGB ??= Math.round(now - started);
                    lastRGB = now;
                    previous = current;
                    rgbChanges++;
                }
                if (now - lastChange > maxGap) {
                    maxGap = now - lastChange;
                    gapStart = lastChange - started;
                }
                if (i && last !== hash) {
                    gaps.push(now - lastChange);
                    changes++;
                    lastChange = now;
                }
                last = hash;
            }
            if (probe) cancelAnimationFrame(frameId);
            gaps.sort((a,b) => a-b);
            return [changes, Math.round(maxGap), Math.round(gaps[Math.ceil(.95*gaps.length)-1] || 0),
                    Math.round(gapStart), gaps.filter(g => g > 150).length,
                    {first_ms:firstRGB, max_gap_ms:Math.round(maxRGB), changes:rgbChanges}, probe];
        }""", [x, y, tracing and not samples, settled])
        if tracing:
            events = page.evaluate('() => {const t = window.gridTrace; delete window.gridTrace; return t}')
            writes = connection.pop('delivery_trace').copy()
            trace = dict(events=events, writes_us=writes, probe=probe, bps=connection['bits_per_second'])
            filename = f'grid-round-{len(samples)+1}.json'
            if not samples:
                filename = 'grid-onset.json'
                trace['frames'] = frames
                assert any('headless_export' in f for f in frames['samples'])
            (run.parent/filename).write_text(json.dumps(trace)+'\n')
            assert writes and any(e[1] == 'decoded' for e in events)
        samples.append(dict(rgb=rgb, initial_queue_bytes=initial_queue, changes=changes, max_gap_ms=gap, p95_ms=p95, gap_start_ms=gap_start,
                            pauses_over_150_ms=pauses, bytes=connection['sent_down']-before,
                            bps=connection['bits_per_second'], queued=connection['queued_down']))
        if tracing:
            frames_seen = probe['frames']
            timers, inputs = probe['timers'], probe['inputs']
            assert len(timers) == len(inputs) == 100 and len(frames_seen) > 1
            # Only count an intermediate state when both adjacent timer
            # readings differ from it. Exclude ambiguous timestamp ties.
            missed = sum(any(a < t < b and h not in (left, right) for t, h in frames_seen)
                         for (a, left), (b, right) in zip(timers, timers[1:]))
            boundary = inputs[0] - last_input if last_input is not None else None
            last_input = inputs[-1]
            ticks = [b[0] for a, b in zip(frames_seen, frames_seen[1:]) if a[1] != b[1]]
            assert len(ticks) > 1
            animation = grid_motion(ticks, inputs, callbacks=(t for t, _ in frames_seen))
            if settled:
                assert (animation['first_ms'] is not None and
                        animation['first_ms'] >= results['rtt_ms'] - 1), 'unexpected pre-response frame'
            animation.update(callbacks=len(frames_seen)-1, missed_windows=missed, input_boundary_ms=boundary,
                             max_input_ms=max(b-a for a, b in zip(inputs, inputs[1:])))
            samples[-1]['animation'] = animation
        if results['vary_link']:
            waits = sorted(round(ahead * 1000) for _, _, ahead, _ in connection.pop('downlink_trace').copy())
            samples[-1]['backlog_p95_ms'] = waits[int(.95 * len(waits))] if waits else None
        assert proxy.latest() is connection and page.locator('body[data-state=connected]').is_visible(), samples
        assert rgb['changes'] > 1, samples
        assert changes > 1 and samples[-1]['bytes'] > 0 and not errors, (samples, errors)
        assert ui()['catalog_actions']['grid_columns'] == grid['grid_columns']
    connection['bits_per_second'] = results['bits_per_second']
    results[mode + '_grid_elapsed_s'] = time.monotonic() - start
    if results['interrupt_grid'] and mode == results['fault_resolution']:
        results['grid_position'] = [x, y]
        return
    page.keyboard.press('Escape')
    page.wait_for_timeout(1500)


def check_menu_damage(frames):
    # This idle desktop has no other direct backdrop. A simultaneous clock
    # or Dock commit may legitimately widen the single export rectangle.
    for frame in frames['samples']:
        if not frame['backdrop_filters']['direct_layers'] or 'headless_export' not in frame:
            continue
        pixels = frame['headless_export']['pixels']
        width, height = frame['physical_size']
        concurrent = set(frame['surface_commits']) - {'unattributed'}
        if not concurrent:
            assert pixels < width * height, ('menu alone invalidated the entire desktop', frame)
        return dict(pixels=pixels, total_us=frame['total_us'], concurrent=sorted(concurrent))
    raise AssertionError('no exported menu backdrop')


def exercise(run, runtime, page, proxy, results, product):
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    url = (run/'remote-url').read_text().strip()
    started = time.monotonic()
    # Preserve the generated preview mode through the fault proxy. Other
    # cases still start in standard resolution to exercise the HD toggle.
    link = proxy.url(url)
    if not results['repeated'] and not results['cold_hd']:
        link = viewer_url(link, 'low-bandwidth')
    if results['idle_recovery']:
        phase = IdleRecoveryPhase()

        def track_idle(socket):
            nonlocal phase
            if urlsplit(socket.url).path == '/websocket':
                # A late response on the previous socket cannot complete this cycle.
                phase = current = IdleRecoveryPhase(compact=compact_echo(socket.url))
                socket.on('framesent', lambda frame: current.record(frame, True, time.monotonic()))
                socket.on('framereceived', lambda frame: current.record(frame, False, time.monotonic()))

        page.on('websocket', track_idle)
    if results['fullscreen']:
        probes = []
        replies = []

        def track_echo(socket):
            if urlsplit(socket.url).path == '/websocket':
                compact = compact_echo(socket.url)
                socket.on('framesent', lambda frame: probes.append(time.monotonic())
                          if health_reply(frame) is not None else None)
                socket.on('framereceived', lambda frame: replies.append(time.monotonic())
                          if health_reply(frame, compact) is not None else None)

        page.on('websocket', track_echo)
    if results['interrupt_input'] or results['chrome_tabs']:
        # Count button events separately from heartbeat traffic on each socket.
        masks = results['pointer_masks'] = []

        def track(socket):
            if urlsplit(socket.url).path != '/websocket':
                return
            buttons = []
            masks.append(buttons)

            def sent(frame):
                if isinstance(frame, bytes) and len(frame) == 6 and frame[0] == 5:
                    buttons.append(frame[1])
                    if frame[1] == 1 and 'menu_epoch_us' in results:
                        results['click_sent_ms'] = round((time.time_ns() // 1000 - results['menu_epoch_us']) / 1000)
            socket.on('framesent', sent)

        page.on('websocket', track)
    if results['trace_grid'] or results['trace_dock']:
        source = (product/'remote/viewer.js').read_text()
    if results['trace_grid']:
        for marker, name in [('this.frameCopied = false;', 'decoded'),
                             ('  _sendEncodings(outputBoundary = false) {', 'encoding')]:
            assert source.count(marker) == 1
            source = source.replace(marker, (f"window.gridMark?.('decoded');\n      " + marker if name == 'decoded'
                                             else marker + f"\n    window.gridMark?.('{name}');"))
        source += """
window.gridMark = name => window.gridTrace?.push([Date.now(), name, rfb.health.receivedBytes,
    rfb.scrollPreviewQuality, rfb._display.pending(), rfb.losslessBitsPerMs, Boolean(rfb.frameCopied), rfb.lastFragmentMs]);
"""
    if results['trace_dock']:
        marker = '  _handleRect() {'
        assert source.count(marker) == 1
        source = source.replace(marker, marker + '''
    if (!window.dockRects) return this.traceHandleRect();
    const {x,y,width,height,encoding} = this._FBU;
    const started = performance.now();
    const complete = this.traceHandleRect();
    window.dockRects.push([started,performance.now(),x,y,width,height,encoding,
        !!complete,this.health.receivedBytes,this._display.pending()]);
    return complete;
  }
  traceHandleRect() {''')
        source += '''
window.dockDelivery = () => ({
    bytes: rfb.health.receivedBytes, quality: rfb.scrollPreviewQuality,
    sweep: !!rfb.narrowSweep, travel: rfb.bottomTravel, samples: rfb.dockSamples,
    rate: rfb.losslessBitsPerMs, pending: !!rfb.frameStart, lastMs: rfb.lastFragmentMs,
});
'''
    if results['trace_grid'] or results['trace_dock']:
        results['instrumented_viewer_sha256'] = hashlib.sha256(source.encode()).hexdigest()
        page.route('**/viewer.js*', lambda route: route.fulfill(content_type='application/javascript', body=source))
    page.goto(link)
    connected = page.locator('body[data-state=connected]')
    wait_connected(page)
    connected_at = time.monotonic()
    results['startup_s'] = connected_at - started
    if results['vary_link']:
        sample_preview(run, results, 'connected')
    canvas = page.locator('#desktop canvas').first
    if results['cold_hd'] or results['repeated']:
        assert page.locator('#preview-hd').is_checked()
        assert canvas.evaluate("c => getComputedStyle(c).cursor === 'default' && c.width === 2*innerWidth")
        results['direct_hd'] = True
        if results['cold_hd']:
            first = proxy.latest()
            results['first_bytes'] = first['sent_down']
            results['rate'] = page.locator('#bandwidth-saving').get_attribute('data-startup-bits-per-second')
            canvas.evaluate('''c => {
                window.sampleHD = () => new Uint32Array(c.getContext('2d')
                    .getImageData(860, 180, 1024, 800).data.buffer);
                window.firstHD = sampleHD();
            }''')
            page.wait_for_timeout(6500)
            page.evaluate('() => { window.restoredHD = sampleHD(); }')
            box = canvas.bounding_box()
            canvas.evaluate('''c => {
                window.dockPixels = () => new Uint32Array(c.getContext('2d')
                    .getImageData(0, c.height-240, c.width, 240).data.buffer);
                window.restDock = dockPixels();
                window.dockChanged = () => dockPixels().some((pixel,i) => pixel !== restDock[i]);
            }''')
            page.mouse.move(box['x']+310, box['y']+box['height']-36)
            page.wait_for_function('() => dockChanged()', timeout=3000)
            page.wait_for_timeout(1500)
            before_exit = first['sent_down']
            page.mouse.move(box['x']+310, box['y']+370)
            page.wait_for_timeout(2000)
            results['dock_return_bytes'] = first['sent_down'] - before_exit
            # Refresh at the same geometry. A scale toggle reflows the Dock,
            # and initial and post-hover icon pixels can differ.
            page.evaluate('''() => {
                window.returnedDock = dockPixels();
                Object.defineProperty(document, 'hidden', {value:true, configurable:true});
                document.dispatchEvent(new Event('visibilitychange'));
                delete document.hidden;
                document.dispatchEvent(new Event('visibilitychange'));
            }''')
            page.locator('body[data-state=resizing]').wait_for(timeout=3000)
            connected.wait_for(timeout=15000)
            # A slow HD return can present a compressed frame first.
            # Require the entire Dock to recover, not just the wallpaper.
            results['dock_preview_diff'] = page.evaluate('''() => dockPixels().reduce(
                (n, p, i) => n + (p !== returnedDock[i]), 0)''')
            page.wait_for_function('''() => dockPixels().every((p, i) => p === returnedDock[i])''',
                                   polling=200, timeout=12000)
            results['dock_diff'] = page.evaluate('''() => {
                const ref = dockPixels();
                return [restDock, returnedDock].map(frame =>
                    frame.reduce((n, pixel, i) => n + (pixel !== ref[i]), 0));
            }''')
            assert results['dock_diff'][1] == 0, results
        page.locator('#preview-hd').uncheck()
        page.wait_for_function('''() => document.body.dataset.state === 'connected'
            && document.querySelector('#desktop canvas')?.width === innerWidth''', timeout=20000)
    if results['cold_hd']:
        page.locator('#preview-hd').check()
        page.wait_for_function('''() => document.body.dataset.state === 'connected'
            && document.querySelector('#desktop canvas')?.width === 2*innerWidth''', timeout=20000)
        results['diff'] = page.evaluate('''() => {
            const ref = sampleHD();
            return [firstHD, restoredHD].map(frame =>
                frame.reduce((n, pixel, i) => n + (pixel !== ref[i]), 0));
        }''')
        assert results['diff'][0] > 0 and results['diff'][1] == 0, results
        assert results['first_bytes'] < 500000 and proxy.latest() is first and not errors
        return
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
    if results['grid_seconds']:
        scroll_grid(run, runtime, page, canvas, proxy, first, results, errors, 'standard')
    standard_fault = results['fault_resolution'] == 'standard'
    if standard_fault:
        results['standard_width'] = canvas.evaluate('c=>c.width')
    else:
        page.locator('#preview-hd').check()
        page.wait_for_function('''() => {
            const c = document.querySelector('#desktop canvas');
            return document.body.dataset.state === 'connected' && c?.width === 2*innerWidth
                && getComputedStyle(c).cursor === 'default';
        }''', timeout=20000)
        results['hd_width'] = canvas.evaluate('c=>c.width')
    assert proxy.latest() is first
    if results['foreground']:
        page.wait_for_timeout(1500)
        canvas.evaluate('''c => {
            const sample = () => new Uint32Array(c.getContext('2d')
                .getImageData(860, 180, 1024, 800).data.buffer);
            const original = sample();
            window.returnDiff = () => sample().reduce((n, p, i) => n + (p !== original[i]), 0);
        }''')
        checks = results['foreground_checks_ms'] = []
        held = []
        started = time.monotonic()

        def poll(route):
            assert route.request.method == 'GET'
            checks.append(round((time.monotonic() - started) * 1000))
            if len(checks) == 2:
                held.append(route)
            else:
                route.continue_()

        other = None
        if results['chrome_tabs']:
            page.evaluate("""() => {
                window.tabStates = [];
                document.addEventListener('visibilitychange', e =>
                    tabStates.push([document.visibilityState, e.isTrusted]));
            }""")

        def window_id(tab):
            session = tab.context.new_cdp_session(tab)
            try:
                return session.send('Browser.getWindowForTarget')['windowId']
            finally:
                session.detach()

        def switch_back():
            nonlocal other
            if results['chrome_tabs']:
                if other is None:
                    other = page.context.new_page()
                    assert window_id(other) == window_id(page)
                other.bring_to_front()
                page.wait_for_function('() => document.hidden', polling=50, timeout=5000)
                page.bring_to_front()
                page.wait_for_function('() => !document.hidden', timeout=5000)
                assert page.locator('#desktop').evaluate('el => el.inert')
                return
            page.evaluate("""() => {
                Object.defineProperty(document, 'hidden', {value:true, configurable:true});
                document.dispatchEvent(new Event('visibilitychange'));
                delete document.hidden;
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            assert page.locator('#desktop').evaluate('el => el.inert')

        page.route('**/output?*', poll)
        before = first['sent_down']
        switch_back()
        deadline = time.monotonic() + 15
        while not held and time.monotonic() < deadline:
            page.wait_for_timeout(25)
        assert held, checks
        results['bytes_before_confirmation'] = first['sent_down'] - before
        assert results['bytes_before_confirmation'] > 16384, checks
        switch_back()
        if results['chrome_tabs']:
            masks[0].clear()
            box = canvas.bounding_box()
            page.mouse.click(box['x'] + 26, box['y'] + 14)
            page.wait_for_timeout(150)
            assert 1 not in masks[0], 'click reached the stale desktop'
            with ControlClient(runtime) as control:
                assert not control.request('metrics')['shell_popup_geometry']
        before = first['sent_down']
        held.pop().continue_()
        page.wait_for_function("() => document.body.dataset.state === 'connected'", timeout=15000)
        if results['chrome_tabs']:
            results['tab_states'] = page.evaluate('tabStates')
            assert results['tab_states'] == [['hidden', True], ['visible', True]] * 2
            assert 1 not in masks[0], 'stale click replayed during recovery'
        results['second_refresh_bytes'] = first['sent_down'] - before
        assert results['second_refresh_bytes'] > 16384, checks
        assert len(checks) == 4, checks
        results['preview_diff'] = page.evaluate('returnDiff()')
        assert results['preview_diff'] > 0
        results['input_ready_ms'] = round((time.monotonic() - started) * 1000)
        assert canvas.evaluate('c=>c.width') == results['hd_width']
        box = canvas.bounding_box()
        top = json.loads((run/'shell-state.json').read_text())['top_panel']
        panel = top['menu']
        window_menu = results['window_menu']
        button = top['window_button']
        click_x = button['x'] + button['width'] / 2 if window_menu else 26
        probe = [round(2 * (button['x'] + 164)), 88] if window_menu else [76, 110]
        results['menu_preloaded'] = panel['instantiated']
        assert panel['instantiated'] and not panel['visible'], panel
        first['delivery_trace'] = []
        results['menu_queue_bytes'] = first['queued_down']
        # Observe browser pixels independently of the compositor poll.
        canvas.evaluate('''(c, [x, y]) => {
            const ctx = c.getContext('2d');
            const visible = () => ctx.getImageData(x, y, 1, 1).data[0] > 135;
            if (visible()) throw Error('menu probe already bright before click');
            window.menuPainted = null;
            c.addEventListener('mousedown', () => {
                const sample = () => {
                    if (visible()) window.menuPainted = Date.now();
                    else requestAnimationFrame(sample);
                };
                requestAnimationFrame(sample);
            }, {once:true, capture:true});
        }''', probe)
        with ControlClient(runtime) as control:
            assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
            results['menu_epoch_us'] = time.time_ns() // 1000
            clicked = time.monotonic()
            page.mouse.click(box['x'] + click_x, box['y'] + 14)
            # The Wayland popup can be registered before its first
            # configured buffer. Keep that event distinct from usable bounds.
            geometries = results['menu_geometries'] = []
            while True:
                popup = control.request('metrics')['shell_popup_geometry']
                elapsed = round((time.monotonic() - clicked) * 1000)
                if popup and (not geometries or geometries[-1]['box'] != popup):
                    geometries.append(dict(ms=elapsed, box=popup))
                if popup and popup['width'] > 0 and popup['height'] > 0:
                    results['popup_ms'] = elapsed
                    break
                assert elapsed < 3000, 'menu never acquired nonempty bounds'
                page.wait_for_timeout(10)
        painted = page.wait_for_function('() => window.menuPainted', timeout=5000).json_value()
        results['click_to_menu_ms'] = round(painted - results['menu_epoch_us'] / 1000)
        results['menu_visible_ms'] = round((time.monotonic() - started) * 1000)
        writes = first.pop('delivery_trace')
        with ControlClient(runtime) as control:
            metrics = control.request('metrics')
            results['visible_menu_geometry'] = metrics['shell_popup_geometry']
            frames = metrics['frame_trace']
            control.request('trace_frames', enabled=False)
        (run.parent/'menu-frames.json').write_text(json.dumps(frames, indent=2)+'\n')
        assert not frames['overwritten'] and frames['samples']
        geometry = results['visible_menu_geometry']
        if window_menu:
            assert geometry['x'] == round(button['x']) and geometry['y'] == 28, geometry
            assert geometry['width'] == 240 and geometry['height'] == 28, geometry
        else:
            assert geometry == dict(x=10, y=28, width=240, height=99)
        origin = frames['session_epoch_us'] - results['menu_epoch_us']
        results['menu_exports'] = [
            dict(ms=round((origin + frame['start_us'] + frame['total_us']) / 1000),
                 pixels=frame['headless_export']['pixels'])
            for frame in frames['samples'] if 'headless_export' in frame]
        assert results['menu_exports']
        panel = json.loads((run/'shell-state.json').read_text())['top_panel']
        if window_menu:
            assert panel['selected_menu'] == 'window' and panel['menu']['visible'], panel['menu']
            assert panel['menu']['window_grid'] and not panel['menu']['actions'], panel['menu']
            assert panel['menu']['window_commands'] == 0, panel['menu']
        else:
            assert panel['selected_menu'] == 'system', panel['selected_menu']
            assert not panel['menu']['window_grid'], 'opening Luma constructed the Window grid'
        results['menu_damage'] = check_menu_damage(frames)
        results['menu_bytes'] = sum(n for _, n in writes)
        (run.parent/'menu-writes.json').write_text(json.dumps(
            [[round((t-results['menu_epoch_us'])/1000, 1), n] for t, n in writes]) + '\n')
        if results['chrome_tabs']:
            assert len(masks) == 1 and masks[0].count(1) == 1 and masks[0][-2:] == [1, 0], masks
        assert page.evaluate('returnDiff()') > 0, 'menu waited for the full lossless repaint'
        page.keyboard.press('Escape')
        page.wait_for_function('() => returnDiff() === 0', polling=200, timeout=12000)
        results['lossless_ms'] = round((time.monotonic() - started) * 1000)
        assert proxy.latest() is first and not errors, errors
        return
    if results['hd_soak_seconds']:
        box = canvas.bounding_box()
        # A live socket alone does not prove the canvas still paints. Track
        # the icon row, away from the clock, tooltip and local cursor.
        sample = """c => {
            const ctx = c.getContext('2d');
            const strip = ctx.getImageData(c.width/2-450,c.height-104,900,65).data;
            const row = strip.subarray(32*3600,33*3600);
            let hash = 0;
            for (let i=0; i<row.length; i+=4) hash=(31*hash+row[i])|0;
            // Keep the original red-channel check. Independently sample
            // RGB across the icon bodies and edges, excluding the hint.
            let rgb = 0;
            for (let y=0; y<65; y+=8) {
                for (let i=y*3600; i<(y+1)*3600; i+=4) {
                    rgb = Math.imul(31,rgb) + (strip[i]<<16 | strip[i+1]<<8 | strip[i+2]) | 0;
                }
            }
            return [hash,rgb];
        }"""
        changes = results['hd_sweep_changes'] = []
        if results['vary_link']:
            # Count encoder negotiations separately from pixels received.
            # Switching back to lossless can queue a repaint during a sweep.
            exporter = run/'remote-exporter-1.log'
            log_start = exporter.stat().st_size
            # Keep one browser clock across reversals. The first move of each
            # return sweep repeats the previous endpoint, often while pixels
            # from the previous sweep are still arriving.
            canvas.evaluate("""c => {
                const ctx = c.getContext('2d');
                const trace = {frames: [], moves: [], starts: [], delivery: []};
                const stamp = () => Math.round(performance.now()*10)/10;
                const move = e => {
                    if (e.isTrusted) trace.moves.push([stamp(),e.clientX,e.clientY]);
                };
                if (window.dockDelivery) window.dockRects = trace.rects = [];
                let id;
                const frame = () => {
                    const row = ctx.getImageData(c.width/2-450,c.height-72,900,1).data;
                    let hash = 0;
                    for (let i=0; i<row.length; i+=4) hash=(31*hash+row[i])|0;
                    trace.frames.push([stamp(),hash]);
                    if (window.dockDelivery) trace.delivery.push(window.dockDelivery());
                    id = requestAnimationFrame(frame);
                };
                window.addEventListener('mousemove',move,true);
                frame();
                window.waitDockMove = async delay => {
                    const last = trace.moves.at(-1);
                    if (last && delay > stamp()-last[0])
                        await new Promise(resolve => setTimeout(resolve,delay-(stamp()-last[0])));
                };
                window.markDockSweep = async delay => {
                    await window.waitDockMove(delay);
                    trace.starts.push(stamp());
                };
                window.finishDockProbe = () => {
                    cancelAnimationFrame(id);
                    window.removeEventListener('mousemove',move,true);
                    delete window.waitDockMove;
                    delete window.markDockSweep;
                    delete window.finishDockProbe;
                    delete window.dockRects;
                    return trace;
                };
            }""")
        started = time.monotonic()
        previous, previous_rgb = canvas.evaluate(sample)
        while (time.monotonic() - started < results['hd_soak_seconds'] or
               (results['vary_link'] and len(changes) < 3)):
            if results['vary_link']:
                sample_preview(run, results, 'hd_dock')
                delay = results['turn_delay_ms']
                if results['pause_after_return'] and len(changes) % 2:
                    delay = 0
                canvas.evaluate('(_,delay) => window.markDockSweep(delay)', delay)
                vary_link(first, len(changes))
                first['downlink_trace'] = []
            count = 0
            last_change = time.monotonic()
            max_gap = 0
            gap_start = 0
            gap_bytes = 0
            last_bytes = first['sent_down']
            sweep_start = last_change
            last_rgb = sweep_start
            max_rgb_gap = rgb_changes = 0
            initial_queue = first['queued_down']
            observations = []
            for i in range(40):
                if i == 0 and changes and results['skip_repeat']:
                    continue
                if i == 2 and changes and results['second_step_ms']:
                    canvas.evaluate('(_,delay) => window.waitDockMove(delay)', results['second_step_ms'])
                step = i if len(changes) % 2 == 0 else 39-i
                page.mouse.move(box['x'] + box['width']/2 - 195 + step*10,
                                box['y'] + box['height'] - 36)
                page.wait_for_timeout(36)
                current, rgb = canvas.evaluate(sample)
                now = time.monotonic()
                max_rgb_gap = max(max_rgb_gap, now - last_rgb)
                rgb_changed = rgb != previous_rgb
                if rgb_changed:
                    rgb_changes += 1
                    last_rgb = now
                    previous_rgb = rgb
                if results['vary_link']:
                    observations.append((now, first['queued_down'], current != previous, rgb_changed))
                if now - last_change > max_gap:
                    max_gap = now - last_change
                    gap_start = last_change - sweep_start
                    gap_bytes = first['sent_down'] - last_bytes
                if current != previous:
                    last_bytes = first['sent_down']
                    count += 1
                    last_change = now
                previous = current
            changes.append(count)
            if results['vary_link']:
                # Include serialization still pending from the previous rate.
                # Queue length divided by the new rate cannot recover it.
                trace = first.pop('downlink_trace').copy()
                waits = sorted(round(ahead * 1000) for _, _, ahead, _ in trace)
                # Keep the same pixel probe and thresholds. Distinguish
                # inherited backlog from new traffic during the longest gap.
                start = sweep_start + gap_start
                end = start + max_gap
                window = [(t, size, ahead) for t, size, ahead, _ in trace if start <= t <= end]
                gap_samples = [(t, queued) for t, queued, _, _ in observations if start < t <= end]
                first_change = next((round((t - sweep_start) * 1000)
                                     for t, _, changed, _ in observations if changed), None)
                results.setdefault('hd_link', []).append(dict(
                    initial_queue_bytes=initial_queue, first_change_ms=first_change,
                    rgb_changes=rgb_changes, rgb_max_gap_ms=round(max_rgb_gap * 1000),
                    gap_other_changes_ms=[round((t - start) * 1000)
                                          for t, _, original, other in observations
                                          if start < t <= end and other and not original],
                    gap_samples=len(gap_samples),
                    gap_peak_queue_bytes=max((queued for _, queued in gap_samples), default=None),
                    gap_received_bytes=sum(size for _, size, _ in window),
                    gap_peak_backlog_ms=round(max((ahead for _, _, ahead in window), default=0) * 1000),
                    bps=first['bits_per_second'], queued=first['queued_down'],
                    down_bytes=sum(size for _, size, _, _ in trace),
                    backlog_p95_ms=waits[int(.95 * len(waits))] if waits else None,
                    max_gap_ms=round(max_gap * 1000), gap_start_ms=round(gap_start * 1000),
                    gap_bytes=gap_bytes, duration_ms=round((now - sweep_start) * 1000)))
            assert connected.is_visible() and proxy.latest() is first, 'HD connection replaced'
            assert canvas.evaluate('c=>c.width') == results['hd_width']
            assert count > 0, 'no visible Dock updates during an HD sweep'
            assert not errors, errors
            if len(changes) % 10 == 0:
                print('HD sweeps on the same connection:', len(changes), flush=True)
        first['bits_per_second'] = results['bits_per_second']
        results['hd_elapsed_s'] = time.monotonic() - started
        if results['vary_link']:
            probe = canvas.evaluate('() => window.finishDockProbe()')
            assert len(probe['starts']) == len(changes) and probe['moves'] and probe['frames']
            (run.parent/'dock-trace.json').write_text(json.dumps(probe)+'\n')
            if results['trace_dock']:
                assert len(probe['delivery']) == len(probe['frames'])
                assert any(r[7] for r in probe['rects'])
            for sweep, interval in zip(results['hd_link'], dock_intervals(probe)):
                sweep['canvas_interval'] = interval
            with exporter.open('rb') as log:
                log.seek(log_start)
                negotiations = log.read()
                if results['trace_dock']:
                    # Count only outstanding damaged pixels, excluding any
                    # clean gaps covered by a cached rectangle.
                    areas = [list(map(int, line.split()[1:])) for line in negotiations.splitlines()
                             if line.startswith(b'hover_area ')]
                    results['hd_hover_areas'] = [
                        dict(pending_px=pending, restored_px=restored) for pending, restored in areas]
                for level in (3, 4, 5, 6):
                    results[f'hd_quality{level}_requests'] = negotiations.count(
                        f'Using image quality level {level} '.encode())
        results['hd_peak_queue_bytes'] = first['peak_queued_down']
        page.mouse.move(box['x'] + 100, box['y'] + 100)
        page.wait_for_timeout(1500)
    if results['grid_seconds'] and not standard_fault:
        scroll_grid(run, runtime, page, canvas, proxy, first, results, errors, 'hd')
    if results['vary_link']:
        sample_preview(run, results, 'before_idle')
        results['idle_s'] = 12
        page.wait_for_timeout(results['idle_s'] * 1000)
        results['sockets'] = sum(c['websocket'] for c in proxy.connections)
        assert results['sockets'] == 1 and proxy.latest() is first and connected.is_visible()
        assert not errors, errors
        with ControlClient(runtime) as control:
            assert not control.request('metrics')['shell_popup_geometry']
            page.mouse.click(box['x'] + 26, box['y'] + 14)
            for _ in range(50):
                page.wait_for_timeout(50)
                if control.request('metrics')['shell_popup_geometry']:
                    break
            else:
                raise AssertionError('menu did not open after idle')
        page.wait_for_function("""() => document.querySelector('#desktop canvas')
            .getContext('2d').getImageData(76, 110, 1, 1).data[0] > 135""", timeout=5000)
        assert proxy.latest() is first and connected.is_visible() and not errors
        sample_preview(run, results, 'after_idle_click')
        results['connected_s'] = time.monotonic() - connected_at
        return
    if results['fullscreen']:
        page.locator('#preview-fullscreen').click()
        page.mouse.move(560, 400)
        page.wait_for_function('''() => document.fullscreenElement &&
            document.body.dataset.state === 'connected' &&
            document.querySelector('#desktop canvas')?.height === 2*innerHeight &&
            getComputedStyle(document.querySelector('header')).opacity === '0' ''', timeout=20000)
        results['full_size'] = canvas.bounding_box()
        assert results['full_size'] == dict(x=0, y=0, width=1120, height=800)
    if results['brief_outages'] or results['fullscreen']:
        notice = page.evaluate_handle('''() => {
            const badge = document.querySelector('#response-notice');
            const trace = {available: !!badge, shown: 0, sampled: 0, duration_ms: []};
            if (!badge) return () => ({...trace, coverage: 'no_element'});
            let start;
            const observer = new MutationObserver(records => {
                const now = performance.now();
                if (records.some(record => record.addedNodes.length)) trace.shown++;
                if (!badge.textContent) {
                    if (start !== undefined && trace.duration_ms.length < 4)
                        trace.duration_ms.push(Math.round((now - start) * 100) / 100);
                    start = undefined;
                    return;
                }
                start = now;
                requestAnimationFrame(() => {
                    if (start !== now || !badge.textContent) return;
                    trace.sampled++;
                    const box = badge.getBoundingClientRect(), style = getComputedStyle(badge);
                    trace.visible = style.visibility === 'visible' && Number(style.opacity) > 0 &&
                        box.width > 0 && box.height > 0 && box.x >= 0 && box.y >= 0 &&
                        box.right <= innerWidth && box.bottom <= innerHeight;
                    trace.fullscreen = !!document.fullscreenElement;
                    trace.toolbar_hidden = getComputedStyle(document.querySelector('header')).opacity === '0';
                    trace.connected = document.body.dataset.state === 'connected';
                    trace.canvas_focus = document.activeElement === document.querySelector('#desktop canvas');
                    const canvas = document.querySelector('#desktop canvas');
                    const under = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
                    trace.canvas_under_center = under === canvas;
                    trace.pass_through = style.pointerEvents === 'none' && !!under && !badge.contains(under);
                    trace.box = [box.x, box.y, box.width, box.height];
                    trace.modal = !!document.querySelector('dialog[open]');
                });
            });
            observer.observe(badge, {childList:true});
            return () => {
                observer.disconnect();
                trace.cleared = !badge.textContent;
                trace.coverage = !trace.shown ? 'unobserved' : !trace.sampled ? 'between_frames' : 'sampled';
                return trace;
            };
        }''')
    if results['brief_outages']:
        box = canvas.bounding_box()
        page.wait_for_timeout(1500)
        samples = results['brief_recovery'] = []
        menu_visible = """() => document.querySelector('#desktop canvas')
            .getContext('2d').getImageData(76, 110, 1, 1).data[0] > 135"""
        with ControlClient(runtime) as control:
            for duration in (600, 1500, 2100):
                assert not control.request('metrics')['shell_popup_geometry']
                first['blocked'].add('down')
                try:
                    sent = first['sent_down']
                    page.mouse.click(box['x'] + 26, box['y'] + 14)
                    page.wait_for_timeout(duration)
                    assert first['sent_down'] == sent
                    assert control.request('metrics')['shell_popup_geometry']
                    assert first['queued_down'] > 0
                    assert not page.evaluate(menu_visible), 'menu reached the viewer during the outage'
                    sample = dict(block_ms=duration, queued=first['queued_down'])
                    samples.append(sample)
                finally:
                    first['blocked'].discard('down')
                resumed = time.monotonic()
                page.wait_for_function(menu_visible, timeout=4000)
                sample['visible_ms'] = round((time.monotonic()-resumed)*1000)
                page.keyboard.press('Escape')
                page.wait_for_function(f'() => !({menu_visible})()', timeout=4000)
                page.wait_for_timeout(1200)
                assert connected.is_visible() and proxy.latest() is first and not errors
                assert not control.request('metrics')['shell_popup_geometry']
        assert sum(c['websocket'] for c in proxy.connections) == 1
        results['brief_feedback'] = notice.evaluate('read => read()')
        notice.dispose()
    if results['repeated']:
        # The same static wallpaper must return losslessly across leases.
        # Leave the clock, transient menus and animated Dock outside the probe.
        canvas.evaluate("""c => {
            const pixels = target => new Uint32Array(target.getContext('2d')
                .getImageData(860, 180, 1024, 800).data.buffer);
            const expected = pixels(c);
            window.recoveryDiff = target => pixels(target).reduce(
                (n, pixel, i) => n + (pixel !== expected[i]), 0);
        }""")
        results['wallpaper_changes'] = []
    if results['interrupt_input']:
        # Stay past a minute boundary so idle probes and the panel clock
        # share the existing socket before we lose only the input direction.
        page.mouse.move(100, 100)
        page.wait_for_timeout(1500)
        sent = first['sent_up']
        page.wait_for_timeout(65000)
        results['idle_up_bytes'] = first['sent_up'] - sent
        assert results['idle_up_bytes'] > 0
        assert first is proxy.latest() and connected.is_visible()
        with ControlClient(runtime) as control:
            assert not control.request('metrics')['shell_popup_geometry']
    # Locator polling can lag a transition by hundreds of milliseconds.
    page.evaluate('''() => {
        const times = window.recoveryTimes = [];
        const observer = new MutationObserver(() => {
            const state = document.body.dataset.state;
            if (state === times.at(-1)?.[0]) return;
            times.push([state, performance.now()]);
            if (state === 'connected') observer.disconnect();
        });
        observer.observe(document.body, {attributes:true, attributeFilter:['data-state']});
    }''')
    if results['fullscreen']:
        # Cut immediately after an idle echo, when a normal check is furthest away.
        page.wait_for_timeout(1100)
        count = len(replies)
        for _ in range(100):
            page.wait_for_timeout(25)
            if len(replies) > count:
                break
        assert len(replies) > count
        probes.clear()
    if results['idle_recovery']:
        # Wait out any input-triggered mid-interval echo and the HD transition.
        # A fresh idle pixel and echo put *both* next deadlines near their
        # maximum distance. Never shorten the fault or retry a failed cut.
        prepared = time.monotonic()
        page.wait_for_timeout(1100)
        deadline = time.monotonic() + 45
        while not phase.ready(time.monotonic() + .010):
            assert time.monotonic() < deadline, ('idle probes did not align', phase.snapshot(time.monotonic()))
            page.wait_for_timeout(10)
        assert first is proxy.latest()
    # Blackhole the active connection. A fresh connection is allowed through.
    started = time.monotonic()
    disconnects = results['disconnect_requests_s'] = []
    responses = results['disconnect_status'] = []

    stages = results['recovery_stages'] = []

    def response_seen(response):
        path = urlsplit(response.url).path
        if path in ('/disconnect', '/session', '/output'):
            stages.append([path, response.request.method, round(time.monotonic() - started, 3), response.status])
        if path == '/disconnect':
            responses.append(response.status)

    requests = results['recovery_requests'] = []

    def observe(request):
        path = urlsplit(request.url).path
        if path in ('/disconnect', '/session', '/output'):
            requests.append([path, request.method, round(time.monotonic() - started, 3)])
        if path == '/disconnect':
            disconnects.append(round(time.monotonic() - started, 3))

    page.on('response', response_seen)
    page.on('request', observe)
    if results['output_glitch'] or results['output_failure']:
        # Fail the presentation check after the HD frame has arrived.
        checks = results['output_checks'] = []

        def glitch(route):
            assert route.request.method == 'GET'
            checks.append(round(time.monotonic() - started, 3))
            if len(checks) == 2 or (len(checks) > 2 and results['output_failure']):
                route.fulfill(status=results['output_failure'] or 503, body='Output unavailable')
            else:
                route.continue_()
        page.route('**/output?*', glitch)
    if results['delay_ack']:
        def delayed_ack(route):
            response = route.fetch()
            assert response.status == 202
            time.sleep(.30)
            route.fulfill(response=response)
        page.route('**/disconnect', delayed_ack, times=1)
    if results['disconnect_failure']:
        page.route('**/disconnect', lambda route: route.fulfill(status=503, body='Unavailable'), times=1)
    if results['slow_retirement'] or results['retirement_takeover']:
        # Model a gateway that still owns the previous socket after a full
        # polling window. The replacement must use real admission afterwards.
        checks = results['retirement_checks'] = []
        def retiring(route):
            checks.append(round(time.monotonic() - started, 3))
            if len(checks) > 51:
                route.continue_()
                return
            assert len([c for c in proxy.connections if c['websocket']]) == 1
            if results['retirement_takeover'] and len(checks) == 51:
                route.fulfill(json=dict(authenticated=True, busy=True, previous_connection=False,
                                        input_ready=True, input_state='active'))
                return
            route.fulfill(json=dict(authenticated=True, busy=True, previous_connection=True,
                                    input_ready=False, input_state='draining'))
        page.route('**/session?*', retiring)
    if results['offline']:
        page.context.set_offline(True)
        page.wait_for_function('() => !navigator.onLine')
    if results['outage']:
        # Keep navigator.onLine true while the desktop endpoint is unreachable.
        failures = results['session_failures'] = []
        checks = results['session_check_s'] = []

        def outage(route):
            checks.append(round(time.monotonic() - started, 3))
            if results['truncated_session']:
                failures.append('truncated-json')
                route.fulfill(status=200, content_type='application/json', body='{"authenticated":')
            elif len(failures) < 2:
                failures.append('connectionrefused')
                route.abort('connectionrefused')
            else:
                failures.append(503)
                route.fulfill(status=503, body='Service unavailable')
        page.route('**/session?*', outage)
    proxy.reject_websocket = results['reject_socket']
    if results['interrupt_grid']:
        def grid_offset():
            ui = json.loads((run/'shell-state.json').read_text())['switcher_ui']
            return ui['catalog_actions']['result_offset'] if ui['catalog_popup_native_focused'] else None

        page.wait_for_timeout(400)
        results['initial_offset'] = grid_offset()
        assert results['initial_offset'] is not None
        # Keep sending wheel input across the downlink cut. The uplink
        # remains usable until the viewer detects the stalled stream.
        canvas.evaluate('''(c, [x,y]) => new Promise(resolve => {
            const box = c.getBoundingClientRect();
            window.gridSteps = 0;
            const timer = setInterval(() => {
                c.dispatchEvent(new WheelEvent('wheel', {bubbles:true, cancelable:true,
                    clientX:box.x+x, clientY:box.y+y, deltaY:12}));
                if (++window.gridSteps === 4) resolve();
                if (window.gridSteps === 20) clearInterval(timer);
            }, 20);
        })''', results['grid_position'])
        results['steps_at_cut'] = page.evaluate('window.gridSteps')
        assert results['steps_at_cut'] < 20
        started = time.monotonic()
    # Count an attempt at the fault boundary, even when recovery subsequently times out.
    attempts = results['reconnect_attempts'] = [dict(confirmed=False)]
    if results['interrupt_input']:
        assert len(masks) == 1
        masks[0].clear()
        cut = time.monotonic()
        first['blocked'].add('up')
        page.wait_for_timeout(50)
        sent, queued = first['sent_up'], first['queued_up']
        page.mouse.click(box['x'] + 26, box['y'] + 14)
        page.wait_for_timeout(300)
        results['queued_input_bytes'] = first['queued_up'] - queued
        assert first['sent_up'] == sent and results['queued_input_bytes'] > 0
        assert masks[0][-2:] == [1, 0], masks
        with ControlClient(runtime) as control:
            assert not control.request('metrics')['shell_popup_geometry']
    else:
        cut = time.monotonic()
        first['blocked'].add('down')
        if results['idle_recovery']:
            results['fault_prepare_ms'] = round((cut - prepared) * 1000, 1)
            results['fault_phase'] = phase.snapshot(cut)
            assert phase.ready(cut), results['fault_phase']
        if results['fullscreen']:
            page.mouse.click(560, 400)
    if results['interrupt_grid']:
        offsets = results['interrupted_offsets'] = []
        # A settled offset beyond the pre-cut input proves later packets
        # reached the desktop even though no more pixels were delivered.
        before_cut = results['initial_offset'] + results['steps_at_cut'] * 12
        for _ in range(30):
            page.wait_for_timeout(60)
            offsets.append(grid_offset())
            if offsets[-1] is not None and offsets[-1] > before_cut:
                break
        else:
            raise AssertionError(f'no grid motion beyond {before_cut}: {offsets}')
    page.wait_for_function("() => document.body.dataset.state === 'retrying'", timeout=9000)
    assert page.locator('#desktop').evaluate('el=>el.inert')
    results['detection_s'] = time.monotonic() - started
    if results['fullscreen']:
        results['probe_after_cut_ms'] = [round((stamp - started) * 1000) for stamp in probes]
        assert len(probes) == 1 and 0 <= results['probe_after_cut_ms'][0] < 800, results['probe_after_cut_ms']
        assert page.evaluate('''() => document.fullscreenElement !== null &&
            getComputedStyle(document.querySelector('header')).opacity === '1' ''')
    if results['offline']:
        # Hold the outage past all three retry delays (1 + 2 + 4 seconds).
        page.wait_for_timeout(8500)
        results['offline_state'] = page.locator('body').get_attribute('data-state')
        assert results['offline_state'] == 'retrying', results['offline_state']
        assert page.locator('#desktop').evaluate('el=>el.inert')
        assert len([c for c in proxy.connections if c['websocket']]) == 1
        restored = time.monotonic()
        page.context.set_offline(False)
    if results['outage']:
        page.wait_for_timeout(9000)
        assert page.evaluate('navigator.onLine') and len(failures) == 3, failures
        results['outage_state'] = page.locator('body').get_attribute('data-state')
        assert results['outage_state'] == 'retrying', results['outage_state']
        assert page.locator('#desktop').evaluate('el=>el.inert')
        assert len([c for c in proxy.connections if c['websocket']]) == 1
    if results['retry_now']:
        # An early retry during an outage must preserve automatic recovery.
        button = page.locator('#reconnect')
        with page.expect_request('**/session?*'):
            button.click()
        page.locator('body[data-state=retrying]').wait_for(timeout=3000)
        assert len(failures) == 4 and failures[-1] == 503, failures
        assert page.locator('#desktop').evaluate('el=>el.inert')
        assert button.is_enabled() and button.inner_text() == '立即重试'
        countdown = page.locator('#connection-detail span[aria-hidden=true]')
        initial = countdown.inner_text()
        page.wait_for_timeout(1200)
        results['countdown'] = [initial, countdown.inner_text()]
        assert initial != results['countdown'][1] and len(failures) == 4, results
        assert len([c for c in proxy.connections if c['websocket']]) == 1
    manual = results['exhaust'] or results['reject_socket']
    if manual:
        page.locator('body[data-state=failed]').wait_for(timeout=135000 if results['exhaust'] else 15000)
        assert page.locator('#desktop').evaluate('el=>el.inert')
        assert page.locator('#reconnect').is_enabled()
        assert page.locator('#disconnect').is_disabled()
        results['stopped_message'] = page.locator('#connection-detail').inner_text()
        assert '自动重连已停止' in results['stopped_message']
        assert '重新连接' in results['stopped_message']
        # Restoring connectivity alone must not restart exhausted retries.
        page.context.set_offline(True)
        page.wait_for_function('() => !navigator.onLine')
        page.context.set_offline(False)
        page.wait_for_timeout(1500)
        assert page.locator('body[data-state=failed]').is_visible()
        if results['exhaust']:
            assert len(failures) == 8, failures
        else:
            results['rejected_sockets'] = sum(bool(c.get('rejected')) for c in proxy.connections)
            assert results['rejected_sockets'] == 3
            proxy.reject_websocket = False
    if results['outage']:
        if manual:
            # The fourth check should follow the third promptly, without
            # bringing the final automatic check forward.
            assert 3.9 <= checks[3] - checks[2] < 6, checks
            assert checks[-1] - checks[0] >= 119, checks
            page.unroute('**/session?*', outage)
        elif results['retry_now']:
            page.unroute('**/session?*', outage)
            restored = time.monotonic()
            page.locator('#reconnect').click()
        else:
            with page.expect_request('**/session?*', timeout=5000):
                page.unroute('**/session?*', outage)
                restored = time.monotonic()
            results['next_check_s'] = time.monotonic() - restored
    if manual:
        restored = time.monotonic()
        page.locator('#reconnect').click()
    if results['output_failure']:
        page.locator('body[data-state=failed]').wait_for(timeout=12000)
        page.wait_for_timeout(500)
        code = results['output_failure']
        assert [status for path, _, _, status in stages if path == '/output'] == (
            [200, 409] if code == 409 else [200, 503, 503]), stages
        assert page.locator('#desktop').evaluate('el=>el.inert')
        assert page.locator('#reconnect').is_enabled()
        assert responses == [202, 202] and not errors, (responses, errors)
        return
    if results['retirement_takeover']:
        page.locator('body[data-state=busy]').wait_for(timeout=15000)
        page.wait_for_timeout(500)
        assert len(checks) == 51 and len([c for c in proxy.connections if c['websocket']]) == 1
        assert page.locator('#desktop').evaluate('el=>el.inert')
        assert page.locator('#reconnect').is_enabled()
        assert responses == [202] and not errors, (responses, errors)
        return
    wait_connected(page, timeout=20000 if results['outage'] or results['slow_retirement'] else 12000)
    if results['slow_retirement']:
        page.unroute('**/session?*', retiring)
        assert len(checks) >= 52 and checks[50] - checks[49] >= 2, checks
        assert len([c for c in proxy.connections if c['websocket']]) == 2
    if manual or results['outage']:
        key = 'manual_to_connected_s' if manual else 'available_to_connected_s'
        results[key] = time.monotonic() - restored
    if results['offline']:
        results['online_to_connected_s'] = time.monotonic() - restored
    results['recovery_s'] = time.monotonic() - started
    times = page.evaluate('window.recoveryTimes')
    results['viewer_stages_ms'] = [[state, round(t - times[0][1])] for state, t in times]
    assert times[-1][0] == 'connected', times
    # This fixture keeps the same presented geometry across leases.
    # Require a fresh check after decoding even without a resize request.
    output = [(method, status) for path, method, _, status in stages if path == '/output']
    if results['output_glitch']:
        page.unroute('**/output?*', glitch)
        assert output == [('GET', 200), ('GET', 503), ('GET', 200)], stages
    else:
        assert output == [('GET', 200), ('GET', 200)], stages
    page.remove_listener('response', response_seen)
    page.remove_listener('request', observe)
    if results['disconnect_failure']:
        assert len(disconnects) == 2 and responses[0] == 503, (disconnects, responses)
    elif not results['offline'] and not results['reject_socket']:
        assert responses and responses[0] == 202, responses
        assert len(disconnects) == 1, disconnects
    if results['delay_ack']:
        ack = next(t for path, _, t, status in stages if path == '/disconnect' and status == 202)
        check = next(t for path, method, t in requests if path == '/session')
        results['ack_to_check_ms'] = round((check - ack) * 1000)
        assert 0 <= results['ack_to_check_ms'] < 120, stages
    results['after_detection_s'] = results['recovery_s'] - results['detection_s']
    assert page.locator('#reconnect').inner_text() == '重新连接'
    first['blocked'].clear()
    assert page.locator('#preview-hd').is_checked() == (not standard_fault)
    assert canvas.evaluate('c=>c.width') == results[results['fault_resolution'] + '_width']
    box = canvas.bounding_box()
    if results['fullscreen']:
        results['recovered_view'] = page.evaluate('''() => ({
            fullscreen: !!document.fullscreenElement, focus: document.activeElement.tagName,
            toolbar: getComputedStyle(document.querySelector('header')).opacity,
            height: document.querySelector('#desktop canvas').height
        })''')
        assert box == results['full_size']
        assert results['recovered_view'] == dict(fullscreen=True, focus='CANVAS', toolbar='0', height=1600)
        results['fullscreen_feedback'] = notice.evaluate('read => read()')
        notice.dispose()
    second = proxy.latest()
    assert second is not first
    results['recovery_down_bytes'] = second['sent_down']
    results['recovery_peak_queue_bytes'] = second['peak_queued_down']
    if results['interrupt_grid']:
        # Retiring a remote seat must dismiss its popup grab. The new
        # lease must start without the old popup holding focus.
        assert page.evaluate('window.gridSteps') == 20
        results['popup_after_recovery'] = grid_offset()
        assert results['popup_after_recovery'] is None, results
        with ControlClient(runtime) as control:
            assert not control.request('metrics')['shell_popup_geometry']
    if results['interrupt_input']:
        # Releasing the stalled relay must not replay a click on the new seat.
        page.wait_for_timeout(500)
        results['late_write_bytes'] = first['late_write_attempted']
        assert first['closed'] or results['late_write_bytes']
        assert len(masks) == 2 and 1 not in masks[1], masks
        with ControlClient(runtime) as control:
            assert not control.request('metrics')['shell_popup_geometry']
    results['additional_recoveries_s'] = []
    for cycle in range(4 if results['repeated'] else 1):
        if cycle:
            attempts.append(dict(confirmed=False))
            cut = time.monotonic()
            second['blocked'].add('down')
            started = time.monotonic()
            page.wait_for_function("() => document.body.dataset.state === 'retrying'", timeout=9000)
            wait_connected(page, timeout=16000)
            second['blocked'].clear()
            previous, second = second, proxy.latest()
            assert second is not previous
            assert page.locator('#preview-hd').is_checked()
            assert canvas.evaluate('c=>c.width') == results['hd_width']
            box = canvas.bounding_box()
            results['additional_recoveries_s'].append(time.monotonic() - started)
        if results['repeated']:
            changed = canvas.evaluate('c => window.recoveryDiff(c)')
            results['wallpaper_changes'].append(changed)
            assert changed > 0, 'expected a transient compressed HD recovery frame'
        # A click after recovery must affect the actual desktop.
        assert canvas.evaluate("""c => {
            const box = c.getBoundingClientRect();
            return document.elementFromPoint(box.x + 26, box.y + 14) === c;
        }"""), 'toolbar controls must not cover the remote menu'
        page.mouse.click(box['x']+26, box['y']+14)
        page.wait_for_function("""() => {
            const c = document.querySelector('#desktop canvas');
            const scale = c.width / c.getBoundingClientRect().width;
            return c.getContext('2d').getImageData(38*scale, 55*scale, 1, 1).data[0] > 135;
        }""", timeout=5000)
        attempts[-1].update(confirmed=True, interactive_ms=round((time.monotonic() - cut) * 1000, 2))
        if results['interrupt_input']:
            assert masks[1][-2:] == [1, 0], masks
            with ControlClient(runtime) as control:
                assert control.request('metrics')['shell_popup_geometry']
        if results['fullscreen']:
            page.keyboard.press('Control+Alt+Shift+P')
            page.wait_for_function('''() => document.activeElement.id === 'fit' &&
                getComputedStyle(document.querySelector('header')).opacity === '1' ''', timeout=3000)
            page.mouse.click(560, 400)
            page.wait_for_function('''() => getComputedStyle(document.querySelector('header')).opacity === '0' ''')
        else:
            page.keyboard.press('Escape')
        if results['repeated']:
            page.wait_for_timeout(6500)
            remaining = canvas.evaluate('c => window.recoveryDiff(c)')
            assert remaining == 0, ('lossy pixels remained after recovery', cycle, remaining)
        if results['grid_seconds']:
            scroll_grid(run, runtime, page, canvas, proxy, second, results, errors, 'recovered_' + results['fault_resolution'])
    second['blocked'].add('down')
    page.wait_for_function("() => document.body.dataset.state === 'retrying'", timeout=9000)
    if results['offline']:
        page.context.set_offline(True)
        page.wait_for_function('() => !navigator.onLine')
    page.locator('#disconnect').click()
    if results['offline']:
        page.context.set_offline(False)
    second['blocked'].clear()
    page.wait_for_timeout(2500)
    assert page.locator('body[data-state=disconnected]').is_visible()
    assert len([c for c in proxy.connections if c['websocket']]) == 2 + len(results.get('additional_recoveries_s', [])) + results.get('rejected_sockets', 0)
    assert not errors, errors
    results['cancelled'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'),
                        help='launch a validated release and recheck its seal after teardown')
    parser.add_argument('--soak-seconds', type=int, default=0)
    parser.add_argument('--hd-soak-seconds', type=int, default=0)
    parser.add_argument('--second-step-ms', type=int, default=0,
                        help='minimum interval between first and second distinct moves after reversing')
    parser.add_argument('--turn-delay-ms', type=int, default=0, help='minimum pointer interval at HD sweep reversals')
    parser.add_argument('--pause-after-return', action='store_true',
                        help='apply --turn-delay-ms only after a full Dock round trip')
    parser.add_argument('--skip-repeat', action='store_true', help='omit duplicate Dock endpoints on reversal')
    parser.add_argument('--trace-dock', action='store_true', help='sample viewer delivery state during --vary-link Dock sweeps')
    parser.add_argument('--fixture-grid', action='store_true', help='use an isolated scrollable launcher catalog')
    parser.add_argument('--settle-grid', action='store_true', help='verify a quiet canvas before each timed HD grid round')
    parser.add_argument('--trace-grid', action='store_true', help='record HD grid launch, compositor export and decode timing')
    parser.add_argument('--grid-seconds', type=int, default=0, help='scroll the launcher in both resolutions and after recovery')
    fault = parser.add_mutually_exclusive_group()
    fault.add_argument('--vary-link', action='store_true', help='cycle bandwidth on one socket without a forced outage')
    fault.add_argument('--interrupt-input', action='store_true', help='stall HD input after 65 seconds idle and verify a fresh click after recovery')
    fault.add_argument('--interrupt-grid', action='store_true', help='cut the HD downlink during a grid gesture')
    fault.add_argument('--interrupt-standard-grid', action='store_true',
                      help='cut the standard downlink during a grid gesture and scroll again after reconnect')
    fault.add_argument('--cold-hd', action='store_true', help='share the constrained link across page assets and HD startup')
    fault.add_argument('--idle-recovery', action='store_true',
                       help='cut the HD downlink after both idle health replies')
    fault.add_argument('--fullscreen', action='store_true', help='interrupt the fullscreen HD viewer with hidden controls')
    fault.add_argument('--brief-outages', action='store_true', help='resume three short downlink stalls on the same socket')
    fault.add_argument('--repeated', action='store_true', help='interrupt four usable HD connections in succession')
    fault.add_argument('--truncated-session', action='store_true', help='interrupt three session JSON responses after HTTP headers')
    fault.add_argument('--outage', action='store_true', help='fail the first three session checks while online')
    fault.add_argument('--retry-now', action='store_true', help='retry early during HTTP failure and after restoration')
    fault.add_argument('--exhaust', action='store_true', help='fail all eight session checks, then reconnect manually')
    fault.add_argument('--reject-socket', action='store_true', help='reject WebSocket upgrades while HTTP stays healthy')
    fault.add_argument('--output-failure', type=int, choices=[409, 503], help='reject presentation checks during recovery')
    fault.add_argument('--chrome-tabs', action='store_true', help='exercise foreground recovery with two real Chrome tabs on a private display')
    fault.add_argument('--foreground', action='store_true', help='switch away twice during HD refresh')
    fault.add_argument('--output-glitch', action='store_true', help='interrupt the HD presentation check during recovery')
    fault.add_argument('--retirement-takeover', action='store_true', help='simulate a different owner after 50 checks')
    fault.add_argument('--slow-retirement', action='store_true', help='keep the previous connection draining past 50 checks')
    fault.add_argument('--delay-ack', action='store_true', help='hold the first successful disconnect response for 300 ms')
    fault.add_argument('--disconnect-failure', action='store_true', help='reject the first disconnect request')
    fault.add_argument('--offline', action='store_true', help='keep the browser offline past the retry budget')
    parser.add_argument('--window-menu', action='store_true', help='probe Window instead of Luma after switching tabs')
    args = parser.parse_args()
    if not __debug__:
        parser.error('assertions are required')
    if args.window_menu and not (args.chrome_tabs or args.foreground):
        parser.error('--window-menu requires --chrome-tabs or --foreground')
    if args.second_step_ms < 0 or (args.second_step_ms and not args.vary_link):
        parser.error('--second-step-ms needs --vary-link and a nonnegative duration')
    if args.pause_after_return and not args.turn_delay_ms:
        parser.error('--pause-after-return requires --turn-delay-ms')
    if args.turn_delay_ms < 0 or (args.turn_delay_ms and not args.vary_link):
        parser.error('--turn-delay-ms needs --vary-link and a nonnegative duration')
    if args.vary_link:
        args.hd_soak_seconds = args.hd_soak_seconds or 12
        args.grid_seconds = args.grid_seconds or 12
    if args.trace_dock and not args.vary_link:
        parser.error('--trace-dock requires --vary-link')
    if args.settle_grid and not (args.trace_grid and args.vary_link):
        parser.error('--settle-grid requires --trace-grid and --vary-link')
    if args.fixture_grid and not args.grid_seconds:
        parser.error('--fixture-grid requires --grid-seconds or --vary-link')
    if args.trace_grid and not args.grid_seconds:
        parser.error('--trace-grid requires --grid-seconds or --vary-link')
    if args.interrupt_standard_grid:
        if args.hd_soak_seconds or args.trace_grid:
            parser.error('--interrupt-standard-grid does not switch to HD')
        args.interrupt_grid = True
    if args.interrupt_grid and not args.grid_seconds:
        parser.error('--interrupt-grid requires --grid-seconds')
    if min(args.soak_seconds, args.hd_soak_seconds, args.grid_seconds) < 0:
        parser.error('soak durations must be nonnegative')
    base = Path(tempfile.mkdtemp(prefix='preview-recovery-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'live'
    home.mkdir(mode=0o700)
    results = dict(passed=False, fault_resolution='standard' if args.interrupt_standard_grid else 'hd',
                   trace_grid=args.trace_grid, settle_grid=args.settle_grid, fixture_grid=args.fixture_grid,
                   trace_dock=args.trace_dock, interrupt_input=args.interrupt_input, cold_hd=args.cold_hd,
                   pause_after_return=args.pause_after_return, skip_repeat=args.skip_repeat, turn_delay_ms=args.turn_delay_ms, second_step_ms=args.second_step_ms,
                   idle_recovery=args.idle_recovery,
                   fullscreen=args.fullscreen, brief_outages=args.brief_outages, vary_link=args.vary_link, interrupt_grid=args.interrupt_grid, repeated=args.repeated,
                   window_menu=args.window_menu, chrome_tabs=args.chrome_tabs, foreground=args.foreground or args.chrome_tabs,
                   output_glitch=args.output_glitch, output_failure=args.output_failure,
                   slow_retirement=args.slow_retirement, retirement_takeover=args.retirement_takeover,
                   delay_ack=args.delay_ack, disconnect_failure=args.disconnect_failure, offline=args.offline,
                   truncated_session=args.truncated_session,
                   outage=args.outage or args.truncated_session or args.exhaust or args.retry_now,
                   exhaust=args.exhaust, retry_now=args.retry_now,
                   reject_socket=args.reject_socket, soak_seconds=args.soak_seconds, hd_soak_seconds=args.hd_soak_seconds,
                   grid_seconds=args.grid_seconds, rtt_ms=90, bits_per_second=4000000)
    launch, product, bundle = SESSION['launch'], ROOT, None
    flags = ['--headless', '--desktop-preview']
    results['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    try:
        if args.installed_bundle:
            product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
            results['installed_bundle'] = {k: bundle[k] for k in ('name', 'commit', 'profile')}
            results['installed_bundle']['payload_sha256'] = bundle['payload']['sha256']
        else:
            flags.extend(['--profile', 'release'])
        env = {'LUMA_TRACE_DELIVERY': '1'} if args.trace_dock else {}
        if args.fixture_grid:
            from preview_grid import grid_catalog
            env['XDG_DATA_DIRS'] = str(grid_catalog(base, ROOT))
        with launch(run, home, None, demo=False, remote=True,
                    extra_env=env, extra_args=flags) as (_, session):
            results['capture'] = check_capture(session, 'headless', product, bundle)
            results['viewer_sha256'] = hashlib.sha256((product/'remote/viewer.js').read_bytes()).hexdigest()
            results['core'] = session['compositor_build']['sha256']
            port = urlsplit((run/'remote-url').read_text().strip()).port
            with closing(FaultProxy(port, delay=.045, bits_per_second=4000000,
                                    path=None if args.cold_hd else '/websocket', shared_rate=args.cold_hd)) as proxy, sync_playwright() as driver:
                if args.chrome_tabs:
                    from browser_fixture import BrowserFixture
                    # Normal Playwright launch emulates focus even in a hidden tab.
                    with closing(BrowserFixture(run, driver, size=(1120, 800),
                                                chromium_executable='/usr/bin/google-chrome')) as fixture:
                        page = fixture.page
                        cdp = page.context.new_cdp_session(page)
                        cdp.send('Emulation.setDeviceMetricsOverride', dict(
                            width=1120, height=800, deviceScaleFactor=2, mobile=False))
                        results['browser_version'] = fixture.browser.version
                        exercise(run, session['runtime'], page, proxy, results, product)
                else:
                    browser = driver.chromium.launch(executable_path=os.getenv('LUMA_TEST_CHROMIUM', '/usr/bin/chromium'),
                                                     chromium_sandbox=True)
                    try:
                        results['browser_version'] = browser.version
                        page = browser.new_page(locale='zh-CN', viewport={'width': 1120, 'height': 800}, device_scale_factor=2)
                        exercise(run, session['runtime'], page, proxy, results, product)
                    finally:
                        browser.close()
        results['passed'] = True
    finally:
        if bundle is not None:
            record_bundle_seal(results, *args.installed_bundle, product, bundle)
        (base/'result.json').write_text(json.dumps(results, indent=2)+'\n')
        print(results)
    assert results['passed'], 'installed bundle did not pass revalidation'


if __name__ == '__main__':
    main()
