#!/usr/bin/env python3
"""Restore the durable desktop topology across real Core and session exits."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu, window_control_point
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('profile_validation', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)


def sources(product_root=ROOT):
    runtime = [product_root/name for name in (
        'Cargo.lock', 'scripts/run-session.py', 'scripts/session_profile.py', 'scripts/sessionctl.py',
        'shell/Shell.qml', 'shell/WorkspaceMenu.qml', 'shell/main.py', 'shell/workspace_actions.py',
    )]
    runtime.extend((product_root/'crates/luma-compositor/src').rglob('*.rs'))
    checks = [Path(__file__).resolve(), *(ROOT/'scripts'/name for name in (
        'verify-session-profile.py', 'validation.py', 'validation_dock.py', 'validation_remote.py',
    ))]
    files = {str(path.relative_to(product_root)): path for path in runtime}
    files.update({str(path.relative_to(ROOT)): path for path in checks})
    return {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in sorted(files.items())}


def model(desk):
    return desk.state()['workspaces']


def matches(value, ids, active):
    return [int(row['id']) for row in value['entries']] == ids and int(value['active']) == active


def dock(desk):
    return next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock'
                 and w['visible'] and w['buffer']), None)


def ui(desk):
    return helpers.read(desk.run/'shell-state.json').get('switcher_ui', {})


def open_menu(desk):
    button = wait(lambda: ui(desk).get('buttons', {}).get('desktops'), 'actual desktop toggle')
    desk.click(wait(lambda: dock(desk), 'visible Dock'), button)
    return wait(lambda: (menu if (menu := ui(desk).get('workspace_menu', {})).get('native_focused') else None),
                'actual Desktops menu has native focus')


def choose(desk, name):
    opened = open_menu(desk)
    aimed = None

    def hovered():
        nonlocal aimed
        menu = ui(desk)['workspace_menu']
        if menu['opening'] != opened['opening'] or not menu['native_focused']:
            return False
        action = next((row for row in menu['actions']
                       if row['name'] == name and row['visible'] and row['enabled']), None)
        tray = dock(desk)
        if not action or not tray:
            return False
        popup = desk.control.request('metrics').get('shell_popup_geometry')
        point = window_control_point(action, tray, popup, desk.state()['outputs'][0]['scale'])
        if point and point != aimed:
            desk.send('mousemove', *point)
            aimed = point
            return False
        return point and action['hovered']

    wait(hovered, 'the original desktop menu highlights '+name)
    desk.send('click', 1)
    wait(lambda: not ui(desk)['workspace_menu']['visible'], 'desktop action accepted and original menu closes')


def expected(desk, ids, active, storage):
    def ready():
        value = model(desk)
        return value if matches(value, ids, active) and value['storage']['status'] == storage else None
    return wait(ready, f'desktops {ids} with active {active} and storage {storage}')


def saved(desk, path, ids, active, next_id):
    value = expected(desk, ids, active, 'saved')
    assert value['storage']['requested_revision'] == value['storage']['saved_revision']
    assert helpers.read(path) == dict(version=1, ids=ids, active=active, next=next_id)
    return value['storage']


def note(desk):
    return wait(lambda: desk.window('org.luma.Probe'), 'actual Notes visible on the active workspace')


def type_note(desk, text):
    original = note(desk)
    activate_window_menu(desk.control, desk.run, original['id'], desk.send)
    desk.send('type', '--clearmodifiers', '--', text)
    wait(lambda: (desk.run/'input.txt').is_file() and (desk.run/'input.txt').read_text() == text,
         'real Notes receives input')
    return original['pid']


def main():
    base = ROOT/'.local/verification'/f'workspace-profile-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    base.mkdir(parents=True)
    home = base/'home'
    home.mkdir(mode=0o700)
    profile = base/'profile'
    journal = profile/'state/workspaces.json'
    temporary = journal.with_name('.workspaces.json.tmp')
    result = dict(passed=False, checks=[], source_sha256=sources(), core_builds=[])
    reference = [path_identity(Path(p)) for p in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')]

    def record(name, **values):
        result['checks'].append(dict(name=name, passed=True, **values))
        print(name, flush=True)

    try:
        first = base/'native'
        with helpers.launch(first, home, profile) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                old_epoch = control.epoch
                desk = helpers.Desktop(first, session, control)
                expected(desk, [1], 1, 'ready')
                choose(desk, 'New Desktop')
                saved(desk, journal, [1, 2], 2, 3)
                choose(desk, 'New Desktop')
                saved(desk, journal, [1, 2, 3], 3, 4)
                choose(desk, 'Close current Desktop')
                saved(desk, journal, [1, 2], 2, 4)
                choose(desk, 'New Desktop')
                saved(desk, journal, [1, 2, 4], 4, 5)
                choose(desk, 'Switch to Desktop 1')
                saved(desk, journal, [1, 2, 4], 1, 5)
                original_pid = type_note(desk, 'original-before-crash')
                desk.send('keydown', 'Super_L', 'key', 'Left', 'keyup', 'Super_L')
                before_crash = saved(desk, journal, [1, 2, 4], 4, 5)
                record('actual create, close, menu switch and keyboard wrap commit the final topology', saved=before_crash)
                pinned = os.pidfd_open(session['compositor_pid'])
                try:
                    signal.pidfd_send_signal(pinned, signal.SIGKILL)
                    assert process.wait(timeout=13) == 1
                finally:
                    os.close(pinned)
            terminal = json.loads(helpers.command(first, 'status').stdout)
            assert terminal['session_status'] == 'failed' and terminal['session_failure']['component'] == 'compositor'
            assert helpers.read(journal)['active'] == 4
            record('Core SIGKILL leaves the confirmed workspace file intact')

        second = base/'remote'
        with helpers.launch(second, home, profile, remote=True) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                assert control.epoch != old_epoch
                client = RemoteInput(session, second, control)
                try:
                    desk = helpers.Desktop(second, session, control, client)
                    expected(desk, [1, 2, 4], 4, 'ready')
                    restarted_note = note(desk)
                    assert restarted_note['workspace'] == '4'
                    assert restarted_note['pid'] != original_pid
                    assert not (second/'input.txt').exists()
                    record('fresh authenticated session restores active Desktop 4, and fresh Notes opens there')
                    choose(desk, 'New Desktop')
                    saved(desk, journal, [1, 2, 4, 5], 5, 6)
                    record('closed Desktop 3 is not reused across the new Core epoch')

                    temporary.mkdir()
                    try:
                        choose(desk, 'Switch to Desktop 4')
                        failed = expected(desk, [1, 2, 4, 5], 4, 'write_failed')
                        assert failed['storage']['requested_revision'] != failed['storage']['saved_revision']
                        assert helpers.read(journal)['active'] == 5
                        open_menu(desk)
                        wait(lambda: 'could not be saved' in ui(desk)['workspace_menu'].get('storage_error', ''),
                             'Desktops menu reports failed persistence')
                        desk.send('key', 'Escape')
                        wait(lambda: not ui(desk)['workspace_menu']['visible'], 'warning menu closes')
                        assert type_note(desk, 'live-after-write-error') == restarted_note['pid']
                        record('real write failure is reported while original Notes remains editable')
                    finally:
                        temporary.rmdir()
                    # A hard exit can leave the uncommitted temporary name.
                    temporary.write_text('interrupted write fragment')
                    choose(desk, 'Switch to Desktop 2')
                    saved(desk, journal, [1, 2, 4, 5], 2, 6)
                    assert not temporary.exists()
                    record('the next topology change retries and replaces interrupted temporary data')

                    choose(desk, 'Switch to Desktop 4')
                    assert matches(model(desk), [1, 2, 4, 5], 4)
                finally:
                    client.close(control)
        assert helpers.read(journal) == dict(version=1, ids=[1, 2, 4, 5], active=4, next=6)
        record('normal stop retains the last changed desktop')

        invalid = b'{"version":2,"ids":[4,5],"active":4,"next":6}\n'
        journal.write_bytes(invalid)
        third = base/'unsupported'
        with helpers.launch(third, home, profile) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(third, session, control)
                expected(desk, [1], 1, 'unavailable')
                open_menu(desk)
                wait(lambda: 'Changes are temporary' in ui(desk)['workspace_menu'].get('storage_error', ''),
                     'Desktops menu reports invalid persisted data')
                desk.send('key', 'Escape')
                wait(lambda: not ui(desk)['workspace_menu']['visible'], 'warning menu closes')
                choose(desk, 'New Desktop')
                expected(desk, [1, 2], 2, 'unavailable')
        assert journal.read_bytes() == invalid
        record('unknown schema is preserved and safe temporary workspaces remain available')

        assert len(set(result['core_builds'])) == 1
        assert reference == [path_identity(Path(p)) for p in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')]
        assert sources() == result['source_sha256']
        result['reference_unchanged'] = True
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
