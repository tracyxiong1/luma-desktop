#!/usr/bin/env python3
"""Enter a mixed Chinese and Latin folder name through the HD viewer and Fcitx."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile

from playwright.sync_api import sync_playwright

from control_client import ControlClient
from validation import wait
from validation_remote import ViewerInput

ROOT = Path(__file__).resolve().parents[1]
helpers = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def exercise(page, session, run, home, control, result):
    folder = home/'你好测试-luma'
    folder.mkdir()
    page.goto((run/'remote-url').read_text().strip())
    page.locator('body.interactive-preview[data-state=connected]').wait_for(timeout=25000)
    assert page.locator('#preview-hd').is_checked()
    desk = helpers['Desktop'](run, session, control, ViewerInput(page))
    shell = helpers['read'](run/'shell-state.json')
    dock = next(w for w in shell['state']['windows'] if w.get('shell_panel') == 'dock')
    icon = next(b for b in shell['switcher_ui']['dock_buttons'] if b['desktop_id'] == 'org.luma.Files.desktop')
    desk.click(dock, icon['geometry'])

    def files():
        return helpers['read'](run/'files-state.json')

    def window():
        return desk.window('org.luma.Files') or {}

    def address():
        return files().get('ui', {}).get('addressText')

    wait(lambda: window().get('active') and files().get('ui'), 'active Files window', 20)
    page.keyboard.press('Control+l')
    wait(lambda: files()['ui']['address']['focused'], 'address focus')
    page.keyboard.press('Control+a')
    page.keyboard.type('~/', delay=60)
    wait(lambda: address() == '~/', 'Latin prefix')
    page.locator('#ime').click()
    for key in 'nihao':
        page.keyboard.press(key)
        page.wait_for_timeout(80)
    popup = wait(lambda: window().get('input_popups'), 'Fcitx candidate window')[0]
    result['candidate'] = popup
    page.wait_for_timeout(350)
    page.screenshot(path=run/'candidate.png')
    page.keyboard.press('Space')
    wait(lambda: address() == '~/你好' and not window().get('input_popups'), 'commit Chinese candidate')
    for key in 'ceshi':
        page.keyboard.press(key)
        page.wait_for_timeout(80)
    candidate = wait(lambda: next((p for p in window().get('input_popups', []) if p['width'] > 120), None),
                     'second candidate list')
    result['clicked'] = candidate
    scale = desk.state()['outputs'][0]['scale']
    assert scale == 2
    box = desk.remote.canvas.bounding_box()
    page.wait_for_timeout(350)
    page.screenshot(path=run/'second.png', clip=dict(x=box['x'] + candidate['x'] - 20,
                    y=box['y'] + candidate['y'] - 40, width=candidate['width'] + 40, height=95))
    desk.send('mousemove', round((candidate['x'] + 18)*scale),
              round((candidate['y'] + 15)*scale), 'click', 1)
    wait(lambda: address() == '~/你好测试' and not window().get('input_popups'), 'click second list')
    page.locator('#ime').click()
    page.keyboard.type('-luma', delay=60)
    wait(lambda: address() == '~/你好测试-luma', 'Latin suffix')
    result['address'] = address()
    page.keyboard.press('Enter')
    wait(lambda: files().get('path') == str(folder) and not files().get('busy'), 'open mixed folder')
    assert window()['active']
    result['passed'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--desktop-cli', action='store_true', help='start through ./luma desktop')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'),
                        help='start through ./luma desktop with a named release')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='preview-ime-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'live'
    home.mkdir()
    result = dict(passed=False)
    flags = ['--headless', '--desktop-preview', '--profile', 'release',
             '--with-xwayland', '--with-ime', '--with-x11-ime']
    options = dict(remote=True, extra_args=flags)
    if args.desktop_cli or args.installed_bundle:
        launcher = [str(ROOT/'luma'), 'desktop']
        if args.installed_bundle:
            store, name = args.installed_bundle
            launcher += ['--installed-bundle', str(Path(store).resolve()), name]
        options = dict(launcher=launcher)
        result['launcher'] = launcher
    try:
        with helpers['launch'](run, home, None, demo=False, **options) as (_, session), \
                ControlClient(session['runtime']) as control, sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
            page = browser.new_page(viewport=dict(width=1120, height=800), device_scale_factor=2)
            try:
                exercise(page, session, run, home, control, result)
            except Exception:
                page.screenshot(path=run/'failure.png')
                raise
            finally:
                browser.close()
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')


if __name__ == '__main__':
    main()
