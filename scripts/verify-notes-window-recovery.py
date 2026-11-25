#!/usr/bin/env python3
"""Verify independent Notes documents and window slots across Core loss."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('notes_validation', ROOT/'scripts/verify-notes-recovery.py')
notes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(notes)
application, helpers = notes.application, notes.helpers
placement = application.placement


def sources():
    paths = (Path(__file__), ROOT/'scripts/output_observer.py')
    return notes.sources() | {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                              for path in paths}


def roots(control):
    return [window for window in application.windows(control, notes.APP) if window['title'].endswith('Luma Notes')]


def by_title(control, path):
    return next((window for window in roots(control) if window['title'] == path.name+' — Luma Notes'), None)


def focused(desk, window, slot):
    activate_window_menu(desk.control, desk.run, window['id'], desk.send)
    if not notes.diagnostic(desk.run, window, slot)[1].get('focused'):
        window = next(w for w in roots(desk.control) if w['id'] == window['id'])
        notes.click_button(desk, window, 'noteEditor', slot=slot)
    wait(lambda: notes.diagnostic(desk.run, window, slot)[1].get('focused'), 'original Notes editor has focus')


def save(desk, window, path, text, slot):
    desk.send('type', '--clearmodifiers', '--', text)
    notes.note_state(desk.run, window, text, dirty=True, slot=slot)
    desk.send('key', 'ctrl+s')
    notes.save_dialog(desk, path)
    notes.note_state(desk.run, window, text, name=path.name, slot=slot)
    assert path.read_text() == text


def keep_draft(desk, window, path, text, base, record, slot):
    focused(desk, window, slot)
    desk.send('key', 'ctrl+a')
    desk.send('type', '--clearmodifiers', '--', text)
    notes.note_state(desk.run, window, text, dirty=True, name=path.name, slot=slot)
    expected = notes.draft_state(path, text, base)
    wait(lambda: notes.document_checkpoint(record) == expected, f'durable checkpoint for slot {slot}')
    return expected


def move(desk, window, slot, dx):
    native = wait(lambda: notes.diagnostic(desk.run, window, slot)[1].get('chrome', {}).get('chrome', {}).get('drag'),
                  'real Notes title bar')
    placement.drag(desk, native, dx, 0, window=window)
    return wait(lambda: next((w for w in roots(desk.control) if w['id'] == window['id']
                              and w['x'] == window['x'] + dx), None), 'actual Note window moves')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'notes-window-recovery-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    alpha, beta = home/'Alpha.txt', home/'Beta.txt'
    list_path = profile/'state/notes-windows.json'
    first_record = profile/'state/notes-document.json'
    geometry = profile/'state/window-placements.json'
    intent = profile/'state/applications.json'
    options = dict(demo=False, extra_args=('--profile', args.profile),
                   extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'})
    reference_paths = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original_refs = [path_identity(p) for p in reference_paths]
    result = dict(passed=False, checks=[], source_sha256=sources(), core_builds=[])

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        run = base/'original'
        with helpers.launch(run, home, profile, **options) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                first = desk.open_app('Luma Notes', notes.APP, desktop_id=notes.DESKTOP)
                focused(desk, first, 1)
                save(desk, first, alpha, 'saved Alpha', 1)
                notes.click_button(desk, first, 'newNoteWindow')
                second = wait(lambda: next((w for w in roots(control) if w['id'] != first['id']), None),
                              'real New Window creates another Notes root')
                focused(desk, second, 2)
                notes.note_state(run, second, '', name='Untitled', slot=2)
                save(desk, second, beta, 'saved Beta', 2)
                book = helpers.read(list_path)
                assert book['windows'][0] == dict(slot=1, identity='')
                identity = book['windows'][1]['identity']
                assert len(identity) == 32 and book['windows'][1]['slot'] == 2
                second_record = profile/'state'/f'notes-document.{identity}.json'
                alpha_draft = keep_draft(desk, first, alpha, 'draft Alpha', 'saved Alpha', first_record, 1)
                beta_draft = keep_draft(desk, second, beta, 'draft Beta', 'saved Beta', second_record, 2)
                assert notes.document_checkpoint(first_record) == alpha_draft
                assert all(path.stat().st_mode & 0o777 == 0o600 for path in (list_path, first_record, second_record))
                assert alpha.read_text() == 'saved Alpha' and beta.read_text() == 'saved Beta'
                assert len({w['pid'] for w in roots(control)}) == len({w['application'] for w in roots(control)}) == 1
                record('real New Window creates independent saved documents and separate private draft checkpoints')

                focused(desk, first, 1)
                first = move(desk, by_title(control, alpha), 1, 61)
                focused(desk, second, 2)
                second = move(desk, by_title(control, beta), 2, -37)
                application.choose_desktop(desk, 'New Desktop')
                application.choose_desktop(desk, 'Switch to Desktop 1')
                focused(desk, second, 2)
                application.choose_desktop(desk, 'Send current window to Desktop 2')
                wait(lambda: (record if (record := helpers.read(geometry).get('notes_windows', {}).get('2'))
                              and record['identity'] == identity and record['placement']['workspace'] == 2
                              and desk.state()['window_placement_storage']['status'] == 'saved' else None),
                     'second Notes window has its own durable position on Desktop 2')
                first_rect, second_rect = placement.rect(first), placement.rect(second)
                assert first_rect != second_rect and helpers.read(geometry)['version'] == 4
                wait(lambda: application.saved(intent, {notes.DESKTOP}), 'Notes is eligible to reopen')
                previous_pid, epoch = first['pid'], control.epoch
                application.stop_core(process, session)

        plain = base/'plain-profile'
        shutil.copytree(profile, plain)
        run = base/'plain'
        with helpers.launch(run, home, plain, **options) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                first = desk.open_app('Luma Notes', notes.APP, desktop_id=notes.DESKTOP)
                assert notes.note_state(run, first, '', name='Untitled', reopened=False)['pending']
                assert len(roots(control)) == 1
                notes.click_button(desk, first, 'recoverNoteWindows')
                second = wait(lambda: by_title(control, beta), 'manual Recover Other Windows reopens Beta')
                notes.note_state(run, second, 'draft Beta', dirty=True, name=beta.name, slot=2)
                assert notes.document_checkpoint(plain/'state'/first_record.name) == alpha_draft
                record('manual opening leaves the other checkpoint dormant until the user recovers other windows')

        run = base/'remote'
        with helpers.launch(run, home, profile, remote=True, restore_apps=True, **options) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                assert control.epoch != epoch
                first = wait(lambda: by_title(control, alpha), 'Alpha restored')
                second = wait(lambda: by_title(control, beta), 'Beta restored')
                assert first['pid'] == second['pid'] != previous_pid
                assert first['workspace'] == '1' and second['workspace'] == '2'
                assert placement.rect(first) == first_rect and placement.rect(second) == second_rect
                notes.note_state(run, first, 'draft Alpha', dirty=True, name=alpha.name, reopened=True)
                notes.note_state(run, second, 'draft Beta', dirty=True, name=beta.name, reopened=True, slot=2)
                assert not control.state()['state']['launch_intents']['recent']
                record('authenticated recovery restores both exact drafts, rectangles and desktops before any client input')

                remote = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, remote)
                    focused(desk, first, 1)
                    close = wait(lambda: notes.diagnostic(run, first)[1].get('chrome', {}).get('chrome', {}).get('close'),
                                 'real Alpha close button')
                    desk.click(first, close)
                    wait(lambda: notes.diagnostic(run, first)[1].get('chrome', {}).get('discardNote'),
                         'actual discard confirmation for Alpha')
                    desk.send('key', 'Escape')
                    wait(lambda: not notes.diagnostic(run, first)[1].get('chrome', {}).get('discardNote'),
                         'cancel closes the first discard confirmation')
                    assert helpers.read(list_path) == book and notes.document_checkpoint(first_record) == alpha_draft
                    desk.click(first, close)
                    notes.click_button(desk, first, 'discardNote')
                    wait(lambda: by_title(control, alpha) is None, 'actual discard and close removes Alpha')
                    assert helpers.read(list_path)['windows'] == [dict(slot=2, identity=identity)]
                    assert notes.document_checkpoint(second_record) == beta_draft and alpha.read_text() == 'saved Alpha'
                    assert 'draft' not in notes.document_checkpoint(first_record)
                    record('cancel keeps both checkpoints and confirmed closing discards only the selected draft')
                finally:
                    remote.close(control)
                application.stop_core(process, session)

        run = base/'survivor'
        with helpers.launch(run, home, profile, restore_apps=True, **options) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                second = wait(lambda: by_title(control, beta), 'only Beta survives another session failure')
                assert len(roots(control)) == 1 and placement.rect(second) == second_rect and second['workspace'] == '2'
                notes.note_state(run, second, 'draft Beta', dirty=True, slot=2)
                focused(desk, second, 2)
                desk.send('key', 'ctrl+s')
                notes.note_state(run, second, 'draft Beta', name=beta.name, slot=2)
                assert beta.read_text() == 'draft Beta' and alpha.read_text() == 'saved Alpha'
                assert notes.document_checkpoint(second_record) == dict(version=1, document=str(beta))
                record('the surviving Notes window has its own geometry and can save its recovered draft normally')

                close = wait(lambda: notes.diagnostic(run, second, 2)[1].get('chrome', {}).get('chrome', {}).get('close'),
                             'real Beta titlebar close')
                desk.click(second, close)
                wait(lambda: not roots(control) and application.saved(intent, set()), 'normal final Notes exit')
                assert helpers.read(list_path) == dict(version=1, windows=[]) and not second_record.exists()
                assert beta.read_text() == 'draft Beta'
                record('normal final close removes the secondary recovery record and preserves the saved document')

        assert len(set(result['core_builds'])) == 1 and sources() == result['source_sha256']
        assert [path_identity(p) for p in reference_paths] == original_refs
        result['reference_unchanged'] = True
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
