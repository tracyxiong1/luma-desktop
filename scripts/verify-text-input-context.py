#!/usr/bin/env python3
"""Verify text-input-v3 field context and Fcitx candidate geometry."""
import argparse
import json
from pathlib import Path
import re
import runpy
import tempfile

from capture import capture
from control_client import ControlClient
from selection_fixture import SelectionFixture, build_client
from validation import wait
from validation_dock import activate_window
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
IME = r'zwp_input_method_v2[@#]\d+'
ACTIVATION = re.compile(rf'{IME}\.activate\(\)')
DONE = re.compile(rf'{IME}\.done\(\)')
PASSWORD = re.compile(rf'{IME}\.content_type\(192, 8\)')
POPUP_CREATED = re.compile(r'get_input_popup_surface\(new id (zwp_input_popup_surface_v2[@#]\d+)')


def exercise(desk, editor, other, result, *, popup_geometry=False):
    log = desk.run / 'ime.log'

    def activate(client, text_focus=False):
        window = wait(lambda: next((item for item in desk.state()['windows']
                                    if item['pid'] == client.process.pid and item['mapped']
                                    and item['visible'] and item['buffer']), None), 'the app window is visible')
        activate_window(desk.control, desk.run, window['id'], desk.send)
        client.wait(lambda state: state['keyboard_focus']
                    and (not text_focus or state['text_input']['focused']), 'the requested window has focus')

    def enable(*updates, offset=None):
        if offset is None:
            offset = log.stat().st_size
        editor.command('text-enable')
        for command in updates:
            editor.command(*command)
        editor.command('text-commit')
        editor.command('sync')

        def delivered():
            with log.open('rb') as stream:
                stream.seek(offset)
                events = stream.read().decode(errors='replace')
            if (start := ACTIVATION.search(events)) and (end := DONE.search(events, start.end())):
                return events[start.start():end.end()]
        return wait(delivered, 'Fcitx receives the committed activation transaction')

    def request(operation, **fields):
        status, _, body = desk.remote.http('/text-input',
                                          dict(lease=desk.remote.lease, operation=operation, **fields))
        return status, body

    def record(label, passed, **details):
        result['checks'].append(dict(name=label, passed=passed, **details))
        print(f'{"PASS" if passed else "FAIL"} {label}', flush=True)

    def metadata(batch, stale):
        return {'stale_surrounding_text': stale in batch, 'stale_password_type': bool(PASSWORD.search(batch))}

    activate(editor, text_focus=True)
    if popup_geometry:
        verify_popup_geometry(desk, editor, log, enable, record)
        assert all(check['passed'] for check in result['checks'])
        return

    first = enable(('text-surrounding', 'superseded-field'), ('text-surrounding', 'ordinary-field'))
    record('Fcitx receives only the final surrounding text of a commit',
           'ordinary-field' in first and 'superseded-field' not in first)

    editor.command('text-surrounding', 'first-field-pending')
    editor.command('text-sensitive')
    editor.command('sync')
    new_field = metadata(enable(), 'first-field-pending')
    record('a new enable discards surrounding text and content type queued for the old field',
           not any(new_field.values()), **new_field)

    password = enable(('text-sensitive',))
    record('an explicit password context still reaches Fcitx', bool(PASSWORD.search(password)))
    editor.command('text-commit')
    editor.command('sync')
    if desk.remote:
        blocked = request('prepare') == (409, {'error': 'text_input_unavailable'})
        record('a password context remains protected across ordinary commits', blocked)

    enable()
    if desk.remote:
        status, target = request('prepare')
        record('a fresh field without optional hints uses the protocol defaults', status == 200, status=status)
        if status == 200:
            text = '新输入'
            reply = request('commit', ticket=target['ticket'], text=text)
            assert reply == (200, {}), reply
            editor.wait(lambda state: state['text_input']['committed'] == text,
                        'the new field receives an authenticated commit')
            record('authenticated text reaches the newly enabled field', True)

    editor.command('text-enable')
    editor.command('text-surrounding', 'first-surface-pending')
    editor.command('text-sensitive')
    editor.command('sync')
    activate(other)
    editor.wait(lambda state: not state['text_input']['focused'], 'the text input receives leave')
    activate(editor, text_focus=True)
    # Commit without re-enabling first. An immediate enable would hide a
    # compositor that only discards old field data on the next enable.
    offset = log.stat().st_size
    editor.command('text-commit')
    editor.command('sync')
    batch = enable(('text-surrounding', 'returned-field'), offset=offset)
    returned = metadata(batch, 'first-surface-pending')
    record('the first activation after focus returns is for the new field',
           'returned-field' in batch and not any(returned.values()), **returned)

    editor.command('text-sensitive')
    editor.command('text-disable')
    editor.command('text-commit')
    editor.command('sync')
    if desk.remote:
        record('a committed disable closes remote input',
               request('prepare') == (409, {'error': 'text_input_unavailable'}))
    fresh = enable(('text-surrounding', 'after-disable'))
    record('the reactivated field has only its new content',
           'after-disable' in fresh and not PASSWORD.search(fresh))
    if desk.remote:
        status, target = request('prepare')
        assert status == 200, status
        assert request('commit', ticket=target['ticket'], text='再次输入') == (200, {})
        editor.wait(lambda state: state['text_input']['committed'] == '再次输入',
                    'the new field receives a second authenticated commit')
        observed = editor.state()['text_input']
        record('done serial counts every client commit including the empty one',
               observed['done_serial'] == observed['commits'] > 0,
               serial=observed['done_serial'], commits=observed['commits'])
    assert all(check['passed'] for check in result['checks'])


def verify_popup_geometry(desk, editor, log, enable, record):
    first = (118, 112, 2, 26)
    updated = (53, 145, 3, 19)

    def popup():
        editor_window = next((window for window in desk.state()['windows']
                              if window['pid'] == editor.process.pid and window['input_popups']), None)
        if editor_window:
            data = editor_window['input_popups'][0]
            cursor = data['cursor']
            offset = editor_window['geometry_offset']
            return (cursor['x'] - editor_window['x'] + offset['x'],
                    cursor['y'] - editor_window['y'] + offset['y'], cursor['width'], cursor['height'])

    def compose():
        desk.send('type', '--clearmodifiers', '--', 'nihao')
        return wait(popup, 'the Fcitx candidate popup is visible')

    def save_frame(name):
        capture(desk.session['display'], desk.session['xauthority'], desk.run / name, desk.session['host_window'])

    def rectangle_event(popup_id, rectangle):
        coordinates = ', '.join(map(str, rectangle))
        return f'{popup_id}.text_input_rectangle({coordinates})'

    def trace_from(offset):
        with log.open('rb') as stream:
            stream.seek(offset)
            return stream.read().decode(errors='replace')

    def received_rectangle(popup_id, rectangle, offset):
        event = rectangle_event(popup_id, rectangle)
        try:
            return wait(lambda: event in trace_from(offset), 'Fcitx receives its caret rectangle', timeout=3)
        except AssertionError:
            return False

    enable(('text-cursor', *first))
    wait(lambda: desk.state()['input_method_keyboard_grabbed'], 'Fcitx has a keyboard grab')
    assert not POPUP_CREATED.search(log.read_text(errors='replace')), (
        'the first popup must be created after the caret commit')
    offset = log.stat().st_size
    desk.send('key', 'ctrl+space')
    placed = compose()
    created = POPUP_CREATED.search(trace_from(offset))
    assert created, 'Fcitx requests a real input popup'
    popup_id = created[1]
    delivered = received_rectangle(popup_id, first, offset)
    record('a late-created popup receives the already committed caret',
           delivered and placed == first, delivered=delivered, cursor=placed)
    save_frame('first-caret.png')

    desk.send('key', 'Escape')
    wait(lambda: popup() is None, 'the first composition closes')
    offset = log.stat().st_size
    enable()
    placed = compose()
    default = (0, 0, 0, 0)
    if (created := POPUP_CREATED.search(trace_from(offset))):
        popup_id = created[1]
    delivered = received_rectangle(popup_id, default, offset)
    record('a new field without a caret starts without the prior placement',
           delivered and placed == default, delivered=delivered, cursor=placed)
    save_frame('new-field.png')

    offset = log.stat().st_size
    editor.command('text-cursor', *updated)
    editor.command('text-commit')
    editor.command('sync')
    wait(lambda: popup() == updated, 'the visible candidate follows a new committed caret')
    save_frame('updated-caret.png')
    delivered = received_rectangle(popup_id, updated, offset)
    record('an active popup follows changes within the same field', delivered, delivered=delivered, cursor=updated)

    activation = enable(('text-cursor', *first))
    delivered = rectangle_event(popup_id, first) in activation
    default_delivered = rectangle_event(popup_id, default) in activation
    record('an existing popup receives the new field caret during activation',
           delivered and not default_delivered, delivered=delivered, default_delivered=default_delivered)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--popup-geometry', action='store_true', help='check the actual Fcitx candidate and caret')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='text-input-context-', dir=ROOT / '.local/verification'))
    print(base, flush=True)
    run, home = base / 'session', base / 'home'
    home.mkdir()
    launch = SESSION['launch']
    result = {'passed': False, 'remote_input': args.remote_input,
              'popup_geometry': args.popup_geometry, 'checks': []}
    if args.installed_bundle:
        _, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'payload')}
    try:
        binary = build_client(base / 'build')
        with launch(run, home, None, remote=args.remote_input, demo=False,
                    extra_env={'LUMA_IME_WAYLAND_DEBUG': 'client'},
                    extra_args=('--profile', 'release', '--with-ime')) as (process, session):
            with (ControlClient(session['runtime']) as control,
                  SelectionFixture(binary, session, run, text_input=True) as editor,
                  SelectionFixture(binary, session, run, name='other', app_id='org.luma.TextInputOther') as other):
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), editor, other, result,
                             popup_geometry=args.popup_geometry)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0
        result['passed'] = True
    finally:
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
