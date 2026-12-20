#!/usr/bin/env python3
"""Click the previous Applications center across the first unpinned app's lifetime."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
SETTINGS = 'org.luma.Settings'


def exercise(desk, result):
    def ui():
        return SESSION['read'](desk.run/'shell-state.json')['switcher_ui']

    def center():
        dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock' and w['visible'])
        box = ui()['buttons']['launcher']
        return [round(dock[k] + box[k] + box[size]/2) for k, size in [('x', 'width'), ('y', 'height')]]

    def click(point):
        desk.send('mousemove', *point, 'click', 1)
        wait(lambda: ui()['catalog_popup_native_focused'], 'old launcher center opens Applications', 4)
        desk.send('key', 'Escape')
        wait(lambda: not ui()['catalog_popup_native_focused'], 'Applications closes')

    wait(lambda: ui().get('buttons', {}).get('launcher'), 'launcher maps')
    assert desk.state()['outputs'][0]['scale'] == 1
    start = center()
    result['empty'] = start
    desk.open_app('System Settings', SETTINGS)
    wait(lambda: ui()['dock_buttons'] and ui()['dock_buttons'][0]['geometry']['width'] > 0,
         'running app has a Dock cell')
    result['running'] = center()
    if not desk.remote:
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'running.png',
                desk.session['host_window'])
    click(start)
    wait(lambda: desk.window(SETTINGS)['active'], 'Settings regains focus')
    desk.send('key', 'Super_L+F6')
    wait(lambda: ui()['dock_focus'] == 'launcher', 'keyboard starts at Applications')
    desk.send('key', 'Right')
    wait(lambda: ui()['dock_focus'] == ui()['dock_buttons'][0]['key'], 'Right reaches Settings')
    desk.send('key', 'Escape')
    wait(lambda: desk.window(SETTINGS)['active'], 'keyboard returns to Settings')
    previous = center()
    desk.control_click('display-settings.json', SETTINGS, 'close')
    wait(lambda: not desk.window(SETTINGS), 'Settings closes')
    click(previous)
    wait(lambda: not ui()['dock_buttons'], 'running cell retired')
    result['closed'] = center()
    click(previous)
    assert all(abs(start[0] - point[0]) < 12 for point in (previous, result['closed']))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='dock-launcher-target-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile, run = base/'home', base/'profile', base/'session'
    home.mkdir()
    SessionProfile(profile).close()
    result = dict(passed=False, remote=args.remote_input)
    try:
        with SESSION['launch'](run, home, profile, demo=False, remote=args.remote_input,
                               extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(SESSION['Desktop'](run, session, control, remote), result)
            finally:
                if remote:
                    remote.close(control)
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
