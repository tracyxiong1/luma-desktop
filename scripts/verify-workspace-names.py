#!/usr/bin/env python3
"""Rename desktops through the actual menu and reopen the same profile."""

import argparse
import json
from pathlib import Path
import runpy
import tempfile

from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
WORKSPACES = runpy.run_path(str(ROOT/'scripts/verify-workspace-profile.py'))
RECOVERY = runpy.run_path(str(ROOT/'scripts/verify-notes-window-recovery.py'))
HELPERS, NOTES = RECOVERY['helpers'], RECOVERY['notes']


def names(desk):
    return {row['id']: row['name'] for row in desk.state()['workspaces']['entries']}


def menu(desk):
    return WORKSPACES['ui'](desk)['workspace_menu']


def focus_action(desk, name):
    opened = WORKSPACES['open_menu'](desk)
    for _ in opened['actions']:
        focused = menu(desk)['focused_action']
        if focused == name:
            wait(lambda: menu(desk)['focused_visible'], 'the focused desktop action is fully visible')
            return
        desk.send('key', 'Down')
        wait(lambda: menu(desk)['focused_action'] != focused, 'the original desktop menu moves focus')
    raise AssertionError(f'{name} is not reachable in the desktop menu')


def choose(desk, name):
    focus_action(desk, name)
    desk.send('key', 'Return')
    wait(lambda: not menu(desk)['visible'], 'the original desktop menu action closes its menu')


def start_rename(desk, text, *, row=None):
    focus_action(desk, row or 'Rename Current Desktop…')
    desk.send('key', 'F2' if row else 'Return')
    wait(lambda: menu(desk)['focused_action'] == 'Desktop name', 'the actual desktop name editor is focused')
    desk.send('key', 'ctrl+a')
    if text:
        desk.send('type', '--clearmodifiers', '--', text)
    else:
        desk.send('key', 'BackSpace')


def rename(desk, text, expected):
    active = desk.state()['workspaces']['active']
    start_rename(desk, text)
    desk.send('key', 'Return')
    wait(lambda: not menu(desk)['visible'] and names(desk)[active] == expected,
         'the original desktop name is applied and the menu closes')
    assert desk.state()['workspaces']['active'] == active


def names_saved(desk, path, expected):
    wait(lambda: desk.state()['workspaces']['name_storage']['status'] == 'saved', 'desktop names are durable')
    assert json.loads(path.read_text()) == dict(version=1, names=expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    parser.add_argument('--rollback-bundle', help='old bundle in the same store to reopen the profile')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--background-shortcut', action='store_true',
                        help='also rename an inactive desktop from its focused row')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='workspace-names-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile = (base/part for part in ('home', 'profile'))
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    state = profile/'state'
    state.mkdir(mode=0o700, exist_ok=True)
    topology = state/'workspaces.json'
    names_path = state/'workspace-names.json'
    write_private_json(topology, dict(version=1, ids=[1, 2], active=1, next=3))
    product, manifest, launch = HELPERS.installed_launch(*args.installed_bundle)
    result = dict(passed=False, checks=[], bundle=manifest, remote=args.remote_input, core_sha256=[])

    def record(text, **details):
        result['checks'].append(dict(name=text, **details))
        print(text, flush=True)

    def exercise(desk):
        assert names(desk) == {'1': 'Desktop 1', '2': 'Desktop 2'}
        original = desk.open_app('Luma Notes', NOTES.APP, desktop_id=NOTES.DESKTOP)
        RECOVERY['focused'](desk, original, 1)
        desk.send('type', '--clearmodifiers', '--', 'Original notes draft')
        initial_layout = topology.read_bytes()
        if args.background_shortcut:
            start_rename(desk, 'Discard background draft', row='Switch to Desktop 2')
            desk.send('key', 'Escape')
            wait(lambda: menu(desk)['focused_action'] == 'Switch to Desktop 2', 'Escape returns to the original row')
            assert names(desk)['2'] == 'Desktop 2' and not names_path.exists()
            desk.send('key', 'Escape')
            wait(lambda: not menu(desk)['visible'], 'Escape closes the desktop menu')

            start_rename(desk, 'Review queue', row='Switch to Desktop 2')
            desk.send('key', 'Return')
            wait(lambda: not menu(desk)['visible'] and names(desk)['2'] == 'Review queue',
                 'the inactive desktop takes the edited name')
            names_saved(desk, names_path, {'2': 'Review queue'})
            assert desk.state()['workspaces']['active'] == '1' and topology.read_bytes() == initial_layout
            RECOVERY['focused'](desk, original, 1)
            NOTES.note_state(desk.run, original, 'Original notes draft', dirty=True)
            record('F2 renames the focused inactive desktop without switching desks or moving the window')

            start_rename(desk, '', row='Switch to Review queue')
            desk.send('key', 'Return')
            wait(lambda: not menu(desk)['visible'] and names(desk)['2'] == 'Desktop 2',
                 'clearing the name restores the inactive desktop label')
            names_saved(desk, names_path, {})
            assert desk.state()['workspaces']['active'] == '1' and topology.read_bytes() == initial_layout
            record('Escape returns to the originating row and clearing the background label keeps the active desktop')

        start_rename(desk, 'Discard this name')
        desk.send('key', 'Escape')
        wait(lambda: menu(desk)['focused_action'] == 'Rename Current Desktop…', 'Escape returns to Rename')
        assert names(desk)['1'] == 'Desktop 1'
        if args.background_shortcut:
            names_saved(desk, names_path, {})
        else:
            assert not names_path.exists()
        desk.send('key', 'Escape')
        wait(lambda: not menu(desk)['visible'], 'Escape closes the real menu')
        rename(desk, 'Development', 'Development')
        names_saved(desk, names_path, {'1': 'Development'})
        assert topology.read_bytes() == initial_layout
        assert next(w for w in desk.state()['windows'] if w['id'] == original['id'])['workspace'] == '1'
        NOTES.note_state(desk.run, original, 'Original notes draft', dirty=True)
        record('rename and cancel preserve the original desktop, window, draft and topology file')

        choose(desk, 'Switch to Desktop 2')
        obstacle = names_path.with_name('.workspace-names.json.tmp')
        obstacle.mkdir()
        try:
            rename(desk, 'Review', 'Review')
            wait(lambda: desk.state()['workspaces']['name_storage']['status'] == 'write_failed', 'disk failure is reported')
            assert json.loads(names_path.read_text())['names'] == {'1': 'Development'}
        finally:
            obstacle.rmdir()
        names_saved(desk, names_path, {'1': 'Development', '2': 'Review'})
        record('the desktop name stays usable when storage fails and retries to disk')

        choose(desk, 'Switch to Development')
        if desk.remote is None:
            accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
            adapter = accessibility(desk.session, desk.run)
            try:
                desk.send('key', 'Super_L+F9')
                wait(lambda: desk.state().get('overview', {}).get('scope') == 'workspace', 'the desktop overview opens')
                adapter.node('Current workspace Development', 'push button')
                adapter.node('Switch to workspace Review', 'push button')
                desk.send('key', 'Escape')
                wait(lambda: not desk.state().get('overview', {}).get('scope'), 'the original overview closes')
            finally:
                adapter.close()
            record('overview controls expose the renamed desktops through AT-SPI')

        def named_button(button):
            assert button['name'] == 'Move to Review', button

        reply = activate_window_menu(desk.control, desk.run, original['id'], desk.send,
            operation='move_window_to_workspace', workspace='2', inspect_action=named_button)['window_action']
        assert reply['action_state'] == 'applied'
        wait(lambda: any(w['id'] == original['id'] and w['workspace'] == '2' for w in desk.state()['windows']),
             'the named Dock action moves the original Notes window')
        assert desk.state()['workspaces']['active'] == '1'
        NOTES.note_state(desk.run, original, 'Original notes draft', dirty=True)
        record('the saved name appears in both the desktop menu and the original Dock destination')

    def reopen(desk):
        assert names(desk) == {'1': 'Development', '2': 'Review'}
        record('a fresh Core restores names for the same original workspace IDs')
        if desk.state()['workspaces']['active'] == '1':
            choose(desk, 'Switch to Review')
        rename(desk, '', 'Desktop 2')
        names_saved(desk, names_path, {'1': 'Development'})
        choose(desk, 'Switch to Development')
        choose(desk, 'Close current Desktop')
        choose(desk, 'New Desktop')
        names_saved(desk, names_path, {})
        assert names(desk) == {'2': 'Desktop 2', '3': 'Desktop 3'}
        record('clearing and closing names do not give a retired label to a new desktop')

        obstacle = topology.with_name('.workspaces.json.tmp')
        obstacle.mkdir()
        try:
            choose(desk, 'New Desktop')
            rename(desk, 'Waiting for topology', 'Waiting for topology')
            wait(lambda: desk.state()['workspaces']['name_storage']['status'] == 'write_failed',
                 'the name waits for its new desktop to be durable')
            assert json.loads(names_path.read_text())['names'] == {} and 4 not in json.loads(topology.read_text())['ids']
        finally:
            obstacle.rmdir()
        WORKSPACES['saved'](desk, topology, [2, 3, 4], 4, 5)
        names_saved(desk, names_path, {'4': 'Waiting for topology'})
        record('the new name reaches disk only after the matching desktop ID is durable')

    def run_case(case, driver, exercise_case, remote=False, sealed=None):
        run = base/case
        environment = {'LUMA_VERIFY_NOTE_DIGEST': '1'}
        if not remote:
            environment['QT_LINUX_ACCESSIBILITY_ALWAYS_ON'] = '1'
        with driver(run, home, profile, demo=False, remote=remote,
                    extra_env=environment) as (session_process, session):
            if sealed is not None:
                executable = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
                assert executable.is_relative_to(sealed)
                if sealed == product:
                    result['core_sha256'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                remote_input = RemoteInput(session, run, control) if remote else None
                try:
                    if remote_input:
                        remote_input.configure_output(920, 720, 1.5)
                        wait(lambda: control.state()['state']['outputs'][0]['scale'] == 1.5, 'the remote scale is presented')
                    exercise_case(HELPERS.Desktop(run, session, control, remote_input))
                finally:
                    if remote_input:
                        remote_input.close(control)
        assert session_process.returncode == 0

    try:
        run_case('first', launch, exercise, args.remote_input, product)
        if args.rollback_bundle:
            old_product, old_manifest, old_launch = HELPERS.installed_launch(args.installed_bundle[0], args.rollback_bundle)

            def rollback(desk):
                assert names(desk) == {'1': 'Desktop 1', '2': 'Desktop 2'}
                choose(desk, 'Switch to Desktop 2')
                assert desk.state()['workspaces']['active'] == '2'

            preserved = names_path.read_bytes()
            run_case('rollback', old_launch, rollback, sealed=old_product)
            assert names_path.read_bytes() == preserved and json.loads(topology.read_text())['active'] == 2
            assert HELPERS.installed_launch(args.installed_bundle[0], args.rollback_bundle)[:2] == (old_product, old_manifest)
            record('the old bundle still reads and updates the unchanged topology while preserving the name file')
        run_case('reopened', launch, reopen, args.remote_input, product)
        assert HELPERS.installed_launch(*args.installed_bundle)[:2] == (product, manifest)
        result['passed'] = True
    finally:
        write_private_json(base/'result.json', result)


if __name__ == '__main__':
    main()
