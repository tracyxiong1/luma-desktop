#!/usr/bin/env python3
"""Alternate searches immediately after closing the previous unpinned application."""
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


def exercise(desk, result):
    def snapshot():
        state = SESSION['read'](desk.run/'shell-state.json')
        ui = state['switcher_ui']
        fields = ui.get('catalog_actions', {})
        return [state.get('catalog_popup_visible'), ui.get('catalog_popup_native_focused'),
                fields.get('search_focused'), state.get('catalog_query'), fields.get('result_desktop_id'),
                [w['title'] for w in state['state']['windows'] if w['active']]]

    def dock_width():
        return next((w['width'] for w in desk.state()['windows']
                     if w.get('shell_panel') == 'dock' and w['visible'] and not w.get('layout_pending')), None)

    initial_width = wait(dock_width, 'initial empty Dock')
    result['checks'] = []
    for seq in range(10):
        for name, app in [('Files', 'org.luma.Files'), ('Notes', 'org.luma.Probe')]:
            desktop_id = 'org.luma.'+name+'.desktop'
            print(seq, name, flush=True)
            try:
                desk.open_app(name, app, desktop_id=desktop_id)
            except Exception:
                result['failure'] = snapshot()
                print(result['failure'], flush=True)
                capture(desk.session['display'], desk.session['xauthority'], desk.run/'failure.png',
                        desk.session['host_window'])
                raise
            window = wait(lambda: w if (w := desk.window(app)) and w['active'] else None, 'active '+name)
            desk.click(window, dict(x=11, y=8, width=21, height=28))
            wait(lambda: not desk.window(app), 'closed '+name)
            wait(lambda: not any(window['id'] in row['window_ids']
                                for row in SESSION['read'](desk.run/'shell-state.json')['dock_applications']),
                 'Dock retires the closed window')
            result['checks'].append(name)
    wait(lambda: dock_width() == initial_width, 'Dock shrinks again after the last launch closes')
    result['restored_width'] = initial_width


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='launcher-focus-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile, run = base/'home', base/'profile', base/'session'
    home.mkdir()
    SessionProfile(profile).close()
    result = dict(passed=False, remote=args.remote_input)
    try:
        with SESSION['launch'](run, home, profile, demo=False, remote=args.remote_input,
                               extra_args=('--profile', args.profile)) as (_, session), ControlClient(session['runtime']) as control:
            result['compositor'] = session['compositor_build']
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
