#!/usr/bin/env python3
"""Measure visible changes during Dock hover, launcher and settings scrolling over delayed RFB."""
import argparse
import base64
from collections import Counter
from contextlib import closing
from io import BytesIO
import json
import math
import os
from pathlib import Path
import runpy
from statistics import median
import struct
import tempfile
import time
from urllib.parse import urlsplit

from PIL import Image, ImageChops
from playwright.sync_api import sync_playwright

from control_client import ControlClient
from network_fault import FaultProxy, viewer_url
from validation import wait
from profile_record import read_private_json, write_private_json

ROOT = Path(__file__).resolve().parents[1]
helpers = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def check_dock_input(page, run, box, control):
    def ui():
        return json.loads((run/'shell-state.json').read_text())['switcher_ui']

    def pins():
        return [b['pin_id'] for b in ui()['dock_buttons'] if b['pin_id']]

    def point(app, key='geometry', fraction=.5):
        state = json.loads((run/'shell-state.json').read_text())
        panel = next(w for w in state['state']['windows'] if w['shell_panel'] == 'dock')
        target = next(b[key] for b in state['switcher_ui']['dock_buttons'] if b['pin_id'] == app)
        assert target['visible'] and target['enabled']
        return tuple(box[k] + panel[k] - panel['geometry_offset'][k] + target[k] + target[size]*ratio
                     for k, size, ratio in [('x', 'width', fraction), ('y', 'height', .5)])

    before = pins()
    files, terminal, next_pin = before[:3]
    assert files == 'org.luma.Files.desktop' and terminal == 'org.luma.Terminal.desktop'
    page.keyboard.press('Meta+F6')
    wait(lambda: ui()['dock_keyboard']['active'], 'keyboard enters the Dock')
    page.keyboard.press('Escape')
    wait(lambda: not ui()['dock_keyboard']['active'], 'Escape returns pointer control')
    for cancel in (True, False):
        page.mouse.move(*point(files, 'pin_grip'))
        page.mouse.down()
        try:
            page.mouse.move(*point(terminal, fraction=.75), steps=6)
            # The insertion marker is anchored to the next pin's leading edge.
            wait(lambda: (drag := ui()['dock_pin_drag'])['active'] and drag['source'] == files
                 and drag['anchor'] == next_pin and not drag['after'], 'Files insertion after Terminal')
            if cancel:
                page.keyboard.press('Escape')
                wait(lambda: not ui()['dock_pin_drag']['active']
                     and control.request('metrics')['pointer_buttons_pressed'] == 1,
                     'Escape cancels before release')
        finally:
            page.mouse.up()
        wait(lambda: control.request('metrics')['pointer_buttons_pressed'] == 0, 'drag button released')
        if cancel:
            assert pins() == before
    wait(lambda: pins() == [terminal, files, *before[2:]], 'only the dragged pin moves')
    assert not ui()['dock_pin_drag']['active']

    def files_visible():
        return any(w['app_id'] == 'org.luma.Files' and w['visible'] for w in control.state()['state']['windows'])

    assert not files_visible()
    page.mouse.click(*point(files))
    wait(files_visible, 'click on the moved pin opens Files')
    return dict(before=before, after=pins(), opened=files)


def check_grid_tile(png, x, y, scale):
    # A blank grid can still look active when only the hover background moves.
    # Check the icon and the first line of its caption independently.
    with Image.open(BytesIO(png)) as image:
        def contrast(top, bottom, half_width):
            bounds = [round(v * scale) for v in (x - half_width, y + top, x + half_width, y + bottom)]
            assert 0 <= bounds[0] < bounds[2] <= image.width and 0 <= bounds[1] < bounds[3] <= image.height
            low, high = image.crop(bounds).convert('L').getextrema()
            return high - low
        levels = dict(icon=contrast(10, 54, 22), caption=contrast(61, 78, 40))
        assert min(levels.values()) >= 80, ('missing launcher icon or caption', levels)
        return levels


def backdrop_reuse(frames):
    """Count submitted content frames, excluding empty redraws from the reuse streak."""
    streak = longest = refreshes = commits = 0
    for frame in frames:
        filters = frame.get('backdrop_filters') or {}
        if filters.get('refreshed'):
            refreshes += 1
        if filters.get('reused', 0) < 2 or filters.get('direct_layers') or filters.get('refreshed'):
            streak = 0
        elif frame['pending_commits']:
            commits += 1
            streak += 1
            longest = max(longest, streak)
    return dict(refresh_frames=refreshes, reused_commit_frames=commits, longest_reuse=longest)


def long_export_gaps(frames):
    """Count complete >=50 ms intervals and the skips seen between their endpoints."""
    counts = dict(consecutive=0, no_damage=0, awaiting_request=0, mixed=0)
    previous = None
    skipped = set()
    for frame in frames:
        if 'headless_export' not in frame:
            skipped.add(frame['headless_skip'])
            continue
        end = frame['start_us'] + frame['total_us']
        if previous is not None and end - previous >= 50_000:
            key = 'mixed' if len(skipped) > 1 else next(iter(skipped), 'consecutive')
            counts[key] += 1
        previous = end
        skipped.clear()
    return counts


def motion_timeline(samples, costs, epoch, trace, deliveries):
    """Align observations in milliseconds. Socket writes do not identify decoded frames."""
    origin = trace['session_epoch_us'] / 1000 - epoch
    exports = [[round(origin + (frame['start_us'] + frame['total_us']) / 1000, 2), frame['index']]
               for frame in trace['samples'] if 'headless_export' in frame]
    writes = [[round(us / 1000 - epoch, 2), size] for us, size in deliveries]
    changes = [i for i, (_, mask) in enumerate(samples) if mask]
    gaps = []
    for a, b in zip(changes, changes[1:]):
        start, end = samples[a][0], samples[b][0]
        if end - start < 50:
            continue
        # Include the callback that sampled the old image, exclude the one
        # that detected the new image. Both the clock and samples are rounded.
        gaps.append(dict(start_ms=start, end_ms=end, callbacks=b-a,
                         max_tick_ms=max(samples[i+1][0]-samples[i][0] for i in range(a, b)),
                         max_probe_ms=round(max(costs[a:b]), 2),
                         socket_bytes=sum(size for t, size in writes if start < t <= end)))
    return dict(epoch_ms=epoch, exports=exports, socket_writes=writes, gaps=gaps,
                probe_ms=[round(v, 2) for v in costs])


def downlink_coverage(timeline, downlink, mbps, rtt_ms):
    """Estimate how long each probe gap overlapped scheduled downstream delivery."""
    if not mbps:
        return None
    origin = timeline['downlink_origin_ms'] + rtt_ms / 2
    spans = []
    for arrival, size, _, delay in downlink:
        end = origin + (arrival + delay) * 1000
        # The relay serializes reads in order. Ignore scheduler overhead
        # within a read, and merge adjacent spans to avoid double counting.
        start = end - size * 8 / (mbps * 1000)
        if spans and start <= spans[-1][1]:
            spans[-1][1] = max(end, spans[-1][1])
        else:
            spans.append([start, end])
    busy = duration = 0
    for gap in timeline['gaps']:
        start, end = gap['start_ms'], gap['end_ms']
        overlap = sum(max(0, min(b, end) - max(a, start)) for a, b in spans)
        gap['scheduled_delivery_ms'] = round(overlap, 2)
        busy += overlap
        duration += end - start
    return round(100 * busy / duration, 1) if duration else None


def browser_tasks(raw):
    # Keep timing and event types only. Trace arguments may contain the URL.
    events = json.loads(raw)['traceEvents']
    marker = next(e for e in events if e['name'] == 'luma-motion-start')
    tasks, slow = [], []
    for event in events:
        if (event['pid'], event['tid']) != (marker['pid'], marker['tid']):
            continue
        start = (event['ts'] - marker['ts']) / 1000
        if event['ph'] != 'X' or not 0 <= start < 4000 or event.get('dur', 0) < 50:
            continue
        name = event['name']
        if name == 'FunctionCall':
            data = event.get('args', {}).get('data', {})
            path = urlsplit(data.get('url', '')).path
            if path in ('/viewer.js', '/connection-health.js') or path.endswith(('/websock.js', '/display.js')):
                name += ':' + path.rsplit('/', 1)[-1] + ':' + str(data.get('lineNumber', 0))
        if name == 'EventDispatch':
            name += ':' + event['args']['data']['type']
        tasks.append([start, event['dur'] / 1000, name])
        if event['dur'] >= 8000:
            cpu = event.get('tdur')
            slow.append(dict(start_ms=start, wall_ms=event['dur']/1000, name=name,
                             thread_ms=None if cpu is None or cpu < 0 else cpu/1000))
    assert any(name == 'FireAnimationFrame' for _, _, name in tasks)
    return sorted(tasks), slow


def task_coverage(tasks, start, end):
    """Milliseconds covered per category. Nested intervals count once within a category."""
    coverage = {}
    until = {}
    for t, duration, name in tasks:
        if t >= end:
            break
        if name.startswith('FunctionCall:websock.js:'):
            key = 'websock_ms'
        elif name.startswith('FunctionCall:display.js:'):
            key = 'display_ms'
        elif name == 'EventDispatch:load':
            key = 'load_ms'
        elif name == 'ThreadControllerImpl::RunTask':
            key = 'main_task_ms'
        elif name == 'FireAnimationFrame':
            key = 'animation_ms'
        elif name in ('MajorGC', 'MinorGC'):
            key = 'gc_ms'
        else:
            continue
        left = max(t, until.get(key, start))
        right = min(t + duration, end)
        if right > left:
            coverage[key] = coverage.get(key, 0) + right - left
            until[key] = right
    return {key: round(value, 2) for key, value in coverage.items()}


def cpu_samples(profile):
    """Count sampled leaf frames without persisting URLs or script sources."""
    labels = {}
    for node in profile['nodes']:
        frame = node['callFrame']
        script = urlsplit(frame['url']).path.rsplit('/', 1)[-1]
        name = frame['functionName'] or '<anonymous>'
        labels[node['id']] = f"{script}:{frame['lineNumber'] + 1} {name}" if script.endswith('.js') else name
    return dict(Counter(labels[i] for i in profile['samples']).most_common())


def visible_shifts(probes):
    """Require unique, non-flat patches to move together in two columns."""
    shifts = []
    for (start, before), (end, after) in zip(probes, probes[1:]):
        votes = Counter()
        for src, dst in zip(before, after):
            old, new = bytes(src), bytes(dst)
            offsets = set()
            for y in range(0, len(new) - 47, 24):
                patch = new[y:y + 48]
                if max(patch) - min(patch) < 32:
                    continue
                pos = old.find(patch)
                if pos >= 0 and pos != y and old.rfind(patch) == pos and new.find(patch) == new.rfind(patch):
                    offsets.add(pos - y)
            votes.update(offsets)
        matches = [dy for dy, count in votes.items() if count >= 2]
        if len(matches) == 1:
            shifts.append(dict(start_ms=start, end_ms=end, up_device_px=matches[0]))
    return shifts


def grid_reversals(turns, shifts):
    """First visible movement in the requested direction before the next turn."""
    for i, (start, direction) in enumerate(turns):
        end = turns[i+1][0] if i+1 < len(turns) else 4000
        match = next((s for s in shifts if start < s['end_ms'] < end
                      and direction * s['up_device_px'] > 0), None)
        yield dict(input_ms=start, direction=direction,
                   wait_ms=match['end_ms']-start if match else None)


def measure(page, proxy, control, base, action, options):
    browser = page.context.browser
    # The 128-frame ring wraps before a four-second sweep finishes.
    # Read once after onset, without draining or restarting the trace.
    capture_startup = action == 'dock' and (options.check_dock_refinement or options.check_dock_startup)
    startup = {}
    if capture_startup:
        def capture_dock_startup():
            startup.update(control.request('metrics')['frame_trace'])
        page.expose_function('captureDockStartup', capture_dock_startup)
    if options.trace_browser:
        browser.start_tracing(page=page, categories=[
            'blink.user_timing', 'devtools.timeline', 'toplevel'])
    redraws = control.request('metrics')['remote_pointer_redraw_requests']
    assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
    if options.profile_cpu:
        profiler = page.context.new_cdp_session(page)
        profiler.send('Profiler.enable')
        profiler.send('Profiler.start')
    ws = proxy.latest()
    start = ws['sent_down']
    clock_offset_ms = (time.time_ns() - time.monotonic_ns()) / 1e6
    ws['downlink_trace'] = []
    ws['delivery_trace'] = []
    ws['uplink_trace'] = []
    result = page.locator('#desktop canvas').first.evaluate("""(canvas, {action, frameInput, gridTravel, traceScroll}) => new Promise(resolve => {
        const dock = action === 'dock', ctx = canvas.getContext('2d');
        const box = canvas.getBoundingClientRect();
        const scale = canvas.width / box.width;
        // Control requests and locator resolution can take several frames.
        // Use the canvas clock for decoded updates as well as visible shifts.
        if (traceScroll && action === 'appearance') window.markSettings('scroll');
        performance.mark('luma-motion-start');
        const start = performance.now();
        if (dock) window.dockStartup = {start, rects:[]};
        if (dock && window.captureDockStartup) setTimeout(() => window.captureDockStartup(), 800);
        let previous, last = 0, next = 0, inputs = 0;
        const gaps = [], samples = [], costs = [], turns = [];
        let lastDirection = 0;
        const epoch = Date.now() - (performance.now() - start);
        let priorColumns, priorTarget = 0, firstInput, dockBaseline, firstDockPixel;
        if (traceScroll) window.scrollProbes = [];
        function tick() {
            const elapsed = performance.now() - start;
            if (elapsed >= 4000) {
                // Start sampling before Python collects traces or waits for the UI.
                if (window.startRefinement) {
                    window.refinement = window.startRefinement();
                    delete window.startRefinement;
                }
                // Separate the startup round trip from pauses during motion.
                // Keep the original inclusive statistics for comparisons.
                const first_ms = gaps[0] ?? null;
                const motion = gaps.slice(1).sort((a,b) => a-b);
                const tail_ms = Math.round(elapsed - last);
                gaps.push(tail_ms);
                gaps.sort((a,b) => a-b);
                const startup = dock ? window.dockStartup : null;
                if (dock) delete window.dockStartup;
                resolve({samples, costs, epoch, inputs, turns,
                         ...(dock ? {first_dock_pixel:firstDockPixel, startup_rects:startup.rects} : {}),
                         changes:gaps.length-1, p95_ms:gaps[Math.floor(gaps.length*.95)],
                         max_ms:gaps.at(-1), first_ms, tail_ms, first_input_ms:firstInput,
                         input_to_change_ms:first_ms === null || firstInput == null || first_ms < firstInput
                             ? null : Math.round(first_ms - firstInput),
                         motion_p95_ms:motion[Math.floor(motion.length*.95)],
                         motion_max_ms:motion.at(-1),
                         pauses_over_100_ms:motion.filter(g=>g>100).length});
                return;
            }
            if (elapsed >= next) {
                next = elapsed + (frameInput ? 0 : 22);
                inputs++;
                if (!dock) window.lastMotionInput = performance.now();
                const options = {bubbles:true, clientX:box.x+310, clientY:box.y+370};
                if (dock) {
                    options.clientX = box.x + 60 + Math.abs(elapsed%2000 - 1000)*.51;
                    options.clientY = box.bottom - 35;
                    firstInput ??= performance.now() - start;
                    canvas.dispatchEvent(new MouseEvent('mousemove', options));
                } else {
                    // Keep the trajectory independent of the browser refresh rate.
                    // The historical 18px at ~30 inputs/s travels 432px per leg.
                    const travel = action === 'launcher' ? gridTravel : 432;
                    const target = (800 - Math.abs(elapsed%1600 - 800)) * (travel / 800);
                    options.deltaY = frameInput ? Math.round(target) - priorTarget
                                                : (elapsed%1600 < 800 ? 18 : -18);
                    priorTarget = Math.round(target);
                    if (traceScroll && action === 'launcher' && options.deltaY) {
                        const direction = Math.sign(options.deltaY);
                        if (lastDirection && direction !== lastDirection)
                            turns.push([Math.round(performance.now()-start), direction]);
                        lastDirection = direction;
                    }
                    if (options.deltaY) firstInput ??= performance.now() - start;
                    canvas.dispatchEvent(new WheelEvent('wheel', options));
                }
            }
            const row = dock ? ctx.getImageData(40*scale,canvas.height-35*scale,550*scale,1)
                             : ctx.getImageData(300*scale,150*scale,1,325*scale);
            let hash = 0;
            for (let i=0; i<row.data.length; i+=4) hash = (31*hash + row.data[i]) | 0;
            // The first lift may only affect an icon edge. Sample RGB across
            // the starting icons until the first change, without adding any
            // events to the historical center-row timing series.
            if (dock && !firstDockPixel && elapsed < 1000) {
                const x = Math.floor(300*scale), w = Math.floor(290*scale);
                const h = Math.floor(80*scale);
                const pixels = ctx.getImageData(x,canvas.height-h,w,h).data;
                if (!dockBaseline) dockBaseline = pixels;
                else {
                    for (let i=0; i<pixels.length; i+=4) {
                        if (pixels[i] === dockBaseline[i] && pixels[i+1] === dockBaseline[i+1] &&
                            pixels[i+2] === dockBaseline[i+2]) continue;
                        firstDockPixel = {ms:Math.round(elapsed-firstInput),
                            x:Math.floor((x+(i/4)%w)/scale),
                            bottom:Math.ceil((h-Math.floor(i/4/w))/scale)};
                        window.dockStartup.done = true;
                        break;
                    }
                }
            }
            // Keep the historical probe and independently check nearby content.
            // A single column may be blank between icons throughout a scroll.
            const columns = [hash];
            const probes = traceScroll && (action === 'launcher' || elapsed < 1000) ? [row.data] : null;
            if (!dock) {
                for (const x of [257.5, 365, 435]) {
                    const pixels = ctx.getImageData(Math.floor(x*scale),150*scale,1,325*scale).data;
                    if (probes) probes.push(pixels);
                    let value = 0;
                    for (let i=0; i<pixels.length; i+=4) value = (31*value + pixels[i]) | 0;
                    columns.push(value);
                }
            }
            const mask = columns.reduce((bits,v,i) =>
                priorColumns && priorColumns[i] !== v ? bits | (1<<i) : bits, 0);
            if (probes && (!priorColumns || mask))
                window.scrollProbes.push([Math.round(elapsed), probes]);
            samples.push([Math.round(elapsed), mask]);
            priorColumns = columns;
            // At logical x=300 the grid shows only the margin of a hovered tile.
            // Measure moving artwork at x=365 while preserving all mask bits.
            const primary = action === 'launcher' ? columns[2] : hash;
            if (previous !== undefined && previous !== primary) {
                gaps.push(Math.round(elapsed-last));
                last = elapsed;
            }
            costs.push(performance.now() - start - elapsed);
            previous = primary;
            requestAnimationFrame(tick);
        }
        tick();
    })""", dict(action=action, frameInput=options.frame_input, gridTravel=options.grid_travel,
                traceScroll=options.trace_settings and action in ('launcher', 'appearance')))
    deliveries = ws.pop('delivery_trace').copy()
    uplink = ws.pop('uplink_trace').copy()
    result['bytes'] = ws['sent_down'] - start
    # Each relay read records its arrival, size, prior queued transmission
    # time and scheduled last-byte delay. Neither delay includes propagation.
    downlink = ws.pop('downlink_trace').copy()
    assert downlink and all(0 <= ahead <= end for _, _, ahead, end in downlink)
    (base/f'{action}-downlink.json').write_text(json.dumps(downlink)+'\n')
    for index, key in ((2, 'backlog'), (3, 'serialization_end')):
        times = sorted(sample[index] for sample in downlink)
        result[f'{key}_ms_p95'] = round(times[int(len(times)*.95)] * 1000, 2)
        result[f'{key}_ms_max'] = round(times[-1] * 1000, 2)
    metrics = control.request('metrics')
    result['early_pointer_redraws'] = metrics['remote_pointer_redraw_requests'] - redraws
    trace = metrics['frame_trace']
    control.request('trace_frames', enabled=False)
    (base/f'{action}-frames.json').write_text(json.dumps(trace, indent=2)+'\n')
    if options.profile_cpu:
        counts = cpu_samples(profiler.send('Profiler.stop')['profile'])
        profiler.detach()
        (base/f'{action}-cpu.json').write_text(json.dumps(counts, indent=2)+'\n')
    if options.trace_browser:
        tasks, slow = browser_tasks(browser.stop_tracing())
        flips = page.evaluate('''() => {
            const origin = performance.getEntriesByName('luma-motion-start').at(-1).startTime;
            return window.lumaFlips.splice(0).filter(([t]) => t >= origin && t < origin+4000)
                .map(([t, ...sample]) => [Math.round(t-origin), ...sample]);
        }''')
        (base/f'{action}-flips.json').write_text(json.dumps(flips)+'\n')
        (base/f'{action}-slow-tasks.json').write_text(json.dumps(slow)+'\n')
        result['task_coverage'] = task_coverage(tasks, 0, 4000)
        (base/f'{action}-tasks.json').write_text(json.dumps(tasks)+'\n')
    turns = result.pop('turns')
    if options.trace_settings and action in ('launcher', 'appearance'):
        # Serialize after motion so extraction cannot interrupt animation.
        probes = page.evaluate('''() => window.scrollProbes.map(([t, cols]) =>
            [t, cols.map(c => Array.from(c.filter((v, i) => i % 4 === 0)))])''')
        shifts = visible_shifts(probes)
        if action == 'launcher':
            result['reversals'] = list(grid_reversals(turns, shifts))
        (base/f'{action}-shifts.json').write_text(json.dumps(shifts)+'\n')
        result['first_upward_ms'] = next((s['end_ms'] for s in shifts if s['up_device_px'] > 0), None)
    samples = result.pop('samples')
    (base/f'{action}-canvas.json').write_text(json.dumps(samples)+'\n')

    def intervals(times):
        return [b-a for a, b in zip(times, times[1:])]

    assert result['changes'] > 5, result
    result['raf_max_ms'] = max(intervals([t for t, _ in samples]))
    changes = [t for t, mask in samples if mask]
    # Downstream bytes include protocol overhead. Count visible changes across
    # all probes, since the original single column can fall between icons.
    assert len(changes) > 5, result
    result['any_probe_changes'] = len(changes)
    result['bytes_per_visible_change'] = round(result['bytes'] / len(changes))
    visible = sorted(intervals(changes))
    result['any_probe_max_ms'] = visible[-1]
    result['any_probe_p95_ms'] = visible[int(.95*len(visible))]
    result['any_probe_pauses_over_100_ms'] = sum(gap > 100 for gap in visible)
    frames = trace['samples']
    assert trace['enabled'] and frames
    costs, epoch = result.pop('costs'), result.pop('epoch')
    if capture_startup:
        assert startup, 'missing early Dock frame trace'
        assert startup['generation'] == trace['generation'] and not startup['overwritten']
        (base/'dock-startup.json').write_text(json.dumps(startup, indent=2)+'\n')
        offset = startup['session_epoch_us'] / 1000 - epoch
        # A single header exit can share the first frame. Allow an
        # incidental clock tick too, but catch sustained two-edge damage.
        joint = peak = 0
        for frame in startup['samples']:
            commits = frame['surface_commits']
            joint = joint + 1 if commits.get('dock') and commits.get('menu_bar') else 0
            peak = max(peak, joint)
        result['joint_panel_dock_run'] = peak
        assert peak <= 2, f'menu bar and Dock committed together for {peak} consecutive frames'
        first = next((f for f in startup['samples'] if f['surface_commits'].get('dock')), None)
        assert first is not None, 'no Dock startup frames'
        render = offset + first['start_us'] / 1000
        result['dock_render_ms'] = round(render, 2)
        if first['pending_commits'] == 1 and first['oldest_commit_wait_us'] is not None:
            result['dock_commit_ms'] = round(render - first['oldest_commit_wait_us'] / 1000, 2)
        exported = next((f for f in startup['samples'] if f['index'] >= first['index']
                         and 'headless_export' in f), None)
        if exported:
            result['export_after_dock_ms'] = round(offset + (
                exported['start_us'] + exported['total_us']) / 1000, 2)
    if 'session_epoch_us' in trace:
        assert len(costs) == len(samples) and deliveries
        timeline = motion_timeline(samples, costs, epoch, trace, deliveries)
        timeline['upstream_writes'] = [[round(us / 1000 - epoch, 2), size] for us, size in uplink]
        # Relay arrivals use monotonic seconds, unlike socket writes.
        timeline['downlink_origin_ms'] = clock_offset_ms - epoch
        result['long_gap_delivery_percent'] = downlink_coverage(
            timeline, downlink, options.mbps, options.rtt_ms)
        timeline['clock_drift_ms'] = round((time.time_ns() - time.monotonic_ns()) / 1e6 - clock_offset_ms, 3)
        assert len(timeline['gaps']) == sum(gap >= 50 for gap in visible)
        assert any(0 <= t <= samples[-1][0] for t, _ in timeline['exports'])
        if options.trace_browser:
            timeline['late_ticks'] = [
                dict(start_ms=a, end_ms=b, coverage=task_coverage(tasks, a, b))
                for (a, _), (b, _) in zip(samples, samples[1:]) if b-a >= 50]
            for gap in timeline['gaps']:
                gap['task_coverage'] = task_coverage(tasks, gap['start_ms'], gap['end_ms'])
        (base/f'{action}-timeline.json').write_text(json.dumps(timeline)+'\n')
        result['probe_p95_ms'] = round(sorted(costs)[int(.95*len(costs))], 2)
        result['long_gaps'] = dict(total=len(timeline['gaps']),
                                   with_writes=sum(g['socket_bytes'] > 0 for g in timeline['gaps']),
                                   late_tick=sum(g['max_tick_ms'] >= 50 for g in timeline['gaps']))
    result['frames'] = trace['total']
    result['sampled'] = len(frames)
    result['backdrop'] = backdrop_reuse(frames)
    # The wallpaper is stationary throughout these scenes. Require a run
    # beyond the surface damage history, allowing transient popup changes.
    assert result['backdrop']['longest_reuse'] >= 12, (action, result['backdrop'])
    for key in ('interval_us', 'total_us', 'bind_render_us', 'oldest_commit_wait_us'):
        values = sorted(frame[key] for frame in frames if frame.get(key) is not None)
        if values:
            result[key + '_p95'] = values[int(len(values) * .95)]
    # First observed surface commit per render cycle, not a client timestamp.
    commits = [frame['start_us'] - frame['oldest_commit_wait_us'] for frame in frames
               if frame.get('oldest_commit_wait_us') is not None]
    commit_gaps = sorted(intervals(commits))
    if commit_gaps:
        result['observed_commit_gap_p95_us'] = commit_gaps[int(.95 * len(commit_gaps))]
    exports = [frame for frame in frames if 'headless_export' in frame]
    assert exports, 'expected a traced headless export during motion'
    result['exports'] = len(exports)
    ends = [frame['start_us'] + frame['total_us'] for frame in exports]
    gaps = sorted(intervals(ends))
    result['sampled_export_gap_max_us'] = gaps[-1] if gaps else None
    result['sampled_export_gap_p95_us'] = gaps[int(len(gaps) * .95)] if gaps else None
    result['non_export_frames'] = len(frames) - len(exports)
    skips = {'no_damage': 0, 'awaiting_request': 0}
    for frame in frames:
        if 'headless_export' in frame:
            assert 'headless_skip' not in frame, frame
            continue
        reason = frame.get('headless_skip')
        assert reason in skips, frame
        skips[reason] += 1
    result['export_skips'] = skips
    result['export_gaps_at_least_50ms'] = long_export_gaps(frames)
    assert sum(result['export_gaps_at_least_50ms'].values()) == sum(gap >= 50_000 for gap in gaps)
    areas = [frame['headless_export']['pixels'] for frame in exports]
    full = [frame['physical_size'][0] * frame['physical_size'][1] for frame in exports]
    assert all(0 < area <= limit for area, limit in zip(areas, full))
    result['partial_exports'] = sum(area < limit for area, limit in zip(areas, full))
    # Fewer exports can lower total pixels while making motion less smooth.
    # Keep the per-export distribution alongside the end-to-end canvas gaps.
    result['sampled_export_pixels'] = sum(areas)
    result['pixels_per_export_median'] = median(areas)
    result['pixels_per_export_p95'] = sorted(areas)[int(.95 * len(areas))]
    result['readback_fraction'] = sum(areas) / sum(full)
    # Compare same-frame damage before the exporter accumulates skipped frames.
    if 'damage' in trace:
        damage = trace['damage']
        assert 0 <= damage['expanded_frames'] <= damage['frames'] <= len(frames), damage
        assert 0 <= damage['bounds_pixels'] <= sum(
            f['physical_size'][0] * f['physical_size'][1] for f in frames), damage
        result['damage'] = damage
    direct = [area < limit for frame, area, limit in zip(exports, areas, full)
              if frame.get('backdrop_filters', {}).get('direct_layers')]
    result['direct_material_exports'] = len(direct)
    result['partial_material_exports'] = sum(direct)
    copies, maps = [], []
    for frame in exports:
        timing = frame['headless_export']
        if 'copy_framebuffer_us' in timing:
            copy = timing['copy_framebuffer_us']
            assert 0 <= copy <= timing['readback_us'], timing
            copies.append(copy)
            maps.append(timing['readback_us'] - copy)
    if copies:
        assert len(copies) == len(exports)
        result['copy_framebuffer_us_p95'] = sorted(copies)[int(len(copies) * .95)]
        result['map_texture_us_p95'] = sorted(maps)[int(len(maps) * .95)]
    for key in ('readback_us', 'publish_us', 'other_bind_render_us'):
        values = []
        for frame in exports:
            timing = frame['headless_export']
            remainder = frame['bind_render_us'] - timing['readback_us'] - timing['publish_us']
            assert remainder >= 0
            values.append(timing.get(key, remainder))
        result[key + '_p95'] = sorted(values)[int(len(values) * .95)]
    assert proxy.latest() is ws, result
    return result


def compare_dock_strip(base, phase, settled, refreshed):
    if settled == refreshed:
        return
    images = []
    for label, url in [('settled', settled), ('refreshed', refreshed)]:
        path = base / f'dock-{phase}-{label}.png'
        path.write_bytes(base64.b64decode(url.split(',', 1)[1]))
        with Image.open(path) as image:
            images.append(image.convert('RGB'))
    diff = ImageChops.difference(*images)
    pixels = sum(pixel != (0, 0, 0) for pixel in diff.getdata())
    raise AssertionError(f'lossless refresh changed settled Dock pixels during {phase}: '
                         f'{pixels} pixels, bounds {diff.getbbox()}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rtt-ms', type=int, default=90, help='added round-trip delay')
    parser.add_argument('--mbps', type=float, default=30, help='link cap, 0 for unlimited')
    parser.add_argument("--opaque-popups", action="store_true", help="disable popup translucency in the test session")
    parser.add_argument('--profile-cpu', action='store_true', help='sample browser JavaScript leaf frames')
    parser.add_argument('--standard', action='store_true', help='use the default 1x preview on the same HiDPI client')
    parser.add_argument('--check-dock-startup', action='store_true',
                        help='check menu bar and Dock frame overlap without requiring lossless HD')
    parser.add_argument('--check-dock-refinement', action='store_true',
                        help='verify temporary quality 6 and exact settled Dock pixels on slow HD links')
    parser.add_argument("--dock-only", action="store_true", help="stop after the Dock sweep and settled hint checks")
    parser.add_argument('--frame-input', action='store_true', help='drive motion on every browser animation frame')
    parser.add_argument('--trace-browser', action='store_true', help='record Chromium main thread task timings')
    parser.add_argument('--long-grid', action='store_true',
                        help='extend the isolated catalog and require room for a full scroll leg')
    parser.add_argument('--grid-travel', type=int, default=432,
                        help='logical pixels per 800 ms launcher leg with --frame-input')
    parser.add_argument('--sidebar-delay-ms', type=int, default=1600,
                        help='probe sidebar input this long after shrinking the viewport')
    parser.add_argument('--section-delay-ms', type=int, default=0,
                        help='wait after Displays opens before clicking Appearance')
    parser.add_argument('--settings-delay-ms', type=int, default=900,
                        help='wait after moving over Appearance before scrolling (default 900 ms)')
    parser.add_argument('--resume-scroll', action='store_true',
                        help='reverse by 48 logical pixels during the settings lossless repaint')
    parser.add_argument('--trace-settings', action='store_true',
                        help='trace launcher and settings scroll displacement and HD frame boundaries')
    parser.add_argument('--check-grid-refinement', action='store_true',
                        help='time grid settling and compare settled pixels with a lossless repaint')
    parser.add_argument('--motion-jpeg', action='store_true',
                        help='experiment with JPEG for a sustained HD launcher gesture in the isolated viewer')
    parser.add_argument('--check-dock-cache', action='store_true',
                        help='require a verified cache restore on Dock exit, including refinement checks')
    parser.add_argument('--check-dock-input', action='store_true',
                        help='exercise keyboard focus, pin reordering and launch after a sweep')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'),
                        help='launch a validated release with its unmodified viewer')
    args = parser.parse_args()
    if args.check_dock_input and not args.dock_only:
        parser.error('--check-dock-input requires --dock-only')
    if args.check_dock_cache:
        args.check_dock_refinement = True
    if args.resume_scroll and not args.trace_settings:
        parser.error('--resume-scroll requires --trace-settings')
    if args.trace_settings and (args.standard or args.dock_only):
        parser.error('--trace-settings requires the HD settings sequence')
    if args.check_grid_refinement and (args.dock_only or args.standard or args.motion_jpeg):
        parser.error('--check-grid-refinement requires normal HD launcher negotiation')
    if args.dock_only and (args.motion_jpeg or args.grid_travel != 432):
        parser.error("--dock-only does not exercise launcher options")
    if args.motion_jpeg and args.standard:
        parser.error('motion JPEG experiment requires HD')
    if args.grid_travel <= 0 or (args.grid_travel != 432 and not args.frame_input):
        parser.error('custom grid travel requires --frame-input and a positive distance')
    if args.long_grid and (args.dock_only or not args.frame_input):
        parser.error('--long-grid requires --frame-input and a launcher run')
    if not math.isfinite(args.mbps * 1_000_000):
        parser.error('link cap must be finite')
    if min(args.rtt_ms, args.mbps, args.settings_delay_ms, args.section_delay_ms, args.sidebar_delay_ms) < 0:
        parser.error('link parameters and settings delay must be nonnegative')
    launch, bundle = helpers['launch'], None
    if args.installed_bundle:
        if (args.trace_browser or args.motion_jpeg or args.check_dock_refinement
                or args.check_grid_refinement or args.trace_settings):
            parser.error('viewer instrumentation requires a workspace run')
        product, bundle, launch = helpers['installed_launch'](*args.installed_bundle)
    base = Path(tempfile.mkdtemp(prefix='preview-motion-', dir=ROOT/'.local/verification'))
    home, run = base/'home', base/'live'
    home.mkdir(mode=0o700)
    print(base, flush=True)
    with launch(run, home, None, demo=False, remote=True,
                extra_args=['--headless', '--desktop-preview', '--profile', 'release']) as (_, session), \
            ControlClient(session['runtime']) as control:
        if bundle:
            assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
        if args.long_grid:
            # Keep the same speed and reversal times as the short catalog.
            # Late-sorting test entries live only in this disposable profile.
            directory = run/'data/applications'
            # Avoid measuring cache hits on a grid of identical artwork.
            theme = Path('/usr/share/icons/Adwaita/48x48')
            icons = sorted(icon for icon in theme.glob('*/*.png')
                           if 'symbolic' not in icon.name and not icon.is_symlink())
            assert len(icons) >= 48, 'long grid needs 48 installed Adwaita icons'
            for i, icon in enumerate(icons[:48]):
                entry = directory/f'org.luma.MotionSample{i:02d}.desktop'
                entry.write_text(f'[Desktop Entry]\nType=Application\nName=Zoom {i:02d}\n'
                                 f'Icon={icon}\nExec=/usr/bin/true\n')
        if args.opaque_popups:
            preference = run/"config/luma/appearance.json"
            appearance = read_private_json(preference, 4096)
            write_private_json(preference, dict(appearance, translucent_popups=False))
        url = (run/'remote-url').read_text().strip()
        with closing(FaultProxy(urlsplit(url).port, delay=args.rtt_ms / 2000,
                                bits_per_second=args.mbps * 1000000 or None,
                                path='/websocket')) as proxy, sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path=os.getenv('LUMA_TEST_CHROMIUM', '/usr/bin/chromium'),
                                             chromium_sandbox=True)
            page = browser.new_page(viewport={'width': 640, 'height': 854}, device_scale_factor=2)
            if args.trace_browser:
                # Time only Luma's publication path. Queuing a future flip
                # is not a publication. Keep the upstream display untouched.
                source = (ROOT/'remote/canvas-damage.js').read_text()
                marker = '    const bounds = this._damageBounds;\n    const copies ='
                assert source.count(marker) == 1
                source = source.replace(marker, '''    const started = performance.now(), tracked = tiles.size;
    let splitCopies = 0;
    try {
''' + marker)
                source = source.replace('    tiles.clear();\n    useBoundingBox = false;',
                                        '    splitCopies = copies?.length || 0;\n    tiles.clear();\n    useBoundingBox = false;')
                end = '  };\n}'
                assert source.count(end) == 1
                source = source.replace(end, '''    } finally {
      window.lumaFlips.push([started, performance.now()-started, tracked, splitCopies]);
    }
''' + end)
                page.add_init_script('window.lumaFlips = []')
                page.route('**/canvas-damage.js*', lambda route: route.fulfill(
                    content_type='application/javascript', body=source))
            sockets = []
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            def opened(socket):
                if urlsplit(socket.url).path != '/websocket':
                    return
                if sockets:
                    # The gateway replaces this file when the next lease closes.
                    previous = run/'remote-transport.json'
                    if previous.exists():
                        (base/f'transport-before-retry-{len(sockets)}.json').write_bytes(previous.read_bytes())
                sockets.append(socket)
            page.on('websocket', opened)
            if args.trace_settings:
                def record_loss(event):
                    with (base/'connection-loss.jsonl').open('a') as stream:
                        stream.write(json.dumps(event)+'\n')
                page.expose_function('recordConnectionLoss', record_loss)
                page.add_init_script('''
                    new MutationObserver(changes => {
                        for (const change of changes) {
                            const {healthReason, healthDetails} = change.target.dataset;
                            if (healthReason) window.recordConnectionLoss({
                                ms: performance.now(), healthReason, healthDetails
                            });
                        }
                    }).observe(document, {subtree:true, attributes:true, attributeFilter:['data-health-reason']});
                ''')
            scale = 1 if args.standard else 2
            if args.motion_jpeg or args.check_dock_refinement or args.check_grid_refinement or args.trace_settings:
                original = (ROOT/'remote/viewer.js').read_text()
                marker = 'if (!this.scrollPreviewQuality && lowBandwidthPreview()'
                assert original.count(marker) == 1
                modified = original.replace(marker, marker.replace('if (', 'if (window.motionJPEG || '))
                modified += """
window.motionQuality = () => rfb.scrollPreviewQuality;
window.scrollProbe = () => ({width:rfb._fbWidth,height:rfb._fbHeight,rate:rfb.losslessBitsPerMs,
  level:rfb.hdScrollQuality,quality:rfb.scrollPreviewQuality});
window.motionBytes = () => rfb.health.receivedBytes;
window.dockTravel = () => rfb.bottomTravel;
window.scrollTravel = () => rfb.scrollTravel;
window.setMotionJPEG = (enabled, box) => {
    window.motionJPEG = enabled;
    rfb._sendEncodings();
    if (!enabled) {
        const [x,y,w,h] = box || [0,0,rfb._fbWidth,rfb._fbHeight];
        rfb.fullFrameReady = false;
        rfb.unpaintedFrame = [[x, y, x+w, y+h]];
        RFB.messages.fbUpdateRequest(rfb._sock, false, x, y, w, h);
    }
};
window.motionReady = () => {
    return rfb.fullFrameReady && !rfb._display.pending();
};
"""
                if args.check_grid_refinement:
                    for marker, event in [
                        ('const complete = strip || super._handleDataRect();', 'rect'),
                        ('this.health?.frameDecoded(fullFrame);', 'decoded'),
                    ]:
                        assert modified.count(marker) == 1
                        modified = modified.replace(marker, marker + """
      if (window.jumpTrace && (EVENT === 'decoded' || (complete && this._FBU.encoding === encodings.encodingCopyRect)))
          window.jumpTrace.push([+(performance.now()-window.lastMotionInput).toFixed(2), EVENT,
              this.health.receivedBytes-window.jumpStartBytes, this._FBU.width, this._FBU.height]);
""".replace('EVENT', repr(event)))
                    marker = 'const quality = compact ? MEDIUM_SCROLL_QUALITY : this.hdScrollQuality;'
                    assert modified.count(marker) == 1
                    modified = modified.replace(marker, marker + '''
    if (compact && !this.scrollPreviewQuality && window.gridFallback === null) {
      window.gridFallback = {magnitude, travel:this.scrollTravel, budget:this.losslessStripBudget,
        rate:this.losslessBitsPerMs, copyRemainingMs:Math.round(this.copyScrollUntil-now)};
    }''')
                    marker = 'now < this.copyScrollUntil) return;'
                    assert modified.count(marker) == 1
                    modified = modified.replace(marker, """
        now < this.copyScrollUntil) {
      window.losslessStripSteps = (window.losslessStripSteps || 0) + 1;
      return;
    }""")
                if args.check_dock_refinement:
                    marker = 'const complete = strip || super._handleDataRect();'
                    assert modified.count(marker) == 1
                    modified = modified.replace(marker, marker + '''
    const startup = window.dockStartup;
    if (startup && !startup.done && startup.rects.length < 64) {
      const {x, y, width, height, encoding} = this._FBU;
      if (width * height > 256 && y + height > this._fbHeight - 160)
        startup.rects.push({ms:Math.round(performance.now()-startup.start),
                            x, y, width, height, encoding, complete, pending:this._display.pending()});
    }
    ''')
                    marker = 'else this._display.blitImage(x, y, width, height, pixels, 0);'
                    assert modified.count(marker) == 1
                    modified = modified.replace(marker, marker + '\n        window.stripRestores = (window.stripRestores || 0) + 1;')
                    marker = 'if (!draining && !deferDockPull && !this._display.pending())'
                    assert original.count(marker) == 1
                    modified = modified.replace(marker, '''
      if (!draining && deferDockPull && !this.frameStart && !this._display.pending())
        window.deferredDockPulls = (window.deferredDockPulls || 0) + 1;
      ''' + marker)
                    marker = '          this.bottomStartX = point[0];'
                    assert modified.count(marker) == 1
                    modified = modified.replace(marker, marker + ' window.dockSweepStart = now;')
                    marker = 'this.narrowSweep = narrow;'
                    assert modified.count(marker) == 1
                    modified = modified.replace(marker, marker + """
            if (narrow && this.awaitingDockPixels) {
              window.earlySweepDistance ??= Math.abs(point[0] - this.bottomStartX);
              (window.earlySweeps ??= []).push([Math.abs(point[0] - this.bottomStartX),
                this.losslessBitsPerMs, now - window.dockSweepStart]);
            }
            """)
                    marker = 'this.motionTimer = setTimeout(pull, '
                    assert modified.count(marker) == 1
                    modified = modified.replace(marker, """
      if (narrowDock) window.narrowDockTicks = (window.narrowDockTicks || 0) + 1;
      """ + marker)
                    marker = 'this.motionTimer = setTimeout(pull, delay);'
                    if marker in modified:
                        modified = modified.replace(marker, marker + """
      if (slowDock) window.slowDockTicks = (window.slowDockTicks || 0) + 1;
      """)
                if args.trace_settings:
                    marker = 'if (!draining && !deferDockPull && !this._display.pending())'
                    assert modified.count(marker) == 1
                    modified = modified.replace(marker, '''
      if (draining && carry && !carry.scrolling && !deferDockPull && !this._display.pending())
          window.settingsTrace?.push([now, 'correction-wait', this.health.receivedBytes,
              this.scrollPreviewQuality, !!this.frameStart]);
      ''' + marker)
                    marker = '  _sendEncodings(outputBoundary = false) {'
                    assert modified.count(marker) == 1
                    modified = modified.replace(marker, marker + """
    window.settingsTrace?.push([performance.now(), 'encoding', this.health?.receivedBytes,
        this.scrollPreviewQuality, document.body.dataset.state,
        new Error().stack.split('\\n').slice(2,5).map(line => line.trim().split(' (')[0])]);
""")
                    marker = 'const complete = strip || super._handleDataRect();'
                    assert modified.count(marker) == 1
                    modified = modified.replace(marker, marker + """
    if (complete && window.settingsTrace) {
        const {encoding, x, y, width, height} = this._FBU;
        window.settingsRects.push([encoding, x, y, width, height]);
    }
""")
                    marker = 'this.health?.frameDecoded(fullFrame);'
                    assert modified.count(marker) == 1
                    modified = modified.replace(marker, marker + """
      window.settingsTrace?.push([performance.now(), 'decoded', this.health.receivedBytes,
                                  this.scrollPreviewQuality, this._display.pending(), window.settingsRects.splice(0)]);
""")
                    modified += """
window.settingsClick = () => ({
    bottomHint: performance.now() < rfb.launchUntil,
    frameBytes: rfb.frameStart ? rfb.health.receivedBytes - rfb.frameStart.bytes : 0,
    quality: rfb.scrollPreviewQuality
});
window.markSettings = name => {
    window.settingsRects ??= [];
    window.settingsTrace ??= [];
    window.settingsTrace.push([performance.now(), name, rfb.health.receivedBytes,
                               rfb.scrollPreviewQuality, rfb._display.pending()]);
};
"""
                page.route('**/viewer.js*', lambda route: route.fulfill(content_type='application/javascript', body=modified))
            page.goto(viewer_url(proxy.url(url), 'low-bandwidth' if args.standard else 'hd'))
            page.locator('body[data-state=connected]').wait_for(timeout=25000)
            page.wait_for_timeout(1000)
            canvas = page.locator('#desktop canvas').first
            assert canvas.evaluate('c => c.width') == 640 * scale
            box = canvas.bounding_box()
            def arm_refinement(region, resume=False):
                canvas.evaluate("""(c, [region, resume]) => {
                  window.startRefinement = async () => {
                    const read = () => new Uint32Array(c.getContext('2d').getImageData(...region).data.buffer);
                    const elapsed = () => Math.round(performance.now() - window.lastMotionInput);
                    let prior = read();
                    const baseline_ms = elapsed();
                    const changes = [], damage = [];
                    // Count all desktop traffic, including outstanding scroll
                    // frames. A quality switch can precede their arrival.
                    const initialBytes = window.motionBytes();
                    const received = () => window.motionBytes() - initialBytes;
                    let lossless_ms = window.motionQuality() ? null : baseline_ms;
                    let reference, restart_ms, response_ms;
                    const stride = region[2], shift = 96 * stride;
                    while (elapsed() < 3000) {
                        await new Promise(resolve => setTimeout(resolve, 50));
                        const current = read();
                        if (lossless_ms === null && !window.motionQuality()) lossless_ms = elapsed();
                        if (current.some((p,i) => p !== prior[i])) {
                            changes.push(elapsed());
                            let pixels = 0, left = stride, right = 0, top = region[3], bottom = 0;
                            for (let y = 0, i = 0; y < region[3]; ++y) {
                                for (let x = 0; x < stride; ++x, ++i) {
                                    if (current[i] === prior[i]) continue;
                                    ++pixels;
                                    left = Math.min(left, x);
                                    right = Math.max(right, x);
                                    top = Math.min(top, y);
                                    bottom = y;
                                }
                            }
                            damage.push({pixels, received_bytes:received(), bounds:[left,top,right+1,bottom+1],
                                         quality:window.motionQuality()});
                        }
                        prior = current;
                        if (resume && !reference && elapsed() >= 520) {
                            reference = current;
                            const box = c.getBoundingClientRect();
                            restart_ms = elapsed();
                            c.dispatchEvent(new WheelEvent('wheel', {bubbles:true, cancelable:true,
                                clientX:box.x+310, clientY:box.y+370, deltaY:-48}));
                        } else if (reference && response_ms === undefined) {
                            // Only compare pixels that differ from the original
                            // position so a flat background cannot pass.
                            let matches = 0, distinct = 0;
                            for (let i = shift; i < current.length; i += 3) {
                                if (reference[i] === reference[i-shift]) continue;
                                distinct++;
                                if (current[i] === reference[i-shift]) matches++;
                            }
                            if (distinct >= 500 && matches >= distinct * .8) response_ms = elapsed() - restart_ms;
                        }
                    }
                    window.regionDifference = () => read().reduce((n,p,i) => n + (p !== prior[i]), 0);
                    return {region, baseline_ms, lossless_ms, received_bytes:received(), changes, damage, settled_ms:changes.at(-1) ?? null,
                            ...(resume ? {restart_ms, response_ms} : {})};
                  };
                }""", [region, resume])

            def check_refinement(coverage=None):
                settle = canvas.evaluate("""async (c, coverage) => {
                    const result = await window.refinement;
                    delete window.refinement;
                    if (window.motionQuality()) throw Error('temporary quality still active');
                    if (coverage) {
                        const read = () => new Uint32Array(c.getContext('2d').getImageData(...coverage).data.buffer);
                        const before = read();
                        window.coverageDifference = () => read().reduce((n,p,i) => n + (p !== before[i]), 0);
                        result.coverage = coverage;
                    }
                    window.setMotionJPEG(false, coverage || result.region);
                    return result;
                }""", coverage)
                for _ in range(200):
                    page.wait_for_timeout(50)
                    if page.evaluate('window.motionReady()'):
                        break
                else:
                    raise AssertionError('lossless refresh timed out')
                settle['different_pixels'] = page.evaluate('window.regionDifference()')
                if coverage:
                    settle['coverage_difference'] = page.evaluate('window.coverageDifference()')
                return settle

            if args.check_dock_refinement:
                snapshot = '''c => {
                    const strip = document.createElement('canvas');
                    strip.width = c.width;
                    strip.height = 240;
                    strip.getContext('2d').drawImage(c, 0, 240-c.height);
                    return strip.toDataURL();
                }'''
                def check_strip(phase):
                    page.wait_for_timeout(2000)
                    if phase in ('hover', 'fine-steps'):
                        tail = page.evaluate('window.finishDockTail()')
                        (base/f'dock-{phase}-tail.json').write_text(json.dumps(tail, indent=2)+'\n')
                        results['dock'][phase.replace('-', '_') + '_tail'] = tail[-1]
                    settled = canvas.evaluate(snapshot)
                    page.evaluate("""() => {
                        if (window.motionQuality()) throw Error('temporary quality still active');
                        const c = document.querySelector('#desktop canvas');
                        window.setMotionJPEG(false, [0,c.height-240,c.width,240]);
                    }""")
                    for _ in range(100):
                        page.wait_for_timeout(100)
                        if page.evaluate('window.motionReady()'):
                            break
                    else:
                        raise AssertionError('lossless Dock refresh timed out')
                    compare_dock_strip(base, phase, settled, canvas.evaluate(snapshot))
            results = {'network': vars(args), 'dock': measure(page, proxy, control, base, 'dock', args),
                       'browser_version': browser.version, 'core': session['compositor_build']['sha256']}
            if bundle:
                results['installed_bundle'] = {k: bundle[k] for k in ('name', 'commit', 'profile')}
            # A fast sweep may skip names, but resting must still show the
            # correct label without a click or a second pointer movement.
            if args.check_dock_refinement:
                start_tail = '''c => {
                    const ctx = c.getContext('2d');
                    const samples = [];
                    const start = performance.now(), bytes = window.motionBytes();
                    let prior, lastChange = null;
                    const sample = () => {
                        const pixels = ctx.getImageData(0,c.height-240,c.width,240).data;
                        let hash = 0;
                        for (let i=0; i<pixels.length; i+=124)
                            hash = Math.imul(31,hash) + (pixels[i]<<16 | pixels[i+1]<<8 | pixels[i+2]) | 0;
                        const ms = Math.round(performance.now()-start);
                        if (prior !== undefined && hash !== prior) lastChange = ms;
                        prior = hash;
                        samples.push({ms, lastChange, quality:window.motionQuality(),
                                      bytes:window.motionBytes()-bytes, hash});
                    };
                    sample();
                    const timer = setInterval(sample, 50);
                    window.finishDockTail = () => { clearInterval(timer); sample(); return samples; };
                }'''
                canvas.evaluate(start_tail)
            page.mouse.move(232, box['y'] + box['height'] - 42)
            for _ in range(40):
                page.wait_for_timeout(50)
                ui = json.loads((run/'shell-state.json').read_text())['switcher_ui']
                hint = ui.get('dock_name_hint', {})
                if (hint.get('source') == 'pointer' and hint.get('text') == 'System Settings'
                        and hint.get('name_presented') and not hint['truncated']):
                    scales = {button['desktop_id']: button['icon_scale'] for button in ui['dock_buttons']}
                    if 1 < scales['org.luma.Notes.desktop'] < scales['org.luma.Settings.desktop']:
                        results['dock']['settled_scales'] = scales
                        break
            else:
                raise AssertionError(('missing settled Dock name or neighbor growth', hint, ui['dock_buttons']))
            results['dock']['sweeps'] = ui['dock_sweeps']
            assert not ui['dock_sweeping'] and ui['dock_sweeps'] > 0, ui['dock_sweeps']
            results['dock']['settled_hint'] = hint['text']
            if args.check_dock_refinement:
                check_strip('hover')
                results['dock']['exact_hover'] = True
                results['dock']['hover_restores'] = page.evaluate('window.stripRestores || 0')
                distance = page.evaluate('window.earlySweepDistance ?? null')
                results['dock']['early_sweep_distance'] = distance
                sweeps = results['dock']['early_sweeps'] = page.evaluate('window.earlySweeps || []')
                for travel, rate, elapsed in sweeps:
                    assert travel >= 96 and elapsed >= 0, sweeps
                results['dock']['narrow_ticks'] = page.evaluate('window.narrowDockTicks || 0')
                results['dock']['slow_ticks'] = page.evaluate('window.slowDockTicks || 0')
                results['dock']['deferred_pulls'] = page.evaluate('window.deferredDockPulls || 0')
                negotiation = (run/'remote-exporter-1.log').read_text()
                assert 'Using image quality level 6 ' in negotiation
                results['dock']['compressed_sweep'] = 'Using image quality level 4 ' in negotiation
                if results['dock']['narrow_ticks']:
                    assert results['dock']['compressed_sweep'], 'no narrow Dock sweep negotiated'
                # Measure vertical entry and exit separately from a sweep.
                # Stop sampling before the forced lossless comparison.
                watch_strip = '''c => {
                    const ctx = c.getContext('2d');
                    const read = () => new Uint32Array(ctx.getImageData(0,c.height-240,c.width,240).data.buffer);
                    let prior = read();
                    window.dockTransition = new Promise(resolve => {
                        const timeout = setTimeout(() => resolve(null), 3000);
                        c.addEventListener('mousemove', () => {
                            window.transitionEpoch = Date.now();
                            window.beforeTransition = window.stripRestores || 0;
                            const start = performance.now(), changes = [];
                            function sample() {
                                const elapsed = Math.round(performance.now() - start);
                                const current = read();
                                for (let i=0; i<current.length; ++i) {
                                    if (prior[i] !== current[i]) {
                                        changes.push(elapsed);
                                        break;
                                    }
                                }
                                prior = current;
                                if (elapsed < 1900) requestAnimationFrame(sample);
                                else {
                                    clearTimeout(timeout);
                                    resolve(changes);
                                }
                            }
                            requestAnimationFrame(sample);
                        }, {once:true});
                    });
                }'''
                def measure_transition(phase, y):
                    assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
                    socket = proxy.latest()
                    socket['delivery_trace'] = []
                    canvas.evaluate(watch_strip)
                    page.mouse.move(310, y)
                    check_strip(phase)
                    changes = page.evaluate('window.dockTransition')
                    assert changes, f'Dock did not respond to pointer {phase}'
                    results['dock'][phase + '_changes_ms'] = changes
                    restores = page.evaluate('(window.stripRestores || 0) - window.beforeTransition')
                    results['dock'][phase + '_restores'] = restores
                    trace = control.request('metrics')['frame_trace']
                    control.request('trace_frames', enabled=False)
                    epoch = page.evaluate('window.transitionEpoch')
                    offset = trace['session_epoch_us'] / 1000 - epoch
                    exports = [[round(offset + (f['start_us'] + f['total_us']) / 1000, 2),
                                f['headless_export']['pixels']] for f in trace['samples'] if 'headless_export' in f]
                    writes = [[round(us / 1000 - epoch, 2), size] for us, size in socket.pop('delivery_trace')
                              if 0 <= us / 1000 - epoch < 1900]
                    results['dock'][phase + '_bytes'] = sum(size for _, size in writes)
                    (base/f'dock-{phase}.json').write_text(json.dumps(dict(epoch=epoch, exports=exports,
                        writes=writes, changes=changes, restores=restores), indent=2)+'\n')
                    return restores

                restores = measure_transition('exit', box['y'] + 370)
                if args.check_dock_cache:
                    assert restores > 0, 'Dock exit did not reuse resting pixels'
                results['dock']['exact_return'] = True
                # One vertical entry, with no horizontal sweep to extend the timer.
                if args.mbps == 30:
                    # Cross the 160 physical pixel band before reaching the inner 64 logical pixels.
                    page.mouse.move(310, box['y'] + box['height'] - 74)
                    page.wait_for_timeout(45)
                log = run/'remote-exporter-1.log'
                quality = 'Using image quality level 6 '
                count = log.read_text().count(quality)
                measure_transition('entry', box['y'] + box['height'] - 42)
                assert log.read_text().count(quality) == count + 1
                results['dock']['exact_entry'] = True
                # Duplicate samples at a reversal must neither discard
                # accumulated motion nor keep the preview alive at rest.
                reversal = results['dock']['reversal'] = canvas.evaluate('''async c => {
                    const box = c.getBoundingClientRect();
                    const move = async x => {
                        c.dispatchEvent(new MouseEvent('mousemove', {bubbles:true,
                            clientX:box.x+x, clientY:box.bottom-42}));
                        await new Promise(resolve => setTimeout(resolve, 40));
                        return [window.dockTravel(), window.motionQuality()];
                    };
                    for (const x of [330,350,370]) await move(x);
                    const before = await move(390);
                    const duplicate = await move(390);
                    const reverse = await move(380);
                    // A delayed pointer sample must not reset a running sweep.
                    await new Promise(resolve => setTimeout(resolve, 70));
                    const delayed = await move(370);
                    // Cross the original 240 ms timer with late samples.
                    for (const x of [360,350]) {
                        await new Promise(resolve => setTimeout(resolve, 70));
                        await move(x);
                    }
                    const continued = [window.dockTravel(), window.motionQuality()];
                    let idle;
                    for (let i=0; i<9; i++) idle = await move(350);
                    return {before, duplicate, reverse, delayed, continued, idle};
                }''')
                assert reversal['before'][0] >= 32 and reversal['before'][1] == 6, reversal
                assert reversal['duplicate'] == reversal['before'], reversal
                assert reversal['reverse'][0] > reversal['before'][0], reversal
                assert reversal['delayed'][0] > reversal['reverse'][0] and reversal['delayed'][1] == 6, reversal
                assert reversal['continued'][0] > reversal['delayed'][0] and reversal['continued'][1] == 6, reversal
                assert not reversal['idle'][1], reversal
                check_strip('reversal')
                # Reach the sweep threshold after one or three timer renewals.
                for key, positions in [('entry_steps', [310,320,330]),
                                       ('slow_entry_steps', [314,318,322,326,330])]:
                    page.mouse.move(310, box['y'] + 370)
                    check_strip('before-steps')
                    count = log.read_text().count(quality)
                    steps = results['dock'][key] = canvas.evaluate('''async (c, positions) => {
                        const box = c.getBoundingClientRect();
                        const samples = [];
                        const start = performance.now();
                        for (const x of positions) {
                            c.dispatchEvent(new MouseEvent('mousemove', {bubbles:true,
                                clientX:box.x+x, clientY:box.bottom-42}));
                            await new Promise(resolve => setTimeout(resolve, 60));
                            samples.push([performance.now()-start, window.dockTravel(), window.motionQuality()]);
                        }
                        return samples;
                    }''', positions)
                    assert [row[1:] for row in steps] == [[2*(x-positions[0]), 6] for x in positions], steps
                    check_strip('steps')
                    assert log.read_text().count(quality) == count + 1, steps
                # A high-rate pointer can cross a whole cell without a
                # single sample reaching eight framebuffer pixels.
                canvas.evaluate(start_tail)
                fine = results['dock']['fine_steps'] = canvas.evaluate('''async c => {
                    const box = c.getBoundingClientRect();
                    for (let x=330; x<=382; x+=2) {
                        c.dispatchEvent(new MouseEvent('mousemove', {bubbles:true,
                            clientX:box.x+x, clientY:box.bottom-42}));
                        await new Promise(resolve => setTimeout(resolve, 16));
                    }
                    return [window.dockTravel(), window.motionQuality()];
                }''')
                assert fine[0] >= 32 and fine[1] == 6, fine
                jitter = results['dock']['fine_jitter'] = canvas.evaluate('''async c => {
                    const box = c.getBoundingClientRect();
                    for (let i=0; i<24; i++) {
                        c.dispatchEvent(new MouseEvent('mousemove', {bubbles:true,
                            clientX:box.x+382+(i%2), clientY:box.bottom-42}));
                        await new Promise(resolve => setTimeout(resolve, 16));
                    }
                    return window.motionQuality();
                }''')
                assert not jitter, jitter
                correction = results['dock']['rest_correction'] = canvas.evaluate('''async c => {
                    const box = c.getBoundingClientRect();
                    c.dispatchEvent(new MouseEvent('mousemove', {bubbles:true,
                        clientX:box.x+387, clientY:box.bottom-42}));
                    await new Promise(resolve => setTimeout(resolve, 40));
                    return [window.dockTravel(), window.motionQuality()];
                }''')
                assert 0 <= correction[0] < 32 and correction[1] == 0, correction
                check_strip('fine-steps')
            if args.check_dock_refinement or args.check_dock_startup:
                # Stay in the Settings cell for longer than the dwell delay.
                # Horizontal motion should keep a single narrow wave active.
                def dock_state():
                    return json.loads((run/'shell-state.json').read_text())['switcher_ui']
                # Start outside Settings even when the HD fine-step sequence was skipped.
                page.mouse.move(387, box['y'] + box['height'] - 42)
                page.wait_for_timeout(800)
                assert not dock_state()['dock_sweeping']
                before = dock_state()['dock_sweeps']
                # Slow down without leaving the cell. Both coarse and fine
                # steps should postpone the hint until the pointer stops.
                for step in (8, 2):
                    for i in range(12):
                        page.mouse.move(232 + (i % 2) * step, box['y'] + box['height'] - 42)
                        page.wait_for_timeout(48)
                    moving = dock_state()
                    assert moving['dock_sweeping'], (step, moving['dock_sweeps'])
                    assert moving['dock_sweeps'] == before + 1, (step, before, moving['dock_sweeps'])
                page.wait_for_timeout(800)
                rested = dock_state()
                label = rested['dock_name_hint']
                assert not rested['dock_sweeping'] and label['name_presented'], label
                assert label['text'] == 'System Settings', label
                assert label['settle_ms'] == 210, label
                results['dock']['single_cell_sweeps'] = rested['dock_sweeps'] - before
                # Resume from a visible name and cross the next icon one
                # logical pixel at a time, slower than the short hint delay.
                for x in range(294, 305):
                    page.mouse.move(x, box['y'] + box['height'] - 42)
                    page.wait_for_timeout(32 if x == 294 else 84)
                resumed = dock_state()
                assert resumed['dock_sweeping'], resumed['dock_name_hint']
                assert resumed['dock_sweeps'] == before + 2, resumed['dock_sweeps']
                # One-pixel tremor must still allow the name to appear.
                for i in range(20):
                    page.mouse.move(304 + (i % 2), box['y'] + box['height'] - 42)
                    page.wait_for_timeout(40)
                stopped = dock_state()
                label = stopped['dock_name_hint']
                assert not stopped['dock_sweeping'] and label['name_presented'], label
                assert label['text'] == 'Applications', label
                results['dock']['resumed_hint'] = label['text']
            if args.dock_only:
                if args.check_dock_input:
                    results['dock']['input'] = check_dock_input(page, run, box, control)
                assert not errors, errors
                assert len(sockets) == 1 and not sockets[0].is_closed()
                browser.close()
                (base/'result.json').write_text(json.dumps(results, indent=2) + '\n')
                print(results['dock'])
                return
            if args.trace_settings:
                page.evaluate("window.markSettings('launch')")
            page.mouse.click(294, box['y'] + box['height'] - 35)
            page.mouse.move(310, box['y'] + 370)
            page.wait_for_timeout(1500)

            def dispatch_wheel(deltas, ctrl=False, x=310, y=370, *, mode=0, shift=False):
                canvas.evaluate("""(c, [deltas, ctrlKey, x, y, deltaMode, shiftKey]) => {
                    const box = c.getBoundingClientRect();
                    for (const [deltaX, deltaY] of deltas)
                        c.dispatchEvent(new WheelEvent('wheel', {bubbles:true, cancelable:true,
                            clientX:box.x+x, clientY:box.y+y, deltaX, deltaY, ctrlKey, deltaMode, shiftKey}));
                }""", [deltas, ctrl, x, y, mode, shift])

            def catalog(query=''):
                state = json.loads((run/'shell-state.json').read_text())
                assert state['catalog_query'] == query, state['catalog_query']
                return state['switcher_ui']['catalog_actions']

            assert catalog()['grid_columns'] > 0
            # Exercise a real DOM auxiliary button through the preview, not a
            # direct RFB injection. The viewer itself must stay on this page.
            initial = catalog()
            popup = control.request('metrics')['shell_popup_geometry']
            tile = initial['result_popup_geometry']
            x = box['x'] + popup['x'] + tile['x'] + tile['width']/2
            y = box['y'] + popup['y'] + tile['y'] + tile['height']/2
            page.mouse.click(x, y, button='right')
            page.wait_for_timeout(650)
            assert catalog()['desktop_id'] == initial['result_desktop_id'], (popup, tile, catalog())
            cdp = page.context.new_cdp_session(page)
            side_masks = []
            def observe_side(frame):
                if isinstance(frame, bytes) and len(frame) == 6 and frame[0] == 5:
                    side_masks.append(frame[1])
            socket = sockets[-1]
            socket.on('framesent', observe_side)
            for button, bits in [('forward', 16), ('back', 8)]:
                for event, buttons in [('mousePressed', bits), ('mouseReleased', 0)]:
                    cdp.send('Input.dispatchMouseEvent', dict(type=event, x=x, y=y, button=button,
                                                              buttons=buttons, clickCount=1))
            page.wait_for_timeout(650)
            assert side_masks == [128, 0], side_masks
            assert sockets[-1] is socket and not socket.is_closed()
            restored = catalog()
            assert not restored['desktop_id'] and restored['opening'] == initial['opening']
            assert restored['result_desktop_id'] == initial['result_desktop_id']
            results['side_button_masks'] = side_masks.copy()
            side_masks.clear()
            cdp.send('Input.dispatchMouseEvent', dict(type='mousePressed', x=x, y=y, button='back',
                                                      buttons=8, clickCount=1))
            page.evaluate("window.dispatchEvent(new FocusEvent('blur'))")
            page.wait_for_timeout(200)
            assert side_masks == [128, 0], side_masks
            cdp.send('Input.dispatchMouseEvent', dict(type='mouseReleased', x=x, y=y, button='back',
                                                      buttons=0, clickCount=1))
            page.wait_for_timeout(200)
            socket.remove_listener('framesent', observe_side)
            cdp.detach()
            assert side_masks == [128, 0], side_masks
            results['side_blur_masks'] = side_masks
            page.keyboard.press('ArrowUp')
            page.mouse.move(310, box['y'] + 370)
            page.wait_for_timeout(400)
            if args.trace_settings:
                page.evaluate("window.markSettings('list')")
            page.keyboard.press('Control+g')
            page.wait_for_timeout(800)

            def check_scroll_hover(name, x, y, delta):
                # Stay in the clear inset of one unselected row. Opposite
                # steps cancel, so the previous selection stays in view.
                bounds = canvas.bounding_box()
                if args.trace_settings:
                    page.evaluate("window.markSettings('hover')")
                page.mouse.move(bounds['x'] + x, bounds['y'] + y)
                page.wait_for_timeout(450)
                hover = canvas.evaluate("""async (c, [x, y, delta, pause, waitForGrid]) => {
                    const box = c.getBoundingClientRect(), ctx = c.getContext('2d');
                    const green = () => ctx.getImageData(Math.round(x*c.width/box.width),
                        Math.round(y*c.height/box.height), 1, 1).data[1];
                    // A stable pixel can hide HD refinement strips still arriving
                    // below it after the switch from list to grid. Require the
                    // same six quiet samples before timing the wheel gesture.
                    const bytes = () => {
                        if (!waitForGrid) return 0;
                        return window.motionQuality() || !window.motionReady() ? null : window.motionBytes();
                    };
                    const baseline = [green()], received = [bytes()];
                    const drained = () => received.at(-1) !== null &&
                        received.slice(-6).every(b => b === received.at(-1));
                    for (let i = 0; i < 30; ++i) {
                        await new Promise(resolve => setTimeout(resolve, 40));
                        baseline.push(green());
                        received.push(bytes());
                        if (baseline.length >= 6 && drained() &&
                            baseline.slice(-6).every(g => g === baseline.at(-1))) break;
                    }
                    if (!drained()) return {baseline, received, pending: true};
                    const before = green(), samples = [];
                    window.markSettings?.('wheel-start');
                    const step = i => c.dispatchEvent(new WheelEvent('wheel', {
                        bubbles:true, cancelable:true, clientX:box.x+x, clientY:box.y+y,
                        deltaY:i%2 ? -delta : delta}));
                    for (let i = 0; i < 16; ++i) {
                        step(i);
                        await new Promise(resolve => setTimeout(resolve, 40));
                        samples.push(green());
                    }
                    // Cross the compositor's 120 ms gesture boundary. Probe
                    // through the next burst to include delayed hover updates.
                    const resumed = [];
                    if (pause) {
                        await new Promise(resolve => setTimeout(resolve, 120));
                        for (let i = 0; i < 8; ++i) {
                            step(i);
                            for (let j = 0; j < 2; ++j) {
                                await new Promise(resolve => setTimeout(resolve, 20));
                                resumed.push(green());
                            }
                        }
                    }
                    await new Promise(resolve => setTimeout(resolve, 800));
                    window.markSettings?.('after');
                    const after = green(), late = [];
                    // Preserve the 800 ms check. On a miss, distinguish a
                    // delayed repaint from a highlight that stays absent.
                    for (let i = 0; i < 20 && Math.abs((late.at(-1) ?? after)-before) > 3; ++i) {
                        await new Promise(resolve => setTimeout(resolve, 100));
                        late.push(green());
                    }
                    return {baseline, before, samples, resumed, after, late};
                }""", [x, y, delta, name == "grid" and args.mbps == 4 and args.frame_input,
                       name == "grid" and args.check_grid_refinement])
                if args.trace_settings:
                    trace = page.evaluate('window.settingsTrace.splice(0)')
                    (base/(name+'-hover.json')).write_text(json.dumps(dict(hover=hover, trace=trace))+'\n')
                assert not hover.get('pending'), (name, 'grid transition did not settle', hover)
                assert len(set(hover['baseline'][-6:])) == 1, (name, hover)
                assert sum(g >= hover['before'] + 8 for g in hover['samples']) >= 5, (name, hover)
                assert all(g >= hover['before'] + 8 for g in hover['resumed']), (name, hover)
                assert abs(hover['after'] - hover['before']) <= 3, (name, hover)
                return hover

            def check_list_scroll(query):
                listing = catalog(query)
                assert control.request('metrics')['popup_grid'] == (not args.opaque_popups)
                assert listing['search_focused']
                assert listing['grid_columns'] == 0 and listing['result_scroll_limit'] >= 12, listing
                offsets = [listing['result_offset']]
                for delta in (12, -12):
                    dispatch_wheel([[0, delta]])
                    page.wait_for_timeout(650)
                    offsets.append(catalog(query)['result_offset'])
                    assert abs(offsets[-1] - offsets[-2] - delta) <= 1, offsets
                return offsets

            first = catalog()['result_popup_geometry']
            popup = control.request('metrics')['shell_popup_geometry']
            results['list_hover'] = check_scroll_hover(
                'list', popup['x'] + first['x'] + 5,
                popup['y'] + first['y'] + first['height'] * 1.5 + 4, 4)
            page.mouse.move(310, box['y'] + 370)
            results['launcher_list_offsets'] = check_list_scroll('')
            page.keyboard.press('a')
            page.wait_for_timeout(800)
            results['launcher_search_offsets'] = check_list_scroll('a')
            page.keyboard.press('Backspace')
            page.wait_for_timeout(600)
            page.keyboard.press('Control+g')
            page.wait_for_timeout(800)
            assert catalog()['grid_columns'] > 0
            grid = catalog()['result_popup_geometry']
            popup = control.request('metrics')['shell_popup_geometry']
            # Screenshots use the browser DPR in both preview modes.
            png = canvas.screenshot(path=base/'launcher-grid.png')
            results['grid_contrast'] = check_grid_tile(png, popup['x'] + grid['x'] + grid['width']/2,
                                                       popup['y'] + grid['y'], 2)
            results['grid_hover'] = check_scroll_hover('grid', 310, 370, 6)
            listing = catalog()
            room = listing['result_scroll_limit'] - listing['result_offset']
            results['grid_range'] = dict(start=listing['result_offset'], limit=listing['result_scroll_limit'],
                                         fits=args.grid_travel <= room)
            if args.long_grid:
                assert room >= args.grid_travel, results['grid_range']
            (base/'grid-range.json').write_text(json.dumps(results['grid_range'])+'\n')
            state = json.loads((run/"shell-state.json").read_text())
            results['popup_grid'] = control.request('metrics')['popup_grid']
            assert results['popup_grid'] == (not args.opaque_popups)
            assert bool(state["popup_material_radius"]) == (not args.opaque_popups)
            if args.motion_jpeg:
                page.evaluate('window.setMotionJPEG(true)')
            if args.check_grid_refinement:
                log = run/'remote-exporter-1.log'
                quality = 'Using image quality level 6 '
                prior_count = log.read_text().count(quality)
                page.evaluate('window.losslessStripSteps = 0; window.gridFallback = null')
                # Exclude the blinking search caret above the first tile.
                region = [popup[k]*scale for k in ('x', 'y', 'width', 'height')]
                top = grid['y'] * scale
                assert 0 < top < region[3]
                region[1] += top
                region[3] -= top
                arm_refinement(region)
            results['launcher'] = measure(page, proxy, control, base, 'launcher', args)
            if args.check_grid_refinement:
                settle = check_refinement()
                settle['quality6_intervals'] = log.read_text().count(quality) - prior_count
                settle['lossless_strip_steps'] = page.evaluate('window.losslessStripSteps')
                settle['fallback'] = page.evaluate('window.gridFallback')
                results['grid_refinement'] = settle
                (base/'grid-refinement.json').write_text(json.dumps(settle)+'\n')
                assert not settle['different_pixels'], settle
                if args.mbps == 4 and args.frame_input and args.grid_travel == 432:
                    assert settle['quality6_intervals'] > 0 or settle['lossless_strip_steps'] > 0, settle
                if args.long_grid and not args.standard:
                    # Six coalesced wheel samples can expose 288 device rows.
                    # Verify travel and the full settled grid in both directions.
                    origin = catalog()['result_offset']
                    sign = -1 if origin >= 144 else 1
                    jumps = results['grid_jumps'] = []
                    # Also force one 96-device-row jump. Six samples can
                    # otherwise coalesce into a different displacement.
                    for direction, step, count in ((sign, 24, 6), (-sign, 24, 6),
                                                   (sign, 48, 1), (-sign, 48, 1)):
                        start = catalog()['result_offset']
                        cursor = log.stat().st_size
                        arm_refinement(region)
                        ws = proxy.latest()
                        ws['uplink_trace'] = []
                        ws['delivery_trace'] = []
                        # Start the browser clock in the same task as the first wheel event.
                        epoch, probe = canvas.evaluate("""(c, [dy, count]) => {
                            const box = c.getBoundingClientRect();
                            window.jumpTrace = [];
                            window.jumpStartBytes = window.motionBytes();
                            window.lastMotionInput = performance.now();
                            for (let i = 0; i < count; i++)
                                c.dispatchEvent(new WheelEvent('wheel', {bubbles:true, cancelable:true,
                                    clientX:box.x+310, clientY:box.y+370, deltaY:dy}));
                            window.refinement = window.startRefinement();
                            delete window.startRefinement;
                            return [performance.timeOrigin + window.lastMotionInput, window.scrollProbe()];
                        }""", [direction * step, count])
                        settled = check_refinement()
                        assert proxy.latest() is ws
                        for key in ('uplink_trace', 'delivery_trace'):
                            probe[key] = [[round(us / 1000 - epoch, 2), size] for us, size in ws.pop(key)]
                        probe['events'] = page.evaluate("""() => {
                            const trace = window.jumpTrace;
                            delete window.jumpTrace;
                            return trace;
                        }""")
                        delta = catalog()['result_offset'] - start
                        with log.open('rb') as stream:
                            stream.seek(cursor)
                            damage = [list(map(int, line.split()[1:])) for line in stream
                                      if line.startswith(b'damage ')]
                        jumps.append(dict(delta=delta, step=step, count=count, probe=probe, capture_damage=damage, **settled))
                        (base/'grid-jumps.json').write_text(json.dumps(jumps)+'\n')
                        assert abs(delta - direction * step * count) <= 1 and not settled['different_pixels'], jumps
            if args.motion_jpeg:
                region = [popup[k]*scale for k in ('x', 'y', 'width', 'height')]
                results['region'] = region
                for name, bounds in [('popup', region), ('full', None)]:
                    start = time.monotonic()
                    before = proxy.latest()['sent_down']
                    page.evaluate('box => window.setMotionJPEG(false, box)', bounds)
                    for _ in range(300):
                        page.wait_for_timeout(50)
                        if page.evaluate('window.motionReady()'):
                            break
                    else:
                        raise AssertionError('lossless refresh did not complete')
                    results[name+'_ms'] = round(1000*(time.monotonic()-start))
                    results[name+'_bytes'] = proxy.latest()['sent_down'] - before
                    page.wait_for_timeout(300)
                    data = canvas.evaluate("c => c.toDataURL().split(',')[1]")
                    (base/(name+'.png')).write_bytes(base64.b64decode(data))
                x,y,w,h = region
                images = [Image.open(base/(name+'.png')).convert('RGB').crop((x,y,x+w,y+h))
                          for name in ('popup','full')]
                diff = ImageChops.difference(*images)
                results['changed'] = diff.getbbox()
                diff.save(base/'diff.png')
                # The search caret may blink between captures. Keep its
                # differences in the evidence and check the full grid below.
                top = grid['y'] * scale
                assert 0 < top < h
                results['grid_changed'] = diff.crop((0, top, w, h)).getbbox()
                (base/'refresh.json').write_text(json.dumps(results, indent=2))
                assert results['grid_changed'] is None, results['grid_changed']
            if args.trace_settings:
                page.evaluate('window.settingsTrace = null')
            def mark_settings(name):
                if args.trace_settings:
                    page.evaluate('name => window.markSettings(name)', name)

            mark_settings('exit')
            page.keyboard.press('Escape')
            page.wait_for_timeout(800)
            assert not control.request('metrics')['popup_grid']
            mark_settings('launch')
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

            def click_section(nav):
                # The window can be fitted to the narrow logical desktop. Map
                # the live navigation item instead of assuming a fixed top inset.
                window = next(w for w in control.state()['state']['windows']
                              if w['app_id'] == 'org.luma.Settings' and w['mapped'] and w['visible'])
                shown = window.get('presentation', window)
                point = [box[k] + shown[k] + shown.get('scale', 1) *
                         (nav[k] + nav[size]/2 - window['geometry_offset'][k])
                         for k, size in (('x', 'width'), ('y', 'height'))]
                page.mouse.click(*point)

            ui = settings_ready('displays')
            mark_settings('displays')
            if args.section_delay_ms:
                page.wait_for_timeout(args.section_delay_ms)
            if args.trace_settings:
                results['before_section_click'] = page.evaluate('() => window.settingsClick()')
            click_section(ui['appearance'])
            if args.trace_settings:
                results['after_section_click'] = page.evaluate('() => window.settingsClick()')
            settings_ready('appearance')
            mark_settings('appearance')
            page.mouse.move(310, box['y'] + 370)
            page.wait_for_timeout(args.settings_delay_ms)
            initial_offset = settings_ready('appearance')['content_y']
            if args.trace_settings:
                arm_refinement([v * scale for v in (250, 150, 320, 325)], args.resume_scroll)
            mark_settings('prepare-scroll')
            try:
                results['appearance'] = measure(page, proxy, control, base, 'appearance', args)
            except AssertionError:
                # Preserve app-side movement even when the canvas stayed still.
                page.wait_for_timeout(1100)
                page.locator('#desktop canvas').first.screenshot(path=base/'appearance-stall.png')
                raise
            else:
                page.wait_for_timeout(1100)
            finally:
                if args.trace_settings:
                    events = page.evaluate('window.settingsTrace')
                    # Preserve diagnostic data if the canvas disappeared before evaluation.
                    prepare = next(t for t, name, *_ in events if name == 'prepare-scroll')
                    start = next((t for t, name, *_ in events if name == 'scroll'), prepare)
                    (base/'settings-trace.json').write_text(json.dumps(
                        [[round(t-start, 2), *fields] for t, *fields in events], indent=2)+'\n')
                state = json.loads((run/'display-settings.json').read_text()).get('ui', {})
                (base/'appearance-offsets.json').write_text(json.dumps({
                    'initial': initial_offset, 'settled': state.get('content_y'),
                    'section': state.get('section'),
                })+'\n')
            offset = settings_ready('appearance')['content_y']
            assert offset - initial_offset >= 12, (initial_offset, offset)
            results['appearance']['final_offset'] = offset
            if args.trace_settings:
                # A late launch repaint can change the sampled row before
                # any scroll pixels arrive. Record large content copies
                # separately, allowing exporters that send fresh pixels.
                exit_at = next(t for t, name, *_ in events if name == 'exit')
                results['appearance']['first_large_update_after_exit_ms'] = next((
                    round(event[0]-exit_at) for event in events
                    if event[0] >= exit_at and event[1] == 'decoded' and
                    sum(w*h for _, _, _, w, h in event[5]) >= 384*1024
                ), None)
                results['appearance']['first_content_copy_ms'] = next((
                    round(event[0]-start) for event in events
                    if event[0] >= start and event[1] == 'decoded' and any(
                        encoding == 1 and width*height >= 384*1024 and
                        x <= 310*scale < x+width and y <= 370*scale < y+height
                        for encoding, x, y, width, height in event[5])
                ), None)
                # Time the content pane, but also verify the surrounding
                # sidebar and window after the deferred repaint.
                settle = check_refinement([v * scale for v in (0, 55, 640, 600)])
                results['settings_refinement'] = settle
                (base/'settings-refinement.json').write_text(json.dumps(settle)+'\n')
                assert not settle['different_pixels'] and not settle['coverage_difference'], settle
                if args.resume_scroll:
                    assert settle.get('response_ms') is not None, settle
            assert any(results[name]['partial_exports'] for name in ('dock', 'launcher', 'appearance'))
            if args.trace_settings:
                # A late section repaint can change every probe without any
                # scroll. Start from the verified lossless view and look for
                # the requested displacement, not merely changed pixels.
                responses = results['appearance']['isolated_scroll'] = []
                for delta in (-12, 12, -12, 12):
                    probes = canvas.evaluate('''async (c, [scale, deltaY]) => {
                        const ctx = c.getContext('2d'), box = c.getBoundingClientRect();
                        const read = () => [257.5, 300, 365, 435].map(x =>
                            ctx.getImageData(Math.floor(x*scale), 150*scale, 1, 325*scale).data);
                        const samples = [[0, read()]];
                        const start = performance.now();
                        c.dispatchEvent(new WheelEvent('wheel', {bubbles:true, cancelable:true,
                            clientX:box.x+310, clientY:box.y+370, deltaY}));
                        while (performance.now()-start < 800) {
                            await new Promise(requestAnimationFrame);
                            const elapsed = Math.round(performance.now()-start);
                            const cols = read(), last = samples.at(-1)[1];
                            if (cols.some((col,j) => col.some((v,i) => i%4 === 0 && v !== last[j][i])))
                                samples.push([elapsed, cols]);
                        }
                        return samples.map(([t, cols]) =>
                            [t, cols.map(c => Array.from(c.filter((v,i) => i%4 === 0)))]);
                    }''', [scale, delta])
                    shifts = visible_shifts(probes)
                    response = next((s['end_ms'] for s in shifts if s['up_device_px'] == delta*scale), None)
                    position = settings_ready('appearance')['content_y']
                    responses.append(dict(delta=delta, position=position, response_ms=response, shifts=shifts))
                    (base/'isolated-scroll.json').write_text(json.dumps(responses, indent=2)+'\n')
                    assert abs(position - offset - sum(row['delta'] for row in responses)) <= 1, responses
                assert all(row['response_ms'] is not None for row in responses), responses
            # Observe the real wire after motion measurements so the event
            # listener cannot change their timing. Each press needs a release.
            point = (310 * scale, 370 * scale)
            pixels = []
            sockets[-1].on('framesent', lambda frame: pixels.append(struct.unpack('!HHhh', frame[1:]))
                           if isinstance(frame, bytes) and len(frame) == 9 and frame[0] == 254 else None)
            masks = []
            sockets[-1].on('framesent', lambda frame: masks.append(frame[1])
                           if isinstance(frame, bytes) and len(frame) == 6 and frame[0] == 5 else None)

            def wheel(deltas, expected, ctrl=True, x=310, y=370):
                masks.clear()
                dispatch_wheel(deltas, ctrl, x, y)
                page.wait_for_timeout(100)
                assert masks == expected, (deltas, masks, expected)

            # One movement below the old notch threshold must visibly
            # scroll the Qt page, including when starting near its lower edge.
            wheel([[0, -12]], [], ctrl=False)
            page.wait_for_timeout(500)
            after = settings_ready('appearance')['content_y']
            assert abs(offset - after - 12) <= 1, (offset, after)
            results['appearance']['small_scroll_delta'] = after - offset
            wheel([[2, 12]], [], ctrl=False)
            page.wait_for_timeout(500)
            returned = settings_ready('appearance')['content_y']
            assert abs(returned - offset) <= 1, (offset, returned)
            results['appearance']['diagonal_scroll_delta'] = returned - after
            fractional = []
            for delta in (-0.25, 0.25):
                wheel([[0, delta]] * 48, [], ctrl=False)
                page.wait_for_timeout(500)
                fractional.append(settings_ready('appearance')['content_y'] - returned)
            results['appearance']['fractional_offsets'] = fractional
            assert abs(fractional[0] + 12) <= 1 and abs(fractional[1]) <= 1, fractional
            for direction in (-1, 1):
                pixels.clear()
                wheel([[0, direction * 0.1]] * 120, [], ctrl=False)
                assert pixels == [(*point, 0, direction * 16)] * 12, pixels
            pixels.clear()
            wheel([[0, 18], [1.5, -2.25], [0.5, -0.75]], [], ctrl=False)
            assert pixels == [(*point, 0, 288), (*point, 16, -32), (*point, 16, -16)], pixels
            pixels.clear()
            wheel([[0, 0.75], [0, -0.75], [0, 0.75]], [], ctrl=False)
            # wheel() already waited 100 ms. This pause separates gestures
            # at the compositor but was shorter than the old viewer timeout.
            page.wait_for_timeout(70)
            wheel([[0, 0.75]], [], ctrl=False)
            wheel([[0, 0.75]], [], ctrl=False, x=311)
            assert not pixels, pixels
            # A partial Ctrl+wheel notch must not zoom a different target.
            masks.clear()
            dispatch_wheel([[0, 18]], True, x=309)
            dispatch_wheel([[0, 18]], True, x=311)
            page.wait_for_timeout(60)
            assert not masks, ('zoom leaked across pointer targets', masks)
            dispatch_wheel([[0, 18]], True, x=311)
            page.wait_for_timeout(60)
            assert masks == [16, 0], masks
            results['appearance']['wheel_target_masks'] = masks.copy()
            masks.clear()
            dispatch_wheel([[0, 18]], True)
            dispatch_wheel([[0, 18]], True, shift=True)
            dispatch_wheel([[0, 1]], True, shift=True, mode=1)
            dispatch_wheel([[0, 1]], False, shift=True, mode=1)
            page.wait_for_timeout(60)
            assert not masks, ('wheel leaked across units or modifiers', masks)
            # Ctrl+wheel stays on the discrete path for zoom.
            wheel([[0, 18]], [])
            wheel([[0, 18]], [16, 0])
            wheel([[0, 18]], [])
            wheel([[0, -18], [0, -18]], [8, 0])
            wheel([[25, 0], [-25, 0]], [64, 0, 32, 0])
            wheel([[0, 120], [0, -120]], [16, 0, 8, 0], ctrl=False)
            wheel([[0, 10]] * 10, [16, 0, 16, 0])
            wheel([[0, 20]], [])
            page.wait_for_timeout(300)
            wheel([[0, 20]], [])
            page.wait_for_timeout(500)
            before_notch = settings_ready('appearance')['content_y']
            masks.clear()
            page.mouse.wheel(0, -120)
            page.wait_for_timeout(800)
            after_notch = settings_ready('appearance')['content_y']
            assert masks == [8, 0], masks
            assert abs(before_notch - after_notch - 48) <= 1, (before_notch, after_notch)
            results['appearance']['wheel_notch_delta'] = after_notch - before_notch
            # One page-mode wheel detent should reach the hovered panel
            # immediately, without borrowing keyboard focus for PageDown.
            masks.clear()
            pixels.clear()
            dispatch_wheel([[0, 1]], mode=2)
            page.wait_for_timeout(500)
            page_down = settings_ready('appearance')['content_y']
            assert masks == [16, 0] and not pixels, ('page down', masks, pixels)
            assert abs(page_down - before_notch) <= 1, (page_down, before_notch)
            dispatch_wheel([[0, -1]], mode=2)
            page.wait_for_timeout(500)
            page_up = settings_ready('appearance')['content_y']
            assert masks == [16, 0, 8, 0] and not pixels, ('page up', masks, pixels)
            assert abs(page_up - after_notch) <= 1, (page_up, after_notch)
            results['appearance']['page_wheel_offsets'] = [after_notch, page_down, page_up]
            masks.clear()
            dispatch_wheel([[1, 0], [-1, 0]], mode=2)
            page.wait_for_timeout(100)
            assert masks == [64, 0, 32, 0] and not pixels, ('page horizontal', masks, pixels)
            if args.check_dock_refinement and scale == 2:
                page.wait_for_timeout(300)
                masks.clear()
                dispatch_wheel([[0, -3]] * 4, mode=1)
                page.wait_for_timeout(100)
                assert masks == [8, 0] * 4, masks
                travel = page.evaluate('window.scrollTravel()')
                results['appearance']['line_travel'] = travel
                assert travel == 4 * 3 * 19, travel
            # Drive past the top and check the real page settles there,
            # then verify a new gesture has no residual displacement.
            wheel([[0, -40]] * 24, [], ctrl=False)
            page.wait_for_timeout(900)
            edge = settings_ready('appearance')['content_y']
            assert abs(edge) <= 1, edge
            # A six-pixel push produces a fractional elastic displacement
            # before alignment. Hold it across the Settings sampling timer.
            stretch = []
            for _ in range(20):
                dispatch_wheel([[0, -6]])
                page.wait_for_timeout(35)
                y = settings_ready('appearance')['content_y']
                if y < 0 and (not stretch or y != stretch[-1]):
                    stretch.append(y)
            results['appearance']['edge_stretch'] = stretch
            (base/'appearance-stretch.json').write_text(json.dumps(stretch)+'\n')
            assert stretch and all(-40 <= y == round(y) for y in stretch), stretch
            page.wait_for_timeout(900)
            assert abs(settings_ready('appearance')['content_y']) <= 1
            wheel([[0, 12]], [], ctrl=False)
            page.wait_for_timeout(500)
            resumed = settings_ready('appearance')['content_y']
            assert abs(resumed - 12) <= 1, resumed
            results['appearance']['edge_return'] = [edge, resumed]
            # A touchpad can accelerate past the 50px wire limit mid-gesture.
            # Keep the pointer in place and check both the wire and Qt offset.
            fast_offsets = []
            for sign in (1, -1):
                pixels.clear()
                wheel([[sign * x, sign * y] for x, y in
                       [(0, 8.5), (3, 50), (7, 83.5), (0, 6)]], [], ctrl=False)
                assert all(0 < max(abs(dx), abs(dy)) <= 800 for _, _, dx, dy in pixels), pixels
                assert sum(dx for _, _, dx, _ in pixels) == sign * 10 * 16, pixels
                assert sum(dy for _, _, _, dy in pixels) == sign * 148 * 16, pixels
                page.wait_for_timeout(600)
                fast_offsets.append(settings_ready('appearance')['content_y'])
            results['appearance']['fast_scroll_offsets'] = fast_offsets
            assert abs(fast_offsets[0] - resumed - 148) <= 1 and abs(fast_offsets[1] - resumed) <= 1, fast_offsets
            # Fractional carry can make the largest continuous delta exactly
            # two full packets. A 100px notch still ends this gesture.
            pixels.clear()
            wheel([[0, .25], [0, 99.75], [0, -100], [0, -83]], [8, 0, 8, 0], ctrl=False)
            assert pixels == [(*point, 0, 800)] * 2, pixels
            page.wait_for_timeout(500)
            page_offsets = {}
            ui = settings_ready('appearance')
            sections = ['displays', 'keyboard', 'recovery', 'wallpaper', 'search', 'sound', 'mouse', 'battery']
            if ui['accessibility_available']:
                sections.append('accessibility')
            if ui['widgets']['available']:
                sections.append('widgets')
            for section in sections:
                nav = ui[section + '_navigation']
                click_section(nav)
                settings_ready(section)
                page.wait_for_timeout(700)
                ui = settings_ready(section)
                before, limit = ui['content_y'], ui['scroll_limit']
                wheel([[0, 12]], [], ctrl=False)
                page.wait_for_timeout(600)
                after = settings_ready(section)['content_y']
                page_offsets[section] = [before, limit, after]
                assert abs(after - min(limit, before + 12)) <= 1, page_offsets
            assert page_offsets['keyboard'][1] >= 12, page_offsets
            results['page_offsets'] = page_offsets
            if section != 'battery':
                nav = ui['battery_navigation']
                click_section(nav)
                settings_ready('battery')
            if args.trace_settings:
                page.evaluate("""() => {
                    const start = performance.now(), events = window.resizeEvents = [];
                    let previous;
                    function sample(kind) {
                        const state = document.body.dataset.state;
                        const ready = window.motionReady();
                        const inert = document.querySelector('#desktop').inert;
                        const height = document.querySelector('#desktop canvas').height;
                        const key = [state, ready, inert, height].join();
                        if (kind || previous !== key)
                            events.push({ms: Math.round(performance.now()-start), kind: kind || 'frame',
                                         state, ready, inert, height});
                        previous = key;
                    }
                    document.addEventListener('wheel', () => sample('wheel'), {once:true, capture:true});
                    requestAnimationFrame(function tick() {
                        sample();
                        if (performance.now()-start < 5000) requestAnimationFrame(tick);
                    });
                }""")
            page.set_viewport_size({'width': 640, 'height': 530})
            page.wait_for_timeout(args.sidebar_delay_ms)
            ui = settings_ready('battery')
            viewport = ui['sections_viewport']
            nav = ui['battery_navigation']
            start = ui['sidebar_y']
            assert start >= 12 and nav['y'] >= viewport['y'] and (
                nav['y'] + nav['height'] <= viewport['y'] + viewport['height'] + 1
            ), (start, nav, viewport, ui['sidebar_limit'])
            pixels.clear()
            wheel([[0, -12]], [], ctrl=False, x=78, y=170)
            page.wait_for_timeout(600)
            moved = settings_ready('battery')
            if args.trace_settings:
                trace = dict(events=page.evaluate('() => window.resizeEvents'), pixels=pixels.copy(),
                             before=start, after=moved['sidebar_y'])
                (base/'sidebar-resize.json').write_text(json.dumps(trace, indent=2)+'\n')
                probe = next(event for event in trace['events'] if event['kind'] == 'wheel')
                assert probe['state'] == 'connected' and not probe['inert'], trace
                assert len(pixels) == 1 and pixels[0][2:] == (0, -12 * 16), trace
            assert abs(moved['sidebar_y'] - start + 12) <= 1, (start, moved['sidebar_y'])
            assert moved['content_y'] == ui['content_y']
            window = next(w for w in control.state()['state']['windows']
                          if w['app_id'] == 'org.luma.Settings' and w['visible'])
            row = moved['appearance']
            results['sidebar_hover'] = check_scroll_hover(
                'sidebar', window['x'] - window['geometry_offset']['x'] + row['x'] + 5,
                window['y'] - window['geometry_offset']['y'] + row['y'] + row['height']/2, 4)
            assert abs(settings_ready('battery')['sidebar_y'] - moved['sidebar_y']) <= 1
            if args.trace_settings:
                # Check the settled desktop below the clock, including the
                # sidebar, against a fresh lossless request after the resize.
                arm_refinement(canvas.evaluate('c => [0, 110, c.width, c.height-110]'))
                page.evaluate('''() => {
                    window.lastMotionInput = performance.now();
                    window.refinement = window.startRefinement();
                }''')
                settle = check_refinement()
                (base/'sidebar-refinement.json').write_text(json.dumps(settle)+'\n')
                assert not settle['different_pixels'], settle
                results['sidebar_refinement'] = settle
            results['sidebar'] = [start, moved['sidebar_y']]
            assert not errors, errors
            assert len(sockets) == 1 and not sockets[0].is_closed(), 'unexpected desktop reconnect'
            results['wheel_steps_verified'] = True
            browser.close()
    transport = json.loads((run/'remote-transport.json').read_text())
    results['transport'] = {key: transport[key] for key in ('peak_output_bytes', 'peak_unconfirmed_bytes')}
    assert transport['peak_output_bytes'] <= 256 * 1024, results
    assert 0 < transport['peak_unconfirmed_bytes'] <= 512 * 1024, results
    results['passed'] = True
    (base/'summary.json').write_text(json.dumps(results, indent=2) + '\n')
    print(results)
    (base/'result.json').write_text(json.dumps(results, indent=2)+'\n')


if __name__ == '__main__':
    main()
