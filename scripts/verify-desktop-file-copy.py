#!/usr/bin/env python3
"""Copy or cut a desktop icon into Files with native or authenticated RFB input."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import time

from capture import capture
from control_client import ControlClient
from file_clipboard_formats import DESKTOP_COPY, DESKTOP_CUT, GNOME_FILES, KDE_CUT_SELECTION, URI_LIST
from selection_fixture import SelectionFixture, build_client
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
FILES = 'org.luma.Files'
APPLICATION = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS = APPLICATION['helpers']
ICONS = runpy.run_path(str(ROOT/'scripts/verify-desktop-items-keyboard.py'))
FOCUSED, PANE = ICONS['focused'], ICONS['pane']


def exercise(base, home, desk, fixture, actor, record, *, cut, chinese):
    desktop = home/'Desktop'
    destination = home/'Destination'
    raw = desktop/os.fsdecode(b'raw-\xff.txt')
    raw_label = os.fsencode(raw.name).decode('utf-8', 'replace')
    payload = b'copied from Desktop\x00\n'
    raw.write_bytes(payload)
    folder = desktop/'Album folder'
    folder.mkdir()
    (folder/'nested.txt').write_text('original tree', encoding='utf-8')
    alias = desktop/'Link to album'
    alias.symlink_to(folder.name, target_is_directory=True)
    stale = desktop/'Stale source.txt'
    stale.write_text('original before replacement', encoding='utf-8')
    private_format = DESKTOP_CUT if cut else DESKTOP_COPY
    notice = 'Cut 1 item.' if cut else 'Copied 1 item.'
    if chinese:
        notice = '已剪切 1 个项目。' if cut else '已拷贝 1 个项目。'
    operation = 'move' if cut else 'copy'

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

    def publish_focused(name, prefix):
        desk.send('key', 'Super_L+F3')
        wait(lambda: PANE(desk)['panel'] == 'desktop_items' and PANE(desk)['return_window'] == files['id'],
             'Files lends focus to the actual desktop icons')
        desk.send('key', 'Home', 'type', '--clearmodifiers', '--', prefix)
        wait(lambda: FOCUSED(desk, name), 'the desired icon has native keyboard focus')
        before = generation()
        desk.send('key', 'ctrl+x' if cut else 'ctrl+c')
        wait(lambda: generation() != before, 'the desktop shortcut publishes a new clipboard selection')
        actor.node(notice, 'label')
        desk.send('key', 'Escape')
        wait(lambda: not PANE(desk)['active'] and files_active(), 'focus returns to Files')

    def paste(expect):
        focus_files()
        previous = {batch['id'] for batch in files_state()['batches']}
        desk.send('key', 'ctrl+v')
        def settled():
            value = files_state()
            return not value['task_busy'] and next((
                batch for batch in value['batches']
                if batch['id'] not in previous and batch['operation'] == operation and batch['counts'] == expect
            ), None)
        return wait(settled, f'the real paste finishes with {expect}')

    def undo(batch):
        desk.click(wait(files_active, 'the original Files window remains active'), files_state()['ui']['undoTask'])
        wait(lambda: not files_state()['task_busy'] and any(
            row['id'] == batch['id'] and row['counts'] == {'undone': 1}
            for row in files_state()['batches']), 'Undo restores the original moved item')

    def icon_visible(name):
        return bool(ICONS['desktop_items'].row(desk, name))

    # The desktop name formatter renders the invalid byte as a replacement glyph.
    raw_inode = raw.stat().st_ino
    publish_focused(raw_label, 'raw')
    assert raw.read_bytes() == payload
    if cut:
        APPLICATION['navigate'](desk, desktop)
        APPLICATION['expect_tabs'](desk.run, [desktop], 0)
        focus_files()
        before = {batch['id'] for batch in files_state()['batches']}
        desk.send('key', 'ctrl+v')
        wait(lambda: 'already in this folder' in files_state()['task_message']
             and files_state()['ui']['pasteFiles']['enabled'], 'same-folder refusal retains the pending cut')
        assert raw.stat().st_ino == raw_inode and {batch['id'] for batch in files_state()['batches']} == before
        record('pasting a desktop cut into its original folder preserves the cut and the file')
        APPLICATION['navigate'](desk, destination)
        APPLICATION['expect_tabs'](desk.run, [destination], 0)

    probe = wait(lambda: desk.window('org.luma.SelectionProtocol'), 'independent Wayland clipboard client')
    activate_window_menu(desk.control, desk.run, probe['id'], desk.send)
    required = {URI_LIST, GNOME_FILES, KDE_CUT_SELECTION, private_format}
    mime = fixture.wait(lambda value: value if required <= set(value.get('mimes', ())) else None,
                        'the desktop selection exposes the file clipboard formats')
    action = 'cut' if cut else 'copy'
    payloads = ((URI_LIST, raw.as_uri()+'\r\n'), (GNOME_FILES, action+'\n'+raw.as_uri()),
                (KDE_CUT_SELECTION, '1' if cut else '0'))
    for index, (kind, expected) in enumerate(payloads):
        data = base/f'payload-{index}.txt'
        fixture.command('receive', kind, data, 0)
        fixture.wait(lambda value: value['receive']['eof'], f'external client reads all of {kind}')
        assert data.read_bytes() == expected.encode('ascii')
    record('an independent Wayland client reads the exact URI and GNOME and KDE actions after the desktop shortcut',
           mimes=mime['mimes'], action=action)

    activate_window_menu(desk.control, desk.run, files['id'], desk.send)
    raw_batch = paste({'completed': 1})
    result = destination/raw.name
    assert result.read_bytes() == payload
    if cut:
        assert not raw.exists() and result.stat().st_ino == raw_inode
        wait(lambda: not icon_visible(raw_label), 'the moved file disappears from the desktop')
        undo(raw_batch)
        assert raw.read_bytes() == payload and raw.stat().st_ino == raw_inode and not result.exists()
        wait(lambda: icon_visible(raw_label), 'Undo restores the original desktop icon')
        wait(lambda: not files_state()['ui']['pasteFiles']['enabled'], 'the accepted cut stays consumed after Undo')
        record('Ctrl+X and Ctrl+V move exact filename bytes once and Undo restores the original inode', uri=raw.as_uri())
    else:
        assert raw.read_bytes() == payload and result.stat().st_ino != raw_inode
        record('Ctrl+C and Ctrl+V copy exact file bytes across Shell and Files', uri=raw.as_uri(), batch=raw_batch['id'])

    publish_focused(folder.name, 'album')
    tree = paste({'completed': 1})
    assert (destination/folder.name/'nested.txt').read_text() == 'original tree'
    if cut:
        assert not folder.exists()
        wait(lambda: not icon_visible(folder.name), 'the moved folder disappears from the desktop')
        undo(tree)
        assert (folder/'nested.txt').read_text() == 'original tree' and not (destination/folder.name).exists()
        wait(lambda: icon_visible(folder.name), 'Undo restores the directory icon before opening a new menu')
    record('a desktop directory tree follows the selected clipboard operation', operation=operation, batch=tree['id'])

    surface = wait(lambda: ICONS['desktop_items'].panel(desk, 'desktop_items'), 'desktop icons are mapped')
    row = wait(lambda: ICONS['desktop_items'].row(desk, alias.name), 'the folder link icon is visible')
    offset = surface['geometry_offset']
    x, y = (round(surface['x'] - offset['x'] + row['x'] + row['width']/2),
            round(surface['y'] - offset['y'] + row['y'] + row['height']/2))
    desk.send('mousemove', x, y, 'click', 3)
    def menu_geometry():
        rect = desk.control.request('metrics')['shell_popup_geometry']
        return rect if rect and rect['width'] > 1 and rect['height'] > 1 else None

    menu = wait(menu_geometry, 'the native menu has its actual size')
    if chinese:
        for label in ('打开…', '拷贝路径', '拷贝文件 URL', '拷贝项目', '在文件管理器中显示…', '剪切项目'):
            actor.node(label, 'menu item')
        run_menu = desk.run/'desktop-menu-zh.png'
        capture(desk.session['display'], desk.session['xauthority'], run_menu,
                desk.session['host_window'])
        record('all six desktop commands expose Chinese accessible names', screenshot=run_menu.name)
    else:
        actor.node('Cut Item' if cut else 'Copy Item', 'menu item')
    before = generation()
    index = 5 if cut else 3
    alias_inode = alias.lstat().st_ino
    desk.send('mousemove', round(menu['x'] + menu['width']/2), round(menu['y'] + menu['height']*(index+.5)/6), 'click', 1)
    wait(lambda: generation() != before and not menu_geometry() and files_active(),
         'the right-click action publishes and closes the menu')
    linked = paste({'completed': 1})
    target_alias = destination/alias.name
    assert target_alias.readlink() == Path(folder.name)
    if cut:
        assert not alias.is_symlink() and target_alias.lstat().st_ino == alias_inode
        wait(lambda: not icon_visible(alias.name), 'moving the link removes its desktop icon')
        undo(linked)
        assert alias.readlink() == Path(folder.name) and alias.lstat().st_ino == alias_inode
        assert not target_alias.is_symlink()
        wait(lambda: icon_visible(alias.name), 'Undo restores the link icon')
    record('the pointer menu transfers the symlink entry itself', operation=operation, batch=linked['id'])

    publish_focused(stale.name, 'stale')
    stale.rename(home/'original stale item.txt')
    stale.write_text('replacement was never selected', encoding='utf-8')
    failed = paste({'failed': 1})
    wait(lambda: 'selected item changed' in files_state()['task_message'], 'Files reports the captured source identity changed')
    assert not (destination/stale.name).exists()
    assert stale.read_text() == 'replacement was never selected'
    record('Files rejects a same-name replacement from an older desktop clipboard selection', batch=failed['id'])


def exercise_selection(base, home, desk, fixture, actor, record, *, cut, chinese):
    desktop, destination = home/'Desktop', home/'Destination'
    folder = desktop/'Album'
    folder.mkdir()
    (folder/'nested.txt').write_bytes(b'the original nested contents')
    alias = desktop/'Link to album'
    alias.symlink_to(folder.name, target_is_directory=True)
    raw = desktop/os.fsdecode(b'raw-\xff.txt')
    raw.write_bytes(b'original raw filename\x00')
    last = desktop/'Z-other.txt'
    last.write_text('outside the selection', encoding='utf-8')
    entries = [folder, alias, raw]
    before = {path: path.lstat().st_ino for path in entries}
    uris = [path.as_uri() for path in entries]
    raw_label = os.fsencode(raw.name).decode('utf-8', 'replace')
    operation, marker = ('move', 'cut') if cut else ('copy', 'copy')
    private_format = DESKTOP_CUT if cut else DESKTOP_COPY

    def selected():
        return ICONS['grid'](desk).get('selection')

    def files_state():
        return APPLICATION['files_state'](desk.run)

    def generation():
        return desk.control.request('metrics')['clipboard_generation']

    def click_icon(path, modifier=None):
        name = os.fsencode(path.name).decode('utf-8', 'replace')
        surface = wait(lambda: ICONS['desktop_items'].panel(desk, 'desktop_items'), 'the desktop icon surface')
        box = wait(lambda: ICONS['desktop_items'].row(desk, name), 'the actual icon is visible: '+name)
        if modifier:
            desk.send('keydown', modifier)
        try:
            desk.click(surface, box)
        finally:
            if modifier:
                desk.send('keyup', modifier)

    files = desk.open_app('Files', FILES)
    APPLICATION['expect_tabs'](desk.run, [home], 0)
    APPLICATION['navigate'](desk, destination)
    APPLICATION['expect_tabs'](desk.run, [destination], 0)

    def enter_grid():
        desk.send('key', 'Super_L+F3')
        wait(lambda: PANE(desk)['panel'] == 'desktop_items' and PANE(desk)['return_window'] == files['id'],
             'the Files window lends focus to the desktop icons')

    def paste(expected):
        window = wait(lambda: (window := desk.window(FILES)) and window['active'] and window, 'Files receives focus')
        desk.click(window, files_state()['ui']['listing'])
        wait(lambda: files_state()['ui']['listingFocused'], 'the Files destination list has focus')
        previous = {batch['id'] for batch in files_state()['batches']}
        desk.send('key', 'ctrl+v')
        return wait(lambda: next((batch for batch in files_state()['batches']
                                  if batch['id'] not in previous and batch['operation'] == operation
                                  and batch['counts'] == expected), None), 'the actual group paste settles')

    # The Files window still owns the keyboard. The desktop button event
    # alone must describe a Command-click, including a second click while held.
    click_icon(folder)
    wait(lambda: selected() == [folder.as_uri()], 'the first desktop item is selected')
    desk.send('keydown', 'Super_L')
    try:
        click_icon(raw)
        wait(lambda: selected() == [folder.as_uri(), raw.as_uri()], 'Command-click adds a nonadjacent icon')
        click_icon(last)
        wait(lambda: selected() == [folder.as_uri(), raw.as_uri(), last.as_uri()], 'held Command adds a third icon')
        click_icon(raw)
        wait(lambda: selected() == [folder.as_uri(), last.as_uri()], 'Command-click removes an icon')
    finally:
        desk.send('keyup', 'Super_L')
    assert desk.window(FILES)['active']
    enter_grid()
    desk.send('key', 'Home')
    wait(lambda: FOCUSED(desk, folder.name), 'Home selects the first desktop icon')
    desk.send('keydown', 'Super_L')
    try:
        click_icon(raw)
        wait(lambda: selected() == [folder.as_uri(), raw.as_uri()], 'Command-click with desktop keyboard focus')
        before_copy = generation()
        desk.send('key', 'c')
        wait(lambda: generation() != before_copy, 'Command held across click and copy')
    finally:
        desk.send('keyup', 'Super_L')
    desk.send('key', 'Super_L+a')
    wait(lambda: selected() == [*uris, last.as_uri()], 'Command+A selects the displayed icons')
    before_copy = generation()
    desk.send('key', 'Super_L+c')
    wait(lambda: generation() != before_copy, 'Command+C publishes the selection')
    desk.send('key', 'Home')
    wait(lambda: selected() == [folder.as_uri()], 'plain navigation replaces the group')
    desk.send('key', 'ctrl+End')
    wait(lambda: FOCUSED(desk, last.name) and selected() == [folder.as_uri()],
         'Control navigation moves focus without replacing the selection')
    desk.send('key', 'ctrl+space')
    wait(lambda: selected() == [folder.as_uri(), last.as_uri()], 'Control+Space adds the focused icon')
    desk.send('key', 'ctrl+a')
    wait(lambda: selected() == [*uris, last.as_uri()], 'Control+A selects the displayed icons')
    desk.send('key', 'ctrl+space')
    wait(lambda: selected() == uris, 'Control+Space can also remove the focused icon')
    click_icon(last, 'Control_L')
    wait(lambda: selected() == [*uris, last.as_uri()], 'Control-click adds the last icon')
    click_icon(last, 'Control_L')
    wait(lambda: selected() == uris, 'Control-click removes the last icon')
    click_icon(folder)
    wait(lambda: selected() == [folder.as_uri()], 'an ordinary click starts a fresh selection')
    click_icon(raw, 'Shift_L')
    wait(lambda: selected() == uris and FOCUSED(desk, raw_label), 'Shift-click selects the range in visual order')
    wait(lambda: actor.request('retarget', pid=desk.session['shell_pid']), 'the actual desktop accessibility tree')
    actor.node(raw_label, 'push button', selected=True)
    actor.node(folder.name, 'push button', selected=True)
    record('Command and Control select items without taking Files focus, and expose the group to accessibility')

    previous_generation = generation()
    if cut:
        desk.send('key', 'ctrl+x')
    else:
        desk.send('key', 'shift+F10')
        actor.node('拷贝所选项目' if chinese else 'Copy Items', 'menu item', focused=True)
        desk.send('key', 'Return')
    wait(lambda: generation() != previous_generation, 'the full desktop selection is published')
    notice = 'Cut 3 items.' if cut else 'Copied 3 items.'
    if chinese:
        notice = '已剪切 3 个项目。' if cut else '已拷贝 3 个项目。'
    actor.node(notice, 'label')
    desk.send('key', 'Escape')
    wait(lambda: not PANE(desk)['active'] and desk.window(FILES)['active'], 'desktop selection returns focus to Files')

    probe = wait(lambda: desk.window('org.luma.SelectionProtocol'), 'an independent Wayland client')
    activate_window_menu(desk.control, desk.run, probe['id'], desk.send)
    required = {URI_LIST, GNOME_FILES, KDE_CUT_SELECTION, private_format}
    fixture.wait(lambda current: required <= set(current.get('mimes', ())), 'the complete clipboard formats are available')
    for kind, expected in (
        (URI_LIST, ('\r\n'.join(uris)+'\r\n').encode('ascii')),
        (GNOME_FILES, ('\n'.join([marker, *uris])).encode('ascii')),
        (KDE_CUT_SELECTION, b'1' if cut else b'0'),
        (private_format, None),
    ):
        receipt = base/f'multi-payload-{kind.split("/")[-1]}.bin'
        fixture.command('receive', kind, receipt, 0)
        fixture.wait(lambda value: value['receive']['eof'], 'read the entire group clipboard payload')
        data = receipt.read_bytes()
        if expected is None:
            binding = json.loads(data)
            assert binding['version'] == 2 and [entry['uri'] for entry in binding['entries']] == uris
            assert [entry['identity']['ino'] for entry in binding['entries']] == [before[path] for path in entries]
        else:
            assert data == expected
    record('an independent client reads every selected file URI, action marker and captured inode in order')

    activate_window_menu(desk.control, desk.run, files['id'], desk.send)
    batch = paste({'completed': 3})
    assert (destination/folder.name/'nested.txt').read_bytes() == b'the original nested contents'
    assert (destination/alias.name).is_symlink() and (destination/alias.name).readlink() == Path(folder.name)
    assert (destination/raw.name).read_bytes() == b'original raw filename\x00'
    assert last.read_text() == 'outside the selection' and not (destination/last.name).exists()
    if cut:
        assert all(not os.path.lexists(path) and (destination/path.name).lstat().st_ino == before[path] for path in entries)
    else:
        assert all(path.lstat().st_ino == before[path] and (destination/path.name).lstat().st_ino != before[path]
                   for path in entries)
    record('one file task batch transfers the selected folder, link and raw-byte file name', batch=batch['id'])

    first, stale = (desktop/name for name in ('Fresh item.txt', 'Stale item.txt'))
    first.write_bytes(b'original fresh file')
    stale.write_bytes(b'original stale file')
    enter_grid()
    click_icon(first)
    click_icon(stale, 'Control_L')
    wait(lambda: selected() == [first.as_uri(), stale.as_uri()], 'both pending items are selected')
    previous_generation = generation()
    desk.send('key', 'ctrl+x' if cut else 'ctrl+c')
    wait(lambda: generation() != previous_generation, 'the original two fresh identities are offered')
    desk.send('key', 'Escape')
    replacement = desktop/'unselected replacement'
    replacement.write_bytes(b'unselected replacement file')
    replacement.replace(stale)
    partial = paste({'completed': 1, 'failed': 1})
    assert (destination/first.name).read_bytes() == b'original fresh file'
    assert stale.read_bytes() == b'unselected replacement file' and not (destination/stale.name).exists()
    record('a same-name substitution rejects only that member of the original desktop group', batch=partial['id'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--chinese', action='store_true')
    parser.add_argument('--cut', action='store_true')
    parser.add_argument('--multi', action='store_true', help='exercise desktop group selection and transfer')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    label = 'cut' if args.cut else 'copy'
    base = ROOT/'.local/verification'/f'desktop-file-{label}-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    (home/'Desktop').mkdir(mode=0o700, parents=True)
    (home/'Destination').mkdir()
    lease = SessionProfile(profile)
    try:
        (Path(lease.environment()['XDG_CONFIG_HOME'])/'show-desktop-items').write_text('1\n')
    finally:
        lease.close()
    sources = ('files/Files.qml', 'files/file_clipboard.py', 'files/tasks.py', 'scripts/file_clipboard_formats.py',
               'scripts/verify-desktop-file-copy.py', 'shell/content_open.py', 'shell/desktop_items.py',
               'shell/DesktopItemsWindow.qml', 'shell/panel_translations.py', 'files/file_queue.py', 'files/task_worker.py')
    result = dict(passed=False, remote_input=args.remote_input, operation=label, multi=args.multi, chinese=args.chinese, checks=[],
                  sources={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in sources})
    result['product_sha256'] = {name: hashlib.sha256((product/name).read_bytes()).hexdigest()
                                for name in ('files/file_clipboard.py', 'scripts/file_clipboard_formats.py')}
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    display_paths = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    references = [path_identity(path) for path in display_paths]

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        binary = build_client(base/'build')
        flags = dict(QT_LINUX_ACCESSIBILITY_ALWAYS_ON='1', GSETTINGS_BACKEND='memory')
        if args.chinese:
            flags['LC_ALL'] = 'zh_CN.UTF-8'
        profile_name = bundle['profile'] if bundle else 'release'
        with launch(run, home, profile, remote=args.remote_input, demo=False, extra_env=flags,
                    extra_args=('--profile', profile_name)) as (_, session), ControlClient(session['runtime']) as control:
            result['core'] = session['compositor_build']['sha256']
            if bundle:
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/profile_name/'luma-compositor')
            client = RemoteInput(session, run, control) if args.remote_input else None
            actor = None
            try:
                actor = ICONS['accessibility'].Accessibility(session, run)
                wait(lambda: actor.request('locate'), 'actual Shell accessibility bus')
                with SelectionFixture(binary, session, run) as fixture:
                    test = exercise_selection if args.multi else exercise
                    test(base, home, HELPERS.Desktop(run, session, control, client), fixture, actor, record, cut=args.cut, chinese=args.chinese)
            finally:
                if actor:
                    actor.close()
                if client:
                    client.close(control)
        assert [path_identity(path) for path in display_paths] == references
        record('the isolated session stops and leaves the reference display intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
