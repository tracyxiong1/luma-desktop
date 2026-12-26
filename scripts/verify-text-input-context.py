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


def exercise(desk, editor, other, result, *, popup_geometry=False, restart_product=None, click_keys=False):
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
    if click_keys:
        verify_click_keys(desk, editor, log, enable, record)
        return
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
    if restart_product is not None:
        if desk.remote:
            status, previous = request('prepare')
            assert status == 200, status
        editor.command('text-enable')
        editor.command('text-surrounding', 'pending-before-restart')
        editor.command('text-sensitive')
        pending = editor.command('sync')
        assert pending['keyboard_focus'] and pending['text_input']['focused']
        before = pending['text_input']
        log = restart_ime(desk, restart_product)
        resumed = editor.command('sync')
        after = resumed['text_input']
        record('IME replacement cycles text focus once without moving keyboard focus',
               resumed['keyboard_focus'] and after['focused']
               and after['enters'] == before['enters'] + 1 and after['leaves'] == before['leaves'] + 1
               and after['keyboard_leaves'] == before['keyboard_leaves'] and after['commits'] == before['commits'],
               **{key: [before[key], after[key]] for key in ('enters', 'leaves', 'keyboard_leaves', 'commits')})

        # An immediate enable would erase any stale pending state. Flush an
        # empty commit first and observe the replacement from its first event.
        editor.command('text-commit')
        editor.command('sync')
        if desk.remote:
            record('an empty commit after IME replacement leaves remote input inactive',
                   request('prepare') == (409, {'error': 'text_input_unavailable'}))
        batch = enable(('text-surrounding', 'after-restart'), offset=0)
        stale = metadata(log.read_text(errors='replace'), 'pending-before-restart')
        record('the replacement IME only activates the fresh field',
               'after-restart' in batch and not any(stale.values()), **stale)
        if desk.remote:
            rejected = request('commit', ticket=previous['ticket'], text='旧凭证')
            record('a ticket from before IME replacement cannot reach the new field',
                   rejected == (409, {'error': 'text_input_changed'})
                   and editor.command('sync')['text_input']['committed'] == before['committed'])
            status, target = request('prepare')
            assert status == 200, status
            assert request('commit', ticket=target['ticket'], text='重启后') == (200, {})
            editor.wait(lambda state: state['text_input']['committed'] == '重启后',
                        'the original editor receives the new authenticated commit')
            observed = editor.state()['text_input']
            record('the original serial includes both commits after IME replacement',
                   observed['done_serial'] == observed['commits'] == before['commits'] + 2,
                   serial=observed['done_serial'], commits=observed['commits'])
    assert all(check['passed'] for check in result['checks'])


GRAB = r'zwp_input_method_keyboard_grab_v2[@#](\d+)'
GRAB_CREATED = re.compile(rf'{IME}\.grab_keyboard\(new id {GRAB}\)')
GRAB_KEY = re.compile(rf'{GRAB}\.key\(\d+, \d+, (\d+), ([01])\)')
EDITOR_KEY = re.compile(r'wl_keyboard[@#]\d+\.key\(\d+, \d+, (\d+), ([01])\)')
BURST = [(42, 1), (45, 1), (45, 0), (42, 0), (21, 1), (21, 0)]  # Shift+X, y
MARKER = [(44, 1), (44, 0)]  # z


def check_click_keys(mode, before, after, old_grab, ime, client):
    switch, cancel = mode == 'switch', mode == 'cancel'
    expected = ([] if cancel else BURST) + MARKER
    changes = {k: v - before['counters'][k] for k, v in after['counters'].items()}
    required = dict(waits=1, click_waits=1, ready=int(not cancel), click_timeouts=int(mode == 'same'),
                    pointer_canceled=int(cancel), discarded_keys=len(BURST) if cancel else 0,
                    focus_canceled=0, ime_canceled=0, overflow=0, timeout=0, virtual_keys_blocked=0)
    assert required.keys() <= changes.keys(), ('missing IME counters', required.keys() - changes.keys())
    assert {k: changes[k] for k in required} == required, changes
    assert after['grab_generation'] == before['grab_generation'] + int(switch)
    assert after['required_grab_generation'] <= after['grab_generation']
    assert after['counters']['max_wait_us'] < after['wait_limit_ms'] * 1000
    assert not after['pending_keys'] and not after['suppressed_keys']
    grabs = list(GRAB_CREATED.finditer(ime))
    keys = list(GRAB_KEY.finditer(ime))
    assert len(grabs) == int(switch) and keys
    release = re.search(r'\[\s*([\d.]+)\]\s+wl_pointer[@#]\d+\.button\(\d+, \d+, 272, 0\)', client)
    assert release
    timings = {}
    if switch:
        commits = re.findall(r'\[\s*([\d.]+)\]\s+-> zwp_text_input_v3[@#]\d+\.commit\(\)', client)
        assert len(commits) == 2
        elapsed = float(commits[-1]) - float(release[1])
        assert elapsed >= 10, ('missing delayed field commit', elapsed)
        timings['release_to_field_commit_ms'] = round(elapsed, 3)
        assert re.search(rf'{IME}\.deactivate\(\).*?{IME}\.activate\(\).*?second-field.*?{IME}\.done\(\)',
                         ime[:grabs[0].start()], re.S)
        assert keys[0].start() > grabs[0].end()
    grab = grabs[0][1] if switch else old_grab
    assert [(m[1], int(m[2]), int(m[3])) for m in keys] == [(grab, *key) for key in expected]
    assert [(int(k), int(s)) for k, s in EDITOR_KEY.findall(client)] == expected
    assert re.findall(r'wl_pointer[@#]\d+\.button\(\d+, \d+, 272, ([01])\)', client) == ['1', '0'] * (1 + cancel)
    if not cancel:
        # The physical Shift press must affect X and be gone before y at the client.
        assert re.search(r'wl_keyboard[@#]\d+\.modifiers\(\d+, 1, .*?\.key\(\d+, \d+, 45, 1\).*?'
                         r'wl_keyboard[@#]\d+\.modifiers\(\d+, 0, .*?\.key\(\d+, \d+, 21, 1\)', client, re.S)
    return dict(grab=grab, keys=expected, generation=after['grab_generation'], counters=changes, **timings)


def verify_click_keys(desk, editor, log, enable, record):
    from validation_remote import _transport as rfb

    def ready():
        gate = desk.control.request('metrics')['ime_gate']
        return gate if (desk.state()['input_method_keyboard_grabbed'] and not gate['pending_keys']
                        and gate['grab_generation'] >= gate['required_grab_generation'] > 0) else None

    enable(('text-surrounding', 'first-field'))
    wait(ready, 'Fcitx holds the original field grab')
    window = next(w for w in desk.state()['windows'] if w['pid'] == editor.process.pid)
    point = desk.hit_point(window, dict(x=0, y=0, width=window['width'], height=window['height']))
    desk.send('mousemove', *point)
    wait(lambda: desk.control.request('metrics')['pointer_window'] == window['id'], 'pointer reaches editor')
    click = rfb.pointer(1, *point) + rfb.pointer(0, *point)
    burst = b''.join(rfb.key(desk.remote.symbol(k), down) for k, down in
                     [('shift', 1), ('X', 1), ('X', 0), ('shift', 0), ('y', 1), ('y', 0)])
    # The second press cancels the burst. Type z before releasing it so the
    # second release cannot start another click wait for the end marker.
    cancel = rfb.pointer(1, *point) + rfb.key(ord('z'), 1) + rfb.key(ord('z'), 0) + rfb.pointer(0, *point)
    for mode in ('switch', 'same', 'cancel'):
        if mode == 'switch':
            editor.command('text-switch-on-click')
        initial = editor.command('sync')['text_input']
        before = wait(ready, 'initial grab is ready')
        old_grab = GRAB_CREATED.findall(log.read_text(errors='replace'))[-1]
        ime_offset, client_offset = log.stat().st_size, editor.log_path.stat().st_size

        def observed():
            return editor.log_path.read_bytes()[client_offset:].decode(errors='replace')

        # One ordinary RFB frame. No pacing between button release and the first key.
        desk.remote.send(click + burst + (cancel if mode == 'cancel' else b''), 'click keys ' + mode)
        if mode != 'cancel':
            wait(lambda: len(EDITOR_KEY.findall(observed())) >= len(BURST), 'editor receives initial keys')
            desk.send('key', 'z')
        wait(lambda: EDITOR_KEY.findall(observed())[-1:] == [('44', '0')], 'editor receives end marker')
        final = editor.command('sync')
        assert final['keyboard_focus'] and final['text_input']['focused']
        assert all(initial[k] == final['text_input'][k] for k in ('enters', 'leaves', 'keyboard_leaves'))
        assert final['text_input']['commits'] == initial['commits'] + (2 if mode == 'switch' else 0)
        assert not final['text_input']['committed'] and not final['text_input']['preedit']
        after = wait(ready, 'Fcitx grab settles')
        metrics = desk.control.request('metrics')
        assert not metrics['keyboard_modifiers']['shift'] and not metrics['pointer_buttons_pressed']
        assert not metrics['keyboard_pressed_count'] and not metrics['keyboard_forwarded_pressed_count']
        ime = log.read_bytes()[ime_offset:].decode(errors='replace')
        details = check_click_keys(mode, before, after, old_grab, ime, observed())
        record('same-surface click keys ' + mode, True, **details)


def restart_ime(desk, product):
    manifest = desk.run / 'session.json'
    old = SESSION['read'](manifest)
    SESSION['command'](desk.run, 'restart-ime', session_root=product).check_returncode()

    def replacement():
        current, state = SESSION['read'](manifest), desk.state()
        pid = current['ime_pid']
        if pid != old['ime_pid'] and state['input_method_pid'] == pid and state['input_method_connected']:
            return current

    current = wait(replacement, 'restart-ime attaches the replacement Fcitx', 6)
    assert current['ime_restarts'] == old['ime_restarts'] + 1
    assert all(current[key] == old[key] for key in ('compositor_pid', 'shell_pid'))
    last = current['ime_last_exit']
    assert last['pid'] == old['ime_pid'] and last['reason'] == 'restart_requested', last
    return desk.run / f"ime-{current['ime_restarts']}.log"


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
    parser.add_argument('--profile', choices=('debug', 'release'), default='release')
    scenario = parser.add_mutually_exclusive_group()
    scenario.add_argument('--popup-geometry', action='store_true', help='check the actual Fcitx candidate and caret')
    scenario.add_argument('--restart-pending', action='store_true', help='replace Fcitx with an uncommitted field')
    scenario.add_argument('--click-keys', action='store_true', help='race Shift+X and y against a field change')
    args = parser.parse_args()
    if args.installed_bundle and args.profile != 'release':
        parser.error('installed bundles require the release profile')
    if args.click_keys and not args.remote_input:
        parser.error('--click-keys requires --remote-input')
    base = Path(tempfile.mkdtemp(prefix='text-input-context-', dir=ROOT / '.local/verification'))
    print(base, flush=True)
    run, home = base / 'session', base / 'home'
    home.mkdir()
    product, launch = ROOT, SESSION['launch']
    result = {'passed': False, 'remote_input': args.remote_input,
              'popup_geometry': args.popup_geometry, 'checks': []}
    if args.click_keys:
        result['click_keys'] = True
    if args.restart_pending:
        result['restart_pending'] = True
    if args.installed_bundle:
        product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'payload')}
    try:
        binary = build_client(base / 'build')
        with launch(run, home, None, remote=args.remote_input, demo=False,
                    extra_env={'LUMA_IME_WAYLAND_DEBUG': 'client'},
                    extra_args=('--profile', args.profile, '--with-ime')) as (process, session):
            result['compositor_build'] = session['compositor_build']
            with (ControlClient(session['runtime']) as control,
                  SelectionFixture(binary, session, run, text_input=True, debug=args.click_keys) as editor,
                  SelectionFixture(binary, session, run, name='other', app_id='org.luma.TextInputOther') as other):
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), editor, other, result,
                             popup_geometry=args.popup_geometry, click_keys=args.click_keys,
                             restart_product=product if args.restart_pending else None)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0
        result['passed'] = True
    finally:
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
