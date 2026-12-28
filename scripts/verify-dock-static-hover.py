"""Measure stationary Dock icon feedback on a real direct HD canvas."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import runpy
import statistics
import tempfile

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
DOCK = runpy.run_path(str(ROOT/'scripts/verify-browser-dock-identity.py'))


def exercise(desk, base, report):
    page = desk.remote.page
    page.mouse.move(200, 300)
    page.wait_for_timeout(1500)
    panel = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
    ui = DOCK['shell'](desk)['switcher_ui']
    assert not ui['dock_magnification']
    cells = [button['geometry'] for button in ui['dock_buttons']]
    assert len(cells) == 4
    centers = [round(panel['x'] - panel['geometry_offset']['x'] + b['x'] + b['width']/2) for b in cells]
    y = round(panel['y'] - panel['geometry_offset']['y'] + cells[0]['y'] + cells[0]['height']/2)
    canvas = page.locator('#desktop canvas').first
    box = canvas.bounding_box()
    assert (box['width'], box['height']) == (940, 940), box

    def capture(name):
        page.screenshot(path=base/(name+'.png'), clip=dict(
            x=box['x']+centers[0]-34, y=box['y']+y-65, width=centers[-1]-centers[0]+70, height=99))

    capture('rest')
    # Compare the four artwork regions, excluding hint bubbles and running dots.
    # Sample on animation frames, not with the Shell diagnostics clock.
    canvas.evaluate("""(canvas, [xs,y]) => {
        if (canvas.width !== 1880 || canvas.height !== 1880) throw Error('expected a 2x canvas');
        const ctx = canvas.getContext('2d');
        // Some viewers synchronize the whole canvas on every readback.
        const left = 2*xs[0]-54, width = 2*(xs.at(-1)-xs[0])+108;
        const read = () => ctx.getImageData(left, 2*y-52, width, 104).data;
        const baseline = read();
        window.readCosts = [];
        window.changes = () => {
            const start = performance.now(), data = read();
            window.readCosts.push(performance.now() - start);
            return xs.map(x => {
                let n = 0;
                for (let row = 0; row < 104; row++) {
                    const offset = 4 * (row * width + 2*x - 54 - left);
                    for (let k = offset; k < offset + 108*4; k += 4) {
                        if (Math.abs(data[k]-baseline[k]) + Math.abs(data[k+1]-baseline[k+1])
                            + Math.abs(data[k+2]-baseline[k+2]) > 12) n++;
                    }
                }
                return n;
            });
        };
        canvas.addEventListener('mousemove', () => window.entered = performance.now(), true);
    }""", [centers, y])
    samples = report['samples'] = []
    for step in range(100):
        target = (1, 2, 0, 3)[step % 4]
        previous = samples[-1]['target'] if samples else None
        page.evaluate('window.entered = null')
        page.mouse.move(box['x']+centers[target], box['y']+y)
        frames = page.evaluate("""async i => {
            const frames = [];
            const start = performance.now();
            do {
                await new Promise(requestAnimationFrame);
                if (window.entered === null) continue;
                const counts = changes();
                frames.push([Math.round(performance.now() - window.entered), ...counts]);
                if (counts[i] > 150 && counts.every((n,j) => j === i || n < 50)) break;
            } while (performance.now() - start < 1000);
            return frames;
        }""", target)
        page.wait_for_timeout(65)
        settled = page.evaluate('changes()')
        samples.append(dict(target=target, frames=frames, settled=settled))
        for _, *counts in frames:
            hits = [i for i, n in enumerate(counts) if n >= 50]
            assert len(hits) <= 1 and all(i in (previous, target) for i in hits), samples[-1]
        assert frames and frames[-1][target+1] > 150, samples[-1]
        assert settled[target] > 150 and all(n < 50 for j, n in enumerate(settled) if j != target), samples[-1]
        if step == 0:
            capture('hover')
    times = sorted(s['frames'][-1][0] for s in samples)
    report['median_read_ms'] = statistics.median(page.evaluate('window.readCosts'))
    report['canvas_ms'] = dict(median=statistics.median(times), p95=times[94], maximum=max(times))
    print(report['canvas_ms'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--firefox-executable', type=Path)
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='dock-static-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home = base/'home'
    home.mkdir(mode=0o700)
    report = dict(passed=False)
    try:
        with sync_playwright() as pw, ExitStack() as stack:
            if args.firefox_executable:
                from browser_fixture import BrowserFixture
                fixture = BrowserFixture(base, pw, firefox=True,
                                         firefox_executable=args.firefox_executable.resolve(strict=True))
                stack.callback(fixture.close)
                browser = fixture.browser
                fixture.page.close()
            else:
                browser = pw.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
                stack.callback(browser.close)
            report.update(browser=browser.browser_type.name, version=browser.version)
            with DOCK['desktop'](browser, base, home, base/'profile', 'live', None) as desk:
                exercise(desk, base, report)
        report['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')


if __name__ == '__main__':
    main()
