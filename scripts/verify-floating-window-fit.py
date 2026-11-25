#!/usr/bin/env python3
"""Exercise startup fitting with real native Wayland terminal and browser windows."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import shutil
import tempfile
import traceback

from application_model import install_fixture_entry
from control_client import ControlClient
from desktop_catalog import read_entry
from terminal_session import APP_ID as TERMINAL
from validation import wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
CHROME, CHROME_DESKTOP = 'google-chrome', 'org.luma.ChromeFitProbe.desktop'


def exercise(desk, remote, home, browser, result):
    reply = (remote.configure_output(640, 480, 1.5) if remote else
             desk.control.request('configure_output', width=640, height=480, scale=1.5))
    assert reply['status'] == 'accepted', reply
    output = wait(lambda: output if (output := desk.state()['outputs'][0])['presented_configuration_id']
                  == reply['configuration_id'] else None, 'narrow output is presented')
    area = result['work_area'] = output['work_area']
    data = desk.run/'data'
    terminal_desktop = TERMINAL+'.desktop'
    terminal = read_entry(terminal_desktop, data/'applications'/terminal_desktop, {}).argv({})
    install_fixture_entry(data, terminal_desktop, 'Luma Terminal',
                          [terminal[0], 'WAYLAND_DEBUG=client', *terminal[1:]], visible=True, app_ids=[TERMINAL])
    install_fixture_entry(data, CHROME_DESKTOP, 'Google Chrome', [
        '/usr/bin/env', 'WAYLAND_DEBUG=client', browser, '--ozone-platform=wayland', '--disable-gpu',
        '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
        '--disable-component-update', f'--user-data-dir={home/"chrome"}', '--window-size=1100,760', 'about:blank',
    ], visible=True, app_ids=[CHROME])

    def matches(window, rect, *, fullscreen=False):
        if (window['maximized'] or window['fullscreen'] != fullscreen
                or any(window[name] != value for name, value in rect.items())):
            return False
        buffer = window['buffer']
        scale = max(buffer['scale'], output['scale'])
        # Window geometry may change before the old buffer is replaced. Allow
        # client-side decoration and shadow extents when checking buffer size.
        return all(abs(buffer[axis] / scale - rect[axis]) <= 64 for axis in ('width', 'height'))

    def observe(app, original, rect, *, fullscreen=False):
        window = desk.window(app)
        if not window or (window['id'], window['pid']) != (original['id'], original['pid']):
            return None
        if not matches(window, rect, fullscreen=fullscreen):
            return None
        if window['id'] not in desk.control.request('metrics')['presented_windows']:
            return None
        return {name: window[name] for name in ('id', 'pid', 'x', 'y', 'width', 'height', 'buffer')}

    def open_fitted(title, app, desktop):
        window = desk.open_app(title, app, desktop_id=desktop)
        result['first_mapped'][app] = {name: window[name] for name in ('id', 'width', 'height', 'buffer')}
        assert matches(window, area), result['first_mapped'][app]
        result['windows'][app] = wait(lambda: observe(app, window, area), 'original floating '+title+' fits')
        launches = desk.run/'application-service-state.json'
        launch = wait(lambda: next((row for row in SESSION['read'](launches).get('launches', [])
                                    if row['pid'] == window['pid'] and row['desktop_id'] == desktop), None),
                      'application service owns the original launch')
        log = desk.run/'applications'/launch['instance']/'output.log'
        wire = log.read_text()
        assert f".configure_bounds({area['width']}, {area['height']})" in wire
        assert f".configure({area['width']}, {area['height']}," in wire
        result['checks'].append(app+'_original_floating_window_fits')
        return window

    open_fitted('Luma Terminal', TERMINAL, terminal_desktop)
    wait((home/'terminal-ready').exists, 'the interactive PTY is ready')
    desk.send('type', '--clearmodifiers', '--', 'stty size > grid.txt')
    desk.send('key', 'Return')
    grid = home/'grid.txt'
    result['pty_grid'] = wait(lambda: grid.read_text().strip() if grid.exists() else None, 'the live PTY reports its size')
    rows, columns = map(int, result['pty_grid'].split())
    assert 0 < rows < 26 and 0 < columns < 88
    result['checks'].append('keyboard_and_pty_grid_follow_the_smaller_terminal')

    chrome = open_fitted('Google Chrome', CHROME, CHROME_DESKTOP)
    desk.send('key', 'F11')
    full = {name: output[name] for name in ('x', 'y', 'width', 'height')}
    result['chrome_fullscreen'] = wait(lambda: observe(CHROME, chrome, full, fullscreen=True), 'Chrome enters full output')
    desk.send('key', 'F11')
    result['chrome_restored'] = wait(lambda: observe(CHROME, chrome, area), 'Chrome returns to the same floating geometry')
    result['checks'].append('chrome_f11_restores_the_fitted_floating_window')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'
    report = Path(tempfile.mkdtemp(prefix='floating-window-fit-', dir=base))
    print(report, flush=True)
    paths = ('crates/luma-compositor/src/handlers/compositor.rs', 'crates/luma-compositor/src/focus.rs',
             'crates/luma-compositor/src/window_layout.rs', 'scripts/verify-floating-window-fit.py')
    result = dict(passed=False, remote=args.remote_input, checks=[], windows={}, first_mapped={},
                  sources={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in paths})
    try:
        browser = shutil.which('google-chrome-stable')
        assert browser, 'Install Google Chrome for the private Wayland test'
        flags = ('--profile', 'release')
        if not args.remote_input:
            flags += ('--max-output-size', '3200x2400')
        with tempfile.TemporaryDirectory(prefix='luma-floating-window-fit-') as directory:
            home = Path(directory)
            (home/'.bashrc').write_text("PS1='luma$ '\n: > \"$HOME/terminal-ready\"\n")
            run = report/'session'
            with SESSION['launch'](run, home, None, demo=False, remote=args.remote_input,
                                   extra_args=flags, extra_env={'SHELL': '/bin/bash'}) as (process, session):
                result['core'] = session['compositor_build']
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        exercise(SESSION['Desktop'](run, session, control, remote), remote, home, browser, result)
                    finally:
                        if remote:
                            remote.close(control)
            assert process.returncode == 0
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
