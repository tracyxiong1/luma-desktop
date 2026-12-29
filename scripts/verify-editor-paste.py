#!/usr/bin/env python3
"""Exercise real editors through a browser, including save and selection after empty paste."""
import argparse
from pathlib import Path
import tempfile

from selection_fixture import SelectionFixture, build_client
from validation import wait
from validation_apps import CODE_APP_IDS, ROOT, code_command, desktop, executable, launch, startup_result
from validation_dock import activate_window


EDITORS = ('mousepad', 'featherpad', 'code', 'gedit', 'gnome-text-editor', 'geany', 'kate', 'xfwrite')
MIME = 'text/plain;charset=utf-8'
# Finish with a distinct nonempty transfer. A guard which swallowed all
# protected pastes, or reused the first payload, must fail the readback.
STAGES = (('text', 'Luma 中文 Café'), ('empty', ''), ('marked-empty', ''), ('marked-text', 'Après 清风'))


def transferred(state, generation, size, after=0):
    rows = [row for row in state['send']['transfers'] if row['source_generation'] == generation
            and row['mime'] in (MIME, 'text/plain')]
    if any(row['active'] for row in rows):
        return False
    reads = [row for row in rows if row['id'] > after]
    return bool(reads) and all(row['done'] and not row['error'] and
                               row['bytes'] == row['size'] == size for row in reads)


def saved(path, value):
    # Some editors append one final newline on save. Never strip other content.
    try:
        data = path.read_bytes()
        return data == value.encode() or (not value.endswith('\n') and data == (value + '\n').encode())
    except FileNotFoundError:
        return False


def readback_result(path, before, expected):
    """Classify a failed synthetic save without exposing bytes or lengths."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return 'missing'
    if data == before:
        return 'unchanged'
    text = data.rstrip(b'\r\n')
    want = expected.encode().rstrip(b'\r\n')
    if not text:
        return 'blank'
    if text == want:
        return 'matched' if data == expected.encode() else 'line-ending'
    if before.rstrip(b'\r\n') in text:
        return 'residual'
    if text in want:
        return 'partial'
    if want in text:
        return 'extra'
    return 'changed'


def prepare_paste(desk, editor, payload, seed, modified):
    # A nonempty paste must be the only edit since the last save. Code
    # can finish saving a dirty seed before its async paste is applied.
    if not payload:
        # Preserve an unsaved, single line. Geany may move the caret if it
        # has to insert the newline on save. The two GNOME editors keep an
        # implicit trailing newline, so Return there would add a blank line.
        newline = () if editor in ('gedit', 'gnome-text-editor') else ('key', 'Return')
        desk.send('key', 'ctrl+a', 'type', '--clearmodifiers', seed, *newline)
        if editor == 'code':
            wait(lambda: modified(True), 'Code received the unsaved seed')
    if editor == 'code':
        before = desk.control.request('metrics')['primary_generation']
    desk.send('key', 'ctrl+a')
    if editor == 'code':
        wait(lambda: desk.control.request('metrics')['primary_generation'] > before,
             'Code published the selection')
    return payload or seed + '\n'


def exercise(base, desk, page, editor, source):
    doc = base/'home'/'edit.txt'
    doc.write_text('original\n')
    command = code_command(base, doc) if editor == 'code' else [executable(editor), doc]

    def visible(predicate):
        return next((w for w in desk.state()['windows'] if w['mapped'] and w['visible'] and
                     w['buffer'] and predicate(w)), None)

    def activate(window):
        activate_window(desk.control, desk.run, window['id'], desk.send, settle=True)
        wait(lambda: visible(lambda w: w['id'] == window['id'] and w['active']), 'focused window')

    def modified(dirty):
        marker = '●' if editor == 'code' else '*'
        return visible(lambda w: w['id'] == window['id'] and w['active'] and
                       doc.name in w['title'] and w['title'].startswith(marker) == dirty)

    def save(value, operation):
        assert not saved(doc, value), 'a previous save could mask a missed paste or key'
        if editor == 'xfwrite':
            # The XIM commit and the next accelerator need separate event
            # turns. Use the editor's modified indicator as the receipt.
            wait(lambda: visible(lambda w: w['id'] == window['id'] and '(changed)' in w['title']),
                 'XFWrite has processed the edit')
        before = doc.read_bytes()
        step = 'modified'
        try:
            if editor in ('code', 'gedit'):
                wait(lambda: modified(True), 'Editor received the edit')
            step = 'readback'
            desk.send('key', 'ctrl+s')
            wait(lambda: saved(doc, value), 'exact contents in the original file', 6)
            if editor in ('code', 'gedit'):
                # The file changes before the application finishes saving.
                # Do not reuse a stale dirty indicator on the following edit.
                step = 'clean'
                wait(lambda: modified(False), 'Editor finished saving the edit')
        except AssertionError:
            print('CI_EDITOR_SAVE', stage, operation, step, readback_result(doc, before, value), flush=True)
            raise
        if editor == 'xfwrite':
            wait(lambda: visible(lambda w: w['id'] == window['id'] and w['title'] == window['title']),
                 'XFWrite finished saving')

    def clipboard():
        return desk.control.request('metrics')['clipboard_generation']

    probe = wait(lambda: visible(lambda w: w['title'].startswith('Luma Selection Probe')), 'clipboard owner')
    launch(desk, command)
    try:
        window = wait(lambda: visible(lambda w: w['active'] and w['role'] == 'application' and
                                      doc.name in w['title'].lower()), 'editor opens the requested file', 40)
    except AssertionError:
        print('CI_EDITOR_START', startup_result(desk.run, 'org.example.AppTest.desktop'), flush=True)
        raise
    assert window['backend'] == ('x11' if editor == 'xfwrite' else 'wayland')
    pid = window['x11_owner']['pid'] if window['backend'] == 'x11' else window['pid']
    assert Path('/proc', str(pid), 'exe').resolve() == Path(command[0]).resolve()
    if editor == 'code':
        assert window['app_id'] in CODE_APP_IDS, 'Unexpected Code window identity'
        # The workbench can map before the file pane handles shortcuts.
        page.wait_for_timeout(1200)
        desk.send('key', 'Escape', 'key', 'ctrl+1')

    completed = []
    for index, (stage, payload) in enumerate(STAGES):
        activate(probe)
        serial = source.wait(lambda s: s if s['keyboard_focus'] else None, 'owner has focus')['input_serial']
        desk.send('key', 'Tab')
        source.wait(lambda s: s['input_serial'] != serial, 'new keyboard serial')
        sample = base/stage
        sample.write_text(payload, encoding='utf-8')
        marker = ()
        if stage.startswith('marked-'):
            source.command('hold-send', MIME)
            marker = ('application/x-luma-sensitive', sample)
        previous = clipboard()
        generation = source.command('offer', MIME, sample, *marker, 'text/plain', sample)['source']['generation']
        source.command('sync')
        wait(lambda: clipboard() > previous, 'new clipboard owner')
        # Core retires a plain offer after all its text representations prove
        # empty. A sensitive offer stays owned by its source until a gesture.
        retired = stage == 'empty'
        accepted = previous + (2 if retired else 1)
        if retired:
            source.wait(lambda s: not s['source']['offered'], 'empty offer retired after capture', 4)
        assert clipboard() == accepted, stage
        activate(window)
        expected = prepare_paste(desk, editor, payload, f'selection{index}', modified)
        # An X11 focus change can start and cancel its own read. Those
        # requests must settle, but cannot prove the delayed paste. Plain
        # offers are captured before the shortcut and may already be retired.
        after = 0
        if marker:
            prior = source.command('sync')['send']['transfers']
            after = max((row['id'] for row in prior), default=0)
        desk.send('key', 'ctrl+v')
        if marker:
            source.wait(lambda s: any(row['id'] > after and row['source_generation'] == generation and row['active']
                                      and row['mime'] == MIME for row in s['send']['transfers']),
                        'delayed protected text request', 4)
            source.command('resume-send')
        size = len(payload.encode())
        source.wait(lambda s: transferred(s, generation, size, after), 'complete transfer', 4)
        # The source closes its pipe before the receiving event loop handles EOF.
        page.wait_for_timeout(250)
        save(expected, 'paste')
        if not payload:
            # A single key must still replace the full original selection.
            desk.send('key', 'x')
            save('x', 'replace')
        state = source.command('sync')
        assert state['source']['offered'] == (not retired) and state['source']['generation'] == generation
        assert clipboard() == accepted and transferred(state, generation, size, after)
        completed.append(stage)
    return completed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--editor', choices=EDITORS, required=True)
    parser.add_argument('--scale', type=int, choices=(1, 2), default=1)
    parser.add_argument('--with-ime', action='store_true')
    args = parser.parse_args()
    parent = ROOT/'.local/verification'
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='editor-', dir=parent) as temp:
        base = Path(temp)
        binary = build_client(base/'build')
        with desktop(base, scale=args.scale, x11=args.editor == 'xfwrite', ime=args.with_ime) as (desk, page):
            with SelectionFixture(binary, desk.session, desk.run) as source:
                completed = exercise(base, desk, page, args.editor, source)
    print('CI_EDITOR', args.editor, *completed)


if __name__ == '__main__':
    main()
