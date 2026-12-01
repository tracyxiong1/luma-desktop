#!/usr/bin/env python3
"""Exercise desktop icon menus with real X11 keys in headed RFB browsers."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import wait


ROOT = Path(__file__).resolve().parents[1]
SUPPORT = runpy.run_path(str(ROOT/'scripts/verify-remote-clipboard.py'))
LAUNCH, READ, VIEWER = (SUPPORT[name] for name in ('LAUNCH', 'READ', 'Viewer'))
SHIFT, F10, ESCAPE, MENU = 0xffe1, 0xffc7, 0xff1b, 0xff67
GESTURE_CANCEL = [(0xffd5, True), (0xffd5, False)]


def check_resumed_notes(desk, original):
    wait(lambda: (note := desk.window('org.luma.Probe'))['id'] == original and note['active']
         and READ(desk.run/'qt-ime.json').get('focused'), 'the new browser lease restores the original Notes focus')


def exercise(engine, browser, session, control, run, target, record, original=None):
    page = browser.page
    desk = VIEWER(page, run, session, control)
    frames = []

    def observe(socket):
        if urlsplit(socket.url).path != '/websocket':
            return

        def receive(payload):
            if isinstance(payload, bytes) and len(payload) == 8 and payload[0] == 4:
                frames.append((int.from_bytes(payload[4:], 'big'), bool(payload[1])))

        socket.on('framesent', receive)

    def drive(*args):
        subprocess.run(['xdotool', *args], env=browser.env, check=True,
                       capture_output=True, timeout=5)

    def await_frames(start, count):
        def received():
            page.wait_for_timeout(20)
            return frames[start:] if len(frames) >= start + count else None

        return wait(received, f'{engine} sends the physical key edges over RFB', 5)

    def key(chord, *symbols):
        start = len(frames)
        drive('key', '--clearmodifiers', chord)
        sent = await_frames(start, 2 * len(symbols))
        assert sent[:len(symbols)] == [(symbol, True) for symbol in symbols], (chord, sent)
        assert sorted(sent[len(symbols):]) == sorted((symbol, False) for symbol in symbols), (chord, sent)
        return sent

    def pane():
        return control.state()['state']['dock_keyboard']

    def scene():
        return control.request('metrics')

    def icon_focused(name):
        grid = READ(run/'shell-state.json').get('desktop_items_ui', {})
        return grid.get('native_focused') and any(row['name'] == name and row['focused'] for row in grid['rows'])

    def popup():
        geometry = scene()['shell_popup_geometry']
        return geometry if geometry and geometry['width'] > 1 and geometry['height'] > 1 else None

    def focus_notes_from_browser():
        desk.click_window('org.luma.Probe', 100, 205)
        wait(lambda: page.evaluate("document.hasFocus() && document.activeElement.tagName === 'CANVAS'"),
             f'{engine} has real canvas focus')
        wait(lambda: READ(run/'qt-ime.json').get('focused'), 'the original Notes editor receives input')

    def enter_icons():
        key('Super_L+F3', 0xffeb, 0xffc0)
        wait(lambda: pane()['panel'] == 'desktop_items' and pane()['return_window'] == note['id'],
             'the original Notes window enters desktop navigation')
        key('End', 0xff57)
        wait(lambda: icon_focused(target.name), 'the exact file icon has native focus')

    def leave_icons():
        key('Escape', ESCAPE)
        wait(lambda: not pane()['active'] and desk.window('org.luma.Probe')['active'],
             'the original Notes window receives focus again')

    page.on('websocket', observe)
    page.goto((run/'remote-url').read_text().strip())
    desk.ready()
    note = desk.window('org.luma.Probe')
    version = browser.browser.version
    assert note['pid'] == session['demo_pid']
    if original is not None:
        check_resumed_notes(desk, original)
        record(engine, version, 'a fresh browser lease restores focus to the original Notes before any click',
               window=original)
    browser.focus()
    page.bring_to_front()
    focus_notes_from_browser()
    enter_icons()

    key('Home', 0xff50)
    wait(lambda: icon_focused('01 Other file.txt'), 'the first icon is ready for paging')
    down = key('Page_Down', 0xff56)
    wait(lambda: icon_focused('01 Row 20.txt'), 'the browser Page Down reaches the next set of desktop rows')
    up = key('Page_Up', 0xff55)
    wait(lambda: icon_focused('01 Other file.txt'), 'the browser Page Up returns to the first icon')
    key('End', 0xff57)
    wait(lambda: icon_focused(target.name), 'the original file is ready for the menu checks')
    record(engine, version, 'Page Down and Page Up move desktop focus through the authenticated viewport',
           page_down=down, page_up=up)

    accepted = scene()['shell_input']['popup_authority']['accepted']
    keyboard = pane()['generation']
    shortcut = key('shift+F10', SHIFT, F10)
    geometry = wait(popup, 'Shift+F10 maps the native desktop menu')
    assert scene()['shell_input']['popup_authority']['accepted'] == accepted + 1
    clipboard = scene()['clipboard_generation']
    key('Down', 0xff54)
    key('Return', 0xff0d)
    wait(lambda: scene()['clipboard_generation'] != clipboard and not popup() and icon_focused(target.name),
         'the native action copies the path and gives focus back to the same icon')
    assert pane()['generation'] == keyboard
    leave_icons()
    key('ctrl+a', 0xffe3, 0x61)
    key('BackSpace', 0xff08)
    wait(lambda: READ(run/'qt-ime.json').get('text') == '', 'clear Notes before testing the actual paste')
    key('ctrl+v', 0xffe3, 0x76)
    wait(lambda: READ(run/'qt-ime.json').get('text') == str(target), 'Notes receives the exact path')
    record(engine, version, 'Shift+F10 opens the native menu and Copy Path pastes the exact path into the original Notes',
           frames=shortcut, menu=geometry, window=note['id'], path=str(target))

    enter_icons()
    key('F10', F10)
    key('ctrl+shift+F10', 0xffe3, SHIFT, F10)
    key('Home', 0xff50)
    wait(lambda: icon_focused('01 Other file.txt'), 'Home reaches the icons after the other F10 chords')
    assert not scene()['shell_popup_geometry']
    menu_key = key('Menu', MENU)
    wait(popup, 'the physical Menu key opens the same native menu')
    key('Escape', ESCAPE)
    wait(lambda: not popup() and icon_focused('01 Other file.txt'), 'Escape returns to the same icon')
    leave_icons()

    page.locator('#fit').focus()
    wait(lambda: page.evaluate("document.activeElement.id === 'fit'"), 'the local browser toolbar has focus')
    before = len(frames)
    drive('key', '--clearmodifiers', 'shift+F10')
    page.wait_for_timeout(250)
    local_frames = frames[before:]
    geometry = scene()['shell_popup_geometry']
    # A late canvas blur may cancel a gesture, without forwarding toolbar input.
    assert local_frames == GESTURE_CANCEL * (len(local_frames) // 2) and not geometry, dict(
        frames=local_frames, menu=geometry, focus=page.evaluate('document.activeElement.id'))
    drive('key', 'Escape')
    focus_notes_from_browser()
    enter_icons()
    record(engine, version, 'Menu opens the desktop menu and toolbar focus keeps Shift+F10 local',
           frames=menu_key, toolbar_cancel_pairs=len(local_frames) // 2)

    before = len(frames)
    drive('keydown', 'Shift_L', 'keydown', 'F10')
    held = await_frames(before, 2)
    assert held[:2] == [(SHIFT, True), (F10, True)]
    wait(lambda: popup() and scene()['system_keys']['physical_keys'] == 2,
         'the native menu and both held keys are live at disconnect')
    return note['id'], version, desk.owner()['terminal_count'], held[:2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--firefox-executable', type=Path)
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'browser-desktop-menu-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run, home, profile = (base/name for name in ('session', 'home', 'profile'))
    base.mkdir(mode=0o700, parents=True)
    result = dict(passed=False, checks=[])

    def record(engine, version, check, **details):
        result['checks'].append(dict(engine=engine, version=version, check=check, **details))
        print(f'{engine} {version} {check}', flush=True)

    try:
        desktop = home/'Desktop'
        desktop.mkdir(mode=0o700, parents=True)
        (desktop/'01 Other file.txt').touch()
        for index in range(24):
            (desktop/f'01 Row {index:02d}.txt').touch()
        target = desktop/'02 Browser 中文.txt'
        target.touch()
        lease = SessionProfile(profile)
        try:
            (Path(lease.environment()['XDG_CONFIG_HOME'])/'show-desktop-items').write_text('1\n')
        finally:
            lease.close()
        paths = ('remote/viewer.js', 'shell/DesktopItemsWindow.qml', 'shell/desktop_items.py',
                 'scripts/browser_fixture.py', 'scripts/verify-browser-desktop-menu.py')
        result['sources'] = {name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in paths}
        # The expected Page Down target belongs to the 1280×800 icon grid.
        with LAUNCH(run, home, profile, remote=True,
                    extra_args=('--profile', 'release', '--remote-fixed-size')) as (process, session), \
                ControlClient(session['runtime']) as control, sync_playwright() as playwright, \
                tempfile.TemporaryDirectory(dir=base, prefix='browsers-') as temporary:
            result['core'] = session['compositor_build']['sha256']
            result['exporter'] = session['remote_exporter']['binary_sha256']
            note = None
            for engine in ('chromium', 'firefox'):
                folder = Path(temporary)/engine
                folder.mkdir(mode=0o700)
                browser = BrowserFixture(folder, playwright, firefox=engine == 'firefox',
                                         firefox_executable=args.firefox_executable)
                try:
                    note, version, terminal_count, held = exercise(engine, browser, session, control, run,
                                                                  target, record, original=note)
                finally:
                    browser.close()

                def revoked():
                    status = control.request('remote_input_status')['remote_input']
                    metrics = control.request('metrics')
                    state = control.state()['state']
                    return (status['phase'] == 'fenced' and status['terminal_count'] > terminal_count
                            and metrics['system_keys']['physical_keys'] == metrics['keyboard_pressed_count'] == 0
                            and not metrics['shell_popup_geometry'] and not state['dock_keyboard']['active']
                            and not READ(run/'qt-ime.json').get('focused'))

                wait(revoked, 'closing the actual browser retires the held keys, menu and borrowed focus')
                record(engine, version, 'closing the browser with Shift and F10 held clears the menu and borrowed focus',
                       window=note, held=held)

            folder = Path(temporary)/'chromium-resume'
            folder.mkdir(mode=0o700)
            browser = BrowserFixture(folder, playwright)
            try:
                desk = VIEWER(browser.page, run, session, control)
                browser.page.goto((run/'remote-url').read_text().strip())
                desk.ready()
                check_resumed_notes(desk, note)
                record('chromium', browser.browser.version,
                       'a fresh browser lease restores focus to the original Notes before any click', window=note)
            finally:
                browser.close()
        assert process.returncode == 0
        assert len(result['checks']) == 10 and len({item['window'] for item in result['checks'] if 'window' in item}) == 1
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')
        print(base, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
