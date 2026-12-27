#!/usr/bin/env python3
"""Keep the original workspace under a stationary pointer while a background save recovers."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import traceback

from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait
from validation_dock import window_control_point
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
workspace = runpy.run_path(str(ROOT/'scripts/verify-workspace-profile.py'))
helpers = workspace['helpers']
IDS = [1, 2, 4, 5]


def sources():
    return {**workspace['sources'](),
            str(Path(__file__).resolve().relative_to(ROOT)): hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}


def exercise(desk, journal, result):
    workspace['expected'](desk, IDS, 4, 'ready')
    note = workspace['note'](desk)
    assert note['workspace'] == '4'
    desk.send('key', 'Super_L+Right')
    workspace['saved'](desk, journal, IDS, 5, 6)

    def menu():
        return workspace['ui'](desk)['workspace_menu']

    def observe(opening):
        current, tray = menu(), workspace['dock'](desk)
        box = desk.control.request('metrics')['shell_popup_geometry']
        if not tray or not box or not current['native_focused'] or current['opening'] != opening:
            return None
        target = next((a for a in current['actions'] if a['name'] == 'Switch to Desktop 2'
                       and a['enabled'] and a['visible']), None)
        if not target:
            return None
        point = window_control_point(target, tray, box, 1)
        if point:
            return dict(point=point, local_y=point[1] - box['y'], hovered=target['hovered'],
                        popup=box, warning=bool(current['storage_error']))

    # Keep the failed revision pending until the actual popup receives motion.
    obstacle = journal.with_name('.workspaces.json.tmp')
    obstacle.mkdir()
    try:
        desk.send('key', 'Super_L+Left')
        failed = workspace['expected'](desk, IDS, 4, 'write_failed')
        assert failed['last_window'] == str(note['id'])
        assert desk.state()['outputs'][0]['scale'] == 1
        opened = workspace['open_menu'](desk)['opening']
        initial = wait(lambda: s if (s := observe(opened)) and s['warning'] else None, 'the original warning')
        desk.send('mousemove', *initial['point'])
        result['before'] = wait(lambda: s if (s := observe(opened)) and s['hovered'] and s['warning'] else None,
                                'the original Switch action receives the pointer')
        assert result['before']['point'] == initial['point']
    finally:
        obstacle.rmdir()

    saved = workspace['saved'](desk, journal, IDS, 4, 6)
    assert saved['saved_revision'] == failed['storage']['requested_revision']
    result['after'] = wait(lambda: s if (s := observe(opened)) and not s['warning'] else None,
                           'the same popup clears the storage warning')
    # Use the existing pointer position. A second motion could hide a shifted action.
    desk.send('click', 1)
    wait(lambda: not menu()['visible'], 'a single click closes the original menu')
    result['reply'] = last = helpers.read(desk.run/'shell-state.json')['workspace_actions']['last']
    state = desk.state()
    editor = next(w for w in state['windows'] if w['id'] == note['id'] and w['pid'] == note['pid'])
    result['final'] = dict(workspace=state['workspaces']['active'], note=editor['workspace'])
    assert last['action']['operation'] == 'switch' and last['action']['workspace'] == '2'
    assert last['status'] == 'accepted' and last['consumed'] and not last['replayed']
    assert result['final'] == dict(workspace='2', note='4')
    assert result['after']['point'] == result['before']['point']
    workspace['saved'](desk, journal, IDS, 2, 6)

    reopened = workspace['open_menu'](desk)['opening']
    assert reopened and reopened != opened
    result['reopened'] = wait(lambda: s if (s := observe(reopened)) and not s['warning']
                              and s['local_y'] < initial['local_y'] else None,
                              'the next opening releases the reserved message row')
    desk.send('key', 'Escape')
    wait(lambda: not menu()['visible'], 'the new menu dismisses')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='workspace-menu-retry-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile, run = base/'home', base/'profile', base/'session'
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    journal = profile/'state/workspaces.json'
    write_private_json(journal, dict(version=1, ids=IDS, active=4, next=6))
    result = dict(remote=args.remote_input, passed=False, source_sha256=sources())
    try:
        with helpers.launch(run, home, profile, remote=args.remote_input) as (process, session), \
                ControlClient(session['runtime']) as control:
            result['compositor'] = session['compositor_build']
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(helpers.Desktop(run, session, control, remote), journal, result)
            finally:
                if remote:
                    remote.close(control)
        assert process.returncode == 0 and result['source_sha256'] == sources()
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
