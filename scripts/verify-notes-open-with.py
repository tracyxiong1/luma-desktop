#!/usr/bin/env python3
"""Open synthetic documents from Files in Notes through the actual application chooser."""
from hashlib import sha256
import json
from pathlib import Path
import runpy
import tempfile

from desktop_catalog import EntryError, read_entry
from validation import wait
from validation_apps import ROOT, desktop


NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-window-recovery.py'))
notes = NOTES['notes']
FILES = 'org.luma.Files'


def sources():
    names = ('scripts/run-session.py', 'src/luma/shell/startup.py', 'shell/main.py', 'shell/notes_windows.py',
             'shell/note_document.py', 'scripts/verify-notes-open-with.py')
    return {name: sha256((ROOT/name).read_bytes()).hexdigest() for name in names}


def exercise(desk, page, out, result):
    home = desk.run.parent/'home'
    document = home/'Tide 中文 100%.txt'
    original = 'Minutes for Thursday\n南门 14:00'
    document.write_text(original)
    protected = home/'Read Only.txt'
    protected.write_text('Keep original')
    protected.chmod(0o444)
    broken = home/'Broken.txt'
    invalid = b'\xff\xfeA'
    broken.write_bytes(invalid)
    press = page.keyboard.press
    read = notes.helpers.read

    def record(check):
        result['checks'].append(check)
        print(check, flush=True)

    def snapshot(name):
        page.wait_for_timeout(400)
        assert page.locator('body').get_attribute('data-state') == 'connected'
        page.screenshot(path=out/(name+'.png'))

    def preferences():
        return {p.name: p.read_bytes() for p in (desk.run/'config').glob('*mimeapps.list')}

    def active_files():
        return next((w for w in desk.state()['windows']
                     if w['app_id'] == FILES and w['active'] and not w['layout_pending']), None)

    def chooser():
        return read(desk.run/'shell-state.json').get('content_open', {})

    def dialog():
        return next((w for w in desk.state()['windows']
                     if w.get('shell_panel') == 'content_dialog' and w['visible']), None)

    def ready():
        view = chooser()
        ui = view.get('ui', {})
        if (view.get('request') and not view.get('busy') and ui.get('open', {}).get('enabled')
                and ui.get('request') == view['request'] and dialog()):
            return view

    entry = read_entry(notes.DESKTOP, desk.run/'data'/'applications'/notes.DESKTOP, {}, for_handlers=True)
    assert entry.explicit_mime_types == entry.mime_types == ('text/plain',)
    assert entry.argv({}, [document.as_uri()]) == [*entry.argv({}), str(document)]
    for uris in ([document.as_uri(), protected.as_uri()], ['https://example.invalid/note.txt']):
        try:
            entry.argv({}, uris)
        except EntryError:
            continue
        raise AssertionError('Notes accepted more than one file or a non-local address')
    record('The session entry declares optional text/plain support and accepts exactly one local file per request')

    prior = preferences()
    draft = desk.open_app('Luma Notes', notes.APP, desktop_id=notes.DESKTOP)
    NOTES['focused'](desk, draft, 1)
    page.keyboard.type('My draft')
    notes.note_state(desk.run, draft, 'My draft', dirty=True)
    first_files = desk.open_app('Files', FILES)

    def select(path, *, cancel=False, secondary=False):
        window = wait(active_files, 'Files focused')
        assert (window['id'] != first_files['id']) == secondary

        def files():
            return read(desk.run/('files-state-2.json' if secondary else 'files-state.json'))

        listing = wait(lambda: (f := files()) and not f.get('busy') and f.get('ui', {}).get('listing')
                       and any(r['name'] == path.name for r in f['rows']) and f, 'Files lists '+path.name)
        row = next(i for i, r in enumerate(listing['rows']) if r['name'] == path.name)
        ui = listing['ui']
        assert not ui['iconView'] and not ui['listingMoving'] and ui['firstVisibleIndex'] == 0
        box = dict(ui['listing'], width=170, height=ui['rowHeight'])
        box['y'] += row*ui['rowHeight']
        desk.send('mousemove', *desk.hit_point(window, box), 'click', 3)
        wait(lambda: (ui := files()['ui']).get('contextVisible') and ui['contextRow'] == row, 'Files context menu')
        if cancel:
            snapshot('context')
        if secondary:
            snapshot('second-context')
        action = wait(lambda: next((e['geometry'] for e in files()['ui']['contextEntries']
                                    if e['text'] == 'Open With…' and e['geometry']['enabled']), None),
                      'Open With menu entry')
        desk.click(window, action)
        view = wait(ready, 'application chooser')
        assert view['files'] in (str(path), path.as_uri())
        handlers = view['handlers']
        index = next(i for i, item in enumerate(handlers) if item['desktop_id'] == notes.DESKTOP)
        assert not handlers[index]['default']
        result['choices'][path.name] = [dict(id=item['desktop_id'], default=item['default']) for item in handlers]
        row = wait(lambda: next((item for item in chooser()['ui']['handlers']
                                 if item['index'] == index and item['in_view']), None), 'Luma Notes in Open With')
        desk.click(dialog(), row)
        view = wait(lambda: (v := ready()) and v['selected'] == index and v, 'Notes selected')
        if cancel:
            snapshot('choice')
            press('Escape')
            wait(lambda: not chooser().get('request') and not dialog(), 'chooser dismissed')
            assert [w['id'] for w in NOTES['roots'](desk.control)] == [draft['id']]
            return
        desk.click(dialog(), view['ui']['open'])
        return wait(lambda: next((w for w in NOTES['roots'](desk.control)
                                 if w['active'] and w['pid'] != draft['pid']), None), 'separate Notes document')

    def close(window):
        press('Meta+w')
        wait(lambda: not any(w['id'] == window['id'] for w in NOTES['roots'](desk.control)), 'document closed')
        notes.note_state(desk.run, draft, 'My draft', dirty=True)

    select(document, cancel=True)
    assert document.read_text() == original and preferences() == prior
    record('Open With offers Notes without making it the default, and Escape does not open the file')
    window = select(document)
    notes.note_state(desk.run, window, original, name=document.name)
    snapshot('opened')
    press('Control+End')
    page.keyboard.type('!')
    notes.note_state(desk.run, window, original+'!', dirty=True)
    assert document.read_text() == original
    press('Meta+s')
    notes.note_state(desk.run, window, original+'!', name=document.name)
    assert document.read_bytes() == (original+'!').encode()
    result['saved_sha256'] = sha256(document.read_bytes()).hexdigest()
    snapshot('saved')
    close(window)
    record('A file name with spaces, Chinese and a percent sign opens intact and only Save writes the edit')

    window = select(broken)
    error = notes.note_state(desk.run, window, '', name='Untitled')
    assert 'UTF-16' in error['message'] and broken.read_bytes() == invalid
    snapshot('invalid')
    close(window)
    record('An incomplete UTF-16 file leaves an untitled editor with an error and the original bytes intact')

    window = select(protected)
    notes.note_state(desk.run, window, 'Keep original', name=protected.name)
    press('Control+End')
    page.keyboard.type('!')
    press('Meta+s')
    wait(lambda: notes.diagnostic(desk.run, window)[1].get('note', {}).get('message')
         == 'This file is read-only. Use Save As to keep your changes.', 'read-only advice is visible')
    notes.note_state(desk.run, window, 'Keep original!', dirty=True)
    snapshot('protected')
    press('Meta+Shift+s')
    wait(lambda: (notes.named_window(desk.control, 'Save Note') or {}).get('active'), 'Save As')
    page.keyboard.type('Copy')
    press('Enter')
    notes.note_state(desk.run, window, 'Keep original!', name='Copy.txt')
    snapshot('copy')
    assert (home/'Copy.txt').read_text() == 'Keep original!'
    assert protected.read_bytes() == b'Keep original' and protected.stat().st_mode & 0o777 == 0o444
    close(window)
    record('A failed Save leaves a read-only file intact, and Save As keeps the edit in a new file')

    wait(active_files, 'Files regains focus')
    press('Meta+n')
    wait(lambda: (w := active_files()) and w['id'] != first_files['id'], 'second Files window active')
    window = select(document, secondary=True)
    notes.note_state(desk.run, window, original+'!', name=document.name)
    snapshot('second-open')
    assert sum(w['app_id'] == FILES and w['visible'] for w in desk.state()['windows']) == 2
    close(window)
    record('Open With in the second Files window reads the saved document while the first window stays open')
    assert preferences() == prior and broken.read_bytes() == invalid
    record('Existing Notes draft and MIME preferences remain unchanged')


def main():
    directory = ROOT/'.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix='notes-open-with-', dir=directory))
    print(out, flush=True)
    result = dict(passed=False, checks=[], choices={}, source_sha256=sources())
    try:
        with tempfile.TemporaryDirectory(prefix='luma-notes-') as base:
            with desktop(Path(base), extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'}) as (desk, page):
                result['core'] = desk.session['compositor_build']['sha256']
                result['browser'] = page.context.browser.version
                try:
                    exercise(desk, page, out, result)
                except Exception:
                    page.screenshot(path=out/'failure.png')
                    raise
        assert sources() == result['source_sha256'], 'Notes sources changed during verification'
        result['passed'] = True
    finally:
        (out/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
