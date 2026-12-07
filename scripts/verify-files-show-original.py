#!/usr/bin/env python3
"""Verify symbolic-link reveal through the row menu, Properties and Actions."""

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
from validation_files import invoke_file_action
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APP['helpers'], APP['FILES']


def attach_probe_holds(run, paths):
    gate = run/'original-probe-hold'
    gate.mkdir()
    holds = {str(path): str(gate/path.name) for path in paths}
    (gate/'sitecustomize.py').write_text('''import os
from pathlib import Path
import sys
import time

if sys.argv[0].endswith('/files/scan.py'):
    holds = HOLDS
    original = os.path.realpath

    def realpath(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if kwargs.get('strict') and (name := holds.get(str(path))):
            marker = Path(name)
            pending = marker.with_suffix('.tmp')
            pending.write_text(str(os.getpid()))
            pending.replace(marker)
            deadline = time.monotonic() + 30
            while not marker.with_suffix('.release').exists() and time.monotonic() < deadline:
                time.sleep(0.02)
        return result

    os.path.realpath = realpath
'''.replace('HOLDS', repr(holds)))
    data = run/'data'
    desktop_id = FILES+'.desktop'
    entry = read_entry(desktop_id, data/'applications'/desktop_id, {})
    argv = entry.argv({})
    argv.insert(1, 'PYTHONPATH='+str(gate))
    install_fixture_entry(data, desktop_id, entry.name, argv, visible=True, app_ids=[FILES], icon=entry.icon)
    return gate


def exercise(desk, home, record, screenshot):
    source, originals = (home/name for name in ('Links', 'Originals'))
    source.mkdir()
    originals.mkdir()
    raw_name = os.fsdecode(b'.original-\xff.txt')
    raw = originals/raw_name
    raw.write_bytes(b'Original raw-byte file')
    raw_display = os.fsencode(raw_name).decode('utf-8', 'replace')
    (originals/'bridge').symlink_to(raw_name)
    directory = originals/'Project Folder'
    directory.mkdir()
    (directory/'note.txt').touch()
    alternate = originals/'Other target.txt'
    alternate.touch()
    hop = originals/'retarget-hop'
    hop.symlink_to(raw_name)
    (source/'Report alias').symlink_to('../Originals/bridge')
    (source/'Folder alias').symlink_to(directory, target_is_directory=True)
    (source/'Broken alias').symlink_to('../Originals/missing')
    (source/'Plain note.txt').touch()
    stalled = source/'Stalled alias'
    stalled.symlink_to(raw)
    retarget = source/'Retarget alias'
    retarget.symlink_to(hop)
    hold = attach_probe_holds(desk.run, (stalled, retarget))
    window = desk.open_app('Files', FILES)
    APP['navigate'](desk, source)
    APP['expect_tabs'](desk.run, [source], 0)

    def state():
        return APP['files_state'](desk.run)

    def view():
        return state()['ui']

    def key(*keys):
        desk.send('key', *keys)

    def click(box):
        desk.click(desk.window(FILES), box)

    def selected(folder, names):
        def matches():
            snapshot = state()
            if (snapshot['path'] == str(folder) and not snapshot['busy']
                    and [snapshot['rows'][idx]['name'] for idx in snapshot['selected_rows']] == names):
                return snapshot

        return wait(matches, f'Files selects {names} in {folder}')

    def choose(name):
        wait(lambda: view().get('listingFocused') and not state()['busy'], 'the original list has keyboard focus')
        key('Home')
        desk.send('type', '--clearmodifiers', '--', name.split()[0])
        selected(source, [name])

    def menu():
        key('shift+F10')
        return wait(lambda: (ui := view()).get('contextVisible') and ui['contextEntries'],
                    'the selected row opens its real context menu')

    def show_original():
        entries = menu()
        item = next(item for item in entries if item['text'] == 'Show Original')
        assert item['geometry']['enabled']
        click(item['geometry'])
        wait(lambda: not view()['contextVisible'], 'the row action closes its menu')

    choose('Report alias')
    show_original()
    revealed = selected(originals, [raw_display])
    assert revealed['hidden'] and desk.window(FILES)['id'] == window['id']
    key('alt+Left')
    selected(source, ['Report alias'])
    record('the row menu follows a relative link chain and Back restores the original link selection')

    choose('Folder alias')
    key('alt+Return')
    button = wait(lambda: (ui := view()).get('propertiesShowOriginal', {}).get('enabled')
                  and ui['propertiesShowOriginal'], 'Properties exposes Show Original for a directory link')
    if screenshot:
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-show-original.png',
                desk.session['host_window'])
    click(button)
    selected(originals, [directory.name])
    assert not view()['propertiesVisible']
    key('alt+Left')
    selected(source, ['Folder alias'])
    record('the Properties action selects the original directory in its parent')

    choose('Plain note.txt')
    assert not any(item['text'] == 'Show Original' for item in menu())
    key('Escape')
    wait(lambda: view()['listingFocused'], 'the ordinary row menu closes')
    key('ctrl+a')
    wait(lambda: len(state()['selected_rows']) == len(tuple(source.iterdir())), 'the full mixed selection is present')
    assert not any(item['text'] == 'Show Original' for item in menu())
    key('Escape')
    wait(lambda: view()['listingFocused'], 'the mixed row menu closes')
    choose('Broken alias')
    show_original()
    wait(lambda: 'original item could not be found or accessed' in view()['addressError'],
         'a missing target is reported without a navigation')
    selected(source, ['Broken alias'])
    record('ordinary and multiple selections stay out of the action, and a broken link reports its missing target')

    choose(retarget.name)
    show_original()
    marker = hold/retarget.name
    wait(marker.is_file, 'resolution is held after reading the original chain')
    replacement = originals/'new hop'
    replacement.symlink_to(alternate.name)
    os.replace(replacement, hop)
    marker.with_suffix('.release').touch()
    wait(lambda: 'link target changed' in view()['addressError'],
         'the revalidation refuses the retargeted chain')
    selected(source, [retarget.name])
    record('changing a link in the chain during resolution cannot reveal the stale original')

    choose(stalled.name)
    show_original()
    marker = hold/stalled.name
    pid = wait(lambda: int(marker.read_text()) if marker.is_file() else None, 'the original lookup is held')
    assert view()['addressPending']
    choose('Plain note.txt')
    wait(lambda: not view()['addressPending'] and not Path(f'/proc/{pid}').exists(),
         'selecting another file retires the held worker')
    selected(source, ['Plain note.txt'])
    record('changing the selection cancels the outstanding original lookup')

    subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '360', '280'],
                   env=desk.env, check=True, timeout=5)
    wait(lambda: view()['shortBrowser'] and not desk.window(FILES)['layout_pending'], 'Files reaches its short layout')
    key('ctrl+l')
    wait(lambda: view()['address']['focused'], 'the compact address control receives focus')
    key('Return')
    choose('Folder alias')
    invoke_file_action('showOriginal', view, click, key)
    selected(originals, [directory.name])
    assert desk.window(FILES)['id'] == window['id']
    record('the short Actions menu still locates a directory target in the same Files window')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--screenshot', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-show-original-run-', dir=ROOT/'.local/verification'))
    home, run = (base/name for name in ('home', 'session'))
    home.mkdir()
    product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    sources = (*(product/'files'/name for name in ('Files.qml', 'main.py', 'scan.py')), Path(__file__))
    result = dict(passed=False, remote_input=args.remote_input, checks=[],
                  bundle={**{key: bundle[key] for key in ('name', 'commit', 'profile')},
                          'payload_sha256': bundle['payload']['sha256']},
                  sources={path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        with launch(run, home, None, remote=args.remote_input, demo=False,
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
