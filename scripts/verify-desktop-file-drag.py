#!/usr/bin/env python3
"""Exercise file drags between the desktop, Files and the running Files Dock entry."""
import argparse
import json
import os
from pathlib import Path
import runpy
import time
import traceback

from control_client import ControlClient
from session_profile import SessionProfile
from validation import record_bundle_seal, source_digests, upstream_qt_mappings, verification_root, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
COPY = runpy.run_path(str(ROOT/'scripts/verify-desktop-file-copy.py'))
APPLICATION, HELPERS, ICONS = (COPY[name] for name in ('APPLICATION', 'HELPERS', 'ICONS'))
DESKTOP = ICONS['desktop_items']
FILES = COPY['FILES']


def modified_move(desk, surface, files, start, target, key, drag_visible):
    """Selection modifiers belong to the original desktop press, even with Files focused."""
    modifier = {'Control_L': 'ctrl', 'Shift_L': 'shift'}[key]

    def sample(window, down, held):
        state = desk.control.request('metrics')
        mods = state['keyboard_modifiers']
        if (state['pointer_window'] == window['id']
                and state['pointer_buttons_pressed'] == state['pointer_internal_pressed_count'] == int(down)
                and all(mods[name] == (held and name == modifier) for name in ('ctrl', 'shift', 'alt', 'logo'))):
            return state

    def focused():
        window = desk.window(FILES)
        return window and window['active'] and (window['id'], window['pid']) == (files['id'], files['pid'])

    desk.send('mousemove', *start)
    before = wait(lambda: sample(surface, False, False), 'pointer over the desktop icon without modifiers')
    assert focused() and not drag_visible()
    try:
        desk.send('keydown', key)
        wait(lambda: sample(surface, False, True), f'{key} held with Files focused')
        try:
            desk.send('mousedown', 1)
            pressed = wait(lambda: sample(surface, True, True), 'the modified primary press reaches the desktop')
            press = pressed['shell_input']['last']
            assert press and press['gesture'] and pressed['shell_input']['issued'] > before['shell_input']['issued']
            desk.send('mousemove', start[0] - 25, start[1], 'mousemove', *target)
            wait(lambda: sample(files, True, True), 'held motion crosses the drag threshold into the Files list')
            assert focused() and not drag_visible(), f'{key} unexpectedly started a desktop drag'
        finally:
            desk.send('mouseup', 1)
        lifted = wait(lambda: sample(files, False, True), 'the pointer is up while the modifier is still held')
        assert lifted.get('file_drag_outcome') == before.get('file_drag_outcome'), f'{key} reached native drop'
        release = lifted['shell_input']['last']
        assert release and int(press['receipt']) < int(release['receipt'])
        assert all(edge['kind'] == 'button' and edge['code'] == 0x110 and edge['state'] == bit
                   for edge, bit in ((press, 1), (release, 0)))
        assert all(press[field] == release[field]
                   for field in ('gesture', 'feed', 'surface', 'source', 'shell_generation'))
    finally:
        desk.send('keyup', key)
    after = wait(lambda: sample(files, False, False), 'the original modifier and primary button are released')
    assert focused() and not drag_visible() and not after['pointer_grabbed']
    assert after.get('file_drag_outcome') == before.get('file_drag_outcome')
    assert after['clipboard_generation'] == before['clipboard_generation']


def exercise(home, desktop, desk, record, *, multi=False, files_focused_selection=False, modified_drag=False):
    destination = home/'Destination'
    raw = desktop/os.fsdecode(b'raw-\xff.txt')
    raw.write_bytes(b'native desktop drag\x00\n')
    album = desktop/'Album'
    album.mkdir()
    (album/'picture.txt').write_text('original tree', encoding='utf-8')
    alias = desktop/'Album link'
    alias.symlink_to(album.name, target_is_directory=True)
    stale = desktop/'Stale item.txt'
    stale.write_text('captured source', encoding='utf-8')
    drop_folder = destination/'Drop folder'
    drop_folder.mkdir()

    files_window = desk.open_app('Files', FILES)
    APPLICATION['expect_tabs'](desk.run, [home], 0)
    APPLICATION['navigate'](desk, destination)
    APPLICATION['expect_tabs'](desk.run, [destination], 0)

    def files():
        return APPLICATION['files_state'](desk.run)

    def ui():
        return files()['ui']

    def metrics():
        return desk.control.request('metrics')

    def point(window, box, *, y_fraction=.5):
        offset = window['geometry_offset']
        scale = desk.state()['outputs'][0]['scale']
        return (round((window['x'] - offset['x'] + box['x'] + box['width']/2) * scale),
                round((window['y'] - offset['y'] + box['y'] + box['height']*y_fraction) * scale))

    def list_point():
        return point(desk.window(FILES), ui()['listing'], y_fraction=.75)

    def drag_active():
        return bool(ICONS['grid'](desk).get('drag_active'))

    def start_drag(source, target, highlighted):
        name = os.fsencode(source.name).decode('utf-8', 'replace')
        surface = wait(lambda: DESKTOP.panel(desk, 'desktop_items'), 'desktop icons are mapped')
        row = wait(lambda: DESKTOP.row(desk, name), 'the exact source icon is visible')
        x, y = point(surface, row)
        desk.send('mousemove', x, y)
        wait(lambda: metrics()['pointer_window'] == surface['id'], 'the actual pointer is over the desktop icons')
        desk.send('mousedown', 1)
        try:
            wait(lambda: metrics()['pointer_buttons_pressed'] == 1, 'the source press reaches the compositor')
            desk.send('mousemove', x - 25, y)
            wait(drag_active, 'the Shell starts a native desktop file drag')
            desk.send('mousemove', *target)
            wait(highlighted, 'the actual drop target highlights while the button is held')
        except BaseException:
            desk.send('key', 'Escape', 'mouseup', 1)
            raise

    def copy_highlighted():
        return ui().get('fileDropActive') and ui().get('fileDropMode') == 'copy'

    def settled():
        state = metrics()
        return not drag_active() and not copy_highlighted() and not state['pointer_grabbed'] and state['pointer_buttons_pressed'] == 0

    def batches():
        return {batch['id'] for batch in files()['batches']}

    def finish(expected):
        before = batches()
        desk.send('mouseup', 1)
        batch = wait(lambda: next((row for row in files()['batches']
                                  if row['id'] not in before and row['counts'] == expected), None),
                     f'Files reports a new batch with {expected}')
        wait(settled, 'the native drop ends and releases the pointer')
        return batch['id']

    def desktop_location():
        return next((row for row in ui()['visiblePlaces'] if row['path'] == str(desktop)), None)

    def wait_for_files():
        return wait(lambda: not files()['busy'] and not files()['task_busy']
                    and files()['generation'] == ui()['generation'], 'the Files listing and queue are current')

    def drag_to_desktop(source, mode):
        wait_for_files()
        row = wait(lambda: next((row for row in ui()['visibleRows'] if row['name'] == source.name), None),
                   'the source row in Files is visible')
        window = desk.window(FILES)
        x, y = point(window, row['geometry'])
        location = wait(desktop_location, 'the configured desktop is a visible Files location')
        desk.send('mousemove', x, y)
        wait(lambda: metrics()['pointer_window'] == window['id'], 'the pointer reaches the source Files window')
        if mode == 'move':
            desk.send('keydown', 'Shift_L')
        desk.send('mousedown', 1, 'sleep', .06, 'mousemove', x + 25, y)
        wait(lambda: ui()['fileDragActive'], 'Files starts the native file drag')
        target_x, target_y = point(window, location['geometry'])
        desk.send('mousemove', target_x, target_y, 'sleep', .08, 'mousemove', target_x + 2, target_y)
        wait(lambda: (row := desktop_location()) and row['mode'] == mode, f'Desktop highlights the {mode} drop')

    def finish_move(expected):
        try:
            return finish(expected)
        finally:
            desk.send('keyup', 'Shift_L')

    def select_with_files_focused():
        def expect_selection(paths):
            expected = [path.as_uri() for path in paths]
            view = wait(lambda: (current := ICONS['grid'](desk)).get('selection') == expected
                        and current, f'the desktop selection is {expected}')
            window = desk.window(FILES)
            assert window['id'] == files_window['id'] and window['active'], window
            assert not ICONS['pane'](desk)['active'] and not view['native_focused'], view

        def modified_click(key, name):
            desk.send('keydown', key)
            try:
                DESKTOP.click_item(desk, name, repeat=1)
            finally:
                desk.send('keyup', key)

        DESKTOP.click_item(desk, album.name, repeat=1)
        expect_selection([album])
        surface = DESKTOP.panel(desk, 'desktop_items')
        raw_name = os.fsencode(raw.name).decode('utf-8', 'replace')
        raw_row = wait(lambda: DESKTOP.row(desk, raw_name), 'the raw-byte desktop icon is visible')
        x, y = point(surface, raw_row)
        desk.send('keydown', 'Control_L', 'mousemove', x, y, 'mousedown', 1)
        try:
            wait(lambda: metrics()['pointer_buttons_pressed'] == 1 and metrics()['keyboard_ctrl'],
                 'the desktop press arrives with Control held')
            desk.send('keyup', 'Control_L')
            wait(lambda: not metrics()['keyboard_ctrl'], 'Control is released before the pointer button')
        finally:
            desk.send('keyup', 'Control_L', 'mouseup', 1)
        expect_selection([album, raw])
        record('the desktop click uses Control from its press while Files retains keyboard focus')

        DESKTOP.click_item(desk, album.name, repeat=1)
        expect_selection([album])
        modified_click('Shift_L', stale.name)
        expect_selection([album, alias, raw, stale])
        record('Shift click selects the visible range without borrowing Files keyboard focus')

        desk.send('keydown', 'Control_L')
        try:
            DESKTOP.click_item(desk, alias.name, repeat=1)
            expect_selection([album, raw, stale])
            desk.send('click', 1)
        finally:
            desk.send('keyup', 'Control_L')
        expect_selection([album, alias, raw, stale])
        APPLICATION['expect_tabs'](desk.run, [destination], 0)
        record('two rapid Control clicks remove and re-add the item without opening it')

        if modified_drag:
            build = desk.session['shell_qt_build']
            mapped = upstream_qt_mappings(surface['pid'], Path(build['receipt_library']).parent)
            record('the desktop icon process uses the selected Shell Qt libraries',
                   pid=surface['pid'], libraries=sorted(mapped), build_manifest_sha256=build['build_manifest_sha256'],
                   source_lock_sha256=build['source_lock_sha256'], protocol_sha256=build['protocol_sha256'])
            before = batches()
            contents = set(destination.iterdir())
            for key in ('Control_L', 'Shift_L'):
                current = wait(lambda: DESKTOP.panel(desk, 'desktop_items'), 'the desktop is mapped')
                assert (current['id'], current['pid']) == (surface['id'], surface['pid'])
                row = wait(lambda: DESKTOP.row(desk, raw_name), 'the original source icon is still visible')
                modified_move(desk, current, files_window, point(current, row), list_point(), key,
                              lambda: drag_active() or ui().get('fileDropActive'))
                assert batches() == before and set(destination.iterdir()) == contents
                record(f'{key} held over the desktop icon does not start a file drop into the focused Files list')

        DESKTOP.click_item(desk, album.name, repeat=1)
        expect_selection([album])
        modified_click('Control_L', raw_name)
        expect_selection([album, raw])

    locations = files()['places']
    assert [row['path'] for row in locations if row['label'] == 'Desktop'] == [str(desktop)], locations
    assert not any(row['path'] == str(home/'Desktop') for row in locations)
    desk.click(desk.window(FILES), wait(desktop_location, 'the configured Desktop shortcut is visible')['geometry'])
    APPLICATION['expect_tabs'](desk.run, [desktop], 0)
    wait(lambda: any(row['name'] == 'Album' for row in ui()['visibleRows']), 'Files displays the desktop folder contents')
    APPLICATION['navigate'](desk, destination)
    APPLICATION['expect_tabs'](desk.run, [destination], 0)
    record('the Desktop location opens the same custom XDG directory used by the actual desktop icons')

    if multi and not files_focused_selection:
        desk.send('key', 'Super_L+F3')
        wait(lambda: ICONS['pane'](desk)['panel'] == 'desktop_items'
             and ICONS['pane'](desk)['return_window'] == files_window['id'],
             'the Files window lends keyboard focus to the desktop icons')
        DESKTOP.click_item(desk, album.name, repeat=1)
        wait(lambda: ICONS['grid'](desk).get('selection') == [album.as_uri()], 'the first icon is selected')
        desk.send('keydown', 'Control_L')
        try:
            DESKTOP.click_item(desk, os.fsencode(raw.name).decode('utf-8', 'replace'), repeat=1)
        finally:
            desk.send('keyup', 'Control_L')
        wait(lambda: ICONS['grid'](desk).get('selection') == [album.as_uri(), raw.as_uri()],
             'both original icons are selected')
        desk.send('key', 'Escape')
        wait(lambda: not ICONS['pane'](desk)['active'] and desk.window(FILES)['active']
             and ICONS['grid'](desk).get('selection') == [album.as_uri(), raw.as_uri()],
             'the desktop group stays selected while keyboard focus returns to Files')
    if modified_drag:
        sequence = metrics().get('file_drag_outcome', {}).get('sequence', 0)
    if files_focused_selection:
        select_with_files_focused()
    if multi or files_focused_selection:
        clipboard = metrics()['clipboard_generation']
        start_drag(raw, list_point(), copy_highlighted)
        batch = finish({'completed': 2})
        if modified_drag:
            outcome = metrics()['file_drag_outcome']
            assert outcome['sequence'] == sequence + 1 and outcome['validated']
        assert (destination/album.name/'picture.txt').read_bytes() == (album/'picture.txt').read_bytes()
        assert (destination/raw.name).read_bytes() == raw.read_bytes()
        assert not (destination/alias.name).exists() and not (destination/stale.name).exists()
        assert metrics()['clipboard_generation'] == clipboard
        record('dragging a selected desktop icon copies the exact group into Files without using the clipboard',
               batch=batch)
        return

    to_copy = destination/'Copy to Desktop.txt'
    to_move = destination/'Move to Desktop.txt'
    to_copy.write_bytes(b'copy to desktop\x00')
    to_move.write_bytes(b'move to desktop\x00')
    original_inode = to_move.stat().st_ino
    clipboard = metrics()['clipboard_generation']
    drag_to_desktop(to_copy, 'copy')
    batch = finish({'completed': 1})
    copied = desktop/to_copy.name
    assert copied.read_bytes() == to_copy.read_bytes() and copied.stat().st_ino != to_copy.stat().st_ino
    wait(lambda: DESKTOP.row(desk, copied.name), 'the copied file appears as an actual desktop icon')
    APPLICATION['expect_tabs'](desk.run, [destination], 0)
    record('a Files drop on Desktop copies the original bytes and immediately appears on the desktop', batch=batch)

    drag_to_desktop(to_move, 'move')
    batch = finish_move({'completed': 1})
    moved = desktop/to_move.name
    assert not to_move.exists() and moved.stat().st_ino == original_inode
    wait(lambda: DESKTOP.row(desk, moved.name), 'the moved file appears on the desktop')
    undo = wait(lambda: (button := ui()['undoTask']) and button['enabled'] and button, 'Undo is enabled')
    desk.click(desk.window(FILES), undo)
    wait(lambda: to_move.exists() and not moved.exists(), 'Undo returns the moved file to Files')
    wait(lambda: not DESKTOP.row(desk, moved.name), 'the undone move leaves the desktop listing')
    assert to_move.stat().st_ino == original_inode and metrics()['clipboard_generation'] == clipboard
    record('Shift drop moves to Desktop and Undo restores the original inode and updates the icons', batch=batch)

    clipboard = metrics()['clipboard_generation']
    start_drag(raw, list_point(), copy_highlighted)
    batch = finish({'completed': 1})
    assert (destination/raw.name).read_bytes() == raw.read_bytes() == b'native desktop drag\x00\n'
    assert raw.stat().st_ino != (destination/raw.name).stat().st_ino
    assert metrics()['clipboard_generation'] == clipboard
    record('desktop drag copies a raw-byte filename and content into Files with clipboard unchanged', batch=batch)

    row = wait(lambda: next((row for row in ui()['visibleRows'] if row['name'] == drop_folder.name), None),
               'the Files destination folder row is visible')
    start_drag(album, point(desk.window(FILES), row['geometry']), copy_highlighted)
    batch = finish({'completed': 1})
    assert (drop_folder/album.name/'picture.txt').read_text() == 'original tree'
    assert not (destination/album.name).exists()
    record('desktop drag copies a directory tree into the highlighted Files folder row', batch=batch)

    before = batches()
    start_drag(alias, list_point(), copy_highlighted)
    desk.send('key', 'Escape')
    wait(lambda: not drag_active() and not copy_highlighted(), 'Escape cancels a highlighted drag before release')
    desk.send('mouseup', 1)
    wait(settled, 'cancelled desktop drag releases the pointer')
    assert batches() == before and not (destination/alias.name).exists()
    start_drag(alias, list_point(), copy_highlighted)
    batch = finish({'completed': 1})
    assert (destination/alias.name).readlink() == Path(album.name)
    record('Escape cancels without a batch and the next drag copies the original symlink', batch=batch)

    start_drag(stale, list_point(), copy_highlighted)
    original_stale = desktop/'Original drag item.txt'
    stale.rename(original_stale)
    stale.write_text('replacement', encoding='utf-8')
    batch = finish({'failed': 1})
    wait(lambda: 'selected item changed' in files()['task_message'], 'the worker refuses the replaced source')
    assert not (destination/stale.name).exists()
    record('Files refuses a same-name replacement after the desktop drag starts', batch=batch)

    wait(lambda: {stale.name, original_stale.name} <= {row['name'] for row in ICONS['grid'](desk)['rows']},
         'the refreshed desktop listing contains both the renamed item and its replacement')
    if desk.remote:
        before = batches()
        start_drag(stale, list_point(), copy_highlighted)
        terminal = desk.remote.close(desk.control)
        desk.remote = None
        wait(settled, 'retiring the RFB lease cancels the desktop drop and drains the pointer')
        assert terminal['phase'] == 'fenced' and batches() == before and not (destination/stale.name).exists()
        desk.remote = RemoteInput(desk.session, desk.run, desk.control)
        start_drag(stale, list_point(), copy_highlighted)
        batch = finish({'completed': 1})
        assert (destination/stale.name).read_text() == 'replacement'
        record('lease retirement cancels a held drag and a fresh lease can drag the replacement', batch=batch)

    def dock_button(*, highlighted=False):
        scene = DESKTOP.shell(desk).get('switcher_ui', {})
        return next((item for item in scene.get('dock_buttons', [])
                     if item['desktop_id'] == FILES+'.desktop' and item['geometry']['visible']
                     and (not highlighted or item['drop_active'])), None)

    def dock_point():
        surface = wait(lambda: DESKTOP.panel(desk, 'dock'), 'the Dock surface is mapped')
        return point(surface, wait(dock_button, 'the live Files Dock icon')['geometry'])

    start_drag(alias, dock_point(), lambda: dock_button(highlighted=True))
    original_album = desktop/'Original album'
    album.rename(original_album)
    album.mkdir()
    desk.send('mouseup', 1)

    def rejected_review():
        content = DESKTOP.shell(desk)['content_open']
        view = content['ui']
        if ('desktop drag target changed' in content['message'] and content['request']
                and view.get('request') == content['request'] and view.get('visible')):
            dialog = next((window for window in desk.state()['windows']
                           if window['shell_panel'] == 'content_dialog' and window['visible'] and window['buffer']), None)
            if dialog:
                return dialog, content

    dialog, review = wait(rejected_review, 'the visible Dock review reports the replaced directory target')
    assert review['handlers'] == []
    APPLICATION['expect_tabs'](desk.run, [destination], 0)
    desk.click(dialog, review['ui']['cancel'])
    wait(lambda: not DESKTOP.shell(desk)['content_open']['request'], 'the rejected Dock drop closes')
    wait(settled, 'the rejected Dock drop releases the pointer')
    record('the Shell Dock refuses an unchanged link whose target directory was replaced during drag')

    wait(lambda: {album.name, original_album.name} <= {row['name'] for row in ICONS['grid'](desk)['rows']},
         'the refreshed desktop listing contains both original and replacement folders')
    start_drag(album, dock_point(), lambda: dock_button(highlighted=True))
    desk.send('mouseup', 1)
    APPLICATION['expect_tabs'](desk.run, [destination, album], 1)
    assert desk.window(FILES)['id'] == files_window['id']
    wait(settled, 'the successful Dock drop releases the pointer')
    record('a fresh desktop directory drag opens a tab in the already running Files window')

    APPLICATION['navigate'](desk, destination)
    APPLICATION['expect_tabs'](desk.run, [destination, destination], 1)
    before = batches()
    drag_to_desktop(to_move, 'move')
    displaced = desktop.with_name('Displaced desk')
    desktop.rename(displaced)
    desktop.mkdir()
    desk.send('mouseup', 1, 'keyup', 'Shift_L')
    wait(lambda: 'drop destination folder changed' in files()['task_message'].lower(),
         'the queue refuses the replaced desktop folder')
    wait(settled, 'a refused drop releases the pointer')
    assert batches() == before
    assert to_move.stat().st_ino == original_inode
    assert not list(desktop.iterdir()) and not (displaced/to_move.name).exists()
    record('the Desktop location refuses a folder replaced while the drop is held')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--multi', action='store_true', help='drag the selected group to the actual Files list')
    selection.add_argument('--files-focused-selection', action='store_true',
                           help='select and drag from the desktop while Files retains keyboard focus')
    parser.add_argument('--modified-drag', action='store_true',
                        help='check that Ctrl and Shift suppress a desktop drag before the normal group copy')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.modified_drag and not args.files_focused_selection:
        parser.error('--modified-drag requires --files-focused-selection')
    base = verification_root(ROOT)/f'desktop-file-drag-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    (home/'Desktop').mkdir(mode=0o700, parents=True)
    desktop = home/'Workspace Desk'
    desktop.mkdir()
    (home/'Destination').mkdir()
    result = dict(passed=False, remote_input=args.remote_input, multi=args.multi or args.files_focused_selection,
                  checks=[])
    if args.files_focused_selection:
        result['files_focused_selection'] = True
    if args.modified_drag:
        result['modified_drag'] = True
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        lease = SessionProfile(profile)
        try:
            config = Path(lease.environment()['XDG_CONFIG_HOME'])
            (config/'show-desktop-items').write_text('1\n')
            (config/'user-dirs.dirs').write_text('XDG_DESKTOP_DIR="$HOME/Workspace Desk"\n')
        finally:
            lease.close()
        sources = ('shell/DesktopItemsWindow.qml', 'shell/desktop_items.py', 'shell/Shell.qml', 'shell/content_open.py',
                   'files/Files.qml', 'files/main.py', 'files/scan.py', 'files/tasks.py', 'files/file_queue.py',
                   'scripts/file_clipboard_formats.py',
                   'scripts/content_open_worker.py')
        result['sources'] = source_digests(ROOT, product, runtime=sources,
            drivers=('scripts/verify-desktop-file-drag.py', 'scripts/validation.py',
                     'scripts/verify-desktop-file-copy.py', 'scripts/validation_remote.py'))
        with launch(run, home, profile, remote=args.remote_input, demo=False,
                    extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            result['core'] = session['compositor_build']['sha256']
            if bundle:
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/bundle['profile']/'luma-compositor')
            client = RemoteInput(session, run, control) if args.remote_input else None
            desk = HELPERS.Desktop(run, session, control, client)
            try:
                exercise(home, desktop, desk, record, multi=args.multi,
                         files_focused_selection=args.files_focused_selection, modified_drag=args.modified_drag)
            finally:
                if desk.remote:
                    desk.remote.close(control)
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        if args.installed_bundle and args.modified_drag:
            record_bundle_seal(result, *args.installed_bundle, product, bundle)
        (base/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')
        print(base, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
