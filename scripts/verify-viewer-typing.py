#!/usr/bin/env python3
"""Exercise rapid path entry through the real desktop viewer and Files."""
import argparse
from contextlib import ExitStack
import itertools
import json
import math
from pathlib import Path
import runpy
import statistics
import tempfile
import time
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from network_fault import FaultProxy
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
FILES = runpy.run_path(str(ROOT / 'scripts/verify-remote-files.py'))


def glyph_times(trace, count):
    frames = trace['frames']
    keys = trace['keys']
    assert len(keys) == count and frames[0][0] <= 0
    # Intersect the settled column profiles across a full cursor blink.
    end = frames[-1][0]
    assert end - keys[-1] >= 1200
    settled = list(map(min, zip(*(c for t, c in frames if t >= end - 1100))))
    groups = [list(xs) for ink, xs in itertools.groupby(range(len(settled)), lambda i: settled[i] > 0)
              if ink]
    glyphs = [xs for xs in groups if len(xs) >= 5]
    assert len(glyphs) == count, [(xs[0], xs[-1]) for xs in groups]
    delays = []
    for key, xs in zip(keys, glyphs):
        # Ignore glyph edges adjacent to the caret. Require a stable match
        # through the end of the sample, not just a transient dark column.
        core = xs[2:-2]
        expected = [settled[x] for x in core]
        visible = None
        for t, columns in reversed(frames):
            if [columns[x] for x in core] != expected:
                break
            visible = t
        assert visible is not None and visible >= key, (key, visible)
        delays.append(visible - key)
    return dict(delays_ms=delays, median_ms=statistics.median(delays), maximum_ms=max(delays),
                changes=len(set(k+d for k,d in zip(keys, delays))),
                largest_sample_gap_ms=max(b[0]-a[0] for a,b in zip(frames, frames[1:])))


def visual_typing(desk, result, interval):
    """Sample the viewer's backing canvas while typing a row of distinct glyphs."""
    page = desk.page
    page.keyboard.press('Control+l')
    wait(lambda: desk.files_ui()['ui']['address']['focused'], 'address focus for visual sampling')
    page.keyboard.press('Control+a')
    page.keyboard.press('Backspace')
    wait(lambda: desk.files_ui()['ui']['addressText'] == '', 'empty address')
    page.wait_for_timeout(2400)
    output = desk.state()['outputs'][0]
    window = desk.window(FILES['APP'])
    field = desk.files_ui()['ui']['address']
    scale = output['scale']
    origin = window['geometry_offset']
    box = [round((window[k] - output[k] - origin[k] + field[k]) * scale) for k in ('x', 'y')]
    box += [round(field[k] * scale) for k in ('width', 'height')]
    count = 14
    desk.canvas.evaluate("""(canvas, box) => {
        const ctx = canvas.getContext('2d');
        const [x,y,w,h] = box;
        if (x < 0 || y < 0 || x+w > canvas.width || y+h > canvas.height)
            throw Error('address outside viewer: ' + box);
        const keys = [], frames = [];
        function key(event) {
            if (event.isTrusted && event.key === 'w') keys.push(performance.now());
        }
        function sample() {
            const t = performance.now();
            const pixels = ctx.getImageData(x,y,w,h).data;
            const columns = new Uint16Array(w);
            for (let j=Math.floor(h*.22); j<h*.78; j++)
                for (let i=4; i<w-4; i++)
                    if (pixels[(j*w+i)*4+1] < 135) columns[i]++;
            frames.push([t, columns]);
            pending = requestAnimationFrame(sample);
        }
        let pending;
        addEventListener('keydown', key, true);
        sample();
        window.finishTyping = () => {
            cancelAnimationFrame(pending);
            removeEventListener('keydown', key, true);
            const origin = keys[0];
            return {box, keys:keys.map(t=>Math.round(t-origin)),
                    frames:frames.map(([t,c])=>[Math.round(t-origin),Array.from(c)])};
        };
    }""", box)
    for _ in range(count):
        page.keyboard.press('w')
        page.wait_for_timeout(interval)
    wait(lambda: desk.files_ui()['ui']['addressText'] == 'w' * count, 'typed visual sample')
    page.wait_for_timeout(1800)
    trace = page.evaluate('window.finishTyping()')
    (desk.run/f'typing-canvas-{interval}.json').write_text(json.dumps(trace)+'\n')
    timing = glyph_times(trace, count)
    result.setdefault('visual', {})[interval] = timing
    print(interval, timing, flush=True)


def exercise(desk, paths, result, rounds):
    page = desk.page
    lease = desk.leases[-1]
    desk.open_app('Files', FILES['APP'])
    wait(lambda: desk.files_ui().get('places'), 'Files locations')
    for index, path in enumerate(paths * rounds):
        immediate = index >= len(paths)
        page.keyboard.press('Control+l')
        wait(lambda: desk.files_ui()['ui']['address']['focused'], 'Files address focus')
        page.keyboard.press('Control+a')
        start = time.monotonic()
        page.keyboard.type(str(path))
        sent = time.monotonic()
        if not immediate:
            wait(lambda: desk.files_ui()['ui']['addressText'] == str(path), 'exact typed path', 10)
        submitted = time.monotonic()
        page.keyboard.press('Enter')
        wait(lambda: desk.files_ui()['path'] == str(path) and
             desk.files_ui()['ui']['listingFocused'], 'entered destination')
        navigated = time.monotonic()
        assert desk.files_ui()['ui']['addressText'] == str(path)
        owner = desk.owner()
        assert desk.leases == [lease] and owner['phase'] == 'active' and owner['browser_lease'] == lease
        assert not desk.errors, desk.errors
        result['entries'].append(dict(chars=len(str(path)), typing_ms=round((sent-start)*1000),
                                      catchup_ms=None if immediate else round((submitted-sent)*1000),
                                      enter_to_directory_ms=round((navigated-submitted)*1000)))
        print(result['entries'][-1], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--visual', action='store_true')
    parser.add_argument('--chrome', action='store_true')
    parser.add_argument('--mbps', type=float, help='limit the desktop WebSocket with 90 ms simulated RTT')
    parser.add_argument('--rounds', type=int, default=2,
                        help='first check the draft, then submit immediately in subsequent rounds')
    args = parser.parse_args()
    if args.mbps is not None and not (math.isfinite(args.mbps) and args.mbps > 0):
        parser.error('--mbps must be finite and positive')
    if args.rounds < 1:
        parser.error('--rounds must be positive')
    base = Path(tempfile.mkdtemp(dir=ROOT/'.local/verification', prefix='viewer-typing-'))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    paths = [home/('folder-' + str(i) + '-' + 'abcdefghij' * size) for i, size in enumerate((1, 6, 12, 18))]
    for path in paths:
        path.mkdir(parents=True)
    result = dict(passed=False, chrome=args.chrome, entries=[], mbps=args.mbps)
    options = ('--profile', 'release')
    if args.mbps:
        options += ('--headless', '--desktop-preview')
    try:
        with sync_playwright() as playwright, FILES['LAUNCH'](
                run, home, None, remote=True, extra_args=options) as (_, session), \
                ControlClient(session['runtime']) as control, ExitStack() as stack:
            url = (run/'remote-url').read_text().strip()
            if args.mbps:
                proxy = FaultProxy(urlsplit(url).port, delay=.045, bits_per_second=args.mbps * 1e6,
                                   path='/websocket')
                stack.callback(proxy.close)
                # Keep the launcher's preview settings when only the relay
                # origin changes. FaultProxy.url preserves the fragment alone.
                original = urlsplit(url)
                url = original._replace(netloc=urlsplit(proxy.url(url)).netloc).geturl()
                assert original.query == 'lite=1&hd=1'
            browser = BrowserFixture(run, playwright, chromium_executable='/usr/bin/google-chrome' if args.chrome else None)
            try:
                desk = FILES['Viewer'](run, session, control, browser.page, viewer_url=url)
                if args.mbps:
                    connection = proxy.latest()
                browser.focus()
                exercise(desk, paths, result, args.rounds)
                if args.visual:
                    for interval in (120, 32):
                        visual_typing(desk, result, interval)
                    assert len(desk.leases) == 1 and desk.owner()['browser_lease'] == desk.leases[0]
                if args.mbps:
                    assert proxy.latest() is connection
                    result['down_bytes'] = connection['sent_down']
            finally:
                browser.close()
        transport = json.loads((run/'remote-transport.json').read_text())
        result['transport'] = {k: transport[k] for k in (
            'reason', 'lifetime_s', 'pong_count', 'max_pong_rtt_ms', 'browser_receipt_count',
            'joined_key_messages', 'peak_key_batch', 'discarded_input_bytes')}
        assert transport['pong_count'] and transport['browser_receipt_count']
        assert not transport['discarded_input_bytes']
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
