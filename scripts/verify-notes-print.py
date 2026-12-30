#!/usr/bin/env python3
"""Exercise Notes print preview, cancellation and saved PDFs through a private desktop viewer."""
import argparse
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import runpy
import tempfile

from PIL import Image, ImageChops

from pdf_search_extract import load_pdfium
from validation import wait
from validation_apps import ROOT, desktop


NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-window-recovery.py'))
notes = NOTES['notes']


def sources():
    names = ('scripts/verify-notes-print.py', 'scripts/verify-notes-recovery.py', 'scripts/validation_apps.py',
             'shell/Probe.qml', 'shell/NotePrintDialog.qml', 'shell/NoteFileDialog.qml', 'shell/note_print.py',
             'shell/note_pdf_text.py', 'shell/note_document.py', 'shell/notes_windows.py', 'shell/panel_translations.py')
    return {name: sha256((ROOT/name).read_bytes()).hexdigest() for name in names}


def pdf_pages(path, paper):
    width, height = {'A4': (595, 842), 'Letter': (612, 792)}[paper]
    pages = []
    with load_pdfium().PdfDocument(path.read_bytes()) as document:
        for page in document:
            with closing(page), closing(page.get_textpage()) as text:
                assert abs(page.get_width() - width) <= 1 and abs(page.get_height() - height) <= 1
                pages.append(''.join(text.get_text_bounded().split()))
    assert pages and all(pages)
    return pages


def exercise(desk, page, out, result):
    home = desk.run.parent/'home'
    chinese = result['chinese']
    preview, save, opening = ('打印', '存储 PDF', '打开备忘录') if chinese else ('Print', 'Save PDF', 'Open Note')
    original = '\n'.join(['Start 备忘录'] + [f'Item{n:03d} Agenda' for n in range(1, 97)] + ['End 完成'])
    edited = original + '!'
    source = home/'Meeting.txt'
    source.write_text(original)
    before = source.stat()
    press = page.keyboard.press

    def record(check):
        result['checks'].append(check)
        print(check, flush=True)

    def frame():
        assert page.locator('body').get_attribute('data-state') == 'connected'
        return Image.open(BytesIO(page.locator('canvas:visible').first.screenshot())).convert('RGB')

    def changed(first, second):
        histogram = ImageChops.difference(first, second).convert('L').histogram()
        return sum(histogram[30:]) / (first.width * first.height)

    def capture(name, *, distinct=None, matches=None):
        previous = None
        def settled():
            nonlocal previous
            current = frame()
            same = previous is not None and changed(previous, current) < .0002
            previous = current
            if not same or (distinct and changed(distinct, current) < .0003):
                return None
            if matches and changed(matches, current) > .001:
                return None
            return current
        try:
            image = wait(settled, 'stable rendered '+name, timeout=6)
        finally:
            if previous:
                previous.save(out/(name+'.png'))
        return image

    def active(title):
        window = notes.named_window(desk.control, title)
        return window if window and window['active'] and window.get('buffer') else None

    def opened(title):
        return wait(lambda: active(title), title+' becomes the active dialog')

    other = desk.open_app('Luma Notes', notes.APP, desktop_id=notes.DESKTOP)
    NOTES['focused'](desk, other, 1)
    page.keyboard.type('Separate draft')
    notes.note_state(desk.run, other, 'Separate draft', dirty=True)
    press('Meta+Shift+n')
    window = wait(lambda: next((w for w in notes.application.windows(desk.control, notes.APP)
                                if w['id'] != other['id'] and w['active']), None), 'second Notes editor')
    notes.note_state(desk.run, window, '', slot=2)

    def state():
        return notes.diagnostic(desk.run, window, 2)[1]

    press('Meta+o')
    opened(opening)
    press('Enter')
    notes.note_state(desk.run, window, original, name=source.name, slot=2)
    wait(lambda: state().get('focused'), 'the opened document receives focus')
    press('Control+End')
    page.keyboard.type('!')
    notes.note_state(desk.run, window, edited, name=source.name, dirty=True, slot=2)
    press('Shift+Home')
    selected = wait(lambda: (s := state().get('selection')) and s[0] != s[1] and s,
                    'only the final line of a multipage note is selected')
    assert sorted(selected) == [edited.rindex('\n')+1, len(edited)]

    def preserved():
        wait(lambda: state().get('focused') and state()['selection'] == selected, 'same selection and focus')
        notes.note_state(desk.run, window, edited, name=source.name, dirty=True, slot=2)
        notes.note_state(desk.run, other, 'Separate draft', dirty=True)
        assert not notes.named_window(desk.control, preview) and not notes.named_window(desk.control, save)
        assert source.read_text() == original
        assert (before.st_ino, before.st_mtime_ns) == (source.stat().st_ino, source.stat().st_mtime_ns)

    def show():
        dialog = opened(preview)
        assert dialog['pid'] == window['pid'] and dialog['id'] not in (window['id'], other['id'])
        assert not any(w['active'] for w in notes.application.windows(desk.control, notes.APP)
                       if w['id'] in (window['id'], other['id']))
        return dialog['id']

    def export(name, paper):
        press('Enter')
        opened(save)
        press('Control+a')
        page.keyboard.type(name)
        press('Enter')
        path = home/(name+'.pdf')
        wait(lambda: path.is_file() and path.stat().st_size and state().get('focused'), 'private PDF committed')
        preserved()
        pages = pdf_pages(path, paper)
        result['exports'][name] = dict(paper=paper, pages=len(pages), sha256=sha256(path.read_bytes()).hexdigest())
        return pages

    capture('editor')
    press('Meta+p')
    dialog = show()
    first = capture('first-page')
    press('ArrowRight')
    second = capture('second-page', distinct=first)
    press('PageUp')
    capture('back-to-first', matches=first)
    press('PageDown')
    capture('forward-again', matches=second)
    press('Meta+=')
    capture('zoom', distinct=second)
    press('Meta+0')
    capture('fit', matches=second)
    press('Enter')
    opened(save)
    capture('picker')
    press('Escape')
    assert show() == dialog
    capture('cancel-picker', matches=second)
    press('Escape')
    preserved()
    assert not list(home.glob('*.pdf'))
    record('Command-P navigates and zooms. Cancelling Save PDF returns to the same page, then to the same selection')

    press('Control+p')
    show()
    capture('control-p', matches=first)
    pages = export('Full', 'A4')
    assert len(pages) >= 3 and ''.join(pages) == ''.join(edited.split()), pages
    record('Ctrl-P exports all numbered lines with both CJK markers and the unsaved edit on A4')

    def menu():
        return notes.helpers.read(desk.run/'shell-state.json')['top_panel']['application_menu']

    exported = wait(lambda: (m := menu()).get('window') == str(window['id']) and m.get('entries') and m,
                    'active note exports a File menu')
    index, = [i for i, item in enumerate(exported['entries'][0]['children']) if item.get('shortcut') == 'Ctrl+P']
    bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')
    desk.click(bar, exported['headers'][0])
    wait(lambda: menu()['opened'] and menu()['focused'] and not menu()['preparing'], 'real File menu')
    press('Home')
    wait(lambda: menu()['selection'] == 0, 'first file action')
    for i in range(index):
        press('ArrowDown')
        wait(lambda: menu()['selection'] == i+1, 'advance to Print')
    capture('file-menu')
    press('Enter')
    show()
    press('ArrowRight')
    capture('menu-second')
    # Reverse tab order from Save as PDF, through Cancel to the current-page radio.
    press('Shift+Tab')
    press('Shift+Tab')
    press('Space')
    capture('current-only')
    for _ in range(2):
        press('Tab')
    subset = export('Current', 'A4')
    assert subset == [pages[1]]
    record('File > Print exports exactly the displayed second page as independently parsed PDF text')

    press('Meta+p')
    show()
    for _ in range(4):
        press('Shift+Tab')
    press('Space')
    capture('letter')
    for _ in range(4):
        press('Tab')
    letter = export('Letter', 'Letter')
    assert ''.join(letter) == ''.join(edited.split())
    record('US Letter exports the complete note with the selected physical page size')

    press('Meta+z')
    notes.note_state(desk.run, window, original, name=source.name, slot=2)
    notes.note_state(desk.run, other, 'Separate draft', dirty=True)
    assert source.read_text() == original and sorted(p.stem for p in home.glob('*.pdf')) == ['Current','Full','Letter']
    record('One undo reverts only the unsaved edit. The original document and other draft are unchanged')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chinese', action='store_true')
    parser.add_argument('--scale', type=int, choices=(1, 2), default=1)
    args = parser.parse_args()
    out = Path(tempfile.mkdtemp(prefix='notes-print-', dir=ROOT/'.local/verification'))
    print(out, flush=True)
    result = dict(passed=False, chinese=args.chinese, scale=args.scale, source_sha256=sources(), checks=[], exports={})
    env = {'LUMA_VERIFY_NOTE_DIGEST': '1'}
    if args.chinese:
        env['LC_ALL'] = 'zh_CN.UTF-8'
    try:
        with desktop(out, scale=args.scale, extra_env=env) as (desk, page):
            result['core'] = desk.session['compositor_build']['sha256']
            result['browser'] = page.context.browser.version
            try:
                exercise(desk, page, out, result)
            except Exception:
                page.screenshot(path=out/'failure.png')
                raise
        assert sources() == result['source_sha256']
        result['passed'] = True
    finally:
        (out/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
