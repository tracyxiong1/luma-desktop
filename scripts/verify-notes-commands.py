#!/usr/bin/env python3
"""Verify Notes command keys through the remote viewer and read back saved fixtures."""
from hashlib import sha256
import json
from pathlib import Path
import runpy
import tempfile

from collaboration_notes import context as notes_context
from validation import wait
from validation_apps import ROOT, desktop


NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-window-recovery.py'))
notes = NOTES['notes']


def sources():
    dependencies = ('scripts/verify-notes-commands.py', 'scripts/validation_apps.py', 'scripts/collaboration_notes.py',
                    'remote/viewer.js', 'remote/text-input.js',
                    'shell/panel_translations.py', 'ui/Luma/ChromeButton.qml')
    return NOTES['sources']() | {name: sha256((ROOT/name).read_bytes()).hexdigest() for name in dependencies}


def exercise(desk, page, out, record, result):
    press = page.keyboard.press
    original = 'Wednesday\nContact Alex at 12\nContact Sam at 14'
    home = desk.run.parent/'home'
    document = home/'Minutes.txt'
    document.write_text(original)
    window = desk.open_app('Luma Notes', notes.APP, desktop_id=notes.DESKTOP)
    NOTES['focused'](desk, window, 1)

    def snapshot(name):
        page.wait_for_timeout(350)
        assert page.locator('body').get_attribute('data-state') == 'connected'
        page.screenshot(path=out/(name+'.png'))

    def state():
        return notes.diagnostic(desk.run, window)[1]

    def chrome():
        return state().get('chrome', {})

    def roots():
        return NOTES['roots'](desk.control)

    def active(dialog):
        return (notes.named_window(desk.control, dialog) or {}).get('active')

    def expect_notes(modal, name, sequence):
        # A visible sheet alone cannot confirm a save or expose the parent editor.
        receipt = dict(id=sequence, status='success', code='saved') if sequence else None

        def matches():
            current = next((w for w in notes.application.windows(desk.control, notes.APP)
                            if w['active'] and w['visible']), None)
            app, controls = notes_context(desk.run, current)
            if (app.get('slot') != 1 or app.get('document') != name or app.get('modal') != modal
                    or app.get('result') != receipt or app.get('dirty') is not False):
                return False
            if modal:
                return current.get('modal_hint') and current.get('parent') == window['id'] and not controls
            return current['id'] == window['id'] and app['focus'] == 'editor' and 'notes:noteEditor' in controls

        wait(matches, 'the Notes collaboration target and save receipt match the active window')

    def check_file(label, file, expected):
        data = file.read_bytes()
        assert data == expected.encode()
        result['files'][label] = dict(name=file.name, bytes=len(data), sha256=sha256(data).hexdigest())

    press('Meta+o')
    wait(lambda: active('Open Note'), 'Open is the active window')
    expect_notes('open', 'Untitled', None)
    snapshot('open')
    press('Enter')
    notes.note_state(desk.run, window, original, name=document.name)
    wait(lambda: state().get('focused'), 'the opened note has focus')
    press('Meta+a')
    wait(lambda: state()['selection'] == [0, len(original)], 'all three lines are selected')
    press('Meta+p')
    wait(lambda: active('Print'), 'Command-P opens the native print preview')
    snapshot('print')
    press('Escape')
    wait(lambda: not notes.named_window(desk.control, 'Print') and state().get('focused'),
         'Escape returns focus to the same note')
    assert state()['selection'] == [0, len(original)]
    press('Meta+s')
    expect_notes(None, document.name, 1)
    notes.note_state(desk.run, window, original)
    assert state()['selection'] == [0, len(original)]
    check_file('after_print', document, original)
    record('Command-P protects the selection and the saved document')

    press('Meta+Shift+s')
    wait(lambda: active('Save Note'), 'Save As has focus')
    expect_notes('save', document.name, 1)
    press('Meta+a')
    snapshot('save-name')
    # Typing must replace the extension too, not leave a.txt or a duplicate suffix.
    page.keyboard.type('Plan.txt')
    press('Enter')
    copy = home/'Plan.txt'
    wait(lambda: copy.is_file() and copy.read_text() == original, 'Save As writes the requested name')
    wait(lambda: state().get('focused'), 'the saved copy has focus')
    expect_notes(None, copy.name, 2)
    assert set(home.glob('*.txt')) == {document, copy}
    record('Command-A in Save As selects the complete name without changing it')

    before = document.stat()
    press('Meta+Shift+s')
    wait(lambda: active('Save Note'), 'Save As has focus')
    page.keyboard.type('Minutes')
    press('Enter')
    snapshot('confirm-replacement')
    assert active('Save Note')
    press('Escape')
    snapshot('cancel-replacement')
    assert active('Save Note')  # Escape dismissed only the warning, not the picker.
    expect_notes('save', copy.name, 2)
    page.keyboard.type('Mira')
    press('Enter')
    copy = home/'Mira.txt'
    wait(lambda: copy.is_file() and state().get('focused'), 'renamed copy is active')
    notes.note_state(desk.run, window, original, name=copy.name)
    expect_notes(None, copy.name, 3)
    check_file('after_cancel', document, original)
    after = document.stat()
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
    check_file('after_rename', copy, original)
    record('Cancel in the overwrite prompt preserves the file and reselects the name without its extension')
    record('Open and Save As isolate the editor. Only completed saves publish fresh collaboration receipts')

    press('Meta+f')
    wait(lambda: chrome().get('find', {}).get('focused'), 'Find is focused')
    page.keyboard.type('Contact')
    wait(lambda: chrome()['find']['count'] == 2, 'two matches before Return')
    press('Enter')
    wait(lambda: chrome()['find']['current'] == 1, 'first match selected')
    press('Meta+g')
    wait(lambda: chrome()['find']['current'] == 2, 'second match selected')
    press('Meta+Alt+f')
    wait(lambda: chrome()['find'].get('replacementFocused'), 'Replace is focused')
    page.keyboard.type('Call')
    snapshot('replace')
    press('Enter')
    changed = original.replace('Contact Sam', 'Call Sam')
    notes.note_state(desk.run, window, changed, dirty=True)
    wait(lambda: chrome()['find']['count'] == 1, 'only the chosen match was edited')
    snapshot('replaced')
    press('Escape')
    wait(lambda: state().get('focused'), 'Escape returns focus to the document')
    press('Meta+z')
    notes.note_state(desk.run, window, original)
    assert copy.read_text() == original
    record('Command-Option-F replaces only the selected occurrence with a single undo step')

    press('Meta+f')
    wait(lambda: chrome().get('find', {}).get('focused'), 'Find is focused again')
    page.keyboard.type('Contact')
    press('Enter')
    wait(lambda: chrome()['find']['current'], 'search selects a match')
    page.keyboard.type('x')
    wait(lambda: chrome()['find']['missing'] and state()['selection'][0] == state()['selection'][1],
         'a new query clears the old match')
    snapshot('missing')
    press('Escape')
    wait(lambda: state().get('focused'), 'the editor regains focus')
    notes.note_state(desk.run, window, original)
    record('An unmatched query clears the old search selection without changing the document')

    press('Control+End')
    page.keyboard.type('!')
    notes.note_state(desk.run, window, original+'!', dirty=True)
    for create in ('Meta+n', 'Meta+Shift+n', 'Control+Shift+n'):
        press(create)
        second = wait(lambda: next((w for w in roots() if w['id'] != window['id'] and w['active']), None),
                      'another Notes window has focus')
        notes.note_state(desk.run, second, '', slot=2)
        notes.note_state(desk.run, window, original+'!', dirty=True)
        snapshot('new-'+create)
        press('Meta+w')
        wait(lambda: [w['id'] for w in roots()] == [window['id']] and state().get('focused'),
             'only the first window remains')
        # Keep the editor idle beyond the Wayland repeat delay. Escape would mask a stuck key.
        page.wait_for_timeout(1500)
        notes.note_state(desk.run, window, original+'!', dirty=True)
        snapshot('closed-'+create)
        assert copy.read_text() == original
        record(create+' creates an independent document and Command-W does not type into the original')

    press('Meta+w')
    wait(lambda: chrome().get('saveBeforeClose'), 'closing a dirty note prompts to save')
    snapshot('save-before-close')
    press('Escape')
    wait(lambda: not chrome().get('saveBeforeClose') and state().get('focused'), 'Escape keeps the dirty note')
    notes.note_state(desk.run, window, original+'!', dirty=True)
    assert copy.read_text() == original
    press('Meta+w')
    wait(lambda: chrome().get('saveBeforeClose'), 'the confirmation opens again')
    press('Enter')
    wait(lambda: copy.read_text() == original+'!' and not roots(), 'Enter saves and closes the document')
    check_file('after_close', copy, original+'!')
    check_file('original', document, original)
    record('Escape cancels closing, Return commits the copy, original bytes preserved')


def main():
    directory = ROOT/'.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix='notes-commands-', dir=directory))
    print(out, flush=True)
    result = dict(passed=False, checks=[], files={}, source_sha256=sources())

    def record(check):
        print(check, flush=True)
        result['checks'].append(check)

    try:
        with tempfile.TemporaryDirectory(prefix='luma-notes-', dir=out) as base:
            with desktop(Path(base), extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'}) as (desk, page):
                result['core'] = desk.session['compositor_build']['sha256']
                result['browser'] = page.context.browser.version
                exercise(desk, page, out, record, result)
        assert result['source_sha256'] == sources(), 'Source files changed during verification'
        result['passed'] = True
    finally:
        (out/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
