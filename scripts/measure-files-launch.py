"""Time real Dock activation through the isolated HD viewer."""
import json
from pathlib import Path
import runpy
import tempfile
import time

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
launch = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))['launch']


def main():
    base = Path(tempfile.mkdtemp(prefix='files-launch-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'live'
    home.mkdir()
    (home/'Documents').mkdir()
    rows = []

    def read(name, default):
        try:
            return json.loads((run/name).read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return default

    def windows():
        return [w for w in read('shell-state.json', {})['state']['windows']
                if w.get('app_id') == 'org.luma.Files']

    with launch(run, home, None, remote=True, demo=False,
                extra_args=['--headless', '--desktop-preview', '--profile', 'release']) as (_, session), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
        page = browser.new_page(viewport=dict(width=1120, height=800), device_scale_factor=2)
        page.goto((run/'remote-url').read_text().strip())
        page.locator('body.interactive-preview[data-state=connected]').wait_for(timeout=25000)
        canvas = page.locator('#desktop canvas').first
        assert canvas.evaluate('c => c.width === 2240')
        seen = set()
        for attempt in range(3):
            page.wait_for_timeout(800)
            state = read('shell-state.json', {})
            dock = next(w for w in state['state']['windows'] if w.get('shell_panel') == 'dock')
            icon = next(i for i in state['switcher_ui']['dock_controls'] if i['name'] == 'Open Files')['geometry']
            box = canvas.bounding_box()
            x, y = [box[k]+dock[k]-dock['geometry_offset'][k]+icon[k]+icon[size]/2
                    for k, size in [('x','width'), ('y','height')]]
            row = {}
            rows.append(row)
            # Sample away from the Dock and pointer. Timestamp in the viewer
            # so status publication and Playwright round trips do not delay it.
            canvas.evaluate("""c => {
                const ctx = c.getContext('2d');
                const sample = () => ctx.getImageData(c.width/2-16, c.height/2-16, 32, 32).data;
                window.filesPaint = null;
                c.addEventListener('pointerdown', () => {
                    const start = performance.now(), before = sample();
                    function check() {
                        const pixels = sample();
                        let changed = 0;
                        for (let i=0; i<pixels.length; i+=4) {
                            const delta = Math.abs(pixels[i]-before[i])
                                + Math.abs(pixels[i+1]-before[i+1])
                                + Math.abs(pixels[i+2]-before[i+2]);
                            if (delta > 60) changed++;
                        }
                        const elapsed = performance.now()-start;
                        if (changed >= 768) window.filesPaint = Math.round(elapsed);
                        else if (elapsed < 12000) requestAnimationFrame(check);
                    }
                    requestAnimationFrame(check);
                }, {once:true, capture:true});
            }""")
            start = time.monotonic()
            page.mouse.click(x, y)
            while time.monotonic()-start < 12:
                elapsed = round((time.monotonic()-start)*1000)
                if 'launch_ms' not in row:
                    for app in read('application-launches.json', []):
                        if app['desktop_id'] == 'org.luma.Files.desktop' and app['pid'] not in seen:
                            row.update(pid=app['pid'], launch_ms=elapsed)
                            seen.add(app['pid'])
                visible = windows()
                if visible:
                    row.setdefault('window_ms', elapsed)
                    if visible[0].get('active'):
                        row.setdefault('focus_ms', elapsed)
                    if visible[0].get('buffer'):
                        row.setdefault('buffer_ms', elapsed)
                if 'buffer_ms' in row and 'focus_ms' in row:
                    break
                page.wait_for_timeout(15)
            row['canvas_ms'] = page.wait_for_function(
                '() => window.filesPaint', timeout=12000).json_value()
            print(row, flush=True)
            (base/'samples.json').write_text(json.dumps(rows, indent=2)+'\n')
            assert 'launch_ms' in row and 'focus_ms' in row and 'buffer_ms' in row
            assert row['canvas_ms'] > 0, row
            page.wait_for_timeout(400)
            page.keyboard.press('Control+w')
            for _ in range(80):
                page.wait_for_timeout(50)
                if not windows():
                    break
            assert not windows()
        browser.close()


if __name__ == '__main__':
    main()
