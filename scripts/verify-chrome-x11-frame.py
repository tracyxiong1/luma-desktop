#!/usr/bin/env python3
"""Check the stock browser's native frame request on a private XWayland display."""
import argparse
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time

from PIL import ImageChops

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window, activate_window_menu

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))


def exercise(desk, home, browser, directory, result):
    live = desk.session
    env = {key: os.environ[key] for key in ('PATH', 'USER', 'LOGNAME') if key in os.environ}
    env.update(HOME=str(home), LANG='C.UTF-8', XDG_RUNTIME_DIR=live['xdg_runtime_dir'],
               DISPLAY=live['xwayland_display'], XAUTHORITY=live['xwayland_authority'],
               DBUS_SESSION_BUS_ADDRESS=live['dbus_address'], XDG_SESSION_TYPE='wayland',
               XDG_CURRENT_DESKTOP='Luma')
    result['version'] = subprocess.check_output([browser, '--version'], env=env, text=True, timeout=5).strip()
    app = subprocess.Popen([browser, '--ozone-platform=x11', '--no-first-run', '--no-default-browser-check',
                            '--disable-background-networking', '--disable-component-update', '--disable-gpu',
                            '--window-size=880,560', f'--user-data-dir={home / "profile"}', 'about:blank'],
                           env=env, cwd=home, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           start_new_session=True)

    def current():
        return next((w for w in desk.state()['windows'] if w.get('x11_id') and w['pid'] == app.pid and w['mapped']
                     and w['visible'] and w['buffer'] and not w['layout_pending']), None)

    try:
        w = wait(lambda: x if (x := current()) and 'about:blank' in x['title'] else None, 'blank X11 tab', 12)
        assert w['backend'] == 'x11'
        result['window'] = w
        if not result['legacy_caption'] and browser.name in ('google-chrome-stable', 'chromium'):
            def browser_row():
                rows = SESSION['read'](desk.run / 'shell-state.json').get('dock_applications', [])
                return next((r for r in rows if w['id'] in r['window_ids']
                             and r.get('external_browser') and r.get('has_icon')), None)

            row = wait(browser_row, 'verified X11 browser has a package icon')
            desktop_id = 'chromium.desktop' if browser.name == 'chromium' else 'google-chrome.desktop'
            assert row['pin_candidate_id'] == desktop_id and row['icon_url']
            assert not any(row[k] for k in ('desktop_id', 'pin_id', 'entry_fingerprint',
                                            'desktop_actions', 'file_drop_capability', 'pinned'))
            result['dock'] = {k: row[k] for k in ('name', 'icon_url', 'pin_candidate_id', 'window_ids')}
        result['properties'] = subprocess.check_output(
            ['xprop', '-id', str(w['x11_id']), '_MOTIF_WM_HINTS', '_NET_FRAME_EXTENTS', 'WM_CLASS'],
            text=True, timeout=5, env=env).splitlines()
        assert '_NET_FRAME_EXTENTS(CARDINAL) = 0, 0, 30, 0' in result['properties']
        if not w['active']:
            desk.send('mousemove', w['x'] + 200, w['y'] + 300, 'click', 1)
            wait(lambda: (x := current()) and x['active'], 'activate Chrome by clicking its content')
        desk.send('key', 'ctrl+t')
        wait(lambda: (x := current()) and x['id'] == w['id'] and x['title'] != w['title'], 'second tab')
        time.sleep(.4)
        capture(live['display'], live['xauthority'], directory / 'two-tabs.png', live['host_window'])
        desk.send('key', 'ctrl+w')
        wait(lambda: (x := current()) and x['id'] == w['id'] and x['title'] == w['title'], 'original tab')

        legacy = result['legacy_caption']
        result['checks'] = ['second tab', 'first tab']

        def click_button(window, action):
            offset = {'red': 22, 'yellow': 42, 'green': 62}[action]
            if legacy:
                offset = window['width'] - {'red': 15, 'yellow': 75, 'green': 45}[action]
            desk.send('mousemove', window['x'] + offset, window['y'] + 15, 'click', 1)

        def zoom(window):
            if not legacy:
                desk.send('keydown', 'alt')
            try:
                click_button(window, 'green')
            finally:
                if not legacy:
                    desk.send('keyup', 'alt')

        def restored():
            x = current()
            return x and (legacy or x['active']) and x['id'] == w['id'] and not x['maximized'] and not x['fullscreen'] and all(
                x[k] == w[k] for k in ('x', 'y', 'width', 'height'))

        if not legacy:
            x, y = w['x'], w['y']
            desk.send('mousemove', x + 100, y + 100)
            def frame():
                return capture(live['display'], live['xauthority'], None, live['host_window']).convert('RGB')

            def painted():
                image = frame()
                rgb = [image.getpixel((x + i, y + 15)) for i in (22, 42, 62)]
                return image if rgb == [(255, 95, 87), (254, 188, 46), (40, 200, 64)] else None

            initial = wait(painted, 'three system buttons painted at the X11 inset')
            desk.send('mousemove', x + 22, y + 15)

            def hovered():
                image = frame()
                diff = ImageChops.difference(initial, image).convert('L')
                for i in (22, 42, 62):
                    crop = diff.crop((x+i-5, y+10, x+i+5, y+20))
                    if sum(n for n, delta in crop.getcolors(100) if delta > 25) < 7:
                        return None
                return image

            wait(hovered, 'all buttons show hover glyphs').save(directory / 'hover.png')
            desk.send('mousedown', 1)
            try:
                desk.send('mousemove', x + 100, y + 100)
            finally:
                desk.send('mouseup', 1)
            time.sleep(.15)
            assert restored()
            result['checks'] += ['traffic lights', 'group hover', 'close cancels outside']
            click_button(w, 'green')
            wait(lambda: (x := current()) and x['fullscreen'] and x['active'], 'plain green enters fullscreen')
            activate_window_menu(desk.control, desk.run, w['id'], desk.send, operation='unfullscreen')
            wait(restored, 'leave fullscreen with original geometry')
            result['checks'].append('fullscreen and restore')

        zoom(w)
        filled = wait(lambda: x if (x := current()) and x['maximized'] and (legacy or x['active']) else None, 'X11 maximize')
        zoom(filled)
        wait(restored, 'restore original geometry')
        result['checks'].append('maximize and restore')
        click_button(w, 'yellow')
        wait(lambda: any(x['id'] == w['id'] and x['minimized'] for x in desk.state()['windows']), 'minimize')
        activate_window(desk.control, desk.run, w['id'], desk.send, overflow='keyboard')
        wait(lambda: (x := current()) and x['active'] and x['id'] == w['id'], 'Dock restores X11 window')
        click_button(w, 'red')
        wait(lambda: not any(x['id'] == w['id'] and x['mapped'] for x in desk.state()['windows']), 'close')
        print(result['version'], result['properties'])
        result['checks'] += ['minimize and Dock', 'close']
    finally:
        if app.poll() is None:
            app.terminate()
        try:
            app.wait(timeout=6)
        except subprocess.TimeoutExpired:
            app.kill()
            app.wait(timeout=5)
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--browser', type=Path, default=Path('/usr/bin/google-chrome-stable'))
    parser.add_argument('--legacy-caption', action='store_true', help='check historical right-side X11 glyphs')
    args = parser.parse_args()
    base = ROOT / '.local/verification'
    base.mkdir(exist_ok=True, parents=True)
    directory = Path(tempfile.mkdtemp(prefix='chrome-x11-frame-', dir=base))
    print(directory, flush=True)
    run = directory / 'live'
    result = {'completed': False, 'legacy_caption': args.legacy_caption}
    try:
        with tempfile.TemporaryDirectory(prefix='luma-chrome-x11-') as tmp:
            home = Path(tmp)
            with SESSION['launch'](run, home, None, demo=False, extra_args=['--profile', 'debug', '--with-xwayland'],
                                   extra_env={'LUMA_EXPERIMENTAL_WAYLAND_SSD': '0'}) as (_, live), \
                    ControlClient(live['runtime']) as control:
                result['core_sha256'] = live['compositor_build']['sha256']
                exercise(SESSION['Desktop'](run, live, control), home, args.browser.absolute(), directory, result)
        result['completed'] = True
    finally:
        (directory / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
