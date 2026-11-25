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
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
CHROME, CHROME_DESKTOP = 'google-chrome', 'org.luma.ChromeFitProbe.desktop'


def exercise(desk, remote, home, browser, live_output, result):
    def configure(width, height):
        reply = (remote.configure_output(width, height, 1.5) if remote else
                 desk.control.request('configure_output', width=width, height=height, scale=1.5))
        assert reply['status'] == 'accepted', reply
        return wait(lambda: output if (output := desk.state()['outputs'][0])['presented_configuration_id']
                    == reply['configuration_id'] else None, 'the requested output is presented')

    output = configure(1280, 900) if live_output else configure(640, 480)
    area = result['work_area'] = output['work_area']
    data = desk.run/'data'
    terminal_desktop = TERMINAL+'.desktop'
    if not live_output:
        # Only the startup check needs the client's Wayland trace. The live
        # resize check launches the session's ordinary Terminal entry.
        def terminal_fingerprint():
            shell = SESSION['read'](desk.run/'shell-state.json')
            return next((row['entry_fingerprint'] for row in shell.get('application_catalog', [])
                         if row['desktop_id'] == terminal_desktop and not row['launch_blocked']), None)

        original = wait(terminal_fingerprint, 'the actual Launcher sees the ordinary Terminal entry')
        argv = read_entry(terminal_desktop, data/'applications'/terminal_desktop, {}).argv({})
        install_fixture_entry(data, terminal_desktop, 'Luma Terminal',
                              [argv[0], 'WAYLAND_DEBUG=client', *argv[1:]], visible=True, app_ids=[TERMINAL])
        traced = wait(lambda: fingerprint if (fingerprint := terminal_fingerprint()) and fingerprint != original else None,
                      'the actual Launcher sees the trace-enabled entry before selection')
        result['terminal_entry_fingerprints'] = dict(original=original, traced=traced)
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

    if live_output:
        terminal = desk.open_app('Luma Terminal', TERMINAL, desktop_id=terminal_desktop)
        chrome = desk.open_app('Google Chrome', CHROME, desktop_id=CHROME_DESKTOP)
        wait(lambda: desk.window(CHROME)['active'], 'Chrome owns focus before resizing')
        original = {TERMINAL: terminal, CHROME: chrome}
        fields = ('id', 'pid', 'x', 'y', 'width', 'height', 'buffer', 'active')
        result['before_change'] = {app: {name: desk.window(app)[name] for name in fields} for app in original}

        def fitted_windows(work_area, snapshots):
            for app, window in original.items():
                width, height = (min(window[axis], work_area[axis]) for axis in ('width', 'height'))

                def settled():
                    current = desk.window(app)
                    if not current:
                        return None
                    snapshots[app] = {name: current[name] for name in fields}
                    x, y = current['x'], current['y']
                    if not (work_area['x'] <= x <= work_area['x'] + work_area['width'] - width
                            and work_area['y'] <= y <= work_area['y'] + work_area['height'] - height):
                        return None
                    return observe(app, window, dict(x=x, y=y, width=width, height=height))

                wait(settled, 'existing '+app+' fits the new work area', 5)

        output = configure(640, 480)
        area = result['work_area'] = output['work_area']
        assert all(window['width'] > area['width'] and window['height'] > area['height'] for window in original.values())
        fitted_windows(area, result['after_change'])
        result['checks'].append('both_original_floating_windows_fit_after_output_change')
        output = configure(900, 652)
        fitted_windows(output['work_area'], result.setdefault('intermediate', {}))
        result['checks'].append('each_axis_fits_the_intermediate_work_area')
        output = configure(1280, 900)
        fitted_windows(output['work_area'], result.setdefault('reexpanded', {}))
        result['checks'].append('original_window_sizes_return_when_space_is_available')
        assert desk.window(CHROME)['active'] and not desk.window(TERMINAL)['active']
        result['checks'].append('output_change_preserves_the_foreground_app')
        activate_window_menu(desk.control, desk.run, terminal['id'], desk.send, operation='minimize')
        wait(lambda: any(w['id'] == terminal['id'] and w['minimized'] for w in desk.state()['windows']),
             'the real Terminal is minimized before the output changes')
        output = configure(640, 480)
        terminal_again = desk.open_app('Luma Terminal', TERMINAL, desktop_id=terminal_desktop)
        assert terminal_again['id'] == terminal['id'] and terminal_again['pid'] == terminal['pid']
        wait(lambda: desk.window(TERMINAL)['active'], 'Terminal receives focus after reselection')
        fitted_windows(area, result['windows'])
        result['checks'].append('restoring_the_minimized_terminal_fits_the_current_output')
    else:
        open_fitted('Luma Terminal', TERMINAL, terminal_desktop)

    wait((home/'terminal-ready').exists, 'the interactive PTY is ready')
    desk.send('type', '--clearmodifiers', '--', 'stty size > grid.txt')
    desk.send('key', 'Return')
    grid = home/'grid.txt'
    result['pty_grid'] = wait(lambda: grid.read_text().strip() if grid.exists() else None, 'the live PTY reports its size')
    rows, columns = map(int, result['pty_grid'].split())
    assert 0 < rows < 26 and 0 < columns < 88
    result['checks'].append('keyboard_and_pty_grid_follow_the_smaller_terminal')

    if live_output:
        current = desk.open_app('Google Chrome', CHROME, desktop_id=CHROME_DESKTOP)
        assert current['id'] == chrome['id'] and current['pid'] == chrome['pid']
        wait(lambda: desk.window(CHROME)['active'], 'Chrome receives focus after reselection')
    else:
        chrome = open_fitted('Google Chrome', CHROME, CHROME_DESKTOP)
    if live_output:
        output = configure(1280, 900)
        fitted_windows(output['work_area'], result.setdefault('before_layout_switch', {}))
        activate_window_menu(desk.control, desk.run, terminal['id'], desk.send, operation='maximize')
        wait(lambda: desk.window(TERMINAL)['maximized'], 'Terminal is maximized on the wide output')
        activate_window_menu(desk.control, desk.run, chrome['id'], desk.send)
        desk.send('key', 'F11')
        full = {name: output[name] for name in ('x', 'y', 'width', 'height')}
        wait(lambda: observe(CHROME, chrome, full, fullscreen=True), 'Chrome is fullscreen on the wide output')
        output = configure(640, 480)
        full = {name: output[name] for name in ('x', 'y', 'width', 'height')}
        wait(lambda: observe(CHROME, chrome, full, fullscreen=True), 'Chrome follows the narrow fullscreen output')
        desk.send('key', 'F11')
        result['chrome_unfullscreen_first'] = wait(
            lambda: w if (w := desk.window(CHROME)) and not w['fullscreen'] else None, 'Chrome exits fullscreen')
        result['chrome_unfullscreen_narrow'] = wait(lambda: observe(CHROME, chrome, area),
                                                    'Chrome exits fullscreen into the narrow work area', 4)
        activate_window_menu(desk.control, desk.run, terminal['id'], desk.send, operation='unmaximize')
        fitted_windows(area, result.setdefault('after_layout_restore', {}))
        result['checks'].append('leaving_fullscreen_and_maximize_restores_floating_windows_within_the_work_area')

        output = configure(1280, 900)
        fitted_windows(output['work_area'], result.setdefault('after_layout_restore_expanded', {}))
        result['checks'].append('both_restored_windows_recover_their_original_size_after_expansion')
        output = configure(640, 480)
        fitted_windows(area, result.setdefault('before_narrow_fullscreen', {}))
        activate_window_menu(desk.control, desk.run, chrome['id'], desk.send)

    desk.send('key', 'F11')
    full = {name: output[name] for name in ('x', 'y', 'width', 'height')}
    result['chrome_fullscreen'] = wait(lambda: observe(CHROME, chrome, full, fullscreen=True), 'Chrome enters full output')
    desk.send('key', 'F11')
    result['chrome_restored'] = wait(lambda: observe(CHROME, chrome, area), 'Chrome returns to the same floating geometry')
    result['checks'].append('chrome_f11_restores_the_fitted_floating_window')

    if live_output:
        output = configure(1280, 900)
        fitted_windows(output['work_area'], result.setdefault('expanded_after_narrow_fullscreen', {}))
        result['checks'].append('fullscreen_while_already_fitted_keeps_the_original_size')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--live-output', action='store_true', help='change the output with both windows already open')
    args = parser.parse_args()
    base = ROOT/'.local/verification'
    report = Path(tempfile.mkdtemp(prefix='floating-window-fit-', dir=base))
    print(report, flush=True)
    paths = ('crates/luma-compositor/src/handlers/compositor.rs', 'crates/luma-compositor/src/focus.rs',
             'crates/luma-compositor/src/handlers/scaling.rs', 'crates/luma-compositor/src/handlers/xdg_shell.rs',
             'crates/luma-compositor/src/window_layout.rs', 'crates/luma-compositor/src/window_state.rs',
             'crates/luma-compositor/src/window_placement.rs',
             'crates/luma-compositor/src/grabs/resize_grab.rs', 'scripts/validation_dock.py',
             'scripts/verify-floating-window-fit.py')
    result = dict(passed=False, remote=args.remote_input, live_output=args.live_output,
                  checks=[], windows={}, first_mapped={}, after_change={},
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
                        exercise(SESSION['Desktop'](run, session, control, remote), remote, home, browser,
                                 args.live_output, result)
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
