#!/usr/bin/env python3
"""Exercise real file cutting and queued moves through the session clipboard."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import time

from control_client import ControlClient
from selection_fixture import SelectionFixture, build_client
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_files import invoke_file_action
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('files_window', ROOT/'scripts/verify-files-window-recovery.py')
files = importlib.util.module_from_spec(spec)
spec.loader.exec_module(files)
application, helpers = files.application, files.helpers
GNOME_FILES, URI_LIST = 'x-special/gnome-copied-files', 'text/uri-list'
KDE_CUT_SELECTION = 'application/x-kde-cutselection'


def exercise_kde(base, home, desk, fixture, record):
    source, target = (home/name for name in ('external', 'target'))
    move = source/os.fsdecode(b'cut-\xfe.txt')
    copy = source/'copy #%.txt'
    consistent = source/'mutual.txt'
    for item in (move, copy, consistent):
        item.write_bytes(b'clipboard bytes\0'+os.fsencode(item.name))

    window = desk.open_app('Files', files.FILES)
    application.navigate(desk, target)
    application.expect_tabs(desk.run, [target], 0)
    probe = wait(lambda: desk.window('org.luma.SelectionProtocol'), 'a separate Wayland clipboard client maps')

    def state():
        return application.files_state(desk.run, 1)

    def generation():
        return desk.control.request('metrics')['clipboard_generation']

    def offer(formats, *, files_available=True):
        activate_window_menu(desk.control, desk.run, probe['id'], desk.send)
        desk.send('key', 'a')
        fixture.wait(lambda value: value['keyboard_focus'] and value['input_serial'], 'actual clipboard key serial')
        arguments = ['offer']
        for index, (mime, data) in enumerate(formats):
            payload = base/f'kde-offer-{fixture.seq}-{index}.bin'
            payload.write_bytes(data)
            arguments.extend((mime, payload))
        before = generation()
        fixture.command(*arguments)
        wait(lambda: generation() > before, 'the source publishes its KDE selection')
        files.activate(desk, window)
        wait(lambda: (ui := state()['ui'])['listingFocused'] and ui['pasteFiles']['enabled'] is files_available,
             'Files receives the current clipboard offer and regains list focus')

    def formats(path, marker):
        return [(URI_LIST, (path.as_uri()+'\r\n').encode('ascii')), (KDE_CUT_SELECTION, marker)]

    def batches():
        return {batch['id'] for batch in state()['batches']}

    def paste(path, payloads, operation):
        data, inode = path.read_bytes(), path.stat().st_ino
        offer(payloads)
        before = batches()
        desk.send('key', 'ctrl+v')
        batch = wait(lambda: next((item for item in state()['batches'] if item['id'] not in before
                                  and item['state'] in ('completed', 'failed')), None),
                     'paste completes through the actual Files queue')
        assert batch['operation'] == operation and batch['counts'] == {'completed': 1}, batch
        output = target/path.name
        assert output.read_bytes() == data
        if operation == 'move':
            assert not path.exists() and output.stat().st_ino == inode
            wait(lambda: not state()['ui']['pasteFiles']['enabled'], 'the admitted cut is consumed')
        else:
            assert path.exists() and output.stat().st_ino != inode

    paste(move, formats(move, b'1'), 'move')
    record('KDE cut moves the file with its original bytes and inode, then consumes the cut')
    paste(copy, formats(copy, b'0'), 'copy')
    record('KDE copy creates a second inode and preserves the source')
    paste(consistent, formats(consistent, b'0') + [(GNOME_FILES, b'copy\n'+consistent.as_uri().encode('ascii'))], 'copy')
    record('matching GNOME and KDE actions admit only one copy')

    for payloads, error, available in (
        (formats(copy, b'1') + [(GNOME_FILES, b'copy\n'+copy.as_uri().encode('ascii'))],
         'The clipboard file actions do not match.', True),
        (formats(copy, b'10'), 'The clipboard file action is invalid.', True),
        ([(KDE_CUT_SELECTION, b'1')], 'The clipboard does not contain files.', False),
    ):
        offer(payloads, files_available=available)
        original = batches(), generation()
        desk.send('key', 'ctrl+v')
        wait(lambda: state()['task_message'] == error, error)
        assert (batches(), generation()) == original and copy.is_file()
    record('conflicting, malformed and marker-only offers leave the file queue and clipboard unchanged')

    application.navigate(desk, source)
    application.expect_tabs(desk.run, [source], 0)
    wait(lambda: not state()['busy'] and state()['ui']['listingFocused'], 'the original source list is ready')
    desk.send('key', 'ctrl+a')
    wait(lambda: count if (count := len(state()['selected_rows'])) == 2 else None, 'select the two remaining source files')
    for shortcut, marker in [('ctrl+x', b'1'), ('ctrl+c', b'0')]:
        files.activate(desk, window)
        wait(lambda: state()['ui']['listingFocused'], 'the source list keeps focus')
        before = generation()
        desk.send('key', shortcut)
        wait(lambda: generation() > before, 'Files publishes its clipboard selection')
        activate_window_menu(desk.control, desk.run, probe['id'], desk.send)
        fixture.wait(lambda value: {KDE_CUT_SELECTION, URI_LIST, GNOME_FILES} <= set(value.get('mimes', [])),
                     'the independent client receives all three file clipboard formats')
        received = base/f'files-kde-{shortcut}.bin'
        fixture.command('receive', KDE_CUT_SELECTION, received, 0)
        fixture.wait(lambda value: value['receive']['eof'], 'read the complete marker bytes')
        assert received.read_bytes() == marker
    assert copy.is_file() and consistent.is_file()
    record('Files Cut and Copy publish byte-exact KDE markers alongside the URI list and GNOME action')


def exercise(base, home, desk, fixture, record):
    run = desk.run
    source, target, external, stale, conflict, pending = (
        home/name for name in ('source', 'target', 'external', 'stale', 'conflict', 'pending')
    )
    initial = [source/'hello #%.txt', source/os.fsdecode(b'raw-\xff')]
    originals = {}
    for path in initial:
        data = b'original bytes \0' + os.fsencode(path.name)
        path.write_bytes(data)
        originals[path] = (data, path.stat().st_ino)
    received_move = external/os.fsdecode(b'external-\x80.txt')
    received_move.write_bytes(b'external move\0')
    received_copy = external/'文件.txt'
    received_copy.write_bytes(b'external copy')
    stale_file = stale/'stale.txt'
    stale_file.write_bytes(b'original selection')
    existing = conflict/'occupied.txt'
    existing.write_bytes(b'original at source')
    (target/existing.name).write_bytes(b'unchanged at destination')
    new_clip = pending/'pending.txt'
    new_clip.write_bytes(b'admission in progress')

    def state(slot):
        return application.files_state(run, slot)

    def navigate(folder, slot):
        application.navigate(desk, folder, slot=slot)
        application.expect_tabs(run, [folder], 0, slot=slot)
        wait(lambda: state(slot)['ui']['listingFocused'], 'real focused file list')

    def focus_listing(slot):
        if not state(slot)['ui']['listingFocused']:
            desk.send('key', 'ctrl+l', 'Escape')
        wait(lambda: state(slot)['ui']['listingFocused'], 'real focused file list')

    def generation():
        return desk.control.request('metrics')['clipboard_generation']

    def cut(slot, count=1, click=None):
        before = generation()
        if click:
            click()
        else:
            desk.send('key', 'ctrl+x')
        message = f'Cut {count} '+('item.' if count == 1 else 'items.')
        wait(lambda: state(slot).get('task_message') == message and generation() > before,
             'file cut reaches the session clipboard')

    def batches(slot):
        return {b['id'] for b in state(slot)['batches']}

    def batch(slot, previous, operation, terminal):
        return wait(lambda: next((b for b in state(slot)['batches']
                                  if b['id'] not in previous and b['operation'] == operation
                                  and b['state'] == terminal), None),
                    f'new {operation} batch reaches {terminal}')

    first = desk.open_app('Files', files.FILES)
    application.expect_tabs(run, [home], 0)
    navigate(source, 1)
    desk.send('key', 'ctrl+a')
    cut(1, 2)
    assert all(path.is_file() for path in initial)
    probe = wait(lambda: desk.window('org.luma.SelectionProtocol'), 'external Wayland clipboard client')
    activate_window_menu(desk.control, run, probe['id'], desk.send)
    fixture.wait(lambda value: set((GNOME_FILES, URI_LIST)) <= set(value.get('mimes', [])),
                 'the cut has both standard file offers')
    for mime, suffix, expected in (
        (GNOME_FILES, 'gnome', b'cut\n'+b'\n'.join(path.as_uri().encode('ascii') for path in initial)),
        (URI_LIST, 'uri', b''.join(path.as_uri().encode('ascii')+b'\r\n' for path in initial)),
    ):
        destination = base/f'cut-{suffix}.bin'
        fixture.command('receive', mime, destination, 0)
        fixture.wait(lambda value: value['receive']['eof'], 'external reader receives all cut data')
        assert destination.read_bytes() == expected
    record('Ctrl+X leaves sources intact and publishes exact moving and URI list data including raw filenames')

    files.activate(desk, first)
    previous = batches(1)
    desk.send('key', 'ctrl+v')
    wait(lambda: 'already in this folder' in state(1).get('task_message', '')
         and state(1)['ui']['pasteFiles']['enabled'], 'same-folder move refuses admission and keeps the cut')
    assert batches(1) == previous and set(source.iterdir()) == set(initial)
    record('same-folder paste makes no duplicate and the cut remains available for another folder')

    second = files.new_window(desk)
    files.activate(desk, second)
    application.expect_tabs(run, [source], 0, slot=2)
    navigate(target, 2)
    previous = batches(2)
    desk.send('key', 'ctrl+v')
    moved = batch(2, previous, 'move', 'completed')
    assert moved['counts'] == {'completed': 2}
    names = {os.fsencode(path.name).decode('utf-8', 'replace') for path in initial}
    wait(lambda: not state(2)['busy'] and not state(2)['task_busy']
         and names <= {row['name'] for row in state(2)['rows']}
         and not state(2)['ui']['pasteFiles']['enabled'], 'accepted cut consumed and target list refreshed')
    for path, (data, inode) in originals.items():
        assert not path.exists()
        output = target/path.name
        assert (output.read_bytes(), output.stat().st_ino) == (data, inode)
    desk.send('key', 'ctrl+v')
    wait(lambda: state(2)['task_message'] == 'The clipboard does not contain files.', 'repeat paste sees no file offer')
    assert len(batches(2)-previous) == 1
    record('cross-window paste moves both original inodes through one batch and consumes the cut')

    def click_action(slot, window, name):
        invoke_file_action(name, lambda: state(slot)['ui'],
                           lambda box: desk.click(files.by_id(desk.control, window['id']), box),
                           lambda key: desk.send('key', key))

    def move_counts(slot, counts):
        return any(row['id'] == moved['id'] and row['counts'] == counts for row in state(slot)['batches'])

    wait(lambda: move_counts(1, {'completed': 2}) and state(1)['ui']['undoTask']['enabled'],
         'the already open source window learns the completed move without reloading History')
    def undo_visible(slot, expected):
        ui = state(slot)['ui']
        return ui.get('undoTaskVisible', expected) == expected

    wait(lambda: all(undo_visible(slot, True) for slot in (1, 2)), 'both windows expose Undo')
    files.activate(desk, first)
    click_action(1, first, 'undoTask')
    wait(lambda: len(list(source.iterdir())) == 2 and state(1)['task'].get('state') == 'undone'
         and not state(1)['task_busy'] and move_counts(2, {'undone': 2}),
         'Undo in the source window restores both originals and updates the destination window')
    files.activate(desk, second)
    focus_listing(2)
    desk.send('key', 'ctrl+shift+z')
    wait(lambda: not list(source.iterdir()) and not state(2)['task_busy'] and move_counts(1, {'completed': 2}),
         'Redo in the other window moves both originals back')
    for path, (data, inode) in originals.items():
        item = target/path.name
        assert (item.read_bytes(), item.stat().st_ino) == (data, inode)
    click_action(2, second, 'undoTask')
    wait(lambda: len(list(source.iterdir())) == 2 and not state(2)['task_busy']
         and move_counts(1, {'undone': 2}) and not state(1)['ui']['undoTask']['enabled'],
         'the other window learns that both originals have been restored')
    if 'undoTaskVisible' in state(1)['ui']:
        wait(lambda: all(undo_visible(slot, False) for slot in (1, 2)), 'both windows retire Undo')
        record('Undo appears in both toolbars after moving files and disappears after the last reversal')
    assert not any((target/path.name).exists() for path in initial)
    for path, (data, inode) in originals.items():
        assert (path.read_bytes(), path.stat().st_ino) == (data, inode)
    record('open Files windows share completed moves and Undo receipts without reopening History')

    files.activate(desk, first)
    navigate(stale, 1)
    cut(1)
    stale_file.rename(home/'moved-away.txt')
    stale_file.write_bytes(b'replacement file')
    files.activate(desk, second)
    focus_listing(2)
    previous = batches(2)
    desk.send('key', 'ctrl+v')
    batch(2, previous, 'move', 'failed')
    assert 'selected item changed' in state(2)['task_message'] and stale_file.read_bytes() == b'replacement file'
    assert not (target/stale_file.name).exists()
    record('replacing a file after cutting cannot move the replacement')

    def external_offer(data):
        payload = base/'provided-file-actions.bin'
        payload.write_bytes(data)
        activate_window_menu(desk.control, run, probe['id'], desk.send)
        desk.send('key', 'a')
        fixture.wait(lambda value: value['keyboard_focus'] and value['input_serial'], 'external input receipt')
        before = generation()
        fixture.command('offer', GNOME_FILES, payload)
        wait(lambda: generation() > before, 'external provider publishes file action')
        files.activate(desk, second)
        focus_listing(2)
        wait(lambda: state(2)['ui']['pasteFiles']['enabled'], 'external action enables real Paste Files')

    for action, path in (('move', received_move), ('copy', received_copy)):
        old = path.stat()
        data = path.read_bytes()
        marker = b'cut' if action == 'move' else b'copy'
        external_offer(marker+b'\n'+path.as_uri().encode('ascii'))
        previous = batches(2)
        desk.send('key', 'ctrl+v')
        batch(2, previous, action, 'completed')
        output = target/path.name
        assert output.read_bytes() == data
        if action == 'move':
            assert not path.exists() and output.stat().st_ino == old.st_ino
            wait(lambda: not state(2)['ui']['pasteFiles']['enabled'], 'external cut consumed')
        else:
            assert path.exists() and output.stat().st_ino != old.st_ino
    record('a real external GNOME-compatible provider can request either cut or copy with a MIME-only offer')

    external_offer(b'rename\n'+received_copy.as_uri().encode('ascii'))
    previous = batches(2)
    desk.send('key', 'ctrl+v')
    wait(lambda: 'file action is invalid' in state(2).get('task_message', ''), 'unknown clipboard action refused')
    assert batches(2) == previous and received_copy.is_file()
    record('an invalid foreign clipboard file action cannot create a mutation batch')

    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: state(2)['ui'].get('scale') == 1.5
             and not files.by_id(desk.control, second['id'])['layout_pending'], 'narrow Files output')
    def selection():
        current = state(2)
        return [current['rows'][i]['name'] for i in current['selected_rows']]

    focus_listing(2)
    # The previous paste already selected a different file. Wait for the exact
    # endpoint, not a snapshot that may still predate the navigation key.
    rows = state(2)['rows']
    index = -1 if rows[0]['name'] == existing.name else 0
    before_conflict = [rows[index]['name']]
    assert before_conflict != [existing.name]
    desk.send('key', 'End' if index else 'Home')
    wait(lambda: selection() == before_conflict, 'the requested destination row is selected before the conflict')
    files.activate(desk, first)
    navigate(conflict, 1)
    cut(1, click=lambda: click_action(1, first, 'cutFiles'))
    files.activate(desk, second)
    previous = batches(2)
    click_action(2, second, 'pasteFiles')
    wait(lambda: state(2)['ui']['conflictVisible'], 'pasted move uses existing conflict dialog')
    running = batch(2, previous, 'move', 'running')
    original_inode = existing.stat().st_ino
    files.activate(desk, first)
    click_action(1, first, 'queueButton')

    def cancel_button():
        ui = state(1)['ui']
        if ui['queueVisible']:
            return next((item['geometry'] for item in ui['batchButtons']
                         if item['name'] == 'cancel-batch-'+running['id']), None)

    action = wait(cancel_button, 'the other window opens Queue and shows Cancel for the exact running batch')
    assert state(2)['ui']['conflictVisible']
    desk.click(files.by_id(desk.control, first['id']), action)
    cancelled = batch(2, previous, 'move', 'cancelled')
    assert cancelled['id'] == running['id'] and cancelled['counts'] == {'cancelled': 1}
    wait(lambda: not state(2)['ui']['conflictVisible']
         and any(row['id'] == running['id'] and row['state'] == 'cancelled' for row in state(1)['batches'])
         and not cancel_button(), 'the original conflict closes and the open Queue shows the cancelled result')
    assert existing.read_bytes() == b'original at source'
    assert existing.stat().st_ino == original_inode
    assert (target/existing.name).read_bytes() == b'unchanged at destination'
    desk.send('key', 'Escape')
    wait(lambda: not state(1)['ui']['queueVisible'], 'close the original Queue')
    record('a second Files window cancels the held move conflict through Queue and both original files remain')

    wait(lambda: not state(2)['busy'] and not state(2)['task_busy'] and selection() == before_conflict,
         'cancelling does not select the existing destination')
    before_retry = set(target.iterdir())
    cut(1)
    files.activate(desk, second)
    focus_listing(2)
    previous = batches(2)
    desk.send('key', 'ctrl+v')
    button = wait(lambda: ui['keepBoth'] if (ui := state(2)['ui'])['conflictOpened']
                  and ui['keepBoth']['enabled'] else None, 'the second cut opens Keep Both')
    desk.click(files.by_id(desk.control, second['id']), button)
    batch(2, previous, 'move', 'completed')
    result, = set(target.iterdir()) - before_retry
    assert not existing.exists() and result.stat().st_ino == original_inode
    assert result.read_bytes() == b'original at source'
    assert (target/existing.name).read_bytes() == b'unchanged at destination'
    wait(lambda: not state(2)['busy'] and not state(2)['task_busy'] and selection() == [result.name]
         and state(2)['ui']['listingFocused'], 'Keep Both focuses the moved file with its generated name')
    desk.send('key', 'space')
    wait(lambda: (s := state(2))['ui']['previewOpened'] and s['preview']['name'] == result.name
         and s['ui']['previewTextPrefix'] == 'original at source', 'Quick Look reads the moved file')
    desk.send('key', 'Escape')
    wait(lambda: not state(2)['ui']['previewVisible'], 'close the moved file preview')
    record('cancel preserves selection and retrying with Keep Both previews the moved inode, not the old file')

    files.activate(desk, first)
    navigate(pending, 1)
    cut(1)
    files.activate(desk, second)
    focus_listing(2)
    previous = batches(2)
    queue = base/'profile/state/luma/file-queue/queue.sqlite3'
    assert queue.is_file()
    with sqlite3.connect(queue) as connection:
        connection.execute('BEGIN IMMEDIATE')
        desk.send('key', 'ctrl+v')
        wait(lambda: state(2)['ui'].get('listingFocused') and not state(2)['ui']['pasteFiles']['enabled'],
             'pending cut blocks a second submission')
        desk.send('key', 'ctrl+v')
        wait(lambda: 'already being queued' in state(2).get('task_message', ''),
             'repeated Ctrl+V cannot submit the pending cut a second time')
        assert batches(2) == previous and new_clip.exists()
        before = generation()
        desk.send('key', 'ctrl+l', 'ctrl+c')
        wait(lambda: generation() > before and state(2)['ui']['address']['focused'],
             'a newer text clipboard is published while the move admission is held')
    batch(2, previous, 'move', 'completed')
    assert len(batches(2) - previous) == 1
    assert not new_clip.exists() and (target/new_clip.name).read_bytes() == b'admission in progress'
    desk.send('type', '--clearmodifiers', '--', 'temporary')
    wait(lambda: state(2)['ui']['addressText'] == 'temporary', 'transient address edit')
    desk.send('key', 'ctrl+a', 'ctrl+v')
    wait(lambda: state(2)['ui']['addressText'] == str(target), 'newer text clipboard survives queue admission')
    desk.send('key', 'ctrl+a', 'ctrl+x')
    wait(lambda: state(2)['ui']['addressText'] == '', 'the address still cuts text')
    record('delayed admission blocks duplicate moves, preserves newer clipboard text, and leaves address Ctrl+X usable')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--kde', action='store_true', help='exercise real clipboard transfers in KDE file selection format')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, bundle, launch = ROOT, None, helpers.launch
    if args.installed_bundle:
        product, bundle, launch = helpers.installed_launch(*args.installed_bundle)
    profile = bundle['profile'] if bundle else args.profile
    base = ROOT/'.local/verification'/f'files-cut-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    for name in ('source', 'target', 'external', 'stale', 'conflict', 'pending'):
        (home/name).mkdir()
    binary = build_client(base/'build')
    paths = ('files/file_clipboard.py','files/file_queue.py','files/tasks.py','scripts/desktop_catalog.py',
             'scripts/file_clipboard_formats.py',
             'scripts/selection_fixture.py','scripts/validation_dock.py','tests/clients/selection_protocol.c',
             str(Path(__file__).relative_to(ROOT)))
    sources = files.sources() | {path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in paths}
    result = dict(passed=False, checks=[], source_sha256=sources, profile=profile, kde=args.kde,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST')
    result['product_sha256'] = {path: hashlib.sha256((product/path).read_bytes()).hexdigest()
                                for path in ('files/file_clipboard.py', 'scripts/file_clipboard_formats.py')}
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference_before = [path_identity(path) for path in references]
    try:
        with launch(run, home, base/'profile', remote=args.remote_input, demo=False,
                    extra_args=('--profile', profile)) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            if bundle:
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/profile/'luma-compositor')
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    with SelectionFixture(binary, session, run) as fixture:
                        desk = helpers.Desktop(run, session, control, remote)
                        verify = exercise_kde if args.kde else exercise
                        verify(base, home, desk, fixture, record)
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in references] == reference_before
        record('isolated session stops and leaves the reference display intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
