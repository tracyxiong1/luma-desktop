#!/usr/bin/env python3
"""Verify independent saved Notes editor positions after compositor loss."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import time

from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('notes_windows', ROOT/'scripts/verify-notes-window-recovery.py')
windows = importlib.util.module_from_spec(spec)
spec.loader.exec_module(windows)
notes, application, helpers = windows.notes, windows.application, windows.helpers
SELECTION_STEPS = 5


def read_view(run, window, slot):
    # A frame swap can lag the live range. Check both in the same snapshot.
    snapshot = notes.diagnostic(run, window, slot)[1]
    view = snapshot.get('chrome', {}).get('editorView', {})
    if view and snapshot.get('selection') == sorted((view['anchor'], view['cursor'])):
        return view
    return {}


def backward_selection(run, window):
    # An intermediate Shift+Left frame is already a backward selection.
    view = read_view(run, window, 1)
    if view and view['anchor'] - view['cursor'] == SELECTION_STEPS and view['scroll_y'] > 100:
        return view


def committed(run, window, slot, record, text):
    def check():
        view = read_view(run, window, slot)
        saved = helpers.read(record).get('view')
        if (view and saved and saved['anchor'] == view['anchor'] and saved['cursor'] == view['cursor']
                and abs(saved['scroll_y'] - view['scroll_y']) < 1 and saved['text_sha256'] == notes.digest(text)):
            return view
    return wait(check, 'durable editor state matches the visible caret, selection and scroll')


def ensure_view(run, window, slot, expected):
    def check():
        actual = read_view(run, window, slot)
        if (actual and actual['anchor'] == expected['anchor'] and actual['cursor'] == expected['cursor']
                and abs(actual['scroll_y'] - expected['scroll_y']) < 1):
            return actual
    return wait(check, 'restored editor shows the committed view')


def open_first(desk, window, path, text, slot):
    windows.focused(desk, window, slot)
    desk.send('key', 'ctrl+o')
    dialog = wait(lambda: notes.named_window(desk.control, 'Open Note'), 'real Open Note dialog')
    notes.click_fraction(desk, dialog, .38, .135)
    desk.send('key', 'Return')
    notes.note_state(desk.run, window, text, name=path.name, slot=slot)
    # The document can change before the transient releases keyboard focus.
    wait(lambda: notes.diagnostic(desk.run, window, slot)[1].get('focused'),
         'opened Notes editor has focus')


def replace_selected(text, view, replacement):
    # The editor's cursor coordinates count UTF-16 code units.
    start, end = sorted((view['anchor'], view['cursor']))
    data = text.encode('utf-16-le')
    return (data[:2*start] + replacement.encode('utf-16-le') + data[2*end:]).decode('utf-16-le')


def main():
    base = ROOT/'.local/verification'/f'notes-view-recovery-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    alpha, beta = home/'Alpha.txt', home/'00-Beta.txt'
    alpha_text = '\n'.join(f'Alpha 🗒 line {i:02d} with its own saved text' for i in range(90))
    beta_text = '\n'.join(f'Beta 🐧 line {i:02d} with enough text to scroll' for i in range(68))
    beta_draft = beta_text + ' local'
    alpha.write_text(alpha_text, encoding='utf-8')
    options = dict(demo=False, extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'})
    result = dict(passed=False, checks=[], core_builds=[], source_sha256=windows.sources() | {
        str(Path(__file__).relative_to(ROOT)): hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    })

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        run = base/'original'
        with helpers.launch(run, home, profile, **options) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                epoch = control.epoch
                desk = helpers.Desktop(run, session, control)
                first = desk.open_app('Luma Notes', notes.APP, desktop_id=notes.DESKTOP)
                open_first(desk, first, alpha, alpha_text, 1)
                desk.send('key', 'ctrl+Home')
                desk.send('key', '--repeat', '42', '--delay', '10', 'Down')
                desk.send('key', 'End')
                desk.send('key', '--repeat', str(SELECTION_STEPS), 'shift+Left')
                selected = wait(lambda: backward_selection(run, first), 'complete backward selection below the fold')
                scroll = notes.diagnostic(run, first)[1]['chrome']['noteEditor']
                first = windows.by_title(control, alpha)
                desk.send('mousemove', first['x'] + round(scroll['x'] + scroll['width']/2),
                          first['y'] + round(scroll['y'] + scroll['height']/2), 'click', '--repeat', '3', '5')
                wait(lambda: read_view(run, first, 1).get('scroll_y', 0) > selected['scroll_y']+50,
                     'real mouse wheel moves the viewport independently of the selected text')
                alpha_record = profile/'state/notes-document.json'
                alpha_view = committed(run, first, 1, alpha_record, alpha_text)
                assert (alpha_view['anchor'], alpha_view['cursor']) == (selected['anchor'], selected['cursor'])
                assert 'draft' not in helpers.read(alpha_record)
                record('real keyboard selection and pointer scroll checkpoint the clean editor independently')

                beta.write_text(beta_text, encoding='utf-8')
                notes.click_button(desk, first, 'newNoteWindow')
                second = wait(lambda: next((w for w in windows.roots(control) if w['id'] != first['id']), None),
                              'independent second Notes window')
                open_first(desk, second, beta, beta_text, 2)
                desk.send('key', 'ctrl+End', 'space', 'l', 'o', 'c', 'a', 'l')
                notes.note_state(run, second, beta_draft, dirty=True, name=beta.name, slot=2)
                desk.send('key', '--repeat', '9', '--delay', '10', 'Up')
                identity = helpers.read(profile/'state/notes-windows.json')['windows'][1]['identity']
                beta_record = profile/'state'/f'notes-document.{identity}.json'
                beta_view = committed(run, second, 2, beta_record, beta_draft)
                assert beta_view['anchor'] == beta_view['cursor'] and beta_view['scroll_y'] > 100
                assert beta_view != alpha_view and helpers.read(beta_record)['draft']['text'] == beta_draft
                assert beta.read_text() == beta_text
                wait(lambda: application.saved(profile/'state/applications.json', {notes.DESKTOP}), 'mapped Notes intent')
                application.stop_core(process, session)
                record('second window checkpoints its distinct insertion position together with the unsaved draft')

        plain = base/'changed-copy'
        shutil.copytree(profile, plain)
        changed = 'Externally changed file\n' * 90
        alpha.write_text(changed, encoding='utf-8')
        run = base/'changed'
        with helpers.launch(run, home, plain, restore_apps=True, **options) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                first = wait(lambda: windows.by_title(control, alpha), 'changed file reopened')
                notes.note_state(run, first, changed, name=alpha.name, reopened=True)
                ensure_view(run, first, 1, dict(anchor=0, cursor=0, scroll_y=0))
        alpha.write_text(alpha_text, encoding='utf-8')
        record('a changed clean document opens at the start instead of applying an earlier text version position')

        run = base/'restored'
        with helpers.launch(run, home, profile, remote=True, restore_apps=True, **options) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                assert control.epoch != epoch
                first = wait(lambda: windows.by_title(control, alpha), 'clean window in authenticated session')
                second = wait(lambda: windows.by_title(control, beta), 'draft window in authenticated session')
                notes.note_state(run, first, alpha_text, name=alpha.name, reopened=True)
                notes.note_state(run, second, beta_draft, dirty=True, name=beta.name, reopened=True, slot=2)
                ensure_view(run, first, 1, alpha_view)
                ensure_view(run, second, 2, beta_view)
                assert control.state()['state']['launch_intents']['total_accepted'] == '0'
                record('authenticated RFB restores both editor views, including direction and scroll, before input')

                client = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, client)
                    for window, path, text, view, slot in (
                            (first, alpha, alpha_text, alpha_view, 1), (second, beta, beta_draft, beta_view, 2)):
                        activate_window_menu(control, run, window['id'], desk.send)
                        wait(lambda: notes.diagnostic(run, window, slot)[1].get('focused'), 'recovered editor focused')
                        desk.send('key', 'x')
                        notes.note_state(run, window, replace_selected(text, view, 'x'), dirty=True,
                                         name=path.name, slot=slot)
                    assert alpha.read_text() == alpha_text and beta.read_text() == beta_text
                finally:
                    client.close(control)
                record('real remote typing replaces the original selection and inserts at the other original caret')
        assert len(set(result['core_builds'])) == 1
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
