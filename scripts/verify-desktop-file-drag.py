#!/usr/bin/env python3
"""Exercise desktop icon drags through Files and the running Files Dock entry."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import time
import traceback

from control_client import ControlClient
from session_profile import SessionProfile
from validation import wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
COPY = runpy.run_path(str(ROOT/'scripts/verify-desktop-file-copy.py'))
APPLICATION, HELPERS, ICONS = (COPY[name] for name in ('APPLICATION', 'HELPERS', 'ICONS'))
DESKTOP = ICONS['desktop_items']
FILES = COPY['FILES']


def exercise(home, desk, record):
    desktop, destination = home/'Desktop', home/'Destination'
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

    if desk.remote:
        wait(lambda: {stale.name, original_stale.name} <= {row['name'] for row in ICONS['grid'](desk)['rows']},
             'the refreshed desktop listing contains both the renamed item and its replacement')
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'desktop-file-drag-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    (home/'Desktop').mkdir(mode=0o700, parents=True)
    (home/'Destination').mkdir()
    result = dict(passed=False, remote_input=args.remote_input, checks=[])

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        lease = SessionProfile(profile)
        try:
            (Path(lease.environment()['XDG_CONFIG_HOME'])/'show-desktop-items').write_text('1\n')
        finally:
            lease.close()
        sources = ('shell/DesktopItemsWindow.qml', 'shell/desktop_items.py', 'shell/Shell.qml', 'shell/content_open.py',
                   'files/Files.qml', 'files/tasks.py', 'files/file_queue.py', 'scripts/file_clipboard_formats.py',
                   'scripts/content_open_worker.py', 'scripts/verify-desktop-file-drag.py')
        result['sources'] = {name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in sources}
        with HELPERS.launch(run, home, profile, remote=args.remote_input, demo=False,
                            extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            result['core'] = session['compositor_build']['sha256']
            client = RemoteInput(session, run, control) if args.remote_input else None
            desk = HELPERS.Desktop(run, session, control, client)
            try:
                exercise(home, desk, record)
            finally:
                if desk.remote:
                    desk.remote.close(control)
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')
        print(base, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
