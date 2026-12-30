#!/usr/bin/env python3
"""Exercise encoded Notes documents and crash recovery through the editor."""
import argparse
from codecs import BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF8
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import time

from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))
APP, DESKTOP, HELPERS = (NOTES[key] for key in ('APP', 'DESKTOP', 'helpers'))
named_window, note_state = (NOTES[key] for key in ('named_window', 'note_state'))


def open_note(desk):
    desk.send('key', 'ctrl+o')
    dialog = wait(lambda: named_window(desk.control, 'Open Note'), 'Open Note dialog')
    NOTES['click_fraction'](desk, dialog, .38, .135)
    if named_window(desk.control, 'Open Note'):
        NOTES['click_fraction'](desk, dialog, .90, .94)
    wait(lambda: not named_window(desk.control, 'Open Note'), 'the file picker closes')


def append(desk, text):
    desk.send('key', 'ctrl+End')
    desk.send('type', '--clearmodifiers', '--', text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'notes-encoding-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    note, copy = home/'Meeting.txt', home/'Recovered.txt'
    pointer = profile/'state/notes-document.json'
    original = '项目简报 📝\nMeeting note'
    suffix = ' opens next week'
    disk, draft = original + suffix, original + suffix + ' with a follow-up'
    formats = (('utf-16-be', BOM_UTF16_BE), ('utf-8', BOM_UTF8), ('utf-16-le', BOM_UTF16_LE))
    options = dict(demo=False, extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'}, extra_args=('--profile', 'release'))
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    application = NOTES['application']
    sources = NOTES['sources']()
    sources['scripts/verify-notes-encoding.py'] = sha256(Path(__file__).read_bytes()).hexdigest()
    result = dict(passed=False, source_sha256=sources, checks=[], core_builds=[])
    launch, bundle = HELPERS.launch, None

    def verify_session(session, window):
        result['core_builds'].append(session['compositor_build']['sha256'])
        if bundle:
            proof['verify_compositor'](session, product, bundle)
            proof['verify_qt'](window['pid'], product, 'shell/main.py')

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        if args.installed_bundle:
            product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
            proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
            options['extra_args'] = ('--profile', bundle['profile'])
            result['installed_bundle'] = bundle
            paths = ('shell/note_document.py', 'shell/notes_windows.py', 'shell/Probe.qml', 'shell/main.py')
            result['installed_sources'] = {path: sha256((product/path).read_bytes()).hexdigest() for path in paths}
            assert all(result['installed_sources'][path] == sources[path] for path in paths)
        run = base/'native'
        with launch(run, home, profile, **options) as (process, session), ControlClient(session['runtime']) as control:
            desk = HELPERS.Desktop(run, session, control)
            window = desk.open_app('Luma Notes', APP, desktop_id=DESKTOP)
            verify_session(session, window)
            activate_window_menu(control, run, window['id'], desk.send)
            for name, bom in formats:
                note.write_bytes(bom + original.encode(name))
                open_note(desk)
                assert not note_state(run, window, original, name=note.name)['message']
                append(desk, suffix)
                note_state(run, window, disk, dirty=True)
                desk.send('key', 'ctrl+s')
                note_state(run, window, disk)
                assert note.read_bytes() == bom + disk.encode(name)
                record(f'opening and saving {name} with a BOM preserves the exact encoding and its Unicode characters')

            note.write_bytes(BOM_UTF16_LE + disk.encode('utf-16-le') + b'\x00')
            open_note(desk)
            wait(lambda: 'plain UTF-8 or BOM-marked UTF-16' in note_state(run, window, disk).get('message', ''),
                 'the malformed file reports an error and preserves the original editor')
            note.write_bytes(BOM_UTF16_LE + disk.encode('utf-16-le'))
            open_note(desk)
            wait(lambda: not note_state(run, window, disk)['message'], 'a new Open successfully replaces the failed read')
            record('an incomplete UTF-16 code unit keeps the open document intact')

            append(desk, ' with a follow-up')
            note_state(run, window, draft, dirty=True)
            state = wait(lambda: saved if (saved := HELPERS.read(pointer)).get('version') == 4 else None,
                         'encoding and draft are committed before Core failure')
            assert state['document'] == str(note) and state['encoding'] == 'utf-16-le'
            assert state['draft'] == dict(text=draft, base_sha256=NOTES['digest'](disk))
            assert note.read_bytes() == BOM_UTF16_LE + disk.encode('utf-16-le')
            wait(lambda: application.saved(profile/'state/applications.json', {DESKTOP}), 'managed Notes recovery intent')
            application.stop_core(process, session)
            record('the private UTF-16 draft records its original encoding and survives Core failure')

        external = BOM_UTF16_BE + disk.encode('utf-16-be')
        note.write_bytes(external)
        run = base/'remote'
        with launch(run, home, profile, remote=True, restore_apps=True, **options) as (process, session), ControlClient(session['runtime']) as control:
            window = wait(lambda: named_window(control, 'Luma Notes'), 'automatically reopened Notes')
            verify_session(session, window)
            recovered = note_state(run, window, draft, dirty=True, name=note.name, reopened=True)
            assert 'Save a copy' in recovered['message']
            remote = RemoteInput(session, run, control)
            try:
                desk = HELPERS.Desktop(run, session, control, remote)
                activate_window_menu(control, run, window['id'], desk.send)
                desk.send('key', 'ctrl+s')
                wait(lambda: 'changed on disk' in note_state(run, window, draft, dirty=True)['message'],
                     'an external encoding change blocks overwriting the original')
                assert note.read_bytes() == external
                NOTES['click_button'](desk, window, 'saveAsNote')
                NOTES['save_dialog'](desk, copy)
                note_state(run, window, draft, name=copy.name)
                assert copy.read_bytes() == BOM_UTF16_LE + draft.encode('utf-16-le')
                assert note.read_bytes() == external and 'draft' not in HELPERS.read(pointer)
                record('authenticated Save As recovers the original encoding without overwriting the re-encoded source')
                extra = ' saved after recovery'
                append(desk, extra)
                note_state(run, window, draft + extra, dirty=True)
                wait(lambda: HELPERS.read(pointer).get('draft', {}).get('text') == draft + extra,
                     'the updated copy has a durable draft')
            finally:
                remote.close(control)
            application.stop_core(process, session)

        run = base/'unchanged'
        with launch(run, home, profile, restore_apps=True, **options) as (_, session), ControlClient(session['runtime']) as control:
            desk = HELPERS.Desktop(run, session, control)
            window = wait(lambda: named_window(control, 'Luma Notes'), 'automatically reopened the unchanged copy')
            verify_session(session, window)
            recovered = note_state(run, window, draft + extra, dirty=True, name=copy.name, reopened=True)
            assert recovered['message'] == 'Recovered unsaved changes.'
            activate_window_menu(control, run, window['id'], desk.send)
            desk.send('key', 'ctrl+s')
            note_state(run, window, draft + extra)
            assert copy.read_bytes() == BOM_UTF16_LE + (draft + extra).encode('utf-16-le')
            assert note.read_bytes() == external and 'draft' not in HELPERS.read(pointer)
            record('an unchanged UTF-16 base accepts the recovered draft on explicit Save')
        assert len(set(result['core_builds'])) == 1 and [path_identity(path) for path in refs] == before
        if bundle:
            assert Releases(Path(args.installed_bundle[0])).validate(bundle['name']) == (product, bundle)
            result['sealed_after_run'] = True
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
