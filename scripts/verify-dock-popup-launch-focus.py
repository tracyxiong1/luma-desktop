#!/usr/bin/env python3
"""Verify delayed app windows after a user enters an existing Dock menu."""
import argparse
import json
import os
from pathlib import Path
import runpy
import select
import tempfile

from application_model import install_fixture_entry
from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import open_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
ENTRY = 'org.luma.LauncherProbe.desktop'
PROBE = 'org.luma.LauncherProbe'
NOTES = 'org.luma.Probe'


def exercise(desk, result, record):
    def ui():
        return SESSION['read'](desk.run/'shell-state.json').get('switcher_ui', {})

    def launch_state(launch_id):
        intents = desk.state()['launch_intents']
        launch = next((row for row in intents['recent'] if row['launch_id'] == launch_id), None)
        return dict(record=launch, pending=intents['pending_foreground'])

    def prepare_launch():
        service = desk.run/'application-service-state.json'
        previous = {row['pid'] for row in SESSION['read'](service).get('launches', []) if row['pid']}
        launch_id = str(int(desk.state()['launch_intents']['total_accepted']) + 1)
        desk.request_app(ENTRY)
        child = wait(lambda: next((row for row in SESSION['read'](service).get('launches', [])
                                   if row['desktop_id'] == ENTRY and row['pid'] and row['pid'] not in previous), None),
                     'the original Launcher request starts the delayed app')
        directory = desk.run/'applications'/child['instance']
        wait(lambda: (probe := SESSION['read'](directory/'probe.json')) and probe['pid'] == child['pid'],
             'the delayed application initializes with its own PID')
        wait(lambda: not SESSION['read'](desk.run/'shell-state.json').get('catalog_popup_visible'),
             'the Launcher closes after accepting the launch')
        accepted = launch_state(launch_id)
        assert accepted['record'] and accepted['record']['foreground_state'] == 'pending', accepted
        assert accepted['pending'] == 1 and desk.window(PROBE) is None
        return child, directory, launch_id, accepted

    def command(directory, sequence, name):
        pending = directory/'command.pending'
        pending.write_text(json.dumps(dict(sequence=sequence, command=name)))
        pending.replace(directory/'command.json')

    def note_menu():
        return next((menu for menu in ui().get('window_menus', []) if menu['visible'] and menu['native_focused']
                     and menu['opening'] and any(item['window'] == str(note['id']) for item in menu['items'])), None)

    def open_pointer_menu():
        state = desk.state()
        dock = next(window for window in state['windows'] if window.get('shell_panel') == 'dock')
        original = next(window for window in state['windows'] if window['id'] == note['id'])
        button = next(item['geometry'] for item in ui()['dock_buttons']
                      if item['application'] == original['application'])
        scale, offset = state['outputs'][0]['scale'], dock['geometry_offset']
        x = round((dock['x']-offset['x']+button['x']+button['width']/2)*scale)
        y = round((dock['y']-offset['y']+button['y']+button['height']/2)*scale)
        desk.send('mousemove', x, y, 'click', 3)

    note = desk.open_app('Luma Notes', NOTES, desktop_id='org.luma.Notes.desktop')
    wait(lambda: desk.window(NOTES)['active'], 'the original Notes window starts in the foreground')
    result['cases'] = cases = {}
    for mode in ('undisturbed', 'keyboard', 'pointer'):
        child, directory, launch_id, accepted = prepare_launch()
        entry = None
        if mode == 'keyboard':
            open_window_menu(desk.control, desk.run, note['id'], desk.send)
        elif mode == 'pointer':
            open_pointer_menu()
        if mode != 'undisturbed':
            entry = wait(note_menu, f'the {mode} opens the original Notes menu')
        before = launch_state(launch_id)
        command(directory, 1, 'show')
        mapped = wait(lambda: item if (item := desk.window(PROBE)) and item['pid'] == child['pid'] else None,
                      'the same delayed application maps a real window')
        if mode == 'undisturbed':
            mapped = wait(lambda: item if (item := desk.window(PROBE)) and item['active'] else None,
                          'an undisturbed launch still gets its ordinary foreground window')
        after = launch_state(launch_id)
        current = note_menu()
        cases[mode] = dict(accepted=accepted, launch_before_map=before, launch_after_map=after, window=mapped['id'],
                           pid=mapped['pid'], new_window_active=mapped['active'],
                           opening=bool(entry), original_menu_retained=bool(entry and current
                                                                          and entry['opening'] == current['opening']))
        if entry:
            assert before['pending'] == after['pending'] == 0, cases[mode]
            assert all(observation['record'] is None or observation['record']['foreground_state'] == 'revoked'
                       for observation in (before, after)), cases[mode]
            assert cases[mode]['original_menu_retained'] and not mapped['active'], cases[mode]
            wait(lambda: (current := note_menu()) and any(item['window'] == str(note['id']) and item['focused']
                                                        for item in current['items']), 'Notes still has its window row focused')
            desk.send('key', 'Return')
            wait(lambda: not note_menu() and desk.window(NOTES)['active'], 'the original menu still activates Notes')
            record(f'the delayed window maps behind the original {mode} Dock menu, which still selects Notes')
        else:
            assert mapped['pid'] == child['pid']
            record('an undisturbed delayed launch still activates the original process window')
        descriptor = os.pidfd_open(child['pid'])
        try:
            command(directory, 2, 'exit')
            assert select.select([descriptor], [], [], 6)[0], 'the original fixture exits'
        finally:
            os.close(descriptor)
        wait(lambda: desk.window(PROBE) is None, 'the original window clears before starting a fresh process')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix='dock-popup-launch-focus-', dir=ROOT/'.local/verification'))
    print(root, flush=True)
    home, profile, run = root/'home', root/'profile', root/'session'
    home.mkdir(mode=0o700)
    product, bundle, launch = ROOT, None, SESSION['launch']
    if args.installed_bundle:
        product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
    result = dict(passed=False, remote_input=args.remote_input, checks=[])
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    SessionProfile(profile).close()
    install_fixture_entry(profile/'data', ENTRY, 'Launcher Probe',
                          [ROOT/'.local/venv/bin/python', ROOT/'tests/clients/launcher_probe.py', '--no-window'],
                          visible=True, app_ids=(PROBE,))

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        with launch(run, home, profile, remote=args.remote_input, demo=False,
                    extra_args=('--profile', bundle['profile'] if bundle else 'release')) as (_, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            if bundle:
                executable = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
                assert executable == product/'target'/bundle['profile']/'luma-compositor'
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), result, record)
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in references] == before
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (root/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
