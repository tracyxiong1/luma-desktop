#!/usr/bin/env python3
"""Verify delayed app windows after a user enters an existing Dock menu."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import subprocess
import tempfile

from application_model import install_fixture_entry
from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, record_bundle_seal, upstream_qt_mappings, verification_root, wait
from validation_dock import activate_window_menu, open_window_menu
from validation_launch import build_fixture
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
ENTRY = 'org.luma.LauncherProbe.desktop'
PROBE = 'org.luma.LauncherProbe'
NOTES = 'org.luma.Probe'


def check_control_release(desk, note, dock, result):
    """A Dock Ctrl+click requires Control on both edges, unlike desktop selection."""
    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    previous = None

    def over_notes():
        nonlocal previous
        state = shell()
        ui = state['switcher_ui']
        popup = state['popup_authority']
        snapshot = desk.state()
        current = next((w for w in snapshot['windows'] if w['id'] == dock['id']
                        and w['pid'] == dock['pid'] and w['visible'] and not w['layout_pending']), None)
        active = next((w for w in snapshot['windows'] if w['id'] == note['id']
                       and w['pid'] == note['pid'] and w['active']), None)
        row = next((item for item in ui['dock_buttons'] if active and item['application'] == active['application']
                    and item['desktop_id'] == 'org.luma.Notes.desktop' and item['window_count'] == 1), None)
        if (not current or not row or popup['openings'] or popup['captures']
                or (current['width'], current['height']) != (ui['dock_width'], ui['dock_height'])):
            previous = None
            return None
        # Mapping Notes can recenter the Dock. Track the activation control
        # until Core geometry and QML hover agree, before starting the gesture.
        box = next((item['geometry'] for item in ui['dock_controls'] if item['key'] == row['key']),
                   row['geometry'])
        point = desk.hit_point(current, box)
        if point != previous:
            desk.send('mousemove', *point)
            previous = point
        elif row['hovered']:
            return current, state

    def edge(pressed, ctrl):
        metrics = desk.control.request('metrics')
        if (metrics['pointer_window'] == dock['id'] and metrics['keyboard_ctrl'] == ctrl
                and metrics['pointer_buttons_pressed'] == metrics['pointer_internal_pressed_count'] == int(pressed)):
            return metrics['shell_input']['last']

    dock, before = wait(over_notes, 'the real Notes button is under the pointer')
    assert not before['switcher_ui']['launcher_hovered']
    ctrl_released = False
    try:
        desk.send('keydown', 'Control_L', 'mousedown', 1)
        press = wait(lambda: edge(True, True), 'Dock receives the primary press with Control')
        desk.send('keyup', 'Control_L')
        ctrl_released = True
        wait(lambda: edge(True, False), 'Control is up while the primary button remains held')
    finally:
        if not ctrl_released:
            desk.send('keyup', 'Control_L')
        desk.send('mouseup', 1)
    release = wait(lambda: edge(False, False), 'Dock receives the release without Control')
    assert all(event['kind'] == 'button' and event['code'] == 0x110 and event['state'] == state
               for event, state in ((press, 1), (release, 0)))
    assert press['gesture'] and int(press['receipt']) < int(release['receipt'])
    assert all(press[key] == release[key] for key in ('gesture', 'surface', 'feed', 'shell_generation', 'source'))

    # A new QML hover fences the release. Reading stale state immediately after
    # the Core event could miss a delayed menu or a plain activation.
    desk.send('mousemove', *desk.hit_point(dock, before['switcher_ui']['buttons']['launcher']))

    def processed():
        state = shell()
        if (state['switcher_ui']['launcher_hovered']
                or state['popup_authority']['last'] != before['popup_authority']['last']
                or state['dock_actions']['last'] != before['dock_actions']['last']):
            return state

    after = wait(processed, 'Shell processes the next hover after the cancelled click')
    popup, actions = after['popup_authority'], after['dock_actions']
    result['control_release'] = check = dict(
        menu_attempt=popup['last'] != before['popup_authority']['last'],
        menu_visible=any(menu['visible'] for menu in after['switcher_ui']['window_menus']),
        activation=actions['last'] != before['dock_actions']['last'],
        pending=actions['pending'] + actions['inflight'] + popup['captures'] + popup['openings'],
        focus_changed=not any(w['id'] == note['id'] and w['active'] for w in desk.state()['windows']),
        shell_changed=actions['shell_generation'] != before['dock_actions']['shell_generation'])
    assert not any(check.values()), check
    assert actions['shell_generation'] == release['shell_generation']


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

    def note_target():
        state = desk.state()
        dock = next(window for window in state['windows'] if window.get('shell_panel') == 'dock')
        original = next(window for window in state['windows'] if window['id'] == note['id'])
        view = ui()
        button = next((item['geometry'] for item in view['dock_buttons']
                       if item['application'] == original['application'] and item['window_count']), None)
        if (button and not dock['layout_pending']
                and (dock['width'], dock['height']) == (view['dock_width'], view['dock_height'])):
            return desk.hit_point(dock, button)

    def open_pointer_menu(control_click=False):
        x, y = wait(note_target, 'the mapped Notes window and its Dock button agree')
        if control_click:
            desk.send('mousemove', x, y, 'keydown', 'Control_L', 'click', 1, 'keyup', 'Control_L')
        else:
            desk.send('mousemove', x, y, 'click', 3)

    note = desk.open_app('Luma Notes', NOTES, desktop_id='org.luma.Notes.desktop')
    wait(lambda: desk.window(NOTES)['active'], 'the original Notes window starts in the foreground')
    if result['release_control_first']:
        dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
        build = desk.session['shell_qt_build']
        mapped = upstream_qt_mappings(dock['pid'], Path(build['receipt_library']).parent)
        result['shell_qt'] = dict(pid=dock['pid'], libraries=sorted(mapped),
                                  build_manifest_sha256=build['build_manifest_sha256'],
                                  source_lock_sha256=build['source_lock_sha256'],
                                  protocol_sha256=build['protocol_sha256'])
        check_control_release(desk, note, dock, result)
        record('releasing Control before the Dock button neither opens the menu nor activates the app')
    result['cases'] = cases = {}
    modes = ('undisturbed',) if result['exit_during_press'] else ('control_click', 'undisturbed', 'keyboard', 'pointer')
    for mode in modes:
        child, directory, launch_id, accepted = prepare_launch()
        entry = None
        if mode == 'keyboard':
            open_window_menu(desk.control, desk.run, note['id'], desk.send)
        elif mode in ('pointer', 'control_click'):
            open_pointer_menu(mode == 'control_click')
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
        if result['exit_during_press']:
            def launcher():
                dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
                return desk.hit_point(dock, ui()['buttons']['launcher'])
            wait(lambda: any(row['application'] == mapped['application'] and row['window_count']
                             for row in ui()['dock_buttons']), 'the running probe occupies a Dock slot')
            width = ui()['dock_width']
            point = launcher()
            desk.send('mousemove', *point)
            wait(lambda: ui()['launcher_hovered'], 'launcher under the pointer')
            desk.send('mousedown', 1)
            wait(lambda: desk.control.request('metrics')['pointer_internal_pressed_count'] == 1, 'held launcher')
        descriptor = os.pidfd_open(child['pid'])
        try:
            command(directory, 2, 'exit')
            assert select.select([descriptor], [], [], 6)[0], 'the original fixture exits'
        finally:
            os.close(descriptor)
        wait(lambda: desk.window(PROBE) is None, 'the original window clears before starting a fresh process')
        # A windowless process can still occupy its running slot. Wait
        # for the service and Shell to retire the original instance.
        wait(lambda: any(row['instance'] == child['instance'] and row['state'] == 'exited'
                         for row in SESSION['read'](desk.run/'application-service-state.json')['launches']),
             'the original probe process has exited in the service')
        wait(lambda: not any(row['application'] == mapped['application']
                             for row in ui()['dock_buttons']), 'Dock retires the previous probe instance')

        if result['exit_during_press']:
            result['anchor'] = dict(before=point, during=launcher())
            if result['cancel_press']:
                desk.send('mousemove', point[0], point[1] - 160)
            desk.send('mouseup', 1)
            assert point == result['anchor']['during'], result['anchor']
            if not result['cancel_press']:
                wait(lambda: ui().get('catalog_popup_native_focused') and ui()['catalog_actions']['search_focused'],
                     'release after process exit opens Launcher search')
                result['anchor']['opened'] = launcher()
                assert point == result['anchor']['opened'], result['anchor']
                desk.send('key', 'Escape')
            result['anchor']['after'] = wait(lambda: ui()['dock_width'] < width and (p := launcher()) != point and p,
                                             'Dock shrinks after dismissal or cancellation')
            assert not ui()['catalog_popup_native_focused']
            record('the launcher stays anchored through process exit and shrinks after dismissal or cancellation')


def exercise_withdrawn_focus(desk, result, record):
    binary, _ = build_fixture(desk.run.parent/'client-build')
    diagnostic = desk.run/'focus-probe.json'
    env = dict(os.environ, XDG_RUNTIME_DIR=desk.session['runtime'],
               WAYLAND_DISPLAY=desk.session['wayland_display'], LUMA_MODAL_PROTOCOL_LOG=str(diagnostic))
    env.pop('WAYLAND_SOCKET', None)
    observations = result['focus_observations'] = []

    with (desk.run/'focus-probe.log').open('wb') as log, subprocess.Popen(
        [binary], env=env, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
    ) as probe:
        sequence = 0

        def client():
            assert probe.poll() is None, probe.returncode
            return SESSION['read'](diagnostic)

        def command(name):
            nonlocal sequence
            sequence += 1
            probe.stdin.write((name+'\n').encode())
            probe.stdin.flush()
            wait(lambda: client().get('sequence') == sequence, 'the native fixture completes '+name)

        def window(index):
            return next((w for w in desk.state()['windows']
                         if w['pid'] == probe.pid and w['mapped'] and w['buffer']
                         and w['title'] == f'Luma Protocol {index}'), None)

        def focus(index):
            item = wait(lambda: window(index), 'the selected native window is mapped')
            activate_window_menu(desk.control, desk.run, item['parent'] or item['id'], desk.send,
                                 expected_window_id=item['id'])
            wait(lambda: client()['keyboard'] == index and window(index)['active'],
                 'the selected client receives actual keyboard focus')
            return item

        def counts():
            return [w['keys'] for w in client()['windows'][:2]]

        def borrow():
            return desk.state()['dock_keyboard']

        try:
            wait(lambda: window(0), 'the first native role maps')
            command('create 1 -1 0')
            sibling = wait(lambda: window(1), 'the second native role maps')
            for remaining in ('unchanged', 'sibling', 'modal', 'alone'):
                original = focus(0)
                before = counts()
                if remaining == 'alone':
                    command('destroy 1')
                    wait(lambda: not window(1), 'the only other application window is gone')
                    desk.send('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
                    wait(lambda: borrow()['active'], 'the real Dock borrows the keyboard')
                    menu = None
                else:
                    menu, opening, _ = open_window_menu(desk.control, desk.run, sibling['id'], desk.send)
                assert borrow()['return_window'] == original['id']
                if remaining != 'unchanged':
                    command('hide 0')
                    wait(lambda: not window(0), 'the original target withdraws from Dock')
                    assert borrow()['active'] and borrow()['return_window'] is None
                    command('show 0 1 1' if remaining == 'modal' else 'show 0 -1 0')
                    remapped = wait(lambda: window(0), 'the original Wayland role remaps behind Dock')
                    assert remapped['id'] == original['id'] and remapped['pid'] == original['pid']
                    if remaining == 'modal':
                        assert remapped['parent'] == sibling['id'] and remapped['modal_hint']
                assert borrow()['active'] and client()['keyboard'] == -1
                if menu:
                    assert menu() and menu()['opening'] == opening['opening']
                    desk.send('key', 'Escape')
                    wait(lambda: not menu(), 'first Escape closes the same Dock menu')
                    assert borrow()['active']
                desk.send('key', 'Escape')
                wait(lambda: not borrow()['active'], 'Escape releases the borrowed Dock keyboard')
                observed = dict(case=remaining, original=original['id'], sibling=sibling['id'],
                                active=[w['id'] for w in desk.state()['windows'] if w['active']],
                                keyboard=client()['keyboard'], keys_before=before)
                observations.append(observed)
                expected_active = {'unchanged': [original['id']], 'sibling': [sibling['id']],
                                   'modal': [], 'alone': []}[remaining]
                assert observed['active'] == expected_active, observed
                if remaining in ('modal', 'alone'):
                    assert observed['keyboard'] == -1
                    desk.send('key', 'x')
                    focus(0)
                    assert counts() == before
                index = 1 if remaining == 'sibling' else 0
                wait(lambda: client()['keyboard'] == index, 'the intended client owns the seat')
                desk.send('key', 'y')
                after = before.copy()
                after[index] += 1
                wait(lambda: counts() == after, 'only the intended client receives a new key')
                observed.update(key_receiver=window(index)['id'], keys_after=after)
                record(f'{remaining} focus after leaving the Dock')
        finally:
            if probe.poll() is None:
                probe.terminate()
            probe.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--cancel-press', action='store_true', help='move off Launcher before releasing')
    parser.add_argument('--release-control-first', action='store_true',
                        help='release Control before the Dock button, then exercise normal menu entry')
    parser.add_argument('--exit-during-press', action='store_true', help='exit a running app while Launcher is held')
    parser.add_argument('--withdrawn-focus', action='store_true',
                        help='remap the original return target while the Dock has keyboard focus')
    args = parser.parse_args()
    if args.cancel_press and not args.exit_during_press:
        parser.error('--cancel-press requires --exit-during-press')
    if args.withdrawn_focus and args.exit_during_press:
        parser.error('choose one focus scenario')
    if args.release_control_first and (args.exit_during_press or args.withdrawn_focus):
        parser.error('--release-control-first requires the normal menu scenarios')
    root = Path(tempfile.mkdtemp(prefix='dock-popup-launch-focus-', dir=verification_root(ROOT)))
    print(root, flush=True)
    home, profile, run = root/'home', root/'profile', root/'session'
    home.mkdir(mode=0o700)
    product, bundle, launch = ROOT, None, SESSION['launch']
    if args.installed_bundle:
        product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
    result = dict(passed=False, cancel_press=args.cancel_press, exit_during_press=args.exit_during_press, remote_input=args.remote_input, checks=[], withdrawn_focus=args.withdrawn_focus,
                  release_control_first=args.release_control_first,
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    SessionProfile(profile).close()
    if not args.withdrawn_focus:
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
                    desk = SESSION['Desktop'](run, session, control, remote)
                    if args.withdrawn_focus:
                        exercise_withdrawn_focus(desk, result, record)
                    else:
                        exercise(desk, result, record)
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in references] == before
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        if args.installed_bundle and args.release_control_first:
            record_bundle_seal(result, *args.installed_bundle, product, bundle)
        (root/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    if not result['passed']:
        raise SystemExit('Dock focus acceptance failed. See result.json.')


if __name__ == '__main__':
    main()
