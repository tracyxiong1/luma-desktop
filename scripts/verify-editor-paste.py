#!/usr/bin/env python3
"""Exercise real editors through a browser, including save and selection after empty paste."""
import argparse
import json
from pathlib import Path
import tempfile

from selection_fixture import SelectionFixture, build_client
from validation import wait
from validation_apps import ROOT, code_command, desktop, executable, launch
from validation_dock import activate_window


EDITORS = ('mousepad', 'featherpad', 'code', 'gedit', 'gnome-text-editor', 'geany', 'kate', 'xfwrite')
MIME = 'text/plain;charset=utf-8'
STAGES = ('text', 'empty', 'marked-empty')


def transferred(state, generation, size):
    rows = [row for row in state['send']['transfers'] if row['source_generation'] == generation
            and row['mime'] in (MIME, 'text/plain')]
    return bool(rows) and all(row['done'] and not row['active'] and not row['error'] and
                              row['bytes'] == row['size'] == size for row in rows)


def saved(path, value):
    # Some editors append one final newline on save. Never strip other content.
    try:
        return path.read_bytes() in (value.encode(), (value + '\n').encode())
    except FileNotFoundError:
        return False


def startup_result(run):
    # An isolated desktop launches just the editor through the app service.
    # Keep raw output, paths, arguments and titles inside that desktop.
    try:
        state = json.loads((run/'application-service-state.json').read_text())
        launches = [item for item in state['launches'] if item['desktop_id'] == 'org.example.AppTest.desktop']
        if len(launches) != 1:
            return 'unconfirmed'
        item, = launches
        if item.get('window_ids'):
            return 'other-window'
        logs = [path for path in (run/'applications').glob('*/output.log')
                if path.parent.name == item.get('instance') and path.is_file() and not path.is_symlink()]
        if len(logs) == 1:
            with logs[0].open('rb') as stream:
                output = stream.read(16384)
            for pattern, reason in ((b'SUID sandbox helper binary', 'sandbox-helper'),
                                    (b'No usable sandbox', 'sandbox-unavailable'),
                                    (b'Failed to move to new namespace', 'namespace'),
                                    (b'error while loading shared libraries', 'library'),
                                    (b'Failed to connect to Wayland display', 'display'),
                                    (b'ENAMETOOLONG', 'path-length')):
                if pattern in output:
                    return reason
        return 'exited' if item.get('exit_code') is not None else 'no-window'
    except (OSError, KeyError, TypeError, ValueError):
        return 'unconfirmed'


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

    def save(value):
        assert not saved(doc, value), 'a previous save could mask a missed paste or key'
        if editor == 'xfwrite':
            # The XIM commit and the next accelerator need separate event
            # turns. Use the editor's modified indicator as the receipt.
            wait(lambda: visible(lambda w: w['id'] == window['id'] and '(changed)' in w['title']),
                 'XFWrite has processed the edit')
        desk.send('key', 'ctrl+s')
        wait(lambda: saved(doc, value), 'exact contents in the original file', 6)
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
        print('CI_EDITOR_START', startup_result(desk.run), flush=True)
        raise
    assert window['backend'] == ('x11' if editor == 'xfwrite' else 'wayland')
    pid = window['x11_owner']['pid'] if window['backend'] == 'x11' else window['pid']
    assert Path('/proc', str(pid), 'exe').resolve() == Path(command[0]).resolve()
    if editor == 'code':
        # The workbench can map before the file pane handles shortcuts.
        page.wait_for_timeout(1200)
        desk.send('key', 'Escape', 'key', 'ctrl+1')

    completed = []
    for index, stage in enumerate(STAGES):
        activate(probe)
        serial = source.wait(lambda s: s if s['keyboard_focus'] else None, 'owner has focus')['input_serial']
        desk.send('key', 'Tab')
        source.wait(lambda s: s['input_serial'] != serial, 'new keyboard serial')
        payload = 'Luma 中文 Café' if stage == 'text' else ''
        sample = base/stage
        sample.write_text(payload, encoding='utf-8')
        marker = ()
        if stage == 'marked-empty':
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
        # Keep this edit dirty. Saving an unchanged on-disk seed could pass
        # even if the editor had stopped handling all subsequent shortcuts.
        seed = f'selection{index}'
        # Include the final newline up front. Inserting it on save can reset
        # the selection in editors such as Geany even without a paste.
        desk.send('key', 'ctrl+a', 'type', '--clearmodifiers', seed, 'key', 'Return', 'key', 'ctrl+a')
        desk.send('key', 'ctrl+v')
        if marker:
            source.wait(lambda s: any(row['source_generation'] == generation and row['active']
                                      and row['mime'] == MIME for row in s['send']['transfers']),
                        'delayed protected text request', 4)
            source.command('resume-send')
        source.wait(lambda s: transferred(s, generation, len(payload.encode())), 'complete transfer', 4)
        # The source closes its pipe before the receiving event loop handles EOF.
        page.wait_for_timeout(250)
        save(payload or seed + '\n')
        if not payload:
            # A single key must still replace the full original selection.
            desk.send('key', 'x')
            save('x')
        state = source.command('sync')
        assert state['source']['offered'] == (not retired) and state['source']['generation'] == generation
        assert clipboard() == accepted and transferred(state, generation, len(payload.encode()))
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
