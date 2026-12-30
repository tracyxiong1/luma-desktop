#!/usr/bin/env python3
"""Save and reopen a real Notes document across compositor failure."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('application_validation', ROOT/'scripts/verify-application-recovery.py')
application = importlib.util.module_from_spec(spec)
spec.loader.exec_module(application)
helpers = application.helpers
APP, DESKTOP = 'org.luma.Probe', 'org.luma.Notes.desktop'


def sources():
    values = application.sources()
    for name in ('scripts/verify-notes-recovery.py', 'shell/main.py', 'shell/Probe.qml', 'shell/NoteFileDialog.qml',
                 'shell/NoteSaveLocation.qml', 'shell/note_document.py', 'shell/notes_windows.py',
                 'shell/NotePrintDialog.qml', 'shell/note_print.py', 'shell/note_pdf_text.py'):
        values[name] = hashlib.sha256((ROOT/name).read_bytes()).hexdigest()
    return values


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def named_window(control, title):
    return next((w for w in application.windows(control, APP) if w['visible']
                 and (w['title'] == title or (title == 'Luma Notes' and w['title'].endswith(' — Luma Notes')))), None)


def diagnostic(run, window, slot=1):
    row = next((launch for launch in application.service(run).get('launches', [])
                if launch['pid'] == window['pid']), None)
    if not row:
        return None, {}
    assert row['desktop_id'] == DESKTOP
    directory = run/'applications'/row['instance']
    return directory, helpers.read(directory/('ime.json' if slot == 1 else f'ime-{slot}.json'))


def note_state(run, window, text, *, dirty=False, name=None, reopened=None, slot=1):
    def matches():
        directory, state = diagnostic(run, window, slot)
        if directory is None:
            return None
        assert 'text' not in state and 'preedit' not in state and not (directory/'input.txt').exists()
        note = state.get('note', {})
        return note if (note.get('slot') == slot and note.get('text_sha256') == digest(text) and note.get('dirty') is dirty
                        and (name is None or note['name'] == name)
                        and (reopened is None or note['reopened'] is reopened)) else None
    return wait(matches, 'rendered Notes editor text and saved state')


def click_fraction(desk, window, x, y):
    # Notes uses the full-sized picker layout on this output.
    desk.click(window, dict(x=window['width']*x, y=window['height']*y, width=0, height=0))


def save_dialog(desk, path):
    # Both the compact save sheet and the expanded browser start in Save As.
    wait(lambda: (named_window(desk.control, 'Save Note') or {}).get('active'), 'active Save Note dialog')
    desk.send('key', 'ctrl+a')
    desk.send('type', '--clearmodifiers', '--', path.name)
    desk.send('key', 'Return')


def draft_state(path, text, base):
    return dict(version=2, document=str(path) if path else None,
                draft=dict(text=text, base_sha256=digest(base)))


def document_checkpoint(path):
    state = helpers.read(path)
    if state.get('version') == 3:
        state = {key: value for key, value in state.items() if key != 'view'}
        state['version'] = 2 if 'draft' in state else 1
    return state


def click_button(desk, window, action, *, slot=1):
    button = wait(lambda: diagnostic(desk.run, window, slot)[1].get('chrome', {}).get(action),
                  f'{action} button on the real window')
    desk.click(window, button)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'notes-recovery-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    note = home/'Meeting.txt'
    copy = home/'Recovered.txt'
    pointer = profile/'state/notes-document.json'
    intent = profile/'state/applications.json'
    note_pointer = dict(version=1, document=str(note))
    options = dict(demo=False, extra_args=('--profile', args.profile),
                   extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'})
    references = lambda: [path_identity(Path(p)) for p in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')]
    original_references = references()
    result = dict(passed=False, checks=[], source_sha256=sources(), core_builds=[])

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        run = base/'native'
        with helpers.launch(run, home, profile, **options) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                window = desk.open_app('Luma Notes', APP, desktop_id=DESKTOP)
                activate_window_menu(control, run, window['id'], desk.send)
                assert not note_state(run, window, '', name='Untitled')['message']
                desk.send('type', '--clearmodifiers', '--', 'First saved version')
                note_state(run, window, 'First saved version', dirty=True)
                desk.send('key', 'ctrl+s')
                save_dialog(desk, note)
                wait(lambda: note.is_file() and note.read_bytes() == b'First saved version', 'atomic new note save')
                note_state(run, window, 'First saved version', name=note.name)
                assert document_checkpoint(pointer) == note_pointer and pointer.stat().st_mode & 0o777 == 0o600
                record('real Save Note writes a UTF-8 file and stores its path in a private profile record')

                desk.send('key', 'ctrl+n')
                note_state(run, window, '', name='Untitled')
                assert document_checkpoint(pointer) == dict(version=1, document=None)
                desk.send('key', 'ctrl+o')
                dialog = wait(lambda: named_window(control, 'Open Note'), 'real Qt Quick Open Note dialog')
                click_fraction(desk, dialog, .38, .135)
                desk.send('key', 'Return')
                note_state(run, window, 'First saved version', name=note.name)
                # The document change can reach diagnostics before the modal
                # window closes and the editor regains keyboard focus.
                wait(lambda: not named_window(control, 'Open Note')
                     and (named_window(control, 'Luma Notes') or {}).get('active'), 'Notes active after Open')
                assert document_checkpoint(pointer) == note_pointer
                record('New clears the recovery location and the real Open Note dialog records it again')

                desk.send('key', 'ctrl+a')
                desk.send('type', '--clearmodifiers', '--', 'Next saved version')
                note_state(run, window, 'Next saved version', dirty=True)
                desk.send('key', 'ctrl+s')
                wait(lambda: note.read_bytes() == b'Next saved version', 'existing note save')
                note_state(run, window, 'Next saved version')
                record('real Save replaces the unchanged document and clears its dirty state')

                external = '磁盘上的新版\nSecond line'
                note.write_text(external, encoding='utf-8')
                desk.send('key', 'ctrl+a')
                draft = 'Unsaved private draft'
                desk.send('type', '--clearmodifiers', '--', draft)
                note_state(run, window, draft, dirty=True)
                checkpoint = draft_state(note, draft, 'Next saved version')
                wait(lambda: document_checkpoint(pointer) == checkpoint, 'durable dirty draft before session failure')
                assert pointer.stat().st_mode & 0o777 == 0o600
                desk.send('key', 'ctrl+s')
                wait(lambda: 'changed on disk' in diagnostic(run, window)[1].get('note', {}).get('message', ''),
                     'Notes reports external modification')
                assert note.read_text() == external and document_checkpoint(pointer) == checkpoint
                wait(lambda: application.saved(intent, {DESKTOP}), 'Core-confirmed managed Notes recovery intent')
                old_pid, old_epoch = window['pid'], control.epoch
                application.stop_core(process, session)
                assert note.read_text() == external and document_checkpoint(pointer) == checkpoint
                record('a private draft survives Core SIGKILL while the externally modified document retains its disk bytes')

        run = base/'remote'
        with helpers.launch(run, home, profile, remote=True, restore_apps=True, **options) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                assert control.epoch != old_epoch
                window = wait(lambda: named_window(control, 'Luma Notes'), 'automatically reopened Notes')
                assert window['pid'] != old_pid
                restored = note_state(run, window, draft, dirty=True, name=note.name, reopened=True)
                assert 'Save a copy' in restored['message'] and document_checkpoint(pointer) == checkpoint
                assert note.read_text() == external
                assert control.state()['state']['launch_intents']['total_accepted'] == '0'
                record('new authenticated session restores the dirty draft before any input and reports the file conflict')

                remote = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, remote)
                    activate_window_menu(control, run, window['id'], desk.send)
                    desk.send('key', 'ctrl+s')
                    wait(lambda: 'changed on disk' in diagnostic(run, window)[1].get('note', {}).get('message', ''),
                         'restored draft cannot overwrite the changed document')
                    assert note.read_text() == external
                    desk.send('key', 'ctrl+n')
                    wait(lambda: diagnostic(run, window)[1].get('focused') is False, 'discard confirmation takes focus')
                    desk.send('key', 'Escape')
                    wait(lambda: diagnostic(run, window)[1].get('focused') is True, 'cancel restores editor focus')
                    note_state(run, window, draft, dirty=True)
                    assert note.read_text() == external
                    record('canceling the discard prompt keeps the dirty editor and the current file')
                    click_button(desk, window, 'saveAsNote')
                    save_dialog(desk, copy)
                    note_state(run, window, draft, name=copy.name)
                    copied = dict(version=1, document=str(copy))
                    assert copy.read_text() == draft and note.read_text() == external and document_checkpoint(pointer) == copied
                    wait(lambda: diagnostic(run, window)[1].get('focused') is True, 'Save As returns focus to the editor')
                    record('Save As preserves the changed original and commits the recovered text to a new file')

                    desk.send('key', 'ctrl+a')
                    desk.send('type', '--clearmodifiers', '--', 'remote edit')
                    note_state(run, window, 'remote edit', dirty=True)
                    desk.send('key', 'ctrl+s')
                    note_state(run, window, 'remote edit')
                    assert copy.read_bytes() == b'remote edit' and document_checkpoint(pointer) == copied
                    record('real authenticated keyboard edits and saves the reopened document')
                    unchanged = 'Draft for the same file'
                    desk.send('key', 'ctrl+a')
                    desk.send('type', '--clearmodifiers', '--', unchanged)
                    note_state(run, window, unchanged, dirty=True)
                    wait(lambda: document_checkpoint(pointer) == draft_state(copy, unchanged, 'remote edit'),
                         'durable draft with its unchanged base file')
                finally:
                    remote.close(control)
                application.stop_core(process, session)

        run = base/'unchanged'
        with helpers.launch(run, home, profile, restore_apps=True, **options) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                window = wait(lambda: named_window(control, 'Luma Notes'), 'draft for an unchanged file')
                state = note_state(run, window, unchanged, dirty=True, name=copy.name, reopened=True)
                assert state['message'] == 'Recovered unsaved changes.' and copy.read_bytes() == b'remote edit'
                activate_window_menu(control, run, window['id'], desk.send)
                desk.send('key', 'ctrl+s')
                note_state(run, window, unchanged)
                assert copy.read_text() == unchanged and document_checkpoint(pointer) == copied
                record('recovered changes to an unchanged file still require an explicit Save and then clear the draft')
                application.stop_core(process, session)

        copy.unlink()
        run = base/'missing'
        with helpers.launch(run, home, profile, restore_apps=True, **options) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                window = wait(lambda: named_window(control, 'Luma Notes'), 'Notes opens after the original file was removed')
                state = note_state(run, window, '', name='Untitled', reopened=False)
                assert 'could not be reopened' in state['message']
                assert not copy.exists() and document_checkpoint(pointer) == copied
                record('a missing document leaves an editable untitled note, a warning and the original location')

                desk = helpers.Desktop(run, session, control)
                activate_window_menu(control, run, window['id'], desk.send)
                untitled = 'My untitled draft'
                desk.send('type', '--clearmodifiers', '--', untitled)
                note_state(run, window, untitled, dirty=True, name='Untitled')
                desk.send('key', 'ctrl+Home')
                desk.send('key', '--repeat', '5', 'Right')
                desk.send('key', '--repeat', '2', 'shift+Right')
                wait(lambda: document_checkpoint(pointer) == draft_state(None, untitled, ''), 'durable untitled draft')
                untitled_view = wait(lambda: view if (view := helpers.read(pointer).get('view', {})).get('anchor') == 5
                                     and view.get('cursor') == 7 else None, 'durable untitled selection')
                application.stop_core(process, session)

        run = base/'untitled'
        with helpers.launch(run, home, profile, **options) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                assert not named_window(control, 'Luma Notes')
                window = desk.open_app('Luma Notes', APP, desktop_id=DESKTOP)
                activate_window_menu(control, run, window['id'], desk.send)
                state = note_state(run, window, '', name='Untitled', reopened=False)
                assert state['pending'] and 'previous session' in state['message']
                desk.send('type', '--clearmodifiers', '--', 'attempted edit')
                assert note_state(run, window, '', name='Untitled')['pending']
                assert document_checkpoint(pointer) == draft_state(None, untitled, '')
                click_button(desk, window, 'recoverNote')
                state = note_state(run, window, untitled, dirty=True, name='Untitled', reopened=True)
                assert not state['pending'] and 'Recovered unsaved changes' in state['message']
                wait(lambda: all(diagnostic(run, window)[1].get('chrome', {}).get('editorView', {}).get(key)
                                 == untitled_view[key] for key in ('anchor', 'cursor')), 'manual recovery restores selection')
                assert sorted(p.name for p in home.iterdir() if p.is_file()) == [note.name]
                record('normal launch protects the untitled draft and restores its selection after the user chooses Recover Draft')

                activate_window_menu(control, run, window['id'], desk.send)
                desk.send('key', 'ctrl+n')
                click_button(desk, window, 'discardNote')
                note_state(run, window, '', name='Untitled')
                assert document_checkpoint(pointer) == dict(version=1, document=None)
                application.stop_core(process, session)

        run = base/'after-discard'
        with helpers.launch(run, home, profile, restore_apps=True, **options) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                window = wait(lambda: named_window(control, 'Luma Notes'), 'Notes after discarding a draft')
                state = note_state(run, window, '', name='Untitled', reopened=False)
                assert not state['message'] and document_checkpoint(pointer) == dict(version=1, document=None)
                record('choosing Discard clears the checkpoint and the discarded text stays absent after another failure')

        assert len(set(result['core_builds'])) == 1 and references() == original_references
        assert sources() == result['source_sha256']
        result['reference_unchanged'] = True
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
