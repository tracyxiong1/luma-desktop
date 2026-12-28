#!/usr/bin/env python3
"""Exercise selection, scrolling and typing in Notes or stock Chrome via the HD browser viewer."""
import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import runpy
import tempfile

from playwright.sync_api import sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from validation import wait
from validation_remote import ViewerInput

ROOT = Path(__file__).resolve().parents[1]
ENCODING = runpy.run_path(str(ROOT/'scripts/verify-notes-encoding.py'))
SESSION, NOTES = ENCODING['HELPERS'], ENCODING['NOTES']


def type_periods(remote):
    remote.page.keyboard.press('Period')
    # Host IMEs can report different symbols on the same physical key.
    remote.canvas.evaluate("""canvas => {
        for (const key of ['。', '．', 'Process', 'Unidentified']) {
            for (const type of ['keydown', 'keyup']) {
                canvas.dispatchEvent(new KeyboardEvent(type, {
                    key, code: 'Period', bubbles: true, cancelable: true,
                }));
            }
        }
    }""")
    remote.page.keyboard.press('Shift+Period')
    remote.page.keyboard.press('a')
    return '.....>a'


def exercise(desk, home):
    line = 'Alpha Bravo 项目 📝'
    end = len(line.encode('utf-16-le')) // 2
    body = '\n'.join([line] * 80)
    path = home/'00.txt'
    path.write_text(body)
    window = desk.open_app('Luma Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])
    page = desk.remote.page

    def state():
        return NOTES['diagnostic'](desk.run, window)[1]

    def view():
        return state()['chrome']['editorView']

    wait(lambda: state().get('focused'), 'editor ready')
    ENCODING['open_note'](desk)
    NOTES['note_state'](desk.run, window, body, name=path.name)
    desk.send('key', 'ctrl+Home')
    editor = wait(lambda: state().get('chrome', {}).get('noteEditor'), 'note editor geometry')

    def expect(anchor, cursor, scroll):
        expected = dict(anchor=anchor, cursor=cursor, scroll_y=scroll)
        try:
            wait(lambda: view() == expected, 'selection and scroll', 3)
        except AssertionError:
            raise AssertionError((expected, view())) from None

    def move(x, y):
        point = dict(x=editor['x'] + x, y=editor['y'] + y, width=0, height=0)
        desk.send('mousemove', *desk.hit_point(window, point))

    def drag(start, stop):
        move(start, 31)
        desk.send('mousedown', 1)
        try:
            move(stop, 31)
        finally:
            desk.send('mouseup', 1)

    drag(12, 300)
    expect(0, end, 0)
    scroll = 0
    for dy in (4, 8, 16, 12, -6, -34, 120, -120):
        page.mouse.wheel(0, dy)
        scroll += dy if abs(dy) < 50 else (48 if dy > 0 else -48)
        expect(0, end, scroll)
    print('Pixel deltas, reversals and discrete steps preserve the selected line')

    desk.send('key', 'ctrl+Home')
    expect(0, 0, 0)
    drag(300, 12)
    expect(end, 0, 0)
    desk.send('key', 'ctrl+c', 'key', 'ctrl+End', 'key', 'ctrl+v')
    NOTES['note_state'](desk.run, window, body + line, dirty=True, name=path.name)
    desk.send('key', 'ctrl+Home')
    expect(0, 0, 0)
    move(40, 31)
    desk.send('click', 1, 'click', 1)
    wait(lambda: state()['selection'] == [0, 5], 'double-click selects only Alpha', 3)
    print('Reverse drag, Unicode copy/paste and double-click select the intended text')

    desk.send('key', 'ctrl+Home')
    expect(0, 0, 0)
    page.wait_for_timeout(550)  # Start a new gesture after the double-click.
    move(12, 31)
    desk.send('mousedown', 1)
    try:
        move(300, editor['height'] - 2)
        wait(lambda: view()['scroll_y'] > editor['height'], 'stationary edge drag scrolls a page', 4)
        down = view()
        assert down['anchor'] == 0 and down['cursor'] > 2 * end, down
        move(40, 2)
        wait(lambda: view()['scroll_y'] < down['scroll_y'] - 100, 'top edge reverses the drag', 3)
        up = view()
        assert up['anchor'] == 0 and up['cursor'] < down['cursor'], (down, up)
    finally:
        desk.send('mouseup', 1)
    page.wait_for_timeout(150)
    released = view()
    page.wait_for_timeout(250)
    assert released['scroll_y'] > 0 and released == view(), (released, view())
    print('Holding either edge scrolls the selection and release stops it')
    desk.send('key', 'ctrl+End')
    suffix = type_periods(desk.remote)
    NOTES['note_state'](desk.run, window, body + line + suffix, dirty=True, name=path.name)
    print('Notes receives each physical period once and preserves Shift+Period')


def exercise_chrome(desk, binary):
    # Read only the synthetic page's title through the compositor. Input must
    # traverse the normal viewer, including the system browser's window frame.
    fixture = runpy.run_path(str(ROOT/'scripts/verify-chromium-paste-menu.py'))
    target = desk.run/'selection.html'
    target.write_text("""<!doctype html><title>Luma Chromium</title>
        <style>body { margin:0; width:2000px; height:4000px }
        p { margin:0; padding:40px; font:20px/32px monospace }</style>
        <p>Alpha Bravo Delta</p><input>
        <script>
        const field = document.querySelector('input');
        field.oninput = report;
        let x = -1, y = -1;
        function report() {
            const sel = getSelection();
            document.title = ['Luma Chromium',x,y,scrollX,scrollY,sel.anchorOffset,
                              sel.focusOffset,sel.toString().length,field.value,'end'].join('|');
        }
        onmousemove = e => { x = e.clientX; y = e.clientY; report() };
        onscroll = document.onselectionchange = report;
        report();
        </script>""")
    result = {'checks': []}
    fixture['launch_desktop_browser'](desk, 'google-chrome.desktop', binary, target, result)

    def window():
        return next(w for w in desk.state()['windows'] if w['id'] == result['launcher']['window'])

    def sample():
        return list(map(int, window()['title'].split('|')[1:8]))

    def move(x, y):
        point = desk.hit_point(window(), dict(x=x, y=y, width=0, height=0))
        desk.send('mousemove', *point)

    wait(lambda: window()['active'] and '|end' in window()['title'], 'Chrome test page')
    page = desk.remote.page
    move(200, 200)
    wait(lambda: sample()[0] >= 0, 'page pointer')
    x, y = sample()[:2]
    left, top = 200 - x, 200 - y
    move(left + 40, top + 56)
    desk.send('mousedown', 1)
    try:
        move(left + 260, top + 56)
    finally:
        desk.send('mouseup', 1)
    wait(lambda: sample()[2:] == [0, 0, 0, 17, 17], 'Chrome selects the line', 3)
    sx = sy = 0
    for dx, dy in ((0, 6), (0, 14), (0, -5), (12, 0), (-12, 0), (0, 120), (0, -120)):
        page.mouse.wheel(dx, dy)
        sx += dx
        sy += dy
        wait(lambda: sample()[2:] == [sx, sy, 0, 17, 17],
             f'Chrome retains the exact selection at scroll position ({sx}, {sy})', 3)
    print('Chrome preserves the selection during vertical and horizontal scrolling')
    page.keyboard.press('Tab')
    suffix = type_periods(desk.remote)
    wait(lambda: f'|{suffix}|end' in window()['title'], 'Chrome receives each physical period once', 4)
    print('Chrome receives each physical period once and preserves Shift+Period')


@contextmanager
def viewer(driver, directory, home, args):
    size = (940, 1084)
    if args.headless_viewer:
        if args.headless_viewer == 'firefox':
            browser = driver.firefox.launch(executable_path=os.getenv('LUMA_TEST_FIREFOX'))
        else:
            # Keep the native and emulated scale equal. Otherwise Chromium
            # divides Playwright wheel deltas by the emulated DPR.
            browser = driver.chromium.launch(
                executable_path=os.getenv('LUMA_TEST_CHROMIUM', '/usr/bin/chromium'),
                chromium_sandbox=True, args=['--disable-gpu', '--disable-background-networking',
                                              f'--force-device-scale-factor={args.scale}'])
        try:
            page = browser.new_page(viewport={'width': size[0], 'height': size[1]},
                                    device_scale_factor=args.scale)
            yield page, page.bring_to_front
        finally:
            browser.close()
    else:
        browser = BrowserFixture(directory, driver, size=size, environment={'HOME': str(home)},
                                 device_scale_factor=args.scale, chromium_native_scale=True)
        try:
            yield browser.page, browser.focus
        finally:
            browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=['release', 'debug'], default='release')
    parser.add_argument('--scale', type=int, choices=[1, 2], default=1)
    parser.add_argument('--chrome', type=Path, help='exercise the installed Google Chrome executable')
    parser.add_argument('--headless-viewer', choices=['chromium', 'firefox'])
    parser.add_argument('--failure-image', type=Path, help='save only the synthetic desktop canvas on failure')
    args = parser.parse_args()
    parent = ROOT/'.local/verification'
    parent.mkdir(exist_ok=True, parents=True)
    directory = Path(tempfile.mkdtemp(prefix='viewer-selection-', dir=parent))
    print(directory, flush=True)
    run = directory/'live'
    with tempfile.TemporaryDirectory(prefix='luma-selection-') as temporary:
        home = Path(temporary)
        flags = ['--direct-desktop', '--profile', args.profile]
        profile = None if args.chrome else directory/'profile'
        with SESSION.launch(run, home, profile, demo=False, extra_args=flags,
                            extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'}) as (_, live), \
                ControlClient(live['runtime']) as control, sync_playwright() as driver, \
                viewer(driver, directory, home, args) as (page, focus):
            try:
                page.goto((run/'remote-url').read_text().strip())
            except Exception:
                raise RuntimeError('Could not open the isolated HD viewer') from None
            try:
                page.locator('body[data-state=connected]').wait_for(timeout=25000)
                desk = SESSION.Desktop(run, live, control, ViewerInput(page))
                wait(lambda: desk.state()['outputs'][0]['scale'] == args.scale, 'viewer output scale')
                focus()
                if args.chrome:
                    exercise_chrome(desk, args.chrome.resolve(strict=True))
                else:
                    exercise(desk, home)
            except Exception:
                if args.failure_image:
                    try:
                        page.locator('#desktop canvas').first.screenshot(path=args.failure_image, timeout=3000)
                    except Exception:
                        print('No canvas available for failure capture')
                raise


if __name__ == '__main__':
    main()
