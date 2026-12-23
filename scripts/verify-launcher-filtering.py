"""Check rapid grid, single-match and empty-result transitions in the HD viewer."""
import json
from pathlib import Path
import runpy
import tempfile
import time

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
launch = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))['launch']


def main():
    base = Path(tempfile.mkdtemp(dir=ROOT/'.local/verification', prefix='launcher-filter-'))
    print(base, flush=True)
    run, home = base/'live', base/'home'
    home.mkdir()
    samples = []

    def state():
        return json.loads((run/'shell-state.json').read_text())

    with launch(run, home, None, remote=True, demo=False,
                extra_args=['--headless', '--desktop-preview', '--profile', 'release']) as _, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
        page = browser.new_page(viewport=dict(width=1120, height=800), device_scale_factor=2)
        page.goto((run/'remote-url').read_text().strip())
        page.locator('body[data-state=connected]').wait_for()
        canvas = page.locator('#desktop canvas').first
        page.wait_for_timeout(1200)
        assert canvas.evaluate('c => c.width === 2240')
        snapshot = state()
        dock = next(w for w in snapshot['state']['windows'] if w.get('shell_panel') == 'dock')
        icon = next(i for i in snapshot['switcher_ui']['dock_controls'] if i['name'] == 'Applications')['geometry']
        box = canvas.bounding_box()
        page.mouse.click(*(box[k]+dock[k]-dock['geometry_offset'][k]+icon[k]+icon[size]/2
                           for k, size in [('x', 'width'), ('y', 'height')]))
        page.wait_for_timeout(900)
        for _ in range(4):
            for query in ('google chrome', '', 'azzzqqzz', ''):
                start = time.monotonic()
                page.keyboard.press('Control+a')
                if query:
                    page.keyboard.type(query, delay=85)
                else:
                    page.keyboard.press('Backspace')
                for _ in range(100):
                    page.wait_for_timeout(20)
                    snapshot = state()
                    ui = snapshot['switcher_ui']['catalog_actions']
                    ids = [row['desktop_id'] for row in snapshot['filtered_catalog']]
                    if snapshot['catalog_query'] != query or not ui['search_focused']:
                        continue
                    if query == 'google chrome':
                        if ids == ['google-chrome.desktop'] and ui['result_desktop_id'] == ids[0]:
                            break
                    elif query:
                        if not ids and not ui['result_desktop_id']:
                            break
                    elif ui['grid_columns'] > 0 and len(ids) > 1:
                        break
                else:
                    raise AssertionError((query, snapshot['catalog_query'], ids[:3], ui))
                samples.append(dict(query=query, count=len(ids), input_to_state_ms=round((time.monotonic()-start)*1000)))
                page.wait_for_timeout(300)
        browser.close()
    warnings = [line for line in (run/'shell.log').read_text().splitlines() if 'DelegateModel::cancel' in line]
    (base/'result.json').write_text(json.dumps(dict(samples=samples, warnings=warnings), indent=2)+'\n')
    assert not warnings, warnings


if __name__ == '__main__':
    main()
