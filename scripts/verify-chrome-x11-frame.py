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

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window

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
        def click_button(window, offset):
            desk.send('mousemove', window['x'] + window['width'] - offset, window['y'] + 15, 'click', 1)

        click_button(w, 45)
        filled = wait(lambda: x if (x := current()) and x['maximized'] else None, 'X11 maximize')
        click_button(filled, 45)
        wait(lambda: (x := current()) and not x['maximized'] and
             all(x[k] == w[k] for k in ('x', 'y', 'width', 'height')), 'restore original geometry')
        click_button(w, 75)
        wait(lambda: any(x['id'] == w['id'] and x['minimized'] for x in desk.state()['windows']), 'minimize')
        activate_window(desk.control, desk.run, w['id'], desk.send, overflow='keyboard')
        wait(lambda: (x := current()) and x['active'] and x['id'] == w['id'], 'Dock restores X11 window')
        click_button(w, 15)
        wait(lambda: not any(x['id'] == w['id'] and x['mapped'] for x in desk.state()['windows']), 'close')
        print(result['version'], result['properties'])
        result['checks'] = ['second tab', 'first tab', 'maximize and restore', 'minimize and Dock', 'close']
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
    args = parser.parse_args()
    base = ROOT / '.local/verification'
    base.mkdir(exist_ok=True, parents=True)
    directory = Path(tempfile.mkdtemp(prefix='chrome-x11-frame-', dir=base))
    print(directory, flush=True)
    run = directory / 'live'
    result = {'completed': False}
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
