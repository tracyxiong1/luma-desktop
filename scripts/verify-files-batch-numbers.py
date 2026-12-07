#!/usr/bin/env python3
"""Verify numbered Batch Rename through real Files input and filesystem receipts."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import traceback

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APP['helpers'], APP['FILES']


def display(name):
    return os.fsencode(name).decode('utf-8', 'replace')


def exercise(desk, home, record, screenshot):
    folder = home/'Rename Set'
    folder.mkdir()
    directory = folder/'Draft folder'
    directory.mkdir()
    (directory/'notes.txt').write_text('Nested document')
    raw = os.fsdecode(b'Draft \xff.txt')
    for name in ('.Draft notes.tar.gz', 'Draft 2.txt', 'Draft 10.txt', raw):
        (folder/name).write_bytes(os.fsencode(name))
    originals = {item.name: item.stat().st_ino for item in folder.iterdir()}
    display_to_name = {display(name): name for name in originals}
    desk.open_app('Files', FILES)
    APP['navigate'](desk, folder)
    APP['expect_tabs'](desk.run, [folder], 0)

    def state():
        return APP['files_state'](desk.run)

    def view():
        return state()['ui']

    def key(*keys):
        desk.send('key', *keys)

    def click(box):
        desk.click(desk.window(FILES), box)

    def control(name):
        return wait(lambda: (item := view().get(name, {})).get('width', 0) and item,
                    f'the actual {name} is laid out')

    def begin():
        key('F2')
        wait(lambda: view().get('batchRenameVisible') and view()['batchRenameFind'].get('focused'),
             'F2 opens Batch Rename focused on Find')
        click(control('batchRenameMethod'))
        wait(lambda: view()['batchRenameMethodOpen'], 'the rename method picker opens')
        key('End', 'Return')
        return wait(lambda: (ui := view())['batchRenameStart'].get('width', 0) and ui,
                    'Add Numbers presents its starting number')

    def enter_number(value):
        click(control('batchRenameStart'))
        wait(lambda: view()['batchRenameStart'].get('focused'), 'the actual starting-number field has keyboard focus')
        key('ctrl+a', 'BackSpace')
        wait(lambda: 'starting number' in view()['batchRenamePreview']['error'],
             'an empty number is rejected')
        assert not view()['batchRenameAccept']['enabled']
        desk.send('type', '--clearmodifiers', '--', str(value))

    click(control('hidden'))
    wait(lambda: state()['hidden'] and not state()['busy'] and len(state()['rows']) == len(originals),
         'the original visible selection includes hidden files')
    click(control('descending'))
    wait(lambda: state()['descending'] and not state()['busy'], 'the listing uses reverse name order')
    click(control('listing'))
    key('ctrl+a')

    def selection_ready():
        snapshot = state()
        if len(snapshot['selected_rows']) == len(originals):
            return snapshot

    ordered = wait(selection_ready, 'all original names are selected')
    selected = [display_to_name[ordered['rows'][index]['name']] for index in ordered['selected_rows']]
    assert selected[0] == directory.name

    begin()
    enter_number(98)

    def expected_name(name, index):
        if name.startswith('.'):
            return f'.{98+index:03} - {name[1:]}'
        return f'{98+index:03} - {name}'

    destinations = {name: expected_name(name, index) for index, name in enumerate(selected)}
    proposed = [dict(before=display(name), after=display(destinations[name])) for name in selected]
    wait(lambda: view()['batchRenamePreview']['items'] == proposed and view()['batchRenameAccept']['enabled'],
         'the dialog previews the complete numbering in visible order')
    if screenshot:
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-batch-numbers.png',
                desk.session['host_window'])
    assert {item.name: item.stat().st_ino for item in folder.iterdir()} == originals
    record('the preview crosses a digit boundary and preserves hidden, compound-extension and raw file names')
    key('Escape')
    wait(lambda: not view()['batchRenameVisible'] and view()['listingFocused'], 'Escape closes the untouched preview')

    occupied = folder/destinations[selected[-1]]
    occupied.write_bytes(b'keep existing item')
    wait(lambda: any(row['name'] == display(occupied.name) for row in state()['rows']) and not state()['busy'],
         'the original directory reader observes the occupied numbered name')
    assert len(state()['selected_rows']) == len(originals)
    begin()
    enter_number(98)
    wait(lambda: 'would conflict' in view()['batchRenamePreview']['error'], 'the occupied name blocks the batch')
    assert not view()['batchRenameAccept']['enabled'] and occupied.read_bytes() == b'keep existing item'
    assert all((folder/name).stat().st_ino == inode for name, inode in originals.items())
    key('Escape')
    wait(lambda: not view()['batchRenameVisible'] and view()['listingFocused'], 'cancel returns to the original selection')
    occupied.unlink()
    wait(lambda: not state()['busy'] and len(state()['rows']) == len(originals), 'the temporary collision is removed')
    record('an existing numbered destination disables confirmation and leaves every original entry intact')

    begin()
    enter_number(98)
    existing = {batch['id'] for batch in state()['batches']}
    click(wait(lambda: (button := view()['batchRenameAccept'])['enabled'] and button, 'the final preview is valid'))
    batch = wait(lambda: next((row for row in state()['batches'] if row['id'] not in existing
                               and row['counts'] == {'completed': len(originals)}), None),
                 'the rename worker completes every previewed item')
    assert {item.name: item.stat().st_ino for item in folder.iterdir()} == {
        destinations[name]: inode for name, inode in originals.items()
    }
    assert (folder/destinations[directory.name]/'notes.txt').read_text() == 'Nested document'
    assert (folder/destinations[raw]).read_bytes() == os.fsencode(raw)
    record('real confirmation renames every previewed entry in place, preserving the raw path bytes and inodes')

    click(control('queueButton'))
    undo = wait(lambda: next((row['geometry'] for row in view()['batchButtons']
                             if row['name'] == 'undo-batch-'+batch['id']), None), 'Queue shows one batch undo')
    click(undo)
    wait(lambda: not state()['task_busy'] and any(row['id'] == batch['id']
                                                 and row['counts'] == {'undone': len(originals)}
                                                 for row in state()['batches']), 'Queue undoes the whole numbering operation')
    assert {item.name: item.stat().st_ino for item in folder.iterdir()} == originals
    key('Escape')
    wait(lambda: not view()['queueVisible'], 'Queue closes')
    record('one Queue action restores all original names and inodes')

    subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '360', '280'],
                   env=desk.env, check=True, timeout=5)
    wait(lambda: view()['shortBrowser'] and not desk.window(FILES)['layout_pending'],
         'the original Files window reaches the short layout')
    key('ctrl+l')
    wait(lambda: view()['address']['focused'], 'the short address control receives focus')
    key('Return')
    wait(lambda: view()['listingFocused'] and not state()['busy'], 'the short listing regains keyboard focus')
    key('ctrl+a')
    wait(lambda: len(state()['selected_rows']) == len(originals), 'the short listing selects the original entries')
    compact = begin()
    assert compact['shortBrowser']
    start = compact['batchRenameStart']
    frame = compact['batchRenameFrame']
    assert start['y'] >= frame['y'] and start['y'] + start['height'] <= frame['y'] + frame['height']
    assert compact['batchRenameAccept']['enabled'] and len(compact['batchRenamePreview']['items']) == len(originals)
    key('Escape')
    wait(lambda: not view()['batchRenameVisible'], 'the short dialog can still be cancelled')
    record('the short dialog exposes its method, number field, confirmation and cancellation')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--screenshot', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-batch-numbers-run-', dir=ROOT/'.local/verification'))
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    home.mkdir()
    product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    sources = (product/'files/Files.qml', product/'files/tasks.py', Path(__file__))
    result = dict(passed=False, remote_input=args.remote_input, checks=[],
                  bundle={**{key: bundle[key] for key in ('name', 'commit', 'profile')},
                          'payload_sha256': bundle['payload']['sha256']},
                  sources={path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        with launch(run, home, profile, remote=args.remote_input, demo=False,
                    extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                product/'target'/bundle['profile']/'luma-compositor')
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(HELPERS.Desktop(run, session, control, remote), home, record, args.screenshot)
            finally:
                if remote:
                    remote.close(control)
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(base, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
