#!/usr/bin/env python3
"""Copy local files through the actual Files and Wayland clipboard entry points."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import time

from control_client import ControlClient
from releasectl import Releases
from selection_fixture import SelectionFixture, build_client
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('files_window', ROOT/'scripts/verify-files-window-recovery.py')
files = importlib.util.module_from_spec(spec)
spec.loader.exec_module(files)
application, helpers = files.application, files.helpers
URI_LIST = 'text/uri-list'


def exercise(base, home, desk, fixture, record):
    run = desk.run
    source, destination, stale, external = (home/name for name in ('source', 'target', 'stale', 'external'))
    raw_name = os.fsdecode(b'raw-\xff')
    expected = {'one #%.txt': b'first\n', raw_name: b'raw path bytes\x00'}
    for name, content in expected.items():
        (source/name).write_bytes(content)
    (source/'directory').mkdir()
    (source/'directory/nested.txt').write_bytes(b'nested\n')
    (source/'link').symlink_to('one #%.txt')
    (stale/'original.txt').write_bytes(b'selected object')
    external_file = external/'来自外部.txt'
    external_file.write_bytes(b'copied from the native Wayland selection client\x00')

    def state(slot):
        return application.files_state(run, slot)

    def navigate(folder, slot):
        application.navigate(desk, folder, slot=slot)
        application.expect_tabs(run, [folder], 0, slot=slot)

    def copy_selected(slot, count=1):
        message = 'Copied 1 item.' if count == 1 else f'Copied {count} items.'
        desk.send('key', 'ctrl+c')
        wait(lambda: state(slot).get('task_message') == message, 'Files copies the selected paths')

    def paste_result(slot, counts, click=None):
        previous = {batch['id'] for batch in state(slot)['batches']}
        if click:
            click()
        else:
            desk.send('key', 'ctrl+v')
        return wait(lambda: next((batch for batch in state(slot)['batches']
                                  if batch['id'] not in previous and batch['counts'] == counts), None),
                    f'paste batch counts {counts}')

    first = desk.open_app('Files', files.FILES)
    application.expect_tabs(run, [home], 0)
    navigate(source, 1)
    desk.send('key', 'ctrl+a')
    wait(lambda: len(state(1)['selected_rows']) == 4, 'folder, symlink, and both files selected')
    copy_selected(1, 4)
    second = files.new_window(desk)
    files.activate(desk, second)
    application.expect_tabs(run, [source], 0, slot=2)
    navigate(destination, 2)
    paste_result(2, {'completed': 4})
    for name, content in expected.items():
        assert (destination/name).read_bytes() == (source/name).read_bytes() == content
        assert (destination/name).stat().st_ino != (source/name).stat().st_ino
    assert (destination/'directory/nested.txt').read_bytes() == b'nested\n'
    assert (destination/'link').readlink() == Path('one #%.txt')
    record('Files shortcuts copy files, a directory, and a symlink across two real windows')

    probe = wait(lambda: desk.window('org.luma.SelectionProtocol'), 'mapped external clipboard client')
    activate_window_menu(desk.control, run, probe['id'], desk.send)
    fixture.wait(lambda value: URI_LIST in value.get('mimes', []), 'external client receives the Files MIME offer')
    received = base/'received-uris.txt'
    fixture.command('receive', URI_LIST, received, 0)
    fixture.wait(lambda value: value['receive']['eof'], 'external client reads the complete Files URI payload')
    paths = [source/name for name in [*expected, 'directory', 'link']]
    lines = received.read_bytes().splitlines(keepends=True)
    assert set(lines) == {(path.as_uri()+'\r\n').encode('ascii') for path in paths}
    assert len(lines) == len(paths)
    record('external Wayland client reads exact standard URI bytes including a non-UTF-8 filename')

    files.activate(desk, first)
    navigate(stale, 1)
    copy_selected(1)
    original = stale/'original.txt'
    original.rename(home/'moved-original.txt')
    original.write_bytes(b'replacement that was never selected')
    files.activate(desk, second)
    paste_result(2, {'failed': 1})
    wait(lambda: 'selected item changed' in state(2).get('task_message', ''), 'worker rejects the replacement file')
    assert not (destination/original.name).exists() and original.read_bytes().startswith(b'replacement')
    record('a file replaced after Files copied it fails identity checks before publishing a destination')

    def set_external(payload):
        offer = base/'external-uris.txt'
        offer.write_bytes(payload)
        activate_window_menu(desk.control, run, probe['id'], desk.send)
        desk.send('key', 'a')
        fixture.wait(lambda value: value['keyboard_focus'] and value['input_serial'], 'actual clipboard key serial')
        generation = desk.control.request('metrics')['clipboard_generation']
        fixture.command('offer', URI_LIST, offer)
        wait(lambda: desk.control.request('metrics')['clipboard_generation'] > generation, 'external clipboard accepted')
        files.activate(desk, second)

    uri = external_file.as_uri().encode('ascii')
    raw_uri = (source/raw_name).as_uri().encode('ascii')
    set_external(b'# local file list\r\n\r\n'+uri+b'\r\n'+uri+b'\r\n'+raw_uri+b'\r\n')
    independent = destination/'external-target'
    independent.mkdir()
    navigate(independent, 2)
    paste_result(2, {'completed': 2})
    assert (independent/external_file.name).read_bytes() == external_file.read_bytes()
    assert (independent/raw_name).read_bytes() == expected[raw_name]
    record('Files pastes an external URI list, ignores comments and duplicates, and preserves filename bytes')

    previous = {batch['id'] for batch in state(2)['batches']}
    set_external(uri+b'\r\nfile://other-host/home/file.txt\r\n')
    desk.send('key', 'ctrl+v')
    wait(lambda: 'only local file locations' in state(2).get('task_message', ''), 'non-local URI rejection')
    assert {batch['id'] for batch in state(2)['batches']} == previous
    assert {path.name for path in independent.iterdir()} == {external_file.name, raw_name}
    record('a mixed local and remote URI offer is rejected without admitting a batch')

    locked, writable = home/'read-only-source', home/'writable-paste'
    locked.mkdir()
    writable.mkdir()
    locked_file = locked/'readable.txt'
    locked_file.write_bytes(b'copy remains available from read-only folders\x00')
    locked.chmod(0o555)
    try:
        set_external(uri+b'\r\n')
        navigate(locked, 2)
        def locked_controls():
            current = state(2)
            ui = current['ui']
            if (current['read_only'] and ui['path'] == str(locked) and ui['generation'] == current['generation']
                    and not ui['busy'] and ui['listingFocused'] and ui['selectedRows'] == current['selected_rows'] == [0]):
                return ui

        ui = wait(locked_controls, 'the presented read-only folder has a focused selected file')
        actions = {key: ui[key]['enabled'] for key in ('copyFiles', 'cutFiles', 'pasteFiles')}
        generation = desk.control.request('metrics')['clipboard_generation']
        desk.send('key', 'ctrl+x')
        message = wait(lambda: text if (text := state(2).get('task_message')) in (
            'Open a writable folder before cutting.', 'Cut 1 item.') else None, 'Files handles the Cut shortcut')
        assert (actions, message) == ({'copyFiles': True, 'cutFiles': False, 'pasteFiles': False},
                                     'Open a writable folder before cutting.'), (actions, message)
        desk.send('key', 'shift+F10')
        entries = wait(lambda: current['contextEntries'] if (current := state(2)['ui'])['contextVisible']
                       and current['contextRow'] == 0 and current['contextEntries'] else None,
                       'the read-only file menu opens')
        assert {entry['text']: entry['geometry']['enabled'] for entry in entries if entry['text'] in ('Copy', 'Cut')} == {
            'Copy': True, 'Cut': False}
        desk.send('key', 'Escape')
        wait(lambda: (current := state(2)['ui'])['listingFocused'] and not current['contextVisible'],
             'the list receives input again after dismissing the file menu')
        desk.send('key', 'ctrl+v')
        wait(lambda: state(2).get('task_message') == 'Open a writable folder before pasting.',
             'the Paste shortcut also reports the read-only destination')
        assert {batch['id'] for batch in state(2)['batches']} == previous
        assert desk.control.request('metrics')['clipboard_generation'] == generation
        assert list(locked.iterdir()) == [locked_file]
        navigate(writable, 2)
        wait(lambda: state(2)['ui']['pasteFiles']['enabled'], 'pasting is available again in a writable folder')
        paste_result(2, {'completed': 1})
        assert (writable/external_file.name).read_bytes() == external_file.read_bytes()
        assert external_file.exists()
        record('read-only Cut and Paste preserve an external clipboard offer and leave the task queue untouched')

        navigate(locked, 2)
        copy_selected(2)
        navigate(writable, 2)
        paste_result(2, {'completed': 1})
        assert (writable/locked_file.name).read_bytes() == locked_file.read_bytes()
        assert (writable/locked_file.name).stat().st_ino != locked_file.stat().st_ino
        record('Copy still transfers the selected read-only source into a writable folder')
    finally:
        locked.chmod(0o755)

    def click_box(box):
        desk.click(files.by_id(desk.control, second['id']), box)

    def click_action(name):
        def enabled_box():
            box = state(2)['ui'][name]
            return box if box.get('enabled') else None

        click_box(wait(enabled_box, 'real '+name+' button is enabled'))

    def shown_conflict():
        value = state(2)
        task, ui = value['task'], value['ui']
        if (task.get('state') == 'waiting_conflict' and ui.get('conflictOpened')
                and ui.get('conflictItemId') == task['id'] and not ui['batchDetailsVisible']):
            return ui

    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: state(2)['ui'].get('scale') == 1.5
             and not files.by_id(desk.control, second['id'])['layout_pending'], 'narrow Files viewport at 1.5×')
    overlap = destination/'overlap'
    original_folder = overlap/'shared'
    original_folder.mkdir(parents=True)
    earlier = stale/original_folder.name
    earlier.write_text('incoming file')
    nested = original_folder/'original.txt'
    nested.write_text('selected original inside the conflict')
    original_inode = nested.stat().st_ino
    navigate(overlap, 2)
    set_external(('\r\n'.join(path.as_uri() for path in (earlier, nested))+'\r\n').encode('ascii'))

    def skip_overlapping_source():
        desk.send('key', 'ctrl+v')
        ui = wait(shown_conflict, 'clipboard conflict with another selected source is presented')
        assert not ui['replaceTask']['enabled'], 'Replace would remove a different selected source'
        assert ui['keepBoth']['enabled'] and ui['skipTask']['enabled']
        click_box(ui['skipTask'])

    paste_result(2, {'skipped': 1, 'completed': 1}, skip_overlapping_source)
    assert nested.stat().st_ino == original_inode and nested.read_text() == 'selected original inside the conflict'
    assert (overlap/nested.name).read_text() == nested.read_text()
    record('Files protects the folder containing another clipboard source and Skip still copies the other file')

    retry_folder = destination/'retry-overlap'
    retry_folder.mkdir()
    selected = retry_folder/'retry.txt'
    selected.write_text('selected source to retain')
    retry_source = stale/selected.name
    retry_source.write_text('incoming retry')
    selected_before = selected.stat()
    navigate(retry_folder, 2)
    set_external(('\r\n'.join(path.as_uri() for path in (retry_source, selected))+'\r\n').encode('ascii'))

    def fail_protected_copy():
        desk.send('key', 'ctrl+v')
        ui = wait(shown_conflict, 'selected file conflict is presented')
        assert not ui['replaceTask']['enabled'] and ui['keepBoth']['enabled']
        retry_folder.chmod(0o555)
        click_box(ui['keepBoth'])

    try:
        failed = paste_result(2, {'failed': 2}, fail_protected_copy)
        wait(lambda: not state(2)['task_busy'], 'the read-only paste fails without committing any item')
    finally:
        retry_folder.chmod(0o755)
    item = next(task for task in state(2)['task_history'] if task['source'] == str(retry_source))
    assert item['state'] == 'failed'
    click_action('queueButton')
    details = wait(lambda: next((button['geometry'] for button in state(2)['ui']['batchButtons']
                                 if button['name'] == 'details-batch-'+failed['id']), None),
                   'the real Details button for the failed paste')
    desk.click(files.by_id(desk.control, second['id']), details)
    retry = wait(lambda: next((button['geometry'] for button in state(2)['ui']['retryButtons']
                               if button['id'] == item['id']), None), 'the failed original item has a Retry button')
    desk.click(files.by_id(desk.control, second['id']), retry)
    ui = wait(shown_conflict, 'retry presents the original file conflict after Details closes')
    assert not ui['replaceTask']['enabled'], 'Retry lost the original batch source protection'
    assert ui['keepBoth']['enabled']
    click_box(ui['keepBoth'])
    wait(lambda: not state(2)['task_busy'] and any(batch.get('retry_of') == item['id']
                 and batch['counts'] == {'completed': 1} for batch in state(2)['batches']), 'Retry publishes a separate copy')
    assert selected.stat().st_ino == selected_before.st_ino and selected.read_text() == 'selected source to retain'
    assert (retry_folder/'retry (2).txt').read_bytes() == retry_source.read_bytes()
    desk.send('key', 'Escape')
    wait(lambda: not state(2)['ui']['queueVisible'], 'close Queue after the retry')
    record('Queue Details retries one failed paste without losing the original source protection')

    navigate(external, 2)
    click_action('copyFiles')
    wait(lambda: state(2).get('task_message') == 'Copied 1 item.', 'Copy Files button')
    paste_result(2, {'completed': 1}, lambda: click_action('pasteFiles'))
    duplicate = external_file.with_name(external_file.stem+' copy'+external_file.suffix)
    assert duplicate.read_bytes() == external_file.read_bytes()
    click_action('undoTask')
    wait(lambda: not duplicate.exists() and not state(2)['task_busy']
         and state(2)['task'].get('state') == 'undone', 'Undo removes the duplicate and the worker settles')
    assert external_file.exists()
    record('same-folder paste makes a duplicate and Files Undo removes only the duplicate')

    duplicate.write_bytes(b'occupied destination')
    wait(lambda: not state(2)['busy'] and any(row['name'] == duplicate.name for row in state(2)['rows']),
         'the refreshed folder displays the occupied destination')
    previous = {batch['id'] for batch in state(2)['batches']}
    click_action('pasteFiles')
    ui = wait(shown_conflict, 'clipboard paste presents the existing conflict dialog')
    assert ui['keepBoth']['enabled']
    click_box(ui['keepBoth'])
    wait(lambda: any(batch['id'] not in previous and batch['state'] == 'completed'
                     for batch in state(2)['batches']), 'conflict copy completes')
    alternate = duplicate.with_name(duplicate.stem+' (2)'+duplicate.suffix)
    assert alternate.read_bytes() == external_file.read_bytes()
    assert duplicate.read_bytes() == b'occupied destination'
    record('paste uses the existing Keep Both conflict action and preserves the occupied destination')

    desk.send('key', 'ctrl+l', 'ctrl+c')
    desk.send('type', '--clearmodifiers', '--', 'temporary')
    wait(lambda: state(2)['ui']['addressText'] == 'temporary', 'address field receives normal text entry')
    desk.send('key', 'ctrl+a', 'ctrl+v')
    wait(lambda: state(2)['ui']['addressText'] == str(external), 'address field copies and pastes ordinary text')
    desk.send('key', 'Escape')
    wait(lambda: state(2)['ui']['listingFocused'] and not state(2)['ui']['pasteFiles']['enabled'],
         'text clipboard does not enable the file paste button')
    desk.send('key', 'ctrl+v')
    wait(lambda: state(2).get('task_message') == 'The clipboard does not contain files.',
         'file shortcut rejects a plain text clipboard')
    record('address field keeps its text shortcuts and a text offer does not paste files')

    long_folder = home/'long-copy'
    long_folder.mkdir()
    limit = os.pathconf(long_folder, 'PC_NAME_MAX')
    stem_bytes = limit - len(' copy.txt')
    stem = '界' * (stem_bytes // 3) + 'a' * (stem_bytes % 3)
    original = long_folder/(stem+' copy.txt')
    original.write_bytes(b'long source')
    navigate(long_folder, 2)
    wait(lambda: state(2)['selected_rows'] == [0] and state(2)['ui']['listingFocused'],
         'the long source name is selected in the file list')
    copy_selected(2)
    paste_result(2, {'completed': 1})
    copies = [item for item in long_folder.iterdir() if item != original]
    assert len(copies) == 1
    copy = copies[0]
    assert copy.name.endswith(' copy (2).txt') and len(os.fsencode(copy.name)) <= limit
    assert copy.read_bytes() == original.read_bytes()
    click_action('undoTask')
    wait(lambda: not copy.exists() and not state(2)['task_busy'], 'Undo removes the bounded copy')
    assert original.read_bytes() == b'long source'
    record('same-folder paste fits multibyte names and gives a new name to an original already ending in copy')

    copy.write_bytes(b'occupied generated name')
    wait(lambda: not state(2)['busy'] and any(row['name'] == copy.name for row in state(2)['rows']),
         'the long conflicting generated name appears in the listing')

    def paste_with_conflict():
        click_action('pasteFiles')
        click_box(wait(shown_conflict, 'the long generated name opens Keep Both')['keepBoth'])

    paste_result(2, {'completed': 1}, paste_with_conflict)
    [alternate] = [item for item in long_folder.iterdir() if item not in (original, copy)]
    assert len(os.fsencode(alternate.name)) <= limit and alternate.name.endswith(' (2).txt')
    assert alternate.read_bytes() == original.read_bytes() == b'long source'
    assert copy.read_bytes() == b'occupied generated name'
    click_action('undoTask')
    wait(lambda: not alternate.exists() and not state(2)['task_busy'], 'Undo removes the numbered alternate')
    assert copy.read_bytes() == b'occupied generated name' and original.read_bytes() == b'long source'
    record('Keep Both fits a bounded alternate and Undo preserves the original and the occupied copy name')

    raw_folder = home/'raw-copy'
    raw_folder.mkdir()
    limit = os.pathconf(raw_folder, 'PC_NAME_MAX')
    raw_prefix = b'raw-\xff' + b'x' * (limit - len(b'raw-\xff.txt'))
    original = raw_folder/os.fsdecode(raw_prefix+b'.txt')
    original.write_bytes(b'raw filename source')
    navigate(raw_folder, 2)
    wait(lambda: state(2)['selected_rows'] == [0] and state(2)['ui']['listingFocused'],
         'the source with raw filename bytes is selected in the file list')
    click_action('copyTask')
    proposal = raw_folder/os.fsdecode(raw_prefix[:-len(b' copy')]+b' copy.txt')
    wait(lambda: state(2)['ui']['operationVisible'], 'the actual Copy dialog presents a suggested path')
    click_action('operationAccept')
    wait(lambda: proposal.exists() and not state(2)['task_busy'], 'accepting the suggested path commits the copy')
    assert proposal.read_bytes() == original.read_bytes()
    click_action('undoTask')
    wait(lambda: not proposal.exists() and not state(2)['task_busy'], 'Undo removes only the dialog copy')
    assert original.read_bytes() == b'raw filename source'
    record('accepting the Copy dialog suggestion preserves raw filename bytes within the directory limit')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, launcher, bundle = ROOT, None, None
    profile = args.profile
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        profile = bundle['profile']
        launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
    base = ROOT/'.local/verification'/f'files-clipboard-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    for name in ('source', 'target', 'stale', 'external'):
        (home/name).mkdir()
    binary = build_client(base/'build')
    files_used = ('files/file_clipboard.py', 'files/file_names.py', 'files/file_queue.py', 'files/tasks.py',
                  'scripts/desktop_catalog.py', 'scripts/selection_fixture.py', 'scripts/validation_dock.py',
                  'tests/clients/selection_protocol.c', str(Path(__file__).relative_to(ROOT)))
    sources = files.sources() | {path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in files_used}
    result = dict(passed=False, checks=[], source_sha256=sources,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST')
    result['product_sha256'] = {path: hashlib.sha256((product/path).read_bytes()).hexdigest()
                                for path in ('files/Files.qml', 'files/file_names.py', 'files/tasks.py')}
    if bundle:
        result['bundle'] = bundle

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference_before = [path_identity(path) for path in references]
    try:
        with helpers.launch(run, home, base/'profile', remote=args.remote_input, demo=False,
                            extra_args=('--profile', profile), session_root=product, launcher=launcher) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            if bundle:
                binary_path = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
                assert binary_path == product/'target'/profile/'luma-compositor'
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    with SelectionFixture(binary, session, run) as fixture:
                        exercise(base, home, helpers.Desktop(run, session, control, remote), fixture, record)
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
