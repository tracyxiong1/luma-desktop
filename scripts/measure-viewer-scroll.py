#!/usr/bin/env python3
"""Measure Files text movements on a real viewer window under trusted wheel input."""
import argparse
from contextlib import closing, contextmanager, suppress
import hashlib
import json
import math
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time

from control_client import ControlClient
from delivery_measurement import scroll_delivery
from measurement_clock import CLOCK_GUARD_NS, CLOCK_MAX_WIDTH_NS, clock_anchors, clock_bounds
from network_fault import FaultProxy
from remote_measurement import (MODES, NETWORK_PROFILES, ViewerMeasurement, check_capture,
                                framebuffer_update_mode, frame_encoding_history, launch_flags,
                                link_mode, set_fixed_viewer_size)
from validation import DesktopTarget, owned_process, wait

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
STEPS = 120
INTERVAL_NS = 17_000_000
SETTLE_MS = 2200
INPUT = runpy.run_path(str(ROOT/'scripts/verify-remote-input.py'))['Input']


# An automatic reconnect clears the previous reason. Observe only the
# viewer's own status attributes and keep the first few failure summaries.
HEALTH_OBSERVER = """() => {
    const failures = [];
    const record = () => {
        const body = document.body.dataset;
        const reason = body.healthReason;
        if (!reason || failures.length >= 8) return;
        const known = ['graphics_timeout', 'probe_timeout', 'send_timeout', 'connect_timeout',
            'transport_closed', 'handshake_closed', 'peer_closed', 'send_limit', 'authentication'];
        const row = {at_ms: Math.round(performance.now()), reason: known.includes(reason) ? reason : 'other'};
        let detail;
        try { detail = JSON.parse(body.healthDetails || 'null'); } catch {}
        for (const name of ['pendingFrameAgeMs', 'lastFrameProgressAgeMs', 'bufferedBytes',
                            'pendingWrites', 'sinceLastCheckMs', 'closeCode']) {
            if (Number.isFinite(detail?.[name])) row[name] = detail[name];
        }
        failures.push(row);
    };
    const observer = new MutationObserver(record);
    observer.observe(document.body, {attributeFilter: ['data-health-reason']});
    record();
    return {stop() { observer.disconnect(); return failures; }};
}"""


def connection_status(proxy):
    # Keep counts only. Requests, URLs and transport errors may include a lease.
    with proxy.lock:
        sockets = [item for item in proxy.connections if item['websocket']]
        return [{key: item[key] for key in ('closed', 'server_eof', 'sent_up', 'sent_down',
                 'queued_up', 'queued_down', 'peak_queued_up', 'peak_queued_down')} for item in sockets[:8]]


@contextmanager
def observe_connection(page, proxy, report):
    trace = page.evaluate_handle(HEALTH_OBSERVER)
    try:
        yield
    except Exception:
        with suppress(Exception):
            report['websockets_at_failure'] = connection_status(proxy)
        report['completed_bursts'] = len(report['runs'])
        try:
            report['health_failures'] = trace.evaluate('t => t.stop()')
        except Exception as error:
            report['health_read_error'] = type(error).__name__
        raise
    else:
        report['health_failures'] = trace.evaluate('t => t.stop()')
        assert not report['health_failures'], 'Viewer reported a health failure'
    finally:
        with suppress(Exception):
            trace.dispose()


def movement(observations, start, end):
    """Only score intervals wholly inside the input burst. Report both edges separately."""
    active = [s['ns'] for s in observations if s['moved'] and start <= s['ns'] <= end]
    if len(active) < 2:
        raise ValueError('Too few visible text changes during wheel input')
    gaps = sorted((b - a) / 1e6 for a, b in zip(active, active[1:]))
    tail = [s['ns'] for s in observations if s['moved'] and s['ns'] > end]
    return dict(visible_changes=len(active), first_ms=(active[0]-start)/1e6,
                visible_changes_per_second=round(len(active)*1e9/(end-start), 2),
                p95_ms=gaps[math.ceil(.95*len(gaps))-1], longest_ms=gaps[-1],
                gaps_over_50ms=sum(g > 50 for g in gaps),
                last_active_to_release_ms=(end-active[-1])/1e6,
                tail_ms=(tail[-1]-end)/1e6 if tail else 0)


def check_inputs(events, direction):
    if not events or not all(e['trusted'] is True and e['canvas'] is True and
                             e['mode'] == events[0]['mode'] and e['delta'] * direction > 0 for e in events):
        raise ValueError('Expected trusted wheel input over the viewer canvas in a single direction')
    # Browsers can coalesce physical notches. Retain the actual DOM unit and
    # distance rather than assuming Firefox lines equal Chromium pixels.
    unit = min(abs(e['delta']) for e in events)
    if not math.isclose(sum(e['delta'] for e in events), direction*unit*STEPS, abs_tol=.01):
        raise ValueError('Browser wheel distance did not match the input burst')


def wheel(page, live, pointer, direction, timing=False):
    # Keep automation round trips out of the input and settling intervals.
    if timing:
        before = clock_anchors(page)
    trace = page.evaluate_handle("""timing => {
        const events = [], updates = [];
        let overflow = false;
        const canvas = document.querySelector('#desktop canvas');
        const delivered = e => {
            if (updates.length < 512) updates.push(e.detail);
            else overflow = true;
        };
        if (timing) {
            canvas.dataset.lumaDeliveryTrace = '1';
            canvas.addEventListener('luma-delivery', delivered);
        }
        const onWheel = e => events.push({
            trusted: e.isTrusted, canvas: e.target === document.querySelector('#desktop canvas'),
            mode: e.deltaMode, delta: e.deltaY, ms: performance.now()
        });
        window.addEventListener('wheel', onWheel, {capture: true, passive: true});
        return {events, updates, get overflow() { return overflow; }, stop() {
            window.removeEventListener('wheel', onWheel, true);
            if (timing) {
                canvas.removeEventListener('luma-delivery', delivered);
                delete canvas.dataset.lumaDeliveryTrace;
            }
        }};
    }""", timing)
    sent, received = live['sent_up'], live['sent_down']
    starts = []
    try:
        start = time.monotonic_ns()
        for index in range(STEPS):
            remaining = start + INTERVAL_NS*index - time.monotonic_ns()
            if remaining > 0:
                time.sleep(remaining/1e9)
            starts.append(time.monotonic_ns())
            pointer.button(5 if direction > 0 else 4)
        end = time.monotonic_ns()
        page.wait_for_timeout(SETTLE_MS)
        events = trace.evaluate('t => t.events')
        delivery = trace.evaluate('t => ({updates:t.updates, trace_overflow:t.overflow})') if timing else {}
    finally:
        trace.evaluate('t => t.stop()')
        trace.dispose()
    up, down = live['sent_up']-sent, live['sent_down']-received
    if timing:
        anchors = before + clock_anchors(page)
        delivery.update(clock_anchors=anchors, before_anchor_count=len(before),
                        clock_offset_bounds_ns=clock_bounds(anchors), clock_guard_ns=CLOCK_GUARD_NS,
                        clock_max_width_ns=CLOCK_MAX_WIDTH_NS, settle_end_ns=end + SETTLE_MS*1_000_000)
    return dict(direction=direction, commands_ns=starts, release_ns=end, events=events,
                browser_events=len(events), delta_sum=sum(e['delta'] for e in events),
                input_duration_ms=(end - starts[0])/1e6,
                bytes_up=up, bytes_down=down, **delivery)


def exercise(browser, run, live, control, report, proxy, probe, base):
    from measurement_window import browser_pixel, calibrate_browser_window
    from validation_remote import ViewerInput

    page = browser.page
    adapter = ViewerInput(page)
    desk = SESSION['Desktop'](run, live, control, adapter)
    dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock' and w['visible'])
    buttons = SESSION['read'](run/'shell-state.json')['switcher_ui']['dock_buttons']
    desk.click(dock, next(b['geometry'] for b in buttons if b['desktop_id'] == 'org.luma.Files.desktop'))
    window = wait(lambda: desk.window('org.luma.Files'), 'Files opens from Dock')

    def layout():
        return SESSION['read'](run/'files-state.json').get('ui', {})

    wait(lambda: (ui := layout()).get('visibleRows') and ui['listing'], 'Files listing')
    page.wait_for_timeout(1200)
    window = desk.window('org.luma.Files')
    initial_ui = layout()
    box = initial_ui['listing']
    viewer_window, calibration = calibrate_browser_window(browser)
    canvas = adapter.canvas.bounding_box()
    mid_y = box['y'] + box['height']/2

    def point(x, y):
        pos = desk.hit_point(window, dict(x=x, y=y, width=0, height=0))
        return browser_pixel(canvas, report['viewer'], calibration, *pos)

    # Sample the filename column only. Exclude the clock, scroll bar and cursor.
    x, y = point(box['x'] + 45, mid_y - 70)
    right, bottom = point(box['x'] + min(236, box['width']*.43), mid_y + 70)
    region = [x, y, right-x, bottom-y]
    center = point(box['x'] + box['width']/2, mid_y)
    report.update(calibration=calibration, pixel_region=region, files_id=window['id'],
                  pixel_target=dict(canvas_css=canvas, pointer_x11=center,
                                    listing={key: box[key] for key in ('x', 'y', 'width', 'height')},
                                    row_height=initial_ui.get('rowHeight')))
    subprocess.run(['xdotool', 'mousemove', '--window', str(viewer_window), *map(str, center)],
                   env=browser.env, timeout=5, check=True)
    wait(lambda: control.request('metrics')['pointer_window'] == window['id'], 'wheel over the Files window')
    page.wait_for_timeout(1200)
    original = layout()['contentY']
    path = base/'pixels.jsonl'
    try:
        link = proxy.latest()
    except StopIteration:
        raise AssertionError('Viewer disconnected before the first wheel input') from None
    with (closing(INPUT(browser.env['DISPLAY'], browser.env['XAUTHORITY'], lambda *_a, **_kw: None)) as pointer,
          path.open('wb') as log, (base/'probe.stderr').open('wb') as err,
          owned_process([str(probe), str(viewer_window), *map(str, region)], env=browser.env,
                        stdout=log, stderr=err) as observer):
        wait(lambda: path.stat().st_size or observer.poll() is not None, 'pixel observer readiness')
        if observer.poll() is not None:
            raise RuntimeError('Browser window pixel observer failed')
        for direction in (1, -1):
            burst = wheel(page, link, pointer, direction, report['delivery_timing'])
            report['runs'].append(burst)
            burst['offset'] = layout()['contentY'] - original
            assert observer.poll() is None, 'Browser window pixel observer exited'
            assert not link['closed'], 'Viewer connection closed during continuous scrolling'
            check_inputs(burst['events'], direction)
            assert desk.window('org.luma.Files')['id'] == window['id']
            assert adapter.canvas.bounding_box() == canvas
    samples = [json.loads(row) for row in path.read_bytes().splitlines(keepends=True) if row.endswith(b'\n')]
    if samples[0]['ink'] < 100:
        raise ValueError('The observation region did not contain enough text')
    for burst in report['runs']:
        stop = burst['release_ns']
        span = [s for s in samples if s['ns'] <= stop + SETTLE_MS*1_000_000]
        burst.update(movement(span, burst['commands_ns'][0], stop))
        print(burst['direction'], burst['offset'], burst['visible_changes'], burst['p95_ms'], burst['longest_ms'], flush=True)
    report['initial_ink'] = samples[0]['ink']
    report['final_text_difference'] = samples[-1]['difference']/samples[0]['ink']
    down, up = report['runs']
    report['returned_to_start'] = down['offset'] > 0 and abs(up['offset']) <= 1 and report['final_text_difference'] < .1
    # Files applies 48 logical pixels per discrete notch. Starting at the
    # top can hide a missing down step once the reverse burst hits the edge.
    report['expected_down_offset'] = STEPS * 48
    report['full_down_distance'] = abs(down['offset'] - report['expected_down_offset']) <= 1


def sources(product):
    paths = [Path(__file__).resolve(), ROOT/'tests/clients/x11_scroll_pixels.c',
             *(ROOT/'scripts'/name for name in ('measurement_window.py', 'remote_measurement.py', 'network_fault.py',
                 'validation.py', 'validation_remote.py', 'verify-session-profile.py', 'browser_fixture.py',
                 'delivery_measurement.py', 'measurement_clock.py',
                 'control_client.py', 'display_lease.py', 'capture.py', 'verify-remote-input.py',
                 'verify-remote-input-integration.py', 'releasectl.py'))]
    runtime = [product/path for path in ('remote/viewer.js', 'remote/gateway.py', 'remote/transport.py',
                                        'scripts/run-session.py', 'files/Files.qml', 'files/main.py', 'ui/Luma/PixelScroll.qml')]
    # Include the code that publishes damaged pixels and schedules pulls,
    # and the assets that determine where the X11 observer samples them.
    for name in ('wheel-input.js', 'canvas-damage.js', 'connection-health.js', 'style.css', 'index.html',
                 'headless_capture.c'):
        path = product/'remote'/name
        if path.is_file():
            runtime.append(path)
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for group, root in ((paths, ROOT), (runtime, product)) for p in group}


def measure(args, flags, base, report):
    from playwright.sync_api import sync_playwright

    from browser_fixture import BrowserFixture
    from measurement_window import build_host_marker, browser_window_pid

    home, run = base/'home', base/'session'
    home.mkdir()
    names = ('Review', 'Release notes', 'Bug triage', 'Projects', 'Design', 'Build logs', 'Quarterly roadmap')
    for n in range(800):
        (home/f'{n:03}  {names[n % len(names)]}.txt').touch()
    target = DesktopTarget(SESSION, args.installed_bundle)
    report['sources'] = sources(target.root)
    probe = build_host_marker(base, ROOT/'tests/clients/x11_scroll_pixels.c')
    delay, rate = NETWORK_PROFILES[args.link]
    report.update(propagation_rtt_ms=round(2000*delay), bits_per_second_each_direction=rate)
    firefox = args.firefox_executable.resolve() if args.firefox_executable else None
    try:
        # A new, private profile installs the same first-login Dock pins for
        # all modes. --desktop-preview would silently turn Headless RFB interactive.
        env = {'LUMA_FILES_SETTLED_SCROLL_LOG': '1'}
        if args.delivery_timing:
            env['LUMA_TRACE_DELIVERY'] = 'segments'
        with (target.launch(run, home, base/'profile', demo=False, extra_args=[*flags, '--profile', 'release'],
                            extra_env=env) as (_, live),
              ControlClient(live['runtime']) as control,
              closing(FaultProxy(live['remote']['port'], delay=delay, bits_per_second=rate)) as proxy,
              sync_playwright() as driver,
              closing(BrowserFixture(run, driver, firefox=bool(firefox), firefox_executable=firefox,
                                     device_scale_factor=2 if firefox else 1)) as browser):
            report['capture'] = check_capture(live, args.backend, target.root, target.manifest)
            report['compositor_build'] = live['compositor_build']
            report['render_backend'] = control.request('metrics')['render_backend']
            assert report['render_backend']['kind'] == ('headless' if args.backend == 'headless' else 'winit')
            page = browser.page
            if firefox:
                pid = browser_window_pid(browser)
            else:
                pid = browser.children[-1].pid
                cdp = page.context.new_cdp_session(page)
                cdp.send('Emulation.setDeviceMetricsOverride', dict(width=1440, height=1040, deviceScaleFactor=2, mobile=False))
            with Path('/proc', str(pid), 'exe').open('rb') as binary:
                report['browser_sha256'] = hashlib.file_digest(binary, 'sha256').hexdigest()
            report['browser_version'] = browser.browser.version
            link = proxy.url((run/'remote-url').read_text().strip())
            assert link_mode(link) == args.viewer_mode
            with closing(ViewerMeasurement(page)) as observation:
                page.goto(link)
                with observe_connection(page, proxy, report):
                    page.locator('body[data-state=connected]').wait_for()
                    set_fixed_viewer_size(page, 1280, 800)
                    viewer = report['viewer'] = observation.read(args.viewer_mode)
                    scale = 1 if args.viewer_mode == 'low-bandwidth' else 2
                    output, = control.state()['state']['outputs']
                    assert (output['width'], output['height'], output['scale']) == (1280, 800, scale)
                    assert (viewer['width'], viewer['height'], viewer['dpr']) == (1280*scale, 800*scale, 2)
                    assert viewer['bandwidth_mode'] == 'automatic'
                    report['framebuffer_updates'] = framebuffer_update_mode(page)
                    assert report['framebuffer_updates'] == 'pull'
                    exercise(browser, run, live, control, report, proxy, probe, base)
                    report['encodings'] = frame_encoding_history(run/'remote-exporter-1.log', 0)
                    assert report['encodings'] and (args.viewer_mode == 'rfb' or set(report['encodings']) == {'tight'})
                    assert observation.read(args.viewer_mode) == viewer and framebuffer_update_mode(page) == 'pull'
                    report['reconnections'] = sum(c['websocket'] for c in proxy.connections) - 1
                    assert report['reconnections'] == 0
        report['cleanup'] = not Path(live['runtime']).exists() and not (run/'remote-url').exists()
        assert report['cleanup']
        if args.delivery_timing:
            scroll_delivery(report['runs'], run)
        assert report['returned_to_start'], 'Files scroll offset or visible text did not return to the start'
        assert report['full_down_distance'], 'Files did not receive the full wheel distance'
    finally:
        probe.unlink(missing_ok=True)
        transport = run/'remote-transport.json'
        if transport.is_file():
            stats = json.loads(transport.read_bytes())
            report['transport'] = {key: stats[key] for key in
                ('reason', 'joined_wheel_messages', 'peak_input_bytes', 'peak_output_bytes',
                 'peak_unconfirmed_bytes', 'lifetime_s', 'browser_probe_count', 'browser_receipt_count',
                 'max_pong_rtt_ms', 'discarded_output_bytes', 'retire_acknowledged') if key in stats}
        target.check_seal(report)
        report['sources_unchanged'] = report['sources'] == sources(target.root)
        assert report['sources_unchanged']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend', choices=('headless', 'x11'), default='headless')
    parser.add_argument('--viewer-mode', choices=MODES, default='hd')
    parser.add_argument('--firefox-executable', type=Path)
    parser.add_argument('--link', choices=('rtt20-50mbps', 'rtt80-5mbps'), default='rtt20-50mbps')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--delivery-timing', action='store_true',
                        help='Record bounded Headless server stages and viewer update byte ranges')
    args = parser.parse_args()
    if args.delivery_timing and args.backend != 'headless':
        parser.error('--delivery-timing requires a Headless exporter')
    try:
        flags = launch_flags(args.backend, args.viewer_mode)
    except ValueError as error:
        parser.error(str(error))
    base = Path(tempfile.mkdtemp(prefix='viewer-scroll-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    report = dict(passed=False, browser='firefox' if args.firefox_executable else 'chromium',
                  backend=args.backend, viewer_mode=args.viewer_mode, link=args.link,
                  endpoint='visible text changes on a private browser X11 window',
                  input_method='XTest wheel on the private browser display', interval_ns=INTERVAL_NS, notches=STEPS,
                  delivery_timing=args.delivery_timing, load_average_before=os.getloadavg(), runs=[])
    try:
        measure(args, flags, base, report)
        report['passed'] = True
    except BaseException as error:
        report['failure'] = type(error).__name__
        raise
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')


if __name__ == '__main__':
    main()
