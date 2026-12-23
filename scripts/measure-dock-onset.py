#!/usr/bin/env python3
"""Measure isolated pointer entry into a resting Dock on the delayed HD viewer."""
import argparse
from contextlib import closing
import json
import math
import os
import signal
from pathlib import Path
import runpy
from statistics import median
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from control_client import ControlClient
from network_fault import FaultProxy

ROOT = Path(__file__).resolve().parents[1]
launch = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))['launch']


def sample(page, canvas, connection, control, x, y, base, delayed_shell):
    page.mouse.move(310, 300)
    # Allow the previous exit animation and hint removal to drain on slow links.
    page.wait_for_timeout(1500)
    canvas.evaluate("""(canvas, [x,y]) => {
        const ctx = canvas.getContext('2d');
        const read = () => ctx.getImageData(2*x-34,2*y-36,68,72).data;
        const before = read();
        window.dockSample = new Promise(resolve => {
            const timeout = setTimeout(() => resolve(null), 3000);
            canvas.addEventListener('mousemove', () => {
                const start = performance.now(), epoch = Date.now();
                function tick() {
                    const pixels = read();
                    let changed = 0;
                    for (let i=0; i<pixels.length; i+=4)
                        if (Math.abs(pixels[i]-before[i]) + Math.abs(pixels[i+1]-before[i+1])
                            + Math.abs(pixels[i+2]-before[i+2]) > 12) changed++;
                    const visible = performance.now() - start;
                    if (changed >= 40 || visible >= 2000) {
                        clearTimeout(timeout);
                        resolve({epoch, visible, changed});
                    }
                    else requestAnimationFrame(tick);
                }
                requestAnimationFrame(tick);
            }, {once:true});
        });
    }""", [x, y])
    box = canvas.bounding_box()
    assert box['width'] == 640 and 0 < x < box['width'] and 0 < y < box['height']
    previous = control.request('metrics')['remote_pointer_redraw_requests']
    assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
    connection['packet_times'] = []
    connection['delivery_trace'] = []
    # Hold only the isolated test Shell. The viewer, compositor and
    # network keep running while the first icon misses the normal deadline.
    if delayed_shell:
        os.kill(delayed_shell, signal.SIGSTOP)
    try:
        page.mouse.move(box['x'] + x, box['y'] + y)
        if delayed_shell:
            page.wait_for_timeout(145)
    finally:
        if delayed_shell:
            os.kill(delayed_shell, signal.SIGCONT)
    row = page.evaluate('window.dockSample')
    assert row, 'missing browser mousemove or animation frame'
    epoch = row['epoch']
    packets = connection.pop('packet_times')
    writes = connection.pop('delivery_trace')
    metrics = control.request('metrics')
    control.request('trace_frames', enabled=False)
    row['early'] = metrics['remote_pointer_redraw_requests'] - previous
    trace = metrics['frame_trace']
    missing = {'dock_enter_us', 'dock_enter_to_commit_us'} - trace.keys()
    if missing:
        path = base / 'incomplete.json'
        path.write_text(json.dumps(dict(x=x, y=y, browser=row, trace=trace,
                                        packets=packets, writes=writes), indent=2) + '\n')
        raise AssertionError(f'Missing {sorted(missing)} at ({x}, {y}), see {path}')
    # The first commit after entry need not be the visible change. Keep
    # compositor timing separate from the browser's pixel observation.
    row['enter'] = round((trace['session_epoch_us'] + trace['dock_enter_us']) / 1000 - epoch, 2)
    row['enter_to_commit'] = trace['dock_enter_to_commit_us'] / 1000
    row['frames'] = [frame for frame in trace['samples'] if frame['surface_commits'].get('dock')]
    assert row['changed'] >= 40 and row['frames'], row
    assert 0 <= row['early'] <= 1, row['early']
    first = next(frame for frame in row['frames']
                 if frame['start_us'] >= trace['dock_enter_us'] + trace['dock_enter_to_commit_us'])
    row['render'] = round((trace['session_epoch_us'] + first['start_us']) / 1000 - epoch, 2)
    # The fixed tool shadow used to trigger a second export within one
    # or two frames. Exclude the later expansion of adjacent icons.
    row['entry_exports'] = sum(1 for frame in row['frames']
                               if 0 <= frame['start_us'] - first['start_us'] < 40000
                               and frame.get('headless_export'))
    row['commit_wait'] = first['oldest_commit_wait_us'] / 1000
    # A commit may precede a viewer pull. Report the first exported Dock
    # area separately from both the commit and encoded network bytes.
    row['export_pixels'] = next((f['headless_export']['pixels'] for f in row['frames']
                                 if f['start_us'] >= first['start_us'] and f.get('headless_export')), None)
    row['packets'] = [(t - epoch, direction, size) for t, direction, size in packets]
    row['writes'] = [(round(t / 1000 - epoch, 2), size) for t, size in writes]
    # Relay packets are transport observations, not decoded RFB boundaries.
    # Ignore small heartbeat messages when estimating the first image traffic.
    row['up'] = next(t for t, direction, _ in row['packets'] if direction == 'up')
    # A cached image may consist entirely of short references. Do not
    # mistake the absence of a large packet for a missing canvas update.
    row['down'] = next((t for t, direction, size in row['packets'] if direction == 'down' and size >= 512), None)
    row['delivery'] = next((t for t, size in row['writes'] if size >= 512), None)
    row['delivered_bytes'] = sum(size for t, size in row['writes'] if 0 <= t <= row['visible'])
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mbps", type=float, default=30, help="downlink cap in Mbps")
    parser.add_argument('--check-entry-quality', action='store_true',
                        help='require one temporary quality 6 interval per entry on slow HD links')
    parser.add_argument('--near-center', action='store_true',
                        help='vary repeated landings by one or two logical pixels')
    parser.add_argument('--late-entry', action='store_true',
                        help='delay the isolated Shell until 145 ms after each entry')
    args = parser.parse_args()
    if not math.isfinite(args.mbps * 1000000) or args.mbps <= 0:
        parser.error("--mbps must be finite and positive")
    base = Path(tempfile.mkdtemp(prefix='dock-onset-', dir=ROOT / '.local/verification'))
    print(base, flush=True)
    run, home = base / 'live', base / 'home'
    home.mkdir(mode=0o700)
    with launch(run, home, None, demo=False, remote=True,
                extra_args=['--headless', '--desktop-preview', '--profile', 'release']) as (_, session), \
            ControlClient(session['runtime']) as control:
        url = (run / 'remote-url').read_text().strip()
        with closing(FaultProxy(urlsplit(url).port, delay=.045, bits_per_second=args.mbps * 1000000,
                                path='/websocket')) as proxy, sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
            page = browser.new_page(viewport={'width': 640, 'height': 854}, device_scale_factor=2)
            page.goto(proxy.url(url).replace('/#', '/?lite=1&hd=1#'))
            page.locator('body[data-state=connected]').wait_for(timeout=25000)
            page.wait_for_timeout(1000)
            canvas = page.locator('#desktop canvas').first
            assert canvas.evaluate('c => c.width === 1280 && c.height === 2 * c.getBoundingClientRect().height')
            data = json.loads((run / 'shell-state.json').read_text())
            panel = next(w for w in data['state']['windows'] if w.get('shell_panel') == 'dock')
            tools = {c['key']: c['geometry'] for c in data['switcher_ui']['dock_controls']}
            connection = proxy.latest()
            rows = []
            for index, name in enumerate(('launcher', 'trash', 'windows', 'apps') * 4):
                box = tools[name]
                x, y = (round(panel[k] - panel['geometry_offset'][k] + box[k] + box[extent] / 2)
                        for k, extent in [('x', 'width'), ('y', 'height')])
                offset = (0, -1, 1, 2)[index // 4] if args.near_center else 0
                x += offset
                row = sample(page, canvas, connection, control, x, y, base,
                             session['shell_pid'] if args.late_entry else None)
                row['late_entry'] = args.late_entry
                assert proxy.latest() is connection
                rows.append(dict(name=name, x=x, y=y, offset=offset, mbps=args.mbps, **row))
                (base / 'samples.json').write_text(json.dumps(rows, indent=2) + '\n')
            if args.check_entry_quality:
                log = (run / 'remote-exporter-1.log').read_text()
                levels = [line.split('Using image quality level ')[1].split()[0]
                          for line in log.splitlines() if 'Using image quality level ' in line]
                assert levels == ['6'] * len(rows), levels
                exports = [row['entry_exports'] for row in rows]
                assert exports == [1] * len(rows), exports
                if args.near_center:
                    # The first export should cover the same icon bounds at
                    # every landing. Wire bytes may include unrelated updates.
                    for first in rows[:4]:
                        areas = [r['export_pixels'] for r in rows if r['name'] == first['name']]
                        assert areas[0] and areas == [areas[0]] * 4, (first['name'], areas)
            disabled = control.request('metrics')['frame_trace']
            assert not disabled['enabled'] and 'dock_enter_us' not in disabled
            assert 'dock_enter_to_commit_us' not in disabled
            for label, group in [('first', rows[:4]), ('repeat', rows[4:]), ('all', rows)]:
                areas = [r['export_pixels'] for r in group if r['export_pixels'] is not None]
                print(label, 'export_pixels', median(areas) if areas else None, {k: round(median(r[k] for r in group), 2) for k in
                              ('up', 'enter', 'enter_to_commit', 'commit_wait', 'render', 'visible', 'delivered_bytes', 'early')})
            browser.close()


if __name__ == '__main__':
    main()
