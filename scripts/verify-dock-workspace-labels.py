#!/usr/bin/env python3
"""Verify workspace labels for indistinguishable Notes windows in the real Dock menu."""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import runpy
import signal
import subprocess
import tempfile

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window_menu, open_window_menu
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput
from validation_shell_supervision import presented_shell, send_owned

ROOT = Path(__file__).resolve().parents[1]
RECOVERY = runpy.run_path(str(ROOT/'scripts/verify-notes-window-recovery.py'))
HELPERS, NOTES = RECOVERY['helpers'], RECOVERY['notes']
ROOTS, FOCUS_NOTES = RECOVERY['roots'], RECOVERY['focused']
Accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
create_workspace = runpy.run_path(str(ROOT/'scripts/verify-window-overview.py'))['create_workspace']
LONG_WORKSPACES = (9000000000000000001, 9000000000000000002)


def exercise(desk, accessibility, record, compact, long_labels=False, check_number=False):
    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: desk.state()['outputs'][0]['scale'] == 1.5, 'desktop presents fractional scale')

    def window(window_id):
        return next(w for w in ROOTS(desk.control) if w['id'] == window_id)

    def active_workspace(target):
        return desk.state()['workspaces']['active'] == str(target)

    def finish_menu(menu):
        desk.send('key', 'Escape')
        wait(lambda: menu() is None, 'first Escape closes the window list')
        desk.send('key', 'Escape')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'second Escape leaves Dock navigation')

    def rows(menu, expected, *, fully_visible=False):
        def matched():
            current = menu()
            if not current:
                return None
            items = {item['window']: item for item in current['items']}
            if ({key: value.get('workspace_label', '') for key, value in items.items()} == expected
                    and (not fully_visible or all(item['in_view'] for item in items.values()))):
                return items
        return wait(matched, f'the live menu labels are {expected}')

    if long_labels:
        def launcher():
            return HELPERS.read(desk.run/'shell-state.json').get('switcher_ui', {})

        desk.send('key', 'Super_L+F6')
        wait(lambda: launcher().get('dock_focus') == 'launcher', 'keyboard focus enters the Applications button')
        desk.send('key', 'space')
        wait(lambda: launcher().get('catalog_popup_native_focused'), 'the Launcher has keyboard focus')
        desk.send('type', '--clearmodifiers', '--', NOTES.DESKTOP)
        wait(lambda: launcher().get('catalog_actions', {}).get('result_desktop_id') == NOTES.DESKTOP,
             'Launcher selects the registered Notes entry')
        desk.send('key', 'Return')
        first = wait(lambda: desk.window(NOTES.APP), 'the original Notes window is mapped')
    else:
        first = desk.open_app('Luma Notes', NOTES.APP, desktop_id=NOTES.DESKTOP)
    first_id = first['id']
    FOCUS_NOTES(desk, first, 1)
    NOTES.click_button(desk, first, 'newNoteWindow')
    second = wait(lambda: next((w for w in ROOTS(desk.control) if w['id'] != first_id), None), 'second Notes window')
    second_id = second['id']
    assert first['pid'] == second['pid'] and first['title'] == second['title']
    one, two = str(first_id), str(second_id)
    title = first['title']
    menu, _, _ = open_window_menu(desk.control, desk.run, first_id, desk.send)
    current = rows(menu, {one: '', two: ''})
    assert all(item.get('title', title) == title and not item.get('workspace_geometry', {}).get('visible')
               for item in current.values())
    accessibility.node(title, 'menu item', focused=True)
    finish_menu(menu)
    record('windows on the current desktop keep their original names without redundant labels')

    first_space, second_space = LONG_WORKSPACES if long_labels else (1, 2)
    first_label, second_label = (f'Desktop {space}' for space in (first_space, second_space))
    if long_labels:
        FOCUS_NOTES(desk, first, 1)
        desk.send('key', 'Super_L+Shift_L+Right')
        wait(lambda: window(first_id)['workspace'] == str(first_space), 'the first Notes moves to the saved desktop')
        FOCUS_NOTES(desk, second, 2)
        desk.send('key', 'Super_L+Shift_L+Right')
        wait(lambda: window(second_id)['workspace'] == str(first_space), 'the second Notes reaches the first saved desktop')
        desk.send('key', 'Super_L+Right')
        wait(lambda: active_workspace(first_space), 'focus enters the first saved desktop')
    else:
        def check_indicator(number):
            def indicator():
                return HELPERS.read(desk.run/'shell-state.json')['switcher_ui']['desktop_indicator']
            if not check_number:
                return
            wait(lambda: indicator()['number'] == number, 'visible Dock workspace number '+number)
            if number:
                box = indicator()['number_box']
                assert box['visible'] and box['width'] > 0, box
                capture(desk.session['display'], desk.session['xauthority'], desk.run.parent/('space-'+number+'.png'),
                        desk.session['host_window'])

        check_indicator('')
        create_workspace(desk)
        check_indicator('2')
        desk.send('key', 'Super_L+Left')
        wait(lambda: active_workspace(1), 'return to Desktop 1')
        check_indicator('1')
    FOCUS_NOTES(desk, second, 2)
    desk.send('key', 'Super_L+Shift_L+Right')
    wait(lambda: window(second_id)['workspace'] == str(second_space) and not window(second_id)['visible'],
         'the second Notes window moves to the other desktop')
    assert active_workspace(first_space) and window(first_id)['workspace'] == str(first_space)
    if long_labels:
        scale = desk.state()['outputs'][0]['scale']
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                        str(round(320 * scale)), str(round(240 * scale))], env=desk.env, check=True, timeout=5)
        wait(lambda: (out := desk.state()['outputs'][0])['width'] == 320 and out['height'] == 240,
             'the private host presents the short 320×240 side Dock')
    elif compact:
        desk.send('windowsize', '--sync', desk.session['host_window'], 320, 360)
        wait(lambda: (out := desk.state()['outputs'][0])['width'] == 320 and out['height'] == 360,
             'desktop presents the compact viewport')

    menu, opened, _ = open_window_menu(desk.control, desk.run, first_id, desk.send)
    split = rows(menu, {one: first_label, two: second_label}, fully_visible=long_labels)
    screenshot = desk.run.parent/'workspace-labels.png'
    if long_labels:
        capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
    for window_id, item in split.items():
        label, row = item['workspace_geometry'], item['geometry']
        assert item['title'] == title and label['visible'] and not item['workspace_truncated'], item
        assert item['in_view'], item
        if long_labels:
            caption = item['title_geometry']
            assert item['workspace_stacked'] and caption['y'] + caption['height'] <= label['y'], item
        assert row['x'] < label['x'] < label['x'] + label['width'] <= row['x'] + row['width'] + .5, item
        assert row['y'] <= label['y'] < label['y'] + label['height'] <= row['y'] + row['height'] + .5, item
    accessibility.node(f'{title}, {first_label}', 'menu item', focused=True)
    desk.send('key', 'Down')
    wait(lambda: any(row['focused'] and row['in_view'] and row['window'] == two for row in menu()['items']),
         'the focused second window row is fully visible')
    remote_name = accessibility.node(f'{title}, {second_label}', 'menu item', focused=True)['name']
    capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
    record('same-title rows show distinct complete workspace labels with accessible names',
           opening=opened['opening'], menu_rows=split, focused_accessible_name=remote_name, screenshot=screenshot.name)
    desk.send('key', 'Return')
    wait(lambda: menu() is None and active_workspace(second_space) and window(second_id)['active'],
         'confirming the other desktop row activates the second Notes window')
    desk.send('type', '--clearmodifiers', '--', 'Second window only')
    NOTES.note_state(desk.run, second, 'Second window only', dirty=True, slot=2)
    NOTES.note_state(desk.run, first, '', dirty=False)
    record('the other desktop row activates and edits only the intended window')

    desk.send('key', 'Super_L+Shift_L+Left')
    wait(lambda: window(second_id)['workspace'] == str(first_space) and not window(second_id)['visible'],
         'both Notes windows return to their common desktop while the other stays active')
    menu, _, _ = open_window_menu(desk.control, desk.run, first_id, desk.send)
    rows(menu, {one: first_label, two: first_label})
    finish_menu(menu)
    activate_window_menu(desk.control, desk.run, first_id, desk.send)
    assert active_workspace(first_space)
    menu, _, _ = open_window_menu(desk.control, desk.run, first_id, desk.send)
    rows(menu, {one: '', two: ''})
    finish_menu(menu)
    record('workspace labels follow relocation and disappear on the common destination')


def exercise_minimized_recovery(desk, accessibility, cleanup, record, orca):
    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: desk.state()['outputs'][0]['scale'] == 1.5, 'desktop presents fractional scale')
    first = desk.open_app('Luma Notes', NOTES.APP, desktop_id=NOTES.DESKTOP)
    FOCUS_NOTES(desk, first, 1)
    NOTES.click_button(desk, first, 'newNoteWindow')
    second = wait(lambda: next((w for w in ROOTS(desk.control) if w['id'] != first['id']), None),
                  'second Notes window')
    assert first['pid'] == second['pid'] and first['title'] == second['title']
    FOCUS_NOTES(desk, second, 2)
    draft = 'Original draft on Desktop 2'
    desk.send('type', '--clearmodifiers', '--', draft)
    NOTES.note_state(desk.run, second, draft, dirty=True, slot=2)
    create_workspace(desk)
    desk.send('key', 'Super_L+Left')
    wait(lambda: desk.state()['workspaces']['active'] == '1', 'Desktop 1 is active')
    FOCUS_NOTES(desk, second, 2)
    desk.send('key', 'Super_L+Shift_L+Right')

    def window(original):
        return next(w for w in ROOTS(desk.control) if w['id'] == original['id'])

    wait(lambda: window(second)['workspace'] == '2' and window(first)['active'],
         'the original foreground window is on Desktop 1 and the draft is on Desktop 2')
    activate_window_menu(desk.control, desk.run, second['id'], desk.send, operation='minimize')

    def hidden():
        actual = window(second)
        return actual['workspace'] == '2' and actual['mapped'] and actual['minimized'] and not actual['visible']

    wait(hidden, 'the original draft remains mapped and minimized on Desktop 2')
    expected = f"{second['title']}, Desktop 2, Minimized"
    if orca:
        orca.start(key_echo=False)
        subscriptions = {'object:statechanged:focused', 'window:activate'}
        wait(lambda: subscriptions <= {value.casefold().replace('-', '').rstrip(':')
                                       for value in accessibility.request('registered_event_types')},
             'Orca has subscribed to actual focus and activation events')

    def focused_row(probe):
        checkpoint = orca.checkpoint() if orca else None
        menu, opened, _ = open_window_menu(desk.control, desk.run, first['id'], desk.send)
        assert len(opened['items']) == 2
        target = str(second['id'])

        def focused():
            return next((item for item in (menu() or {}).get('items', []) if item['focused']), None)

        row = wait(focused, 'a window row has focus')
        if row['window'] != target:
            if orca:
                orca.hear(checkpoint, f"{first['title']}, Desktop 1", exact=True)
                checkpoint = orca.checkpoint()
            desk.send('key', 'Down')
            row = wait(lambda: (item := focused()) and item['window'] == target and item,
                       'the minimized Desktop 2 window row has focus')
        assert row['title'] == f"↙ {second['title']}" and row['workspace_label'] == 'Desktop 2'
        node = wait(lambda: next((item for item in probe.snapshot() if item.get('role') == 'menu item'
                                  and {'focused', 'showing', 'visible'} <= set(item.get('states', []))), None),
                    'AT-SPI sees focus on the window row')
        speech = orca.hear(checkpoint, expected, exact=True) if orca else None
        return menu, opened['opening'], dict(name=node['name'], speech=speech)

    _, opening, before = focused_row(accessibility)
    accessibility.close()
    original, _, _, generation = wait(lambda: presented_shell(desk.control, desk.run),
                                      'the original Shell is presented')
    epoch = desk.control.epoch
    send_owned(original['shell_pid'], signal.SIGKILL)
    replacement, _, _, new_generation = wait(
        lambda: presented_shell(desk.control, desk.run, previous=original['shell_pid']), 'replacement Shell is presented', 20)
    assert replacement['shell_last_exit']['pid'] == original['shell_pid']
    assert replacement['shell_last_exit']['exit_code'] == -signal.SIGKILL
    assert replacement['compositor_pid'] == original['compositor_pid'] and desk.control.epoch == epoch
    assert int(new_generation) > int(generation) and hidden()
    assert desk.state()['workspaces']['active'] == '1' and window(first)['active']
    new_accessibility = Accessibility(replacement, desk.run)
    cleanup.callback(new_accessibility.close)
    menu, reopened, after = focused_row(new_accessibility)
    assert reopened != opening
    record('Shell replacement preserves the two original windows and the minimized row',
           before=dict(pid=original['shell_pid'], generation=generation, **before),
           after=dict(pid=replacement['shell_pid'], generation=new_generation, **after),
           window=second['id'], expected_name=expected)
    assert before['name'] == after['name'] == expected, (before['name'], after['name'], expected)

    desk.send('key', 'Return')

    def restored():
        actual = window(second)
        if (not menu() and desk.state()['workspaces']['active'] == '2' and actual['active']
                and actual['visible'] and not actual['minimized']
                and actual['id'] in desk.control.request('metrics')['presented_windows']):
            return actual

    actual = wait(restored, 'the original minimized window is restored and presented on Desktop 2')
    for field in ('pid', 'window_generation', 'x', 'y', 'width', 'height'):
        assert actual[field] == second[field], (field, actual[field], second[field])
    if desk.remote:
        lease = desk.control.request('remote_input_status')['remote_input']
        assert lease['phase'] == 'active' and lease['browser_lease'] == desk.remote.lease
    NOTES.note_state(desk.run, second, draft, dirty=True, slot=2)
    desk.send('key', 'End', 'type', '--clearmodifiers', '--', '!')
    NOTES.note_state(desk.run, second, draft+'!', dirty=True, slot=2)
    NOTES.note_state(desk.run, first, '', dirty=False)
    record('the new Dock restores and edits only the original minimized draft',
           window=actual['id'], pid=actual['pid'], workspace=actual['workspace'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--dock-position', choices=('left', 'bottom', 'right'), default='bottom')
    parser.add_argument('--scheme', choices=('light', 'dark'), default='light')
    parser.add_argument('--compact', action='store_true', help='resize the native host window to 320×360')
    parser.add_argument('--long-workspace-labels', action='store_true',
                        help='exercise two long saved desktop IDs in the short side Dock')
    parser.add_argument('--minimized-recovery', action='store_true',
                        help='verify the minimized window name across Shell replacement and real Dock restore')
    parser.add_argument('--orca-runtime', type=Path, help='also require synthesized speech in the recovery scenario')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.compact and args.remote_input:
        parser.error('--compact uses the native host window')
    if args.compact and args.minimized_recovery:
        parser.error('--compact uses the workspace label layout scenario')
    if args.long_workspace_labels and (args.dock_position == 'bottom' or args.compact or args.minimized_recovery):
        parser.error('--long-workspace-labels requires the side Dock label scenario')
    if args.orca_runtime and not args.minimized_recovery:
        parser.error('--orca-runtime requires --minimized-recovery')
    base = Path(tempfile.mkdtemp(prefix='dock-workspace-labels-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, checks=[], remote=args.remote_input, position=args.dock_position,
                  scheme=args.scheme, compact=args.compact, minimized_recovery=args.minimized_recovery,
                  long_workspace_labels=args.long_workspace_labels)
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    result['shell_sha256'] = hashlib.sha256((product/'shell/Shell.qml').read_bytes()).hexdigest()
    result['model_sha256'] = hashlib.sha256((product/'shell/main.py').read_bytes()).hexdigest()

    def record(name, **evidence):
        result['checks'].append(dict(name=name, **evidence))
        print(name, flush=True)

    try:
        with tempfile.TemporaryDirectory(prefix='luma-workspace-labels-') as directory:
            home, profile = (Path(directory)/name for name in ('home', 'profile'))
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            config = profile/'config/luma'
            config.mkdir(mode=0o700)
            write_private_json(config/'appearance.json',
                               dict(version=1, scheme=args.scheme, dock_position=args.dock_position))
            if args.long_workspace_labels:
                write_private_json(profile/'state/workspaces.json', dict(version=1, ids=[1, *LONG_WORKSPACES],
                                                                        active=1, next=LONG_WORKSPACES[-1] + 1))
            run = base/'session'
            with launch(run, home, profile, remote=args.remote_input, demo=False,
                        extra_args=('--profile', bundle['profile'] if bundle else 'release'),
                        extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1', 'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1',
                                   'GSETTINGS_BACKEND': 'memory'}) as (process, session), \
                    ControlClient(session['runtime']) as control, ExitStack() as cleanup:
                result['core'] = session['compositor_build']
                if bundle:
                    assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
                remote = RemoteInput(session, run, control) if args.remote_input else None
                if remote:
                    cleanup.callback(remote.close, control)
                accessibility = Accessibility(session, run)
                cleanup.callback(accessibility.close)
                desk = HELPERS.Desktop(run, session, control, remote)
                if args.minimized_recovery:
                    orca = OrcaSpeech(args.orca_runtime, session, run) if args.orca_runtime else None
                    if orca:
                        cleanup.callback(orca.close)
                    exercise_minimized_recovery(desk, accessibility, cleanup, record, orca)
                else:
                    exercise(desk, accessibility, record, args.compact, args.long_workspace_labels, not bundle)
            assert process.returncode == 0
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
