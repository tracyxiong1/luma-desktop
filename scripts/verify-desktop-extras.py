#!/usr/bin/env python3
"""Check opt-in desktop features together through the public desktop command."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import runpy
import sqlite3
import tempfile

from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput
from widget_host import SNAPSHOT_NAME

ROOT = Path(__file__).resolve().parents[1]
keyboard = runpy.run_path(str(ROOT/'scripts/verify-screen-keyboard.py'))
helpers = keyboard['PROFILE']
notes = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    launcher = [str(ROOT/'luma'), 'desktop', '--widgets', '--screen-keyboard', '--usage-time']
    if args.installed_bundle:
        launcher += ['--installed-bundle', *args.installed_bundle]
    base = Path(tempfile.mkdtemp(prefix='desktop-extras-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile, run = base/'home', base/'profile', base/'run'
    home.mkdir(mode=0o700)
    with helpers['launch'](run, home, profile, launcher=launcher, demo=False,
                           extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'}) as (_, session), \
            ControlClient(session['runtime']) as control, ExitStack() as cleanup:
        remote = RemoteInput(session, run, control)
        cleanup.callback(remote.close, control)
        desk = helpers['Desktop'](run, session, control, remote)
        snapshot = Path(session['runtime'])/SNAPSHOT_NAME
        rows = wait(lambda: helpers['read'](snapshot).get('rows'), 'built-in widgets')
        ids = [row['id'] for row in rows]
        assert ids == ['clock', 'uptime'], ids
        assert session['usage_time_pid']
        note = desk.open_app('Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')
        desk.click(note, dict(x=100, y=180, width=0, height=0))
        wait(lambda: notes['diagnostic'](run, note)[1].get('focused'), 'Notes editor focus')
        button, _ = wait(lambda: keyboard['panel'](desk, False), 'keyboard button')
        desk.click(button, dict(x=0, y=0, width=button['width'], height=button['height']))
        window, _ = wait(lambda: keyboard['panel'](desk, True), 'keyboard opened')
        assert not window['active']
        x, y = keyboard['key_position'](desk, 'a')
        desk.click(window, dict(x=x, y=y, width=0, height=0))
        notes['note_state'](run, note, 'a', dirty=True)
        database = profile/'state/application-usage.sqlite3'
        db = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)
        cleanup.callback(db.close)
        assert db.execute('SELECT enabled FROM consent WHERE id=1').fetchone() == (0,)
    report = dict(launcher=launcher, widgets=ids, usage_enabled=False, typed='a', passed=True)
    (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')


if __name__ == '__main__':
    main()
