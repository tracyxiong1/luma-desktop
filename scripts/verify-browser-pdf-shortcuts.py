#!/usr/bin/env python3
"""Drive real Files PDF search with X11 keys sent to headed RFB browsers."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from application_model import install_fixture_entry
from browser_fixture import BrowserFixture
from control_client import ControlClient
from desktop_catalog import read_entry
from preview_fixtures import create
from releasectl import Releases
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
SUPPORT = runpy.run_path(str(ROOT/'scripts/verify-remote-clipboard.py'))
LAUNCH, READ, VIEWER = (SUPPORT[name] for name in ('LAUNCH', 'READ', 'Viewer'))


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def session_window(desk, app_id):
    window = desk.window(app_id)
    assert window['mapped'] and window['visible']
    return window


def open_files(desk, run, folder):
    entry = run/'data/applications/org.luma.Files.desktop'
    argv = read_entry('org.luma.Files.desktop', entry, os.environ).argv(os.environ)
    argv.extend(('--directory', str(folder)))
    install_fixture_entry(run/'data', 'org.luma.Files.desktop', 'Files', argv,
                          visible=True, app_ids=['org.luma.Files'])

    def launcher():
        scene = READ(run/'shell-state.json')
        if scene.get('application_service_ready'):
            return scene['switcher_ui']['buttons']['launcher']

    box = wait(launcher, 'live Launcher button')
    shell = wait(lambda: next((window for window in desk.control.state()['state']['windows']
                               if window['role'] == 'shell' and window['mapped'] and window['buffer']), None),
                 'live Shell surface')
    canvas = desk.page.locator('canvas')
    frame = canvas.bounding_box()
    width, height = canvas.evaluate('c => [c.width, c.height]')
    scale = desk.control.state()['state']['outputs'][0]['scale']
    x = (shell['x'] + box['x'] + box['width'] / 2) * scale
    y = (shell['y'] + box['y'] + box['height'] / 2) * scale
    desk.page.mouse.click(frame['x'] + x * frame['width'] / width, frame['y'] + y * frame['height'] / height)
    wait(lambda: READ(run/'shell-state.json').get('catalog_popup_visible'), 'Launcher opens through the browser')
    desk.page.keyboard.type('Files')

    def result_index():
        scene = READ(run/'shell-state.json')
        if scene.get('catalog_query') == 'Files':
            return next((i + 1 for i, row in enumerate(scene['filtered_catalog'])
                         if row['desktop_id'] == 'org.luma.Files.desktop'), None)

    for _ in range(wait(result_index, 'Files listed by the live Launcher')):
        desk.page.keyboard.press('ArrowDown')
    desk.page.keyboard.press('Enter')
    return session_window(desk, 'org.luma.Files')


def exercise(engine, browser, session, control, run, folder, record, *, wheel_zoom=False, pointer_pan=False):
    page = browser.page
    desk = VIEWER(page, run, session, control)
    frames = []
    wheel_buttons = []

    def observe(socket):
        if urlsplit(socket.url).path != '/websocket':
            return

        def key_frame(data):
            if isinstance(data, bytes) and len(data) == 8 and data[0] == 4:
                frames.append((int.from_bytes(data[4:], 'big'), bool(data[1])))
            elif wheel_zoom and isinstance(data, bytes) and len(data) == 6 and data[0] == 5 and data[1] & 24:
                wheel_buttons.append(data[1])

        socket.on('framesent', key_frame)

    page.on('websocket', observe)
    page.goto((run/'remote-url').read_text().strip())
    desk.ready()
    browser.focus()
    page.bring_to_front()
    if engine == 'chromium':
        original = open_files(desk, run, folder)
    else:
        original = session_window(desk, 'org.luma.Files')

    def files():
        return READ(run/'files-state.json')

    def focus_files_area(name):
        box = wait(lambda: files().get('ui', {}).get(name), f'Files {name} geometry')
        desk.click_window('org.luma.Files', box['x']+box['width']/2, box['y']+box['height']/2)

    def key(chord, *, expect_symbol=None):
        page.evaluate('document.hasFocus()')
        before = len(frames)
        subprocess.run(['xdotool', 'key', '--clearmodifiers', chord], env=browser.env,
                       check=True, capture_output=True, timeout=5)
        if expect_symbol is not None:
            def delivered():
                page.wait_for_timeout(20)
                return (expect_symbol, False) in frames[before:]

            wait(delivered, f'{engine} sends {chord} over RFB')
        return frames[before:]

    def state_match(index, page_number):
        info = files().get('preview', {})
        found = info.get('pdf_find', {})
        return info['page'] == page_number and found.get('index') == index and found.get('count') == 3 and not info['busy']

    focus_files_area('listing')
    wait(lambda: page.evaluate("document.hasFocus() && document.activeElement.tagName === 'CANVAS'"),
         f'{engine} canvas has real X11 focus')
    wait(lambda: files().get('ui', {}).get('listingFocused'), 'actual Files list focus')
    key('Home', expect_symbol=0xff50)
    key('space', expect_symbol=0x20)
    wait(lambda: files().get('preview', {}).get('kind') == 'pdf' and files()['preview']['status'] == 'ready',
         'original Files PDF preview')

    opened = key('ctrl+f', expect_symbol=0x66)
    assert opened[:2] == [(0xffe3, True), (0x66, True)], opened
    wait(lambda: files()['ui']['previewFindOpen'], f'{engine} Control+F opens the remote Find field')
    page.keyboard.type('Search marker')
    key('Return', expect_symbol=0xff0d)
    wait(lambda: state_match(1, 2), 'first real PDF hit')
    next_hit = key('F3', expect_symbol=0xffc0)
    assert next_hit == [(0xffc0, True), (0xffc0, False)], next_hit
    wait(lambda: state_match(2, 3), f'{engine} F3 advances to the third page')
    previous = key('shift+F3', expect_symbol=0xffc0)
    assert previous[:2] == [(0xffe1, True), (0xffc0, True)], previous
    assert sorted(previous[2:]) == [(0xffc0, False), (0xffe1, False)], previous
    wait(lambda: state_match(1, 2), f'{engine} Shift+F3 returns to the previous page and hit')
    assert page.evaluate("document.hasFocus() && document.activeElement.tagName === 'CANVAS'")
    assert session_window(desk, 'org.luma.Files')['id'] == original['id']
    wait(lambda: control.request('metrics')['keyboard_pressed_count'] == 0, 'no held keys after the browser chord')
    record(f'{engine} physical lookup keys reach the original Files PDF preview through the authenticated canvas',
           engine=engine, version=browser.browser.version, window=original['id'],
           frames=dict(open=opened, next=next_hit, previous=previous))

    page.locator('#fit').focus()
    wait(lambda: page.evaluate("document.activeElement.id === 'fit'"), 'browser focus outside the canvas')
    offset = len(frames)
    key('ctrl+f')
    page.wait_for_timeout(300)
    assert (0x66, True) not in frames[offset:]
    assert state_match(1, 2)
    key('Escape')
    focus_files_area('previewViewport')
    wait(lambda: page.evaluate("document.hasFocus() && document.activeElement.tagName === 'CANVAS'"),
         'canvas regains focus after a local shortcut')
    key('Escape', expect_symbol=0xff1b)
    wait(lambda: not files()['ui']['previewFindOpen'], 'Escape closes the remote Find field')
    if wheel_zoom:
        before = files()
        box = before['ui']['previewViewport']
        desk.click_window('org.luma.Files', box['x'] + box['width'] * .67, box['y'] + box['height'] * .63)
        viewport = page.evaluate('() => [innerWidth, innerHeight, devicePixelRatio]')
        offset = len(frames)
        page.keyboard.down('Control')
        try:
            page.mouse.wheel(0, -120)
        finally:
            page.keyboard.up('Control')

        def painted_zoom():
            page.wait_for_timeout(20)
            current = files()
            if (current['ui']['previewZoom'] == before['ui']['previewZoom'] * 1.5
                    and current['ui']['previewImageStatus'] == 1 and current['preview']['status'] == 'ready'
                    and current['preview']['page'] == before['preview']['page']):
                return current

        try:
            after = wait(painted_zoom, f'{engine} wheel renders the same PDF page at the new remote zoom')
        except AssertionError as error:
            raise AssertionError(dict(engine=engine, wheel_buttons=wheel_buttons, keys=frames[offset:],
                                      zoom=files()['ui']['previewZoom'])) from error
        assert wheel_buttons and page.evaluate('() => [innerWidth, innerHeight, devicePixelRatio]') == viewport
        assert (0xffe3, True) in frames[offset:] and (0xffe3, False) in frames[offset:]
        record(f'{engine} canvas Control+wheel zooms the remote PDF without changing the browser viewport',
               engine=engine, zoom=after['ui']['previewZoom'], page=after['preview']['page'], wheel_buttons=wheel_buttons)
    if pointer_pan:
        zoom = files()['ui']['previewZoom']
        while zoom < 5.0625:
            zoom *= 1.5
            key('ctrl+equal', expect_symbol=0x3d)
            wait(lambda: (view := files())['ui']['previewZoom'] == zoom and view['ui']['previewImageStatus'] == 1
                 and view['preview']['status'] == 'ready', f'{engine} zooms the PDF before dragging')

        before = files()
        view = before['ui']['previewViewport']
        window = desk.window('org.luma.Files')
        offset = window['geometry_offset']
        canvas = page.locator('canvas')
        frame = canvas.bounding_box()
        pixel_width, pixel_height = canvas.evaluate('c => [c.width, c.height]')
        scale = control.state()['state']['outputs'][0]['scale']
        x_ratio, y_ratio = scale * frame['width'] / pixel_width, scale * frame['height'] / pixel_height
        x = frame['x'] + (window['x'] - offset['x'] + view['x'] + view['width'] / 2) * x_ratio
        y = frame['y'] + (window['y'] - offset['y'] + view['y'] + view['height'] / 2) * y_ratio
        page.mouse.move(x, y)
        page.mouse.down()
        start = before['ui']['previewImageScroll']
        try:
            page.mouse.move(x - 16 * x_ratio, y - 16 * y_ratio)
            wait(lambda: (scroll := files()['ui']['previewImageScroll'])['pointerPanning']
                 and abs(scroll['x'] - start['x'] - 16) <= 2 and abs(scroll['y'] - start['y'] - 16) <= 2,
                 f'{engine} pans the remote PDF on the first drag motion')
            page.mouse.move(x - 64 * x_ratio, y - 52 * y_ratio)
            end = wait(lambda: scroll if abs((scroll := files()['ui']['previewImageScroll'])['x'] - start['x'] - 64) <= 2
                       and abs(scroll['y'] - start['y'] - 52) <= 2 else None,
                       f'{engine} drags the remote PDF on both axes')
        finally:
            page.mouse.up()
        wait(lambda: not files()['ui']['previewImageScroll']['pointerPanning'], f'{engine} releases the remote grab')
        page.wait_for_timeout(200)
        after = files()
        assert after['preview']['page'] == before['preview']['page'] and after['ui']['previewZoom'] == zoom
        assert after['ui']['previewImageScroll'] == end | {'pointerPanning': False}
        record(f'{engine} canvas drag pans the zoomed remote PDF and stays at the release position',
               engine=engine, page=after['preview']['page'], delta=[end['x'] - start['x'], end['y'] - start['y']])
    key('Escape', expect_symbol=0xff1b)
    wait(lambda: files()['ui']['listingFocused'] and not files()['ui']['previewVisible'],
         'Escape returns focus to the original Files list')
    record(f'{engine} local toolbar focus keeps the find shortcut out of RFB and the remote canvas resumes input')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--firefox-executable', type=Path)
    parser.add_argument('--wheel-zoom', action='store_true', help='also check PDF Control+wheel from the browser canvas')
    parser.add_argument('--pointer-pan', action='store_true', help='also check dragging a zoomed PDF from the browser canvas')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'browser-pdf-keys-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    base.mkdir(mode=0o700, parents=True)
    run = base/'session'
    home = base/'home'
    home.mkdir(mode=0o700)
    results = dict(passed=False, checks=[])

    def record(check, **proof):
        results['checks'].append(dict(check=check, **proof))
        print(check, flush=True)

    try:
        options = dict(extra_args=('--profile', 'release'))
        product = ROOT
        if args.installed_bundle:
            store, name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle = releases.validate(name)
            options = dict(session_root=product, launcher=[sys.executable, str(ROOT/'scripts/releasectl.py'),
                           '--store', str(releases.store), 'launch', '--bundle', name, '--'])
            results['commit'] = bundle['commit']
        results['sources'] = {name: digest(product/name) for name in (
            'remote/viewer.js', 'files/Files.qml', 'files/preview.py', 'scripts/browser_fixture.py',
            'scripts/preview_fixtures.py', 'scripts/verify-browser-pdf-shortcuts.py')}
        with tempfile.TemporaryDirectory(dir=base, prefix='fixture-') as temporary:
            scratch = Path(temporary)
            folder = scratch/'pdf'
            folder.mkdir()
            generated = scratch/'generated'
            create(generated, third_page=True, search_text=True)
            pdf = folder/'03-pages.pdf'
            (generated/pdf.name).rename(pdf)
            original = digest(pdf)
            with LAUNCH(run, home, None, remote=True, **options) as (process, session), \
                    ControlClient(session['runtime']) as control, sync_playwright() as playwright:
                results['exporter'] = session['remote_exporter']['binary_sha256']
                results['core'] = session['compositor_build']['sha256']
                for engine in ('chromium', 'firefox'):
                    directory = scratch/engine
                    directory.mkdir(mode=0o700)
                    browser = BrowserFixture(directory, playwright, firefox=engine == 'firefox',
                                             firefox_executable=args.firefox_executable)
                    try:
                        exercise(engine, browser, session, control, run, folder, record,
                                 wheel_zoom=args.wheel_zoom, pointer_pan=args.pointer_pan)
                    finally:
                        browser.close()
                    wait(lambda: control.request('remote_input_status')['remote_input']['phase'] == 'fenced',
                         f'{engine} actual lease retires')
                assert digest(pdf) == original
                assert len({check['window'] for check in results['checks'] if 'window' in check}) == 1
                assert digest(Path('/proc')/str(session['compositor_pid'])/'exe') == results['core']
            assert process.returncode == 0
        if args.installed_bundle:
            assert releases.validate(name) == (product, bundle)
            results['sealed_after_run'] = True
        results['passed'] = True
    except Exception:
        results['error'] = traceback.format_exc()
        print(results['error'], file=sys.stderr)
    finally:
        (base/'result.json').write_text(json.dumps(results, indent=2, ensure_ascii=False)+'\n')
        print(base, flush=True)
    return 0 if results['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
