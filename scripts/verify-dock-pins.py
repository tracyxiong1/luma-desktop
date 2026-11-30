#!/usr/bin/env python3
"""Exercise Dock pins through real keyboard input and across a session restart."""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import runpy
import stat
import subprocess
import sys
import tempfile

from application_model import install_fixture_entry
from control_client import ControlClient
from profile_record import read_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
PROBE = 'org.luma.LauncherProbe'
NOTES = 'org.luma.Probe'
PROBE_ENTRY = PROBE+'.desktop'
NOTES_ENTRY = 'org.luma.Notes.desktop'


def exercise(desk, profile, entry, phase, record):
    pin_file = profile/'config/luma/dock-pins.json'

    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def rows():
        return shell().get('dock_applications', [])

    def row(desktop_id):
        return next((item for item in rows() if item['pin_id'] == desktop_id), None)

    def view():
        return shell().get('switcher_ui', {})

    def layout():
        return [item['pin_id'] for item in rows() if item['pinned']]

    def saved(expected):
        wait(lambda: layout() == expected, 'pinned entries appear in the saved order')
        assert read_private_json(pin_file, 4096) == dict(version=1, entries=expected)
        assert stat.S_IMODE(pin_file.stat().st_mode) == 0o600
        assert [item['pin_id'] for item in rows()[:len(expected)]] == expected

    def focus_button(desktop_id):
        if desk.state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
            wait(lambda: not desk.state()['dock_keyboard']['active'], 'leave prior Dock focus')
        current = wait(lambda: row(desktop_id), 'original Dock row')
        key = 'application:'+str(current['id'])
        desk.send('key', 'Super_L+F6')
        wait(lambda: view().get('dock_focus') == 'launcher', 'real Dock keyboard entry')
        selected = 'launcher'
        for _ in view()['dock_controls']:
            if selected == key:
                break
            desk.send('key', 'Tab')
            selected = wait(lambda: focus if (focus := view().get('dock_focus')) and focus != selected else None,
                            'Dock advances to next visible item')
        assert selected == key
        return current

    def change_pin(desktop_id, pinned, *, cancel=False, pointer=False):
        current = focus_button(desktop_id)
        dock_id = current['id']

        def menu():
            return next((item for item in view().get('window_menus', []) if item['dock_id'] == dock_id), {})

        def focus_signature(state):
            return (tuple(item['focused'] for item in state['items']),
                    tuple(item['focused'] for item in state['desktop_actions']),
                    state['desktop_action_toggle']['focused'], state['pin_action']['focused'])

        if pointer:
            dock = next(window for window in desk.state()['windows'] if window.get('shell_panel') == 'dock')
            box = next(item['geometry'] for item in view()['dock_controls'] if item['key'] == f'application:{dock_id}')
            scale = desk.state()['outputs'][0]['scale']
            desk.send('mousemove', round((dock['x'] + box['x'] + box['width']/2)*scale),
                      round((dock['y'] + box['y'] + box['height']/2)*scale), 'click', 3)
        else:
            desk.send('key', 'Down')
        opened = wait(lambda: item if (item := menu()).get('native_focused') and item['visible'] else None,
                      'actual Dock popup is focused')
        assert opened['pin_action']['name'] == ('Pin to Dock' if pinned else 'Remove from Dock')
        for _ in range(len(opened['items']) + len(opened['desktop_actions']) + 2):
            info = menu()
            if info['pin_action']['focused']:
                break
            before = focus_signature(info)
            desk.send('key', 'Tab')
            wait(lambda: (current_menu := menu()).get('visible') and
                 focus_signature(current_menu) != before, 'the next menu item receives actual focus')
        assert menu()['pin_action']['focused'] and menu()['pin_action']['in_view']
        assert menu()['opening'] == opened['opening']
        if pointer:
            pin = menu()['pin_action']
            desk.send('mousemove', round((dock['x'] + pin['x'] + pin['width']/2)*scale),
                      round((dock['y'] + pin['y'] + pin['height']/2)*scale), 'click', 1)
        else:
            desk.send('key', 'Escape' if cancel else 'Return')
        wait(lambda: not menu().get('visible'), 'the original Dock menu closes')
        return dock_id

    def state(desktop_id, launch_state):
        return wait(lambda: item if (item := row(desktop_id)) and item['launch_state'] == launch_state else None,
                    'Dock state '+launch_state)

    def probe_command(kind, **arguments):
        item = row(PROBE_ENTRY)
        directory = desk.run/'applications'/item['instance']
        probe = wait(lambda: SESSION['read'](directory/'probe.json'), 'real launcher probe')
        command = directory/'command.pending'
        command.write_text(json.dumps(dict(sequence=probe['command_sequence']+1, command=kind, **arguments)))
        command.replace(directory/'command.json')

    if phase == 'create':
        desk.open_app('Luma Notes', NOTES, desktop_id=NOTES_ENTRY)
        desk.open_app('Launcher Probe', PROBE)
        change_pin(PROBE_ENTRY, True, cancel=True)
        assert not pin_file.exists() and not layout()
        probe_id = change_pin(PROBE_ENTRY, True)
        saved([PROBE_ENTRY])
        notes_id = change_pin(NOTES_ENTRY, True, pointer=True)
        saved([PROBE_ENTRY, NOTES_ENTRY])
        assert row(PROBE_ENTRY)['id'] == probe_id and row(NOTES_ENTRY)['id'] == notes_id
        record('cancel leaves preferences untouched, then keyboard and right-click pin two apps in order')

        probe_command('new_window')
        wait(lambda: row(PROBE_ENTRY)['window_count'] == 2, 'two real windows share the pinned app row')
        assert [item['id'] for item in rows() if item['pin_id'] == PROBE_ENTRY] == [probe_id]
        probe_command('exit', code=0)
        stopped = state(PROBE_ENTRY, 'stopped')
        assert stopped['id'] == probe_id and stopped['window_count'] == 0
        record('the pinned delegate survives a two-window group closing and retains its place')

        focus_button(PROBE_ENTRY)
        desk.send('key', 'space')
        wait(lambda: (window := desk.window(PROBE)) and window['active'],
             'ordinary Space launches and activates the stopped Dock entry')
        assert state(PROBE_ENTRY, 'running')['id'] == probe_id
        assert [item['id'] for item in rows() if item['pin_id'] == PROBE_ENTRY] == [probe_id]
        record('Space from the stopped pin launches and activates a single live Dock group')
        saved([PROBE_ENTRY, NOTES_ENTRY])
    else:
        wait(lambda: shell().get('application_service_ready'), 'application catalog becomes ready')
        saved([PROBE_ENTRY, NOTES_ENTRY])
        stopped = state(PROBE_ENTRY, 'stopped')
        state(NOTES_ENTRY, 'stopped')
        assert not desk.window(PROBE) and not desk.window(NOTES)
        record('a fresh session restores both stopped entries in the same order')

        original = entry.read_bytes()
        entry.unlink()
        missing = state(PROBE_ENTRY, 'unavailable')
        assert missing['id'] == stopped['id'] and not missing['entry_fingerprint']
        focus_button(PROBE_ENTRY)
        desk.send('key', 'space')
        assert not desk.window(PROBE)
        entry.write_bytes(original)
        restored = state(PROBE_ENTRY, 'stopped')
        assert restored['id'] == stopped['id'] and restored['entry_fingerprint']
        record('uninstall and reinstall update the same pin without opening stale commands')

        change_pin(PROBE_ENTRY, False)
        wait(lambda: row(PROBE_ENTRY) is None, 'removing a stopped pin removes its entry')
        saved([NOTES_ENTRY])
        focus_button(NOTES_ENTRY)
        desk.send('key', 'space')
        notes = wait(lambda: desk.window(NOTES), 'the remaining pin still launches')
        change_pin(NOTES_ENTRY, False)
        saved([])
        assert desk.window(NOTES)['id'] == notes['id'] and row(NOTES_ENTRY)['window_count'] == 1
        record('removing a stopped or running pin updates the record and preserves the open window')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    target = Path(tempfile.mkdtemp(prefix='dock-pins-', dir=ROOT/'.local/verification'))
    print(target, flush=True)
    result = dict(passed=False, checks=[], remote_input=args.remote_input)
    launcher, product = None, ROOT
    if args.installed_bundle:
        store, name = args.installed_bundle
        release = Releases(Path(store))
        product, manifest = release.validate(name)
        launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(release.store),
                    'launch', '--bundle', name, '--']
        result['bundle'] = manifest
    result['source_sha256'] = {file: hashlib.sha256((product/file).read_bytes()).hexdigest()
                              for file in ('shell/main.py', 'shell/Shell.qml', 'shell/dock_pins.py')}

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference = [path_identity(path) for path in refs]
    try:
        with tempfile.TemporaryDirectory(prefix='profile-', dir=target) as directory:
            home, profile = Path(directory)/'home', Path(directory)/'profile'
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            entry = install_fixture_entry(profile/'data', PROBE_ENTRY, 'Launcher Probe',
                [ROOT/'.local/venv/bin/python', ROOT/'tests/clients/launcher_probe.py'],
                visible=True, app_ids=(PROBE,))
            for phase in ('create', 'reopen'):
                live = target/phase
                with SESSION['launch'](live, home, profile, demo=False, remote=args.remote_input,
                                       launcher=launcher, session_root=product,
                                       extra_args=('--profile', 'release')) as (process, session):
                    result['compositor'] = session['compositor_build']
                    with ControlClient(session['runtime']) as control, ExitStack() as cleanup:
                        remote = RemoteInput(session, live, control) if args.remote_input else None
                        if remote:
                            cleanup.callback(remote.close, control)
                        exercise(SESSION['Desktop'](live, session, control, remote), profile, entry, phase, record)
                assert process.returncode == 0
                if phase == 'create':
                    checkpoint = Path(directory)/'checkpoint'
                    subprocess.run(['/usr/bin/python3', '-B', str(product/'scripts/profilectl.py'),
                                    'checkpoint', str(profile), str(checkpoint)],
                                   check=True, capture_output=True, timeout=10)
                    original = profile/'config/luma/dock-pins.json'
                    assert (checkpoint/'config/luma/dock-pins.json').read_bytes() == original.read_bytes()
                    record('the real offline profile checkpoint preserves the ordered pin record')
            assert [path_identity(path) for path in refs] == reference
            if args.installed_bundle:
                assert release.validate(name) == (product, manifest)
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (target/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
