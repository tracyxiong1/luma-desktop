#!/usr/bin/env python3
"""Restore previously mapped built-ins in a new authenticated session."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('placement_validation', ROOT/'scripts/verify-window-placement.py')
placement = importlib.util.module_from_spec(spec)
spec.loader.exec_module(placement)
workspace, helpers = placement.workspace, placement.helpers
FILES, SETTINGS = 'org.luma.Files', 'org.luma.Settings'
FILES_ID, SETTINGS_ID = (app+'.desktop' for app in (FILES, SETTINGS))


def sources(product_root=ROOT, *, product_files=(), checks=()):
    # A sealed release can have a different set of Rust modules from the
    # checkout running the verifier. Enumerate and read from the same tree.
    runtime = {
        'settings/Displays.qml', 'protocols/luma-window-placement-v1.xml', 'scripts/build.sh',
        'scripts/window_placement_client.py', *product_files,
        *('files/'+name for name in ('Files.qml', 'main.py', 'tab_session.py', 'task_worker.py', 'scan.py',
                                     'window_placement_client.c')),
        *('scripts/'+name for name in ('application_recovery.py', 'application_service.py', 'application_exec_gate.py',
                                       'application_journal.py', 'application_model.py', 'run-session.py',
                                       'session_profile.py', 'profile_record.py')),
    }
    runtime.update(str(p.relative_to(product_root)) for p in (product_root/'crates/luma-compositor/src').rglob('*.rs'))
    files = {name: product_root/name for name in runtime}
    drivers = (str(Path(__file__).resolve().relative_to(ROOT)), 'scripts/verify-window-placement.py',
               'scripts/verify-workspace-profile.py', 'scripts/verify-session-profile.py',
               'scripts/validation.py', 'scripts/validation_remote.py', *checks)
    files.update({name: ROOT/name for name in drivers})
    return {name: hashlib.sha256(p.read_bytes()).hexdigest() for name, p in sorted(files.items())}


def service(run):
    return helpers.read(run/'application-service-state.json')


def restore_state(run):
    return service(run).get('application_restore', {})


def saved(path, entries):
    return helpers.read(path) == {'version': 1, 'applications': sorted(entries)}


def windows(control, app):
    return [w for w in control.state()['state']['windows']
            if w['app_id'] == app and w['mapped'] and w['buffer']]


def stop_core(process, session):
    descriptor = os.pidfd_open(session['compositor_pid'])
    try:
        signal.pidfd_send_signal(descriptor, signal.SIGKILL)
        assert process.wait(timeout=18) == 1
    finally:
        os.close(descriptor)


def choose_desktop(desk, name):
    workspace.open_menu(desk)

    def focused():
        menu = workspace.ui(desk)['workspace_menu']
        return menu.get('focused_action') if menu.get('focused_visible') else None

    action = wait(focused, 'initial desktop menu focus')
    for _ in range(32):
        if action == name:
            desk.send('key', 'space')
            wait(lambda: not workspace.ui(desk)['workspace_menu']['visible'], 'desktop choice closes menu')
            return
        desk.send('key', 'Tab')
        action = wait(lambda: current if (current := focused()) and current != action else None,
                      'visible desktop menu focus advances towards ' + name)
    raise AssertionError('Workspace keyboard action unavailable: '+name)


def files_state(run, slot=1):
    name = 'files-state.json' if slot == 1 else f'files-state-{slot}.json'
    return helpers.read(run/name)


def expect_tabs(run, paths, active, *, slot=1):
    def loaded():
        state = files_state(run, slot)
        if (not state.get('busy', True) and state['active'] == active
                and [tab['path'] for tab in state['tabs']] == list(map(str, paths))
                and state['path'] == str(paths[active])):
            return state
    return wait(loaded, 'Files tabs and active folder are visible')


def navigate(desk, path, *, slot=1):
    desk.send('key', 'ctrl+l')
    # RemoteInput sends one WebSocket frame per character. Wait for the
    # actual editor between bursts so a busy compositor cannot backlog a path.
    text = str(path)
    step = 24 if desk.remote else len(text)
    for start in range(0, len(text), step):
        desk.send('type', '--clearmodifiers', '--', text[start:start+step])
        wait(lambda: files_state(desk.run, slot).get('ui', {}).get('addressText') == text[:start+step],
             'typed folder address')
    desk.send('key', 'Return')


def tab_history(*paths, position=None):
    return dict(history=list(map(str, paths)), position=len(paths)-1 if position is None else position)


def tab_window(slot, active, *histories, identity=''):
    return dict(slot=slot, active=active, identity=identity, tabs=list(histories))


def tab_record(*windows):
    return dict(version=5, windows=list(windows))


def main():
    base = ROOT/'.local/verification'/f'application-recovery-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    base.mkdir(parents=True, mode=0o700)
    home, profile = base/'home', base/'profile'
    home.mkdir(mode=0o700)
    (home/'saved.txt').write_text('actual existing file\n')
    archive, missing, branch = (home/name for name in ('Archive', 'Gone', 'Branch'))
    for folder in (archive, missing, branch):
        folder.mkdir()
    (archive/'archived.txt').write_text('second folder listing\n')
    (branch/'branch.txt').write_text('forward history folder listing\n')
    intent = profile/'state/applications.json'
    geometry = profile/'state/window-placements.json'
    tabs = profile/'state/files-tabs.json'
    result = dict(passed=False, checks=[], source_sha256=sources(), core_builds=[])
    references = lambda: [path_identity(Path(p)) for p in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')]
    original_refs = references()

    def record(name, **values):
        result['checks'].append(dict(name=name, passed=True, **values))
        print(name, flush=True)

    try:
        invalid = subprocess.run([helpers.SESSION, '--restore-apps', '--output-dir', str(base/'missing')],
                                 capture_output=True, text=True, timeout=5)
        assert invalid.returncode == 2 and '--restore-apps requires --session-profile' in invalid.stderr
        assert not (base/'missing').exists()
        record('automatic application reopening requires an explicit private profile')

        run = base/'original'
        with helpers.launch(run, home, profile) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                old_epoch = control.epoch
                desk = helpers.Desktop(run, session, control)
                files = desk.open_app('Files', FILES)
                desk.open_app('System Settings', SETTINGS)
                wait(lambda: saved(intent, {FILES_ID, SETTINGS_ID}), 'confirmed mapped application set')
                assert restore_state(run)['enabled'] is False
                desk.control_click('display-settings.json', SETTINGS, 'close')
                wait(lambda: not windows(control, SETTINGS)
                     and saved(intent, {FILES_ID}), 'real closed Settings is removed from recovery')
                record('real user close removes Settings from the profile and excludes the test-only demo')

                activate_window_menu(control, run, files['id'], desk.send)
                expect_tabs(run, [home], 0)
                desk.send('key', 'ctrl+t')
                expect_tabs(run, [home, home], 1)
                navigate(desk, archive)
                assert [row['name'] for row in expect_tabs(run, [home, archive], 1)['rows']] == ['archived.txt']
                navigate(desk, branch)
                expect_tabs(run, [home, branch], 1)
                desk.send('key', 'alt+Left')
                expect_tabs(run, [home, archive], 1)
                desk.send('key', 'ctrl+t')
                expect_tabs(run, [home, archive, archive], 2)
                navigate(desk, missing)
                expect_tabs(run, [home, archive, missing], 2)
                desk.send('key', 'ctrl+shift+Tab')
                expect_tabs(run, [home, archive, missing], 1)
                home_tab = tab_history(home)
                archive_tab = tab_history(home, archive, branch, position=1)
                missing_tab = tab_history(archive, missing)
                saved_tabs = tab_record(tab_window(1, 1, home_tab, archive_tab, missing_tab))
                assert helpers.read(tabs) == saved_tabs and tabs.stat().st_mode & 0o777 == 0o600
                record('real navigation saves independent tab histories and a cursor with both directions available')

                drag = wait(lambda: placement.diagnostic(desk).get('chrome', {}).get('drag'), 'real Files title')
                placement.drag(desk, drag, 61, -19)
                moved = wait(lambda: w if (w := placement.current(desk)) and w['x'] == files['x']+61
                             and w['y'] == files['y']-19 else None, 'real Files title drag')
                choose_desktop(desk, 'New Desktop')
                workspace.saved(desk, profile/'state/workspaces.json', [1, 2], 2, 3)
                choose_desktop(desk, 'Switch to Desktop 1')
                workspace.saved(desk, profile/'state/workspaces.json', [1, 2], 1, 3)
                activate_window_menu(control, run, files['id'], desk.send)
                choose_desktop(desk, 'Send current window to Desktop 2')
                placement.saved(desk, geometry, lambda info: info['workspace'] == 2)
                workspace.saved(desk, profile/'state/workspaces.json', [1, 2], 1, 3)
                old_pid = moved['pid']
                prior_rect = placement.rect(moved)
                stop_core(process, session)
            assert saved(intent, {FILES_ID})
            status = json.loads(helpers.command(run, 'status').stdout)
            assert status['session_failure']['component'] == 'compositor'
            record('Core SIGKILL leaves the previously mapped application set available')
        assert helpers.read(tabs) == saved_tabs
        missing.rmdir()

        run = base/'without-restore'
        with helpers.launch(run, home, profile) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                wait(lambda: restore_state(run).get('saved') == [FILES_ID], 'old set loaded without opt-in')
                assert not windows(control, FILES) and not windows(control, SETTINGS)
                assert restore_state(run)['outcomes'] == {}
        assert saved(intent, {FILES_ID})
        assert helpers.read(tabs) == saved_tabs
        record('ordinary reopening preserves the prior choice and starts no saved apps')

        run = base/'with-restore'
        with helpers.launch(run, home, profile, remote=True, restore_apps=True) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                assert control.epoch != old_epoch
                def restored():
                    entries = windows(control, FILES)
                    outcome = restore_state(run).get('outcomes', {}).get(FILES_ID, {})
                    if outcome.get('state') == 'failed':
                        raise AssertionError(outcome.get('reason'))
                    return entries[0] if len(entries) == 1 and outcome.get('state') == 'running' else None
                files = wait(restored, 'automatic Files open on the new Core')
                assert files['pid'] != old_pid and files['workspace'] == '2'
                assert placement.rect(files) == prior_rect
                assert not windows(control, SETTINGS)
                assert control.state()['state']['launch_intents']['total_accepted'] == '0'
                gates = [json.loads(line) for line in (run/'application-authority.jsonl').read_text().splitlines()]
                launch = next(row for row in service(run)['launches'] if row['pid'] == files['pid'])
                registration = [r for r in gates if r['command'] == 'worker_adopt_instance'
                                and r['request']['instance'] == launch['instance']]
                assert len(registration) == 1 and registration[0]['reply']['registered'] is True
                record('opt-in reopens only the saved Files as a new registered process with saved geometry and desktop',
                       rectangle=placement.rect(files))
                model = expect_tabs(run, [home, archive, missing], 1)
                assert not model['error'] and not model['tab_session_error']
                assert [row['name'] for row in model['rows']] == ['archived.txt']
                assert not model['task'] and not model['task_busy']
                assert helpers.read(tabs) == saved_tabs
                wait(lambda: (ui := files_state(run).get('ui', {})).get('back', {}).get('enabled')
                     and ui.get('forward', {}).get('enabled'), 'both recovered navigation buttons are enabled')
                record('new Files restores all tabs and reads the selected folder before the first client input')

                client = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, client)
                    repeated = desk.open_app('Files', FILES)
                    assert repeated['pid'] == files['pid'] and len(windows(control, FILES)) == 1
                    desk.send('key', 'alt+Right')
                    assert [r['name'] for r in expect_tabs(run, [home, branch, missing], 1)['rows']] == ['branch.txt']
                    desk.send('key', 'alt+Left')
                    expect_tabs(run, [home, archive, missing], 1)
                    desk.send('key', 'alt+Left')
                    expect_tabs(run, [home, home, missing], 1)
                    navigate(desk, archive)
                    expect_tabs(run, [home, archive, missing], 1)
                    archive_tab = tab_history(home, archive)
                    assert helpers.read(tabs) == tab_record(tab_window(1, 1, home_tab, archive_tab, missing_tab))
                    wait(lambda: files_state(run).get('ui', {}).get('forward', {}).get('enabled') is False,
                         'forward history is cut at the new branch')
                    record('authenticated RFB traverses both saved directions and cuts the previous branch on new navigation')

                    desk.send('key', 'ctrl+Tab')
                    unavailable = expect_tabs(run, [home, archive, missing], 2)
                    assert unavailable['error'] and not unavailable['rows']
                    desk.send('key', 'alt+Left')
                    assert [r['name'] for r in expect_tabs(run, [home, archive, archive], 2)['rows']] == ['archived.txt']
                    desk.send('key', 'alt+Right')
                    assert expect_tabs(run, [home, archive, missing], 2)['error']
                    desk.send('key', 'ctrl+w')
                    expect_tabs(run, [home, archive], 1)
                    assert helpers.read(tabs) == tab_record(tab_window(1, 1, home_tab, archive_tab))
                    desk.send('key', 'ctrl+Tab')
                    assert any(row['name'] == 'saved.txt' for row in expect_tabs(run, [home, archive], 0)['rows'])
                    record('the missing directory stays in its history and a real Back still returns to a readable folder')
                    chrome = wait(lambda: placement.diagnostic(desk).get('chrome', {}).get('close'), 'actual Files close')
                    desk.click(repeated, chrome)
                    wait(lambda: not windows(control, FILES) and saved(intent, set()), 'real Files close clears the saved record')
                    record('normal Launcher reuses the restored process and a real close removes its record')
                finally:
                    client.close(control)

        intent.write_text(json.dumps(dict(version=1, applications=[FILES_ID])))
        legacy = json.dumps(dict(version=1, paths=[str(home), str(archive)], active=1)).encode()
        tabs.write_bytes(legacy)
        run = base/'legacy-tabs'
        with helpers.launch(run, home, profile, restore_apps=True) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                files = wait(lambda: desk.window(FILES), 'Files opens the legacy tabs')
                assert expect_tabs(run, [home, archive], 1)['tab_session_error'] == ''
                assert tabs.read_bytes() == legacy
                wait(lambda: files_state(run).get('ui', {}).get('back', {}).get('enabled') is False,
                     'legacy paths do not invent previous history')
                activate_window_menu(control, run, files['id'], desk.send)
                navigate(desk, branch)
                expect_tabs(run, [home, branch], 1)
                assert helpers.read(tabs) == tab_record(tab_window(1, 1, home_tab, tab_history(archive, branch)))
        record('a legacy single-window record preserves its current paths and adds history at the next real navigation')

        invalid_tabs = b'{"version":99,"paths":["/"],"active":0}'
        tabs.write_bytes(invalid_tabs)
        run = base/'invalid-tabs'
        with helpers.launch(run, home, profile, restore_apps=True) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                files = wait(lambda: desk.window(FILES), 'Files starts with an unsupported tab record')
                assert expect_tabs(run, [home], 0)['tab_session_error']
                activate_window_menu(control, run, files['id'], desk.send)
                desk.send('key', 'ctrl+t')
                assert expect_tabs(run, [home, home], 1)['tab_session_error']
        assert tabs.read_bytes() == invalid_tabs
        record('an unsupported tab record keeps its bytes and Files remains usable with a Home tab')

        invalid = b'{"version":1,"applications":["org.luma.Files.desktop"],"command":[]}'
        intent.write_bytes(invalid)
        run = base/'invalid-record'
        with helpers.launch(run, home, profile, restore_apps=True) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                wait(lambda: restore_state(run).get('status') == 'unavailable', 'bad recovery record diagnostics')
                assert not windows(control, FILES)
        assert intent.read_bytes() == invalid
        record('unexpected saved fields are rejected and the original file is preserved')

        assert len(set(result['core_builds'])) == 1
        assert references() == original_refs
        assert sources() == result['source_sha256']
        result['reference_unchanged'] = True
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
