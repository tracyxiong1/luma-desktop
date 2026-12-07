#!/usr/bin/env python3
"""Reveal exact completed file results through the actual Files queue."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import tempfile
import traceback

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APP['helpers'], APP['FILES']


def exercise(desk, home, record, screenshot):
    source, target = (home/name for name in ('Source', 'Target'))
    source.mkdir()
    target.mkdir()
    (source/'Report.txt').write_text('Copied from the selected source')
    (target/'Report.txt').write_text('The existing destination')
    raw_name = os.fsdecode(b'.notes-\xff.dat')
    (source/raw_name).write_bytes(b'Original raw-byte contents')
    window = desk.open_app('Files', FILES)

    def state():
        return APP['files_state'](desk.run)

    def ui():
        return state()['ui']

    def key(*keys):
        desk.send('key', *keys)

    def click(geometry):
        desk.click(desk.window(FILES), geometry)

    def control(name):
        click(wait(lambda: (button := ui().get(name)) and button.get('enabled') and button,
                   f'{name} is enabled'))

    def navigate(directory):
        APP['navigate'](desk, directory)
        APP['expect_tabs'](desk.run, [directory], 0)

    def select(name):
        row = wait(lambda: next((row for row in ui()['visibleRows'] if row['name'] == name), None),
                   f'{name} has a visible row')
        click(row['geometry'])
        wait(lambda: selected(state()) == [name] and ui()['listingFocused'], f'{name} is selected')

    def selected(snapshot):
        return [snapshot['rows'][index]['name'] for index in snapshot['selected_rows']]

    def settled(previous):
        return wait(lambda: next((batch for batch in state()['batches'] if batch['id'] not in previous
                                  and batch['state'] == 'completed' and batch['counts'] == {'completed': 1}
                                  and not state()['task_busy']), None), 'the new single-file batch completes')['id']

    def queue_button(name):
        return wait(lambda: next((item['geometry'] for item in ui().get('batchButtons', [])
                                  if item['name'] == name), None), f'Queue provides {name}')

    def open_details(batch):
        if not ui()['queueVisible']:
            control('queueButton')
        click(queue_button('details-batch-'+batch))
        wait(lambda: ui()['batchDetailsVisible'] and ui()['batchDetailsCount'] == 1,
             'the results dialog displays the selected batch')

    def show_result(path, shot=False):
        visible = str(path).encode('utf-8', 'surrogateescape').decode('utf-8', 'replace')
        button = wait(lambda: next((row['geometry'] for row in ui()['resultButtons']
                                    if row['destination'] == visible), None),
                      'Show Result is bound to the actual published path')
        if shot:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-task-result.png',
                    desk.session['host_window'])
        click(button)
        wait(lambda: not ui()['batchDetailsVisible'] and not ui()['queueVisible'],
             'the Results and Queue dialogs close')

    navigate(source)
    select('Report.txt')
    key('ctrl+c')
    wait(lambda: state()['task_message'] == 'Copied 1 item.', 'the clipboard copy has settled')
    navigate(target)
    key('ctrl+v')
    wait(lambda: ui()['conflictOpened'], 'the original destination opens a real conflict')
    control('keepBoth')
    copied = settled(set())
    result, = set(target.iterdir()) - {target/'Report.txt'}
    assert result.read_bytes() == (source/'Report.txt').read_bytes()
    assert (target/'Report.txt').read_text() == 'The existing destination'
    navigate(source)
    open_details(copied)
    show_result(result, screenshot)
    APP['expect_tabs'](desk.run, [target], 0)
    wait(lambda: selected(state()) == [result.name] and ui()['listingFocused'], 'the kept-both result is selected')
    assert desk.window(FILES)['id'] == window['id']
    key('alt+Left')
    APP['expect_tabs'](desk.run, [source], 0)
    record('Show Result follows the actual Keep both path, selects its copy and preserves Back')

    replacement = home/'Replacement'
    replacement.write_text('Another object with the same output name')
    replacement.replace(result)
    open_details(copied)
    show_result(result)
    wait(lambda: 'The task result has changed' in ui()['addressError'], 'a replaced output reports its stale receipt')
    assert state()['path'] == str(source) and result.read_text() == 'Another object with the same output name'
    record('a same-path replacement reports the stale result without changing directory')

    key('ctrl+h')
    raw_display = os.fsencode(raw_name).decode('utf-8', 'replace')
    select(raw_display)
    key('ctrl+c')
    wait(lambda: state()['task_message'] == 'Copied 1 item.', 'the raw-name clipboard offer has settled')
    navigate(target)
    key('ctrl+v')
    raw_id = settled({copied})
    assert (target/raw_name).read_bytes() == (source/raw_name).read_bytes()
    navigate(source)
    key('ctrl+h')
    wait(lambda: not state()['hidden'], 'the browser has hidden files turned off before showing the result')
    open_details(raw_id)
    show_result(target/raw_name)
    APP['expect_tabs'](desk.run, [target], 0)
    wait(lambda: selected(state()) == [raw_display] and state()['hidden'], 'the original raw-byte hidden file is selected')
    record('a hidden raw-byte result is located using the original path stored in the receipt')

    control('newFolderTask')
    wait(lambda: ui()['operationVisible'] and ui()['destination']['focused'], 'the new folder editor has focus')
    key('ctrl+a')
    desk.send('type', '--clearmodifiers', '--', 'Finished Folder')
    wait(lambda: ui()['destinationText'] == 'Finished Folder', 'actual folder name entry')
    control('operationAccept')
    folder = settled({copied, raw_id})
    navigate(source)
    open_details(folder)
    show_result(target/'Finished Folder')
    APP['expect_tabs'](desk.run, [target], 0)
    wait(lambda: selected(state()) == ['Finished Folder'], 'the created folder is selected in its parent')
    record('Show Result selects the created folder in its parent rather than entering it')

    control('queueButton')
    click(queue_button('undo-batch-'+folder))
    wait(lambda: not (target/'Finished Folder').exists() and not state()['task_busy'], 'the folder creation was undone')
    open_details(folder)
    assert not ui()['resultButtons']
    record('the Undo receipt removes the Show Result action from that batch')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--screenshot', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-task-results-', dir=ROOT/'.local/verification'))
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    home.mkdir()
    product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    result = dict(passed=False, remote_input=args.remote_input, checks=[], bundle={
        'name': bundle['name'], 'commit': bundle['commit'], 'payload_sha256': bundle['payload']['sha256'],
    })
    sources = ('files/file_queue.py', 'files/tasks.py', 'files/main.py', 'files/scan.py', 'files/Files.qml')
    result['source_sha256'] = {name: hashlib.sha256((product/name).read_bytes()).hexdigest() for name in sources}

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        with launch(run, home, profile, remote=args.remote_input, demo=False,
                    extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                product/'target'/bundle['profile']/'luma-compositor')
            client = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(HELPERS.Desktop(run, session, control, client), home, record, args.screenshot)
            finally:
                if client:
                    client.close(control)
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
