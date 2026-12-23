#!/usr/bin/env python3
"""Verify file path and local URL navigation with real Files input."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import traceback

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from desktop_catalog import read_entry
from validation import wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APP['helpers'], APP['FILES']


def attach_probe_hold(run, home):
    gate = run/'address-probe-hold'
    gate.mkdir()
    targets = {str(home/name): str(gate/f'{name}.json') for name in ('Slow draft.txt', 'Slow tab.txt')}
    (gate/'sitecustomize.py').write_text('''import json
import os
from pathlib import Path
import sys
import time

if sys.argv[0].endswith('/files/scan.py'):
    targets = TARGETS
    original = os.lstat

    def lstat(path, *args, **kwargs):
        if marker := targets.get(str(path)):
            report = Path(marker)
            temporary = report.with_suffix('.tmp')
            temporary.write_text(json.dumps({'pid': os.getpid()}))
            temporary.replace(report)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                time.sleep(0.05)
        return original(path, *args, **kwargs)

    os.lstat = lstat
'''.replace('TARGETS', repr(targets)))
    data = run/'data'
    desktop_id = FILES+'.desktop'
    entry = read_entry(desktop_id, data/'applications'/desktop_id, {})
    argv = entry.argv({})
    argv.insert(1, 'PYTHONPATH='+str(gate))
    install_fixture_entry(data, desktop_id, entry.name, argv, visible=True, app_ids=[FILES], icon=entry.icon)
    return gate


def exercise(desk, home, record, screenshot, *, worktree):
    folder = home/'Address Sample'
    folder.mkdir()
    path = folder/'Zebra preview #1.txt'
    path.write_text('Original address-selected document')
    for index in range(32):
        (folder/f'Clip-{index:02}.txt').touch()
    raw_name = os.fsdecode(b'.private-\xff.txt')
    raw = folder/raw_name
    raw.write_bytes(b'Raw file name')
    broken = folder/'Broken target.txt'
    broken.symlink_to('missing target')
    (folder/'file:notes.txt').touch()
    linked_folder = home/'Open via link'
    linked_folder.symlink_to(folder.name, target_is_directory=True)
    for name in ('Slow draft.txt', 'Slow tab.txt'):
        (home/name).touch()
    hold = attach_probe_hold(desk.run, home)
    window = desk.open_app('Files', FILES)
    APP['expect_tabs'](desk.run, [home], 0)

    def state():
        return APP['files_state'](desk.run)

    def view():
        return state()['ui']

    def key(*keys):
        desk.send('key', *keys)

    def submit(value):
        APP['navigate'](desk, value)

    def find_selection(parent, names):
        def selected():
            snapshot = state()
            ui = snapshot.get('ui', {})
            if not snapshot['busy'] and snapshot['path'] == str(parent) and not ui.get('addressPending', True):
                displayed = [snapshot['rows'][index]['name'] for index in snapshot['selected_rows']]
                if displayed == names and ui.get('generation') == snapshot['generation']:
                    return snapshot

        return wait(selected, f'Files selects {names} in {parent}')

    key('Home')
    find_selection(home, [folder.name])
    if worktree:
        draft = str(folder.relative_to(home)) + 'X'
        submit(draft)
        wait(lambda: view()['addressError'] or state()['path'] != str(home), 'missing directory lookup finishes')
        assert state()['path'] == str(home) and view()['addressText'] == draft
        find_selection(home, [folder.name])
        key('BackSpace')
        wait(lambda: not view()['addressError'] and view()['addressText'] == folder.name,
             'a missing directory can be corrected without reopening the address bar')
        key('Return')
        APP['expect_tabs'](desk.run, [folder], 0)
        wait(lambda: view()['listingFocused'], 'the corrected folder returns focus to the list')
        key('alt+Left')
        find_selection(home, [folder.name])
        record('a missing address preserves the selection and history and can be corrected with Backspace')
    submit(str(path.relative_to(home)))
    find_selection(folder, [path.name])

    def row_in_view():
        ui = view()
        listing = ui['listing']
        return any(row['name'] == path.name and row['geometry']['y'] >= listing['y']
                   and row['geometry']['y'] + row['geometry']['height'] <= listing['y'] + listing['height']
                   for row in ui['visibleRows'])

    wait(row_in_view, 'the addressed entry scrolls fully into view')
    assert desk.window(FILES)['id'] == window['id']
    if screenshot:
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-address-reveal.png',
                desk.session['host_window'])
    key('alt+Left')
    find_selection(home, [folder.name])
    key('alt+Right')
    find_selection(folder, [path.name])
    record('a relative file path selects and scrolls to the entry, with the original history and focus restored')

    key('ctrl+f')
    wait(lambda: view()['nameFilterInput'].get('focused'), 'the name filter receives input')
    desk.send('type', '--clearmodifiers', '--', 'Clip-15')
    wait(lambda: view()['nameFilterText'] == 'Clip-15', 'the filter hides the target')
    submit(raw.as_uri())
    raw_display = os.fsencode(raw_name).decode('utf-8', 'replace')
    assert find_selection(folder, [raw_display])['hidden'] and not view()['nameFilterOpen']
    submit('file:notes.txt')
    find_selection(folder, ['file:notes.txt'])
    record('a file URL reveals a hidden raw-byte name through an existing filter, and literal colon names still resolve')

    submit(broken.as_uri())
    broken_state = find_selection(folder, [broken.name])
    assert any(row['name'] == broken.name and row['link'] and row['unavailable'] for row in broken_state['rows'])
    submit('file://localhost'+linked_folder.as_uri().removeprefix('file://'))
    linked_view = APP['expect_tabs'](desk.run, [linked_folder], 0)
    invalid_urls = ['file://not-local.invalid/tmp/example', 'file:///tmp/%ZZ']
    if worktree:
        # A copied Chrome URL can carry navigation state after the encoded
        # file name. Never interpret a literal filename as a URL.
        web = folder/'Chapter #1 ?100%2F.html'
        web.touch()
        submit(web.as_uri() + '?view=full#chapter')
        find_selection(folder, [web.name])
        submit(broken.as_uri())
        find_selection(folder, [broken.name])
        submit(str(web))
        find_selection(folder, [web.name])
        record('Ctrl+L reveals a local browser URL and preserves literal path punctuation')
        submit(linked_folder)
        linked_view = APP['expect_tabs'](desk.run, [linked_folder], 0)
        invalid_urls.extend(('file:///tmp/example?query=%ZZ', 'file://remote.invalid/tmp/page#chapter'))
    else:
        invalid_urls.append('file:///tmp/example?query=1')
    for invalid in invalid_urls:
        submit(invalid)
        wait(lambda: view()['addressError'] == 'Enter a valid local file URL.',
             'an invalid file URL is reported in the original view')
        assert state()['path'] == str(linked_folder) and not view()['addressPending']
        assert state()['selected_rows'] == linked_view['selected_rows']
        if worktree:
            assert view()['addressText'] == invalid, 'the rejected URL must remain editable'
            key('Escape')
            wait(lambda: view()['listingFocused'] and not view()['addressError']
                 and view()['addressText'] == str(linked_folder), 'Escape discards the rejected URL')
    if worktree:
        copied = web.as_uri() + '?view=full#chapter'
        submit(copied + '%')
        wait(lambda: view()['addressError'] and view()['addressText'] == copied + '%',
             'a malformed URL remains available for correction')
        key('BackSpace')
        wait(lambda: not view()['addressError'] and view()['addressText'] == copied,
             'editing in place clears the error')
        key('Return')
        find_selection(folder, [web.name])
        submit(linked_folder)
        APP['expect_tabs'](desk.run, [linked_folder], 0)
        record('a malformed local URL can be corrected in place or discarded with Escape')
    record('a broken link is revealed itself, a local directory link opens, and invalid URLs leave the location intact')

    def started(name):
        path = hold/f'{name}.json'
        return wait(lambda: json.loads(path.read_text())['pid'] if path.is_file() else None,
                    'the real address worker is held on the fixture')

    def retired(pid):
        wait(lambda: not Path(f'/proc/{pid}').exists(), 'the superseded metadata worker exits')

    if worktree:
        key('ctrl+shift+g')
        wait(lambda: view()['goFocused'], 'Go to Folder is ready')
        desk.send('type', '--clearmodifiers', '--', str(home/'Slow draft.txt'))
        key('Return')
        pid = started('Slow draft.txt')
        wait(lambda: view()['goChecking'], 'the popup keeps the draft during a slow lookup')
        key('Escape')
        retired(pid)
        (hold/'Slow draft.txt.json').unlink()
        wait(lambda: not view()['goVisible'] and view()['listingFocused'], 'cancel returns focus')
        assert state()['path'] == str(linked_folder)
        record('Escape cancels a pending Go to Folder lookup without navigation')

    submit(home/'Slow draft.txt')
    pid = started('Slow draft.txt')
    wait(lambda: view()['addressPending'] and view()['addressText'] == str(home/'Slow draft.txt'),
         'the slow request keeps its submitted draft while resolving')
    assert state()['path'] == str(linked_folder)
    key('ctrl+l')
    desk.send('type', '--clearmodifiers', '--', str(path))
    wait(lambda: view()['addressText'] == str(path) and not view()['addressPending'],
         'editing the next address cancels the older request')
    retired(pid)
    key('Return')
    find_selection(folder, [path.name])
    record('editing and submitting a newer address retires a held metadata worker without moving the original view')

    submit(home/'Slow tab.txt')
    pid = started('Slow tab.txt')
    wait(lambda: view()['addressPending'], 'another address is pending in the original tab')
    key('ctrl+t')
    APP['expect_tabs'](desk.run, [folder, folder], 1)
    retired(pid)
    submit(broken.as_uri())
    find_selection(folder, [broken.name])
    key('ctrl+shift+Tab')
    APP['expect_tabs'](desk.run, [folder, folder], 0)
    find_selection(folder, [path.name])
    record('switching tabs cancels the pending address and preserves both tabs’ separate selections')

    subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '360', '280'],
                   env=desk.env, check=True, timeout=5)
    wait(lambda: view()['shortBrowser'] and not desk.window(FILES)['layout_pending'], 'the compact address bar is available')
    submit(broken.as_uri())
    find_selection(folder, [broken.name])
    assert view()['listingFocused'] and desk.window(FILES)['id'] == window['id']
    record('the compact address bar still reveals a file in the original Files window')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--screenshot', action='store_true')
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    source.add_argument('--worktree', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-address-reveal-run-', dir=ROOT/'.local/verification'))
    home, run = (base/name for name in ('home', 'session'))
    home.mkdir()
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    sources = (*(product/'files'/name for name in ('Files.qml', 'FolderAddress.qml', 'main.py', 'scan.py')), Path(__file__))
    result = dict(passed=False, remote_input=args.remote_input, checks=[],
                  sources={path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})

    if bundle:
        result['bundle'] = {**{key: bundle[key] for key in ('name', 'commit', 'profile')},
                            'payload_sha256': bundle['payload']['sha256']}

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        with launch(run, home, None, remote=args.remote_input, demo=False,
                    extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            result['core'] = session['compositor_build']['sha256']
            if bundle:
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/bundle['profile']/'luma-compositor')
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(HELPERS.Desktop(run, session, control, remote), home, record, args.screenshot, worktree=args.worktree)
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
