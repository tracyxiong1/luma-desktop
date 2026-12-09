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
from application_model import install_fixture_entry
from desktop_catalog import read_entry
from validation import wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APP['helpers'], APP['FILES']


def hold_result_probe(run, directory, path):
    gate = run/'task-result-hold'
    gate.mkdir()
    (gate/'sitecustomize.py').write_text('''import os
from pathlib import Path
import sys
import time

if sys.argv[0].endswith('/files/scan.py'):
    gate = Path(GATE)
    original = os.lstat

    def lstat(path, *args, **kwargs):
        if path == TARGET and (gate/'armed').exists():
            pending = gate/'pid.tmp'
            pending.write_text(str(os.getpid()))
            pending.replace(gate/'pid')
            deadline = time.monotonic()+30
            while time.monotonic() < deadline:
                time.sleep(.05)
        return original(path, *args, **kwargs)

    os.lstat = lstat
'''.replace('GATE', repr(str(gate))).replace('TARGET', repr(str(path))))
    desktop = FILES+'.desktop'
    entry = read_entry(desktop, directory/'applications'/desktop, {})
    argv = entry.argv({})
    argv.insert(1, 'PYTHONPATH='+str(gate))
    install_fixture_entry(directory, desktop, entry.name, argv, visible=True, app_ids=[FILES], icon=entry.icon)
    return gate


def exercise(desk, home, data, record, screenshot):
    source, target = (home/name for name in ('Source', 'Target'))
    source.mkdir()
    target.mkdir()
    (source/'Report.txt').write_text('Copied from the selected source')
    (target/'Report.txt').write_text('The existing destination')
    raw_name = os.fsdecode(b'.notes-\xff.dat')
    (source/raw_name).write_bytes(b'Original raw-byte contents')
    finished_folder = target/'Finished Folder'
    hold = hold_result_probe(desk.run, data, finished_folder)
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

    def show_result(path, shot=False, *, closes=True):
        visible = str(path).encode('utf-8', 'surrogateescape').decode('utf-8', 'replace')
        button = wait(lambda: next((row['geometry'] for row in ui()['resultButtons']
                                    if row['destination'] == visible), None),
                      'Show Result is bound to the actual published path')
        if shot:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-task-result.png',
                    desk.session['host_window'])
        click(button)
        if closes:
            wait(lambda: not ui()['batchDetailsVisible'] and not ui()['queueVisible'],
                 'the Results and Queue dialogs close after finding the result')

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
    click(wait(lambda: ui()['batchDetailsOpened'] and (options := ui()['batchResultFilter'])
               and options['ready'] and options['search'], 'the path search opens for the completed copy'))
    wait(lambda: (options := ui()['batchResultFilter']) and options['editing'] and options['input']['focused'],
         'the completed copy search is ready for typing')
    desk.send('type', '--clearmodifiers', '--', result.name)
    key('Return')
    wait(lambda: (options := ui()['batchResultFilter']) and options['ready']
         and options['pathQuery'] == result.name and options['matches'] == 1,
         'the actual Keep both name matches even though it differs from the requested path')
    record('search finds the actual Keep both destination in the completed batch')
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
    show_result(result, closes=False)
    def stale_feedback():
        visible = ui()
        assert visible['batchDetailsVisible'] and visible['queueVisible'], 'stale results keep both dialogs open'
        return 'The task result has changed' in visible.get('batchResultError', '')
    wait(stale_feedback, 'the replaced destination reports its stale receipt inside Details')
    if screenshot:
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-stale-result.png',
                desk.session['host_window'])
    assert state()['path'] == str(source) and result.read_text() == 'Another object with the same output name'
    key('Escape')
    wait(lambda: not ui()['batchDetailsVisible'] and ui()['queueVisible'], 'Escape returns to the original queue')
    key('Escape')
    wait(lambda: not ui()['queueVisible'] and ui()['listingFocused'], 'the original file list remains active')
    record('a same-path replacement shows inline feedback and leaves the original queue and directory available')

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
    (hold/'armed').touch()
    show_result(finished_folder, closes=False)
    pid = wait(lambda: int((hold/'pid').read_text()) if (hold/'pid').is_file() else None,
               'the real Files metadata worker reaches the held result')
    wait(lambda: ui().get('batchResultPending') and ui()['batchDetailsVisible'],
         'Details stays open during the lookup')
    assert Path('/proc', str(pid)).exists()
    key('Escape')
    wait(lambda: ui()['queueVisible'] and not ui()['batchDetailsVisible'] and not ui()['batchResultPending'],
         'closing Details cancels the held lookup and retains the Queue')
    wait(lambda: not Path('/proc', str(pid)).exists(), 'the held result process retires')
    (hold/'armed').unlink()
    assert state()['path'] == str(source)
    record('closing Details while the result is being read cancels only that lookup and preserves the original folder')
    open_details(folder)
    show_result(finished_folder)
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
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-task-results-', dir=ROOT/'.local/verification'))
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    home.mkdir()
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    result = dict(passed=False, remote_input=args.remote_input, checks=[])
    if bundle:
        result['bundle'] = dict(name=bundle['name'], commit=bundle['commit'], payload_sha256=bundle['payload']['sha256'])
    sources = ('files/file_queue.py', 'files/tasks.py', 'files/main.py', 'files/scan.py', 'files/Files.qml')
    result['source_sha256'] = {name: hashlib.sha256((product/name).read_bytes()).hexdigest() for name in sources}

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        with launch(run, home, profile, remote=args.remote_input, demo=False,
                    extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                product/'target'/'release'/'luma-compositor')
            client = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(HELPERS.Desktop(run, session, control, client), home, profile/'data', record, args.screenshot)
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
