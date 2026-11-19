#!/usr/bin/env python3
"""Save and reopen a real Notes document across compositor failure."""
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
    for name in ('scripts/verify-notes-recovery.py', 'shell/main.py', 'shell/Probe.qml', 'shell/note_document.py'):
        values[name] = hashlib.sha256((ROOT/name).read_bytes()).hexdigest()
    return values


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def named_window(control, title):
    return next((w for w in application.windows(control, APP) if w['title'] == title and w['visible']), None)


def diagnostic(run, window):
    row = next((launch for launch in application.service(run).get('launches', [])
                if launch['pid'] == window['pid']), None)
    if not row:
        return None, {}
    assert row['desktop_id'] == DESKTOP
    directory = run/'applications'/row['instance']
    return directory, helpers.read(directory/'ime.json')


def note_state(run, window, text, *, dirty=False, name=None, reopened=None):
    def matches():
        directory, state = diagnostic(run, window)
        if directory is None:
            return None
        assert 'text' not in state and 'preedit' not in state and not (directory/'input.txt').exists()
        note = state.get('note', {})
        return note if (note.get('text_sha256') == digest(text) and note.get('dirty') is dirty
                        and (name is None or note['name'] == name)
                        and (reopened is None or note['reopened'] is reopened)) else None
    return wait(matches, 'rendered Notes editor text and saved state')


def click_fraction(desk, window, x, y):
    # The locked Qt Quick FileDialog uses its fixed-size default layout on this output.
    desk.click(window, dict(x=window['width']*x, y=window['height']*y, width=0, height=0))


def main():
    base = ROOT/'.local/verification'/f'notes-recovery-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    note = home/'Meeting.txt'
    pointer = profile/'state/notes-document.json'
    intent = profile/'state/applications.json'
    note_pointer = dict(version=1, document=str(note))
    options = dict(demo=False, extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'})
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
                dialog = wait(lambda: named_window(control, 'Save Note'), 'real Qt Quick Save Note dialog')
                click_fraction(desk, dialog, .43, .865)
                desk.send('type', '--clearmodifiers', '--', note.name)
                click_fraction(desk, dialog, .77, .94)
                wait(lambda: note.is_file() and note.read_bytes() == b'First saved version', 'atomic new note save')
                note_state(run, window, 'First saved version', name=note.name)
                assert helpers.read(pointer) == note_pointer and pointer.stat().st_mode & 0o777 == 0o600
                record('real Save Note writes a UTF-8 file and stores its path in a private profile record')

                desk.send('key', 'ctrl+n')
                note_state(run, window, '', name='Untitled')
                assert helpers.read(pointer) == dict(version=1, document=None)
                desk.send('key', 'ctrl+o')
                dialog = wait(lambda: named_window(control, 'Open Note'), 'real Qt Quick Open Note dialog')
                click_fraction(desk, dialog, .38, .135)
                desk.send('key', 'Return')
                note_state(run, window, 'First saved version', name=note.name)
                assert helpers.read(pointer) == note_pointer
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
                desk.send('key', 'ctrl+s')
                wait(lambda: 'changed on disk' in diagnostic(run, window)[1].get('note', {}).get('message', ''),
                     'Notes reports external modification')
                assert note.read_text() == external and helpers.read(pointer) == note_pointer
                wait(lambda: application.saved(intent, {DESKTOP}), 'Core-confirmed managed Notes recovery intent')
                old_pid, old_epoch = window['pid'], control.epoch
                application.stop_core(process, session)
                assert note.read_text() == external and helpers.read(pointer) == note_pointer
                record('external modification stays on disk when Save is refused and the Core is killed')

        run = base/'remote'
        with helpers.launch(run, home, profile, remote=True, restore_apps=True, **options) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                assert control.epoch != old_epoch
                window = wait(lambda: named_window(control, 'Luma Notes'), 'automatically reopened Notes')
                assert window['pid'] != old_pid
                restored = note_state(run, window, external, name=note.name, reopened=True)
                assert not restored['message'] and helpers.read(pointer) == note_pointer
                assert control.state()['state']['launch_intents']['total_accepted'] == '0'
                record('new authenticated session reads the current disk bytes before any client input')

                remote = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, remote)
                    activate_window_menu(control, run, window['id'], desk.send)
                    desk.send('key', 'ctrl+a')
                    desk.send('type', '--clearmodifiers', '--', 'remote edit')
                    note_state(run, window, 'remote edit', dirty=True)
                    desk.send('key', 'ctrl+n')
                    wait(lambda: diagnostic(run, window)[1].get('focused') is False, 'discard confirmation takes focus')
                    desk.send('key', 'Escape')
                    wait(lambda: diagnostic(run, window)[1].get('focused') is True, 'cancel restores editor focus')
                    note_state(run, window, 'remote edit', dirty=True)
                    assert note.read_text() == external
                    record('canceling the discard prompt keeps the dirty editor and the current file')
                    desk.send('key', 'ctrl+s')
                    note_state(run, window, 'remote edit')
                    assert note.read_bytes() == b'remote edit'
                    record('real authenticated keyboard edits and saves the reopened document')
                finally:
                    remote.close(control)
                application.stop_core(process, session)

        note.unlink()
        run = base/'missing'
        with helpers.launch(run, home, profile, restore_apps=True, **options) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                window = wait(lambda: named_window(control, 'Luma Notes'), 'Notes opens after the original file was removed')
                state = note_state(run, window, '', name='Untitled', reopened=False)
                assert 'could not be reopened' in state['message']
                assert not note.exists() and helpers.read(pointer) == note_pointer
                record('a missing document leaves an editable untitled note, a warning and the original location')

        assert len(set(result['core_builds'])) == 1 and references() == original_references
        assert sources() == result['source_sha256']
        result['reference_unchanged'] = True
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
