#!/usr/bin/env python3
"""Check rapid Escape presses while Control Center borrows the menu bar."""
from contextlib import ExitStack
import argparse
import json
from pathlib import Path
import runpy
import tempfile
import time

from control_client import ControlClient
from validation import focus_control_center, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
helpers = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='control-escape-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'run'
    home.mkdir(mode=0o700)
    report = dict(remote=args.remote_input, passed=False, samples=[])
    with helpers['launch'](run, home, None, remote=args.remote_input,
                           extra_args=('--profile', 'release')) as (_, session), \
            ControlClient(session['runtime']) as control, ExitStack() as cleanup:
        remote = None
        if args.remote_input:
            remote = RemoteInput(session, run, control)
            cleanup.callback(remote.close, control)
        desk = helpers['Desktop'](run, session, control, remote)
        def panel():
            return helpers['read'](run/'shell-state.json').get('top_panel', {})
        def editor():
            return helpers['read'](run/'qt-ime.json')
        note = wait(lambda: desk.window('org.luma.Probe'), 'Notes')
        activate_window_menu(control, run, note['id'], desk.send)
        for delay in (250, 120, 80, 40, 20, 0, 0, 0):
            wait(lambda: editor().get('focused'), 'editor has focus')
            desk.send('key', 'Super_L+F2')
            wait(lambda: panel().get('native_focused'), 'menu bar focus')
            focus_control_center(desk.send, panel)
            desk.send('key', 'Down')
            wait(lambda: panel().get('control_center', {}).get('native_focused'), 'Control Center')
            if delay == 250:
                desk.send('keydown', 'Escape')
                try:
                    wait(lambda: panel().get('native_focused'), 'one Escape returns to the menu bar')
                    time.sleep(.7)
                    assert desk.state()['dock_keyboard']['active'] and not editor().get('focused')
                    report['held_escape_kept_menu_focus'] = True
                finally:
                    desk.send('keyup', 'Escape')
            else:
                desk.send('key', 'Escape')
            if delay:
                time.sleep(delay/1000)
            desk.send('key', 'Escape')
            wait(lambda: not panel().get('control_center', {}).get('visible'), 'popup closes')
            try:
                wait(lambda: editor().get('focused'), 'editor regains focus', 2)
                restored = True
            except AssertionError:
                restored = False
            row = dict(delay_ms=delay, restored=restored, keyboard=desk.state()['dock_keyboard'])
            report['samples'].append(row)
            print(row, flush=True)
            (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')
            if not restored:
                assert panel()['native_focused']
                desk.send('key', 'Escape')
            wait(lambda: editor().get('focused'), 'focus returns')
            before = editor()['text']
            desk.send('key', 'f')
            wait(lambda: editor().get('text') == before+'f', 'Notes accepts input')
    assert all(r['restored'] for r in report['samples'])
    report['passed'] = True
    (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')


if __name__ == '__main__':
    main()
