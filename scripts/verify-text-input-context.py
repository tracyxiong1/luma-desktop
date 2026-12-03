#!/usr/bin/env python3
"""Verify text-input-v3 context reset across field and surface changes."""
import argparse
import json
from pathlib import Path
import re
import runpy
import tempfile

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


def exercise(desk, editor, other, result):
    log = desk.run / 'ime.log'

    def activate(client, text_focus=False):
        window = wait(lambda: next((item for item in desk.state()['windows']
                                    if item['pid'] == client.process.pid and item['mapped']
                                    and item['visible'] and item['buffer']), None), 'the app window is visible')
        activate_window(desk.control, desk.run, window['id'], desk.send)
        client.wait(lambda state: state['keyboard_focus']
                    and (not text_focus or state['text_input']['focused']), 'the requested window has focus')

    def enable(*updates):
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
    first = enable(('text-surrounding', 'ordinary-field'))
    record('Fcitx receives the current field context', 'ordinary-field' in first)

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

    editor.command('text-surrounding', 'first-surface-pending')
    editor.command('text-sensitive')
    editor.command('sync')
    activate(other)
    editor.wait(lambda state: not state['text_input']['focused'], 'the text input receives leave')
    activate(editor, text_focus=True)
    returned = metadata(enable(('text-surrounding', 'returned-field')), 'first-surface-pending')
    record('returning to the surface only submits its new field state',
           not any(returned.values()), **returned)
    assert all(check['passed'] for check in result['checks'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='text-input-context-', dir=ROOT / '.local/verification'))
    print(base, flush=True)
    run, home = base / 'session', base / 'home'
    home.mkdir()
    launch = SESSION['launch']
    result = {'passed': False, 'remote_input': args.remote_input, 'checks': []}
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
                    exercise(SESSION['Desktop'](run, session, control, remote), editor, other, result)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0
        result['passed'] = True
    finally:
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
