#!/usr/bin/env python3
"""Copy a desktop icon into Files using real native or authenticated RFB input."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import time

from control_client import ControlClient
from file_clipboard_formats import DESKTOP_COPY, GNOME_FILES, URI_LIST
from selection_fixture import SelectionFixture, build_client
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
FILES = 'org.luma.Files'
APPLICATION = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS = APPLICATION['helpers']
ICONS = runpy.run_path(str(ROOT/'scripts/verify-desktop-items-keyboard.py'))
FOCUSED, PANE = ICONS['focused'], ICONS['pane']


def exercise(base, home, desk, fixture, actor, record):
    desktop = home/'Desktop'
    destination = home/'Destination'
    raw = desktop/os.fsdecode(b'raw-\xff.txt')
    payload = b'copied from Desktop\x00\n'
    raw.write_bytes(payload)
    folder = desktop/'Album folder'
    folder.mkdir()
    (folder/'nested.txt').write_text('original tree', encoding='utf-8')
    alias = desktop/'Link to album'
    alias.symlink_to(folder.name, target_is_directory=True)
    stale = desktop/'Stale source.txt'
    stale.write_text('original before replacement', encoding='utf-8')

    def files_state():
        return APPLICATION['files_state'](desk.run)

    def generation():
        return desk.control.request('metrics')['clipboard_generation']

    files = desk.open_app('Files', FILES)
    APPLICATION['expect_tabs'](desk.run, [home], 0)
    APPLICATION['navigate'](desk, destination)
    APPLICATION['expect_tabs'](desk.run, [destination], 0)

    def files_active():
        window = desk.window(FILES)
        return window if window and window['id'] == files['id'] and window['active'] else None

    def focus_files():
        window = wait(files_active, 'the original Files window is active')
        desk.click(window, files_state()['ui']['listing'])
        wait(lambda: files_state()['ui']['listingFocused'], 'Files destination list is focused')

    def copy_focused(name, prefix):
        desk.send('key', 'Super_L+F3')
        wait(lambda: PANE(desk)['panel'] == 'desktop_items' and PANE(desk)['return_window'] == files['id'],
             'Files lends focus to the actual desktop icons')
        desk.send('key', 'Home', 'type', '--clearmodifiers', '--', prefix)
        wait(lambda: FOCUSED(desk, name), 'the desired icon has native keyboard focus')
        before = generation()
        desk.send('key', 'ctrl+c')
        wait(lambda: generation() != before, 'Ctrl+C publishes a new clipboard selection')
        actor.node('Copied 1 item.', 'label')
        desk.send('key', 'Escape')
        wait(lambda: not PANE(desk)['active'] and files_active(), 'focus returns to Files')

    def paste(expect):
        focus_files()
        previous = {batch['id'] for batch in files_state()['batches']}
        desk.send('key', 'ctrl+v')
        return wait(lambda: next((batch for batch in files_state()['batches']
                                  if batch['id'] not in previous and batch['counts'] == expect), None),
                    f'the real paste finishes with {expect}')

    # The desktop name formatter renders the invalid byte as a replacement glyph.
    copy_focused(os.fsencode(raw.name).decode('utf-8', 'replace'), 'raw')
    copied = paste({'completed': 1})
    assert (destination/raw.name).read_bytes() == payload == raw.read_bytes()
    assert (destination/raw.name).stat().st_ino != raw.stat().st_ino
    record('Ctrl+C and Ctrl+V copy exact file bytes across Shell and Files', uri=raw.as_uri(), batch=copied['id'])

    probe = wait(lambda: desk.window('org.luma.SelectionProtocol'), 'independent Wayland clipboard client')
    activate_window_menu(desk.control, desk.run, probe['id'], desk.send)
    mime = fixture.wait(lambda value: value if {URI_LIST, GNOME_FILES, DESKTOP_COPY} <= set(value.get('mimes', ())) else None,
                        'the desktop selection exposes standard clipboard formats')
    for index, (kind, expected) in enumerate(((URI_LIST, raw.as_uri()+'\r\n'), (GNOME_FILES, 'copy\n'+raw.as_uri()))):
        data = base/f'payload-{index}.txt'
        fixture.command('receive', kind, data, 0)
        fixture.wait(lambda value: value['receive']['eof'], f'external client reads all of {kind}')
        assert data.read_bytes() == expected.encode('ascii')
    record('an independent Wayland client reads the exact standard URI and GNOME copy offers', mimes=mime['mimes'])

    activate_window_menu(desk.control, desk.run, files['id'], desk.send)
    copy_focused(folder.name, 'album')
    tree = paste({'completed': 1})
    assert (destination/folder.name/'nested.txt').read_text() == 'original tree'
    record('an icon copy sends a directory tree into the chosen Files folder', batch=tree['id'])

    surface = wait(lambda: ICONS['desktop_items'].panel(desk, 'desktop_items'), 'desktop icons are mapped')
    row = wait(lambda: ICONS['desktop_items'].row(desk, alias.name), 'the folder link icon is visible')
    offset = surface['geometry_offset']
    x, y = (round(surface['x'] - offset['x'] + row['x'] + row['width']/2),
            round(surface['y'] - offset['y'] + row['y'] + row['height']/2))
    desk.send('mousemove', x, y, 'click', 3)
    actor.node('Copy Item', 'menu item')

    def menu_geometry():
        rect = desk.control.request('metrics')['shell_popup_geometry']
        return rect if rect and rect['width'] > 1 and rect['height'] > 1 else None

    menu = wait(menu_geometry, 'the native menu has its actual size')
    before = generation()
    desk.send('mousemove', round(menu['x'] + menu['width']/2), round(menu['y'] + menu['height']*3.5/5), 'click', 1)
    wait(lambda: generation() != before and not menu_geometry() and files_active(),
         'right-click Copy Item publishes and closes the menu')
    linked = paste({'completed': 1})
    assert (destination/alias.name).readlink() == Path(folder.name)
    record('the pointer menu copies the selected symlink entry', batch=linked['id'])

    copy_focused(stale.name, 'stale')
    stale.rename(home/'original stale item.txt')
    stale.write_text('replacement was never selected', encoding='utf-8')
    failed = paste({'failed': 1})
    wait(lambda: 'selected item changed' in files_state()['task_message'], 'Files reports the captured source identity changed')
    assert not (destination/stale.name).exists()
    assert stale.read_text() == 'replacement was never selected'
    record('Files rejects a same-name replacement from an older desktop copy', batch=failed['id'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'desktop-file-copy-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    (home/'Desktop').mkdir(mode=0o700, parents=True)
    (home/'Destination').mkdir()
    lease = SessionProfile(profile)
    try:
        (Path(lease.environment()['XDG_CONFIG_HOME'])/'show-desktop-items').write_text('1\n')
    finally:
        lease.close()
    sources = ('files/file_clipboard.py', 'scripts/file_clipboard_formats.py', 'scripts/verify-desktop-file-copy.py',
               'shell/desktop_items.py', 'shell/DesktopItemsWindow.qml', 'files/file_queue.py', 'files/task_worker.py')
    result = dict(passed=False, remote_input=args.remote_input, checks=[],
                  sources={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        binary = build_client(base/'build')
        flags = dict(QT_LINUX_ACCESSIBILITY_ALWAYS_ON='1', GSETTINGS_BACKEND='memory')
        with HELPERS.launch(run, home, profile, remote=args.remote_input, demo=False, extra_env=flags,
                            extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            result['core'] = session['compositor_build']['sha256']
            client = RemoteInput(session, run, control) if args.remote_input else None
            actor = None
            try:
                actor = ICONS['accessibility'].Accessibility(session, run)
                wait(lambda: actor.request('locate'), 'actual Shell accessibility bus')
                with SelectionFixture(binary, session, run) as fixture:
                    exercise(base, home, HELPERS.Desktop(run, session, control, client), fixture, actor, record)
            finally:
                if actor:
                    actor.close()
                if client:
                    client.close(control)
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
