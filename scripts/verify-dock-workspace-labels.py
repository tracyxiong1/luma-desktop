#!/usr/bin/env python3
"""Verify workspace labels for indistinguishable Notes windows in the real Dock menu."""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window_menu, open_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
RECOVERY = runpy.run_path(str(ROOT/'scripts/verify-notes-window-recovery.py'))
HELPERS, NOTES = RECOVERY['helpers'], RECOVERY['notes']
ROOTS, FOCUS_NOTES = RECOVERY['roots'], RECOVERY['focused']
Accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
create_workspace = runpy.run_path(str(ROOT/'scripts/verify-window-overview.py'))['create_workspace']


def exercise(desk, accessibility, record, compact):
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

    def rows(menu, expected):
        def matched():
            current = menu()
            if not current:
                return None
            items = {item['window']: item for item in current['items']}
            if {key: value.get('workspace_label', '') for key, value in items.items()} == expected:
                return items
        return wait(matched, f'the live menu labels are {expected}')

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

    create_workspace(desk)
    desk.send('key', 'Super_L+Left')
    wait(lambda: active_workspace(1), 'return to Desktop 1')
    FOCUS_NOTES(desk, second, 2)
    desk.send('key', 'Super_L+Shift_L+Right')
    wait(lambda: window(second_id)['workspace'] == '2' and not window(second_id)['visible'],
         'the second Notes window moves to Desktop 2')
    assert active_workspace(1) and window(first_id)['workspace'] == '1'
    if compact:
        desk.send('windowsize', '--sync', desk.session['host_window'], 320, 360)
        wait(lambda: (out := desk.state()['outputs'][0])['width'] == 320 and out['height'] == 360,
             'desktop presents the compact viewport')

    menu, opened, _ = open_window_menu(desk.control, desk.run, first_id, desk.send)
    split = rows(menu, {one: 'Desktop 1', two: 'Desktop 2'})
    for window_id, item in split.items():
        label, row = item['workspace_geometry'], item['geometry']
        assert item['title'] == title and item['in_view'] and label['visible'] and not item['workspace_truncated'], item
        assert row['x'] < label['x'] < label['x'] + label['width'] <= row['x'] + row['width'], item
        assert row['y'] <= label['y'] < label['y'] + label['height'] <= row['y'] + row['height'], item
    accessibility.node(f'{title}, Desktop 1', 'menu item', focused=True)
    desk.send('key', 'Down')
    wait(lambda: any(row['focused'] and row['window'] == two for row in menu()['items']), 'second window row gains focus')
    remote_name = accessibility.node(f'{title}, Desktop 2', 'menu item', focused=True)['name']
    screenshot = desk.run.parent/'workspace-labels.png'
    capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
    record('same-title rows show distinct complete workspace labels with accessible names',
           opening=opened['opening'], menu_rows=split, focused_accessible_name=remote_name, screenshot=screenshot.name)
    desk.send('key', 'Return')
    wait(lambda: menu() is None and active_workspace(2) and window(second_id)['active'],
         'confirming the Desktop 2 row activates the second Notes window')
    desk.send('type', '--clearmodifiers', '--', 'Second window only')
    NOTES.note_state(desk.run, second, 'Second window only', dirty=True, slot=2)
    NOTES.note_state(desk.run, first, '', dirty=False)
    record('the Desktop 2 row activates and edits only the intended window')

    desk.send('key', 'Super_L+Shift_L+Left')
    wait(lambda: window(second_id)['workspace'] == '1' and not window(second_id)['visible'],
         'both Notes windows return to Desktop 1 while Desktop 2 stays active')
    menu, _, _ = open_window_menu(desk.control, desk.run, first_id, desk.send)
    rows(menu, {one: 'Desktop 1', two: 'Desktop 1'})
    finish_menu(menu)
    activate_window_menu(desk.control, desk.run, first_id, desk.send)
    assert active_workspace(1)
    menu, _, _ = open_window_menu(desk.control, desk.run, first_id, desk.send)
    rows(menu, {one: '', two: ''})
    finish_menu(menu)
    record('workspace labels follow relocation and disappear on the common destination')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--dock-position', choices=('left', 'bottom', 'right'), default='bottom')
    parser.add_argument('--scheme', choices=('light', 'dark'), default='light')
    parser.add_argument('--compact', action='store_true', help='resize the native host window to 320×360')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.compact and args.remote_input:
        parser.error('--compact uses the native host window')
    base = Path(tempfile.mkdtemp(prefix='dock-workspace-labels-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, checks=[], remote=args.remote_input, position=args.dock_position,
                  scheme=args.scheme, compact=args.compact)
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
                exercise(HELPERS.Desktop(run, session, control, remote), accessibility, record, args.compact)
            assert process.returncode == 0
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
