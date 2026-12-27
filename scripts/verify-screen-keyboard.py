#!/usr/bin/env python3
"""Exercise the actual on-screen keyboard in an isolated native or authenticated RFB session."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import shlex
import tempfile
import traceback

from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput, _transport

ROOT = Path(__file__).resolve().parents[1]
PROFILE = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))


def panel(desk, expanded):
    state = desk.state()
    model = state.get('screen_keyboard', {})
    if model.get('expanded') is not expanded or not model.get('visible'):
        return None
    return next(((w, model) for w in state['windows']
                 if w.get('shell_panel') == 'screen_keyboard' and w['visible'] and w['buffer']
                 and [w['width'], w['height']] == model['size']), None)


def key_position(desk, label):
    window, model = wait(lambda: panel(desk, True), 'actual onscreen keyboard is expanded')
    key = next(k for k in model['keys'] if k['label'] == label)
    assert key['enabled'], key
    x = (key['x']+key['span']/2)*window['width']/model['columns']
    y = (key['row']+.5)*window['height']/model['rows']
    return x, y


def exercise(desk, lock_commands, record, *, worktree):
    run, session, control = desk.run, desk.session, desk.control

    def notes():
        return PROFILE['read'](run/'qt-ime.json')

    def point(window, x, y):
        scale = desk.state()['outputs'][0]['scale']
        offset = window['geometry_offset']
        return (round((window['x']-offset['x']+x)*scale), round((window['y']-offset['y']+y)*scale))

    def open_keyboard():
        window, _ = wait(lambda: panel(desk, False), 'keyboard pill is visibly mapped')
        desk.send('mousemove', *point(window, window['width']/2, window['height']/2), 'click', 1)
        return wait(lambda: panel(desk, True), 'real keyboard window expands')

    def key_point(label):
        window, _ = wait(lambda: panel(desk, True), 'visible keyboard')
        return point(window, *key_position(desk, label))

    def click(label):
        desk.send('mousemove', *key_point(label), 'click', 1)

    def text(expected):
        wait(lambda: notes().get('text') == expected and not notes().get('preedit'),
             f'Qt Notes contains {expected!r}')

    note = wait(lambda: desk.window('org.luma.Probe'), 'real Notes window')
    desk.send('mousemove', *point(note, 100, 180), 'click', 1)
    wait(lambda: notes().get('focused') and desk.state()['input_method_keyboard_grabbed'],
         'Qt editor and Fcitx are ready')
    original = note['id']
    if worktree:
        button, model = wait(lambda: panel(desk, False), 'compact keyboard button')
        assert model['size'] == [40, 40] and (button['width'], button['height']) == (40, 40)
        state = desk.state()
        dock = next(w for w in state['windows'] if w['shell_panel'] == 'dock' and w['visible'])
        work = state['outputs'][0]['work_area']
        assert button['x'] >= dock['x'] + dock['width'] + 16, (button, dock)
        assert button['y'] >= work['y'] + work['height'], (button, work)
        assert button['y'] == dock['y'] + (dock['height'] - button['height']) // 2
        record('keyboard button clears the work area and aligns with the bottom Dock')
        capture(session['display'], session['xauthority'], run/'keyboard-button.png', session['host_window'])
        record('collapsed keyboard exposes a 40px square surface and hit target')
    window, _ = open_keyboard()
    assert not window['active']
    click('a')
    text('a')
    click('Shift')
    wait(lambda: any(k['latched'] for k in desk.state()['screen_keyboard']['keys']), 'one-shot Shift')
    click('B')
    text('aB')
    click('3')
    click('←')
    click('Backspace')
    text('a3')
    click('→')
    click('Space')
    click('Enter')
    text('a3 \n')
    assert desk.window('org.luma.Probe')['id'] == original and notes()['focused']
    assert control.request('metrics')['keyboard_pressed_count'] == 0
    record('focused Qt Notes receives letters, one-shot Shift, digits, navigation, deletion and line breaks')

    capture(session['display'], session['xauthority'], run/'screen-keyboard.png', session['host_window'])
    desk.send('mousemove', *key_point('q'), 'mousedown', 1, 'mousemove', *key_point('w'), 'mouseup', 1)
    click('t')
    text('a3 \nt')
    record('a release over another key cancels the press instead of typing either key')

    desk.send('mousemove', *key_point('v'), 'mousedown', 1)
    for mode in (True, False):
        desk.send('keydown', 'Super_L', 'key', 'd', 'keyup', 'Super_L')
        wait(lambda: desk.state()['workspaces']['desktop_shown'] is mode, 'physical Show Desktop toggles')
    wait(lambda: desk.window('org.luma.Probe') and notes()['focused'], 'original target returns')
    desk.send('mouseup', 1)
    click('x')
    text('a3 \ntx')
    record('a press from the previous focus interval cannot type after Notes returns')

    click('中 / 英')
    for char in 'nihao':
        click(char)
    wait(lambda: notes().get('preedit', '').replace(' ', '') == 'nihao', 'Fcitx receives on-screen Pinyin')
    assert desk.window('org.luma.Probe')['input_popups']
    capture(session['display'], session['xauthority'], run/'screen-keyboard-pinyin.png', session['host_window'])
    click('Space')
    text('a3 \ntx你好')
    click('中 / 英')
    click('Hide')
    wait(lambda: panel(desk, False), 'Hide returns to the collapsed pill')
    open_keyboard()
    click('z')
    text('a3 \ntx你好z')
    record('on-screen IME switching, candidate display and commit work through the real Fcitx session')

    if desk.remote:
        applied = desk.remote.configure_output(960, 640, 1.5)
        wait(lambda: (out := desk.state()['outputs'][0])['configuration_id'] == applied['configuration_id']
             and out['scale'] == 1.5, 'authenticated RFB changes output mode')
        click('2')
        text('a3 \ntx你好z2')
        record('authenticated RFB reaches the same keys after a 1.5x output resize')

    expected = notes()['text']
    desk.send('mousemove', *key_point('a'), 'mousedown', 1,
              'keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
    wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'real session lock')
    assert not desk.state()['screen_keyboard']['visible']
    desk.send('mouseup', 1, 'click', 1)
    assert notes()['text'] == expected
    (lock_commands/'draw').touch()
    # A buffer commit can precede the locker's wl_keyboard.enter callback.
    wait(lambda: (lock_commands/'painted').exists() and (lock_commands/'keyboard').exists(),
         'the real lock surface is painted and takes keyboard focus')
    assert (lock_commands/'enter-keys').read_text().strip() == '0'
    desk.send('key', 'a', 'Return')
    wait(lambda: control.request('metrics')['session_lock'] == 'unlocked', 'fixture unlocks')
    open_keyboard()
    click('7')
    text(expected+'7')
    assert notes()['focused'] and control.request('metrics')['keyboard_pressed_count'] == 0
    record('lock removes the keyboard and cancels held presses before the original editor can resume')


def exercise_layout(desk, layout, record, result):
    run, session = desk.run, desk.session

    def notes():
        return PROFILE['read'](run/'qt-ime.json')

    def text(expected):
        wait(lambda: notes().get('text') == expected and not notes().get('preedit'),
             f'Qt Notes contains {expected!r}')

    def symbols(label):
        return [key for key in desk.state()['screen_keyboard']['keys'] if key['label'] == label]

    def click(label):
        window, _ = wait(lambda: panel(desk, True), 'visible keyboard')
        x, y = key_position(desk, label)
        desk.click(window, dict(x=x, y=y, width=0, height=0))

    def physical(name, keysym):
        if desk.remote:
            desk.remote.send(_transport.key(keysym, True) + _transport.key(keysym, False),
                             'layout-specific physical key')
        else:
            desk.send('key', name)

    profiles = {
        'de': (('de', None), ('zyä', ((1, 6), (2, 11), (3, 2), (3, 3)), ('z', 'ä', '<', 'y')),
               (('z', 'y', 'ä', '<', '^', 'e'), 'zyä<ê'), ('q', 'a')),
        'dvorak': (('us', 'dvorak'), ('zyl', ((1, 1), (2, 3), (2, 4), (3, 4)), ("'", 'e', 'u', 'q')),
                   (("'", 'e', 'u', 'q'), "'euq"), ('q', 'a')),
        'ru': (('ru', None), ('фй', ((1, 1), (2, 1), (3, 3)), ('й', 'ф', 'я')),
               (('й', 'ф', 'я'), 'йфя'), ('й', 'ф')),
    }
    active, (expected, locations, labels), (keys, inserted), (shift_key, caps_key) = profiles[layout]
    assert (session['keyboard_layout'], session['keyboard_variant']) == active
    note = wait(lambda: desk.window('org.luma.Probe'), 'real Notes window')
    desk.click(note, dict(x=100, y=180, width=0, height=0))
    wait(lambda: notes().get('focused') and desk.state()['input_method_keyboard_grabbed'],
         'Qt editor and Fcitx are ready')
    if layout == 'ru':
        physical('Cyrillic_ef', 0x06c6)
        physical('Cyrillic_shorti', 0x06ca)
    else:
        desk.send('key', 'z', 'y')
        if layout == 'de':
            physical('adiaeresis', 0x00e4)
        else:
            desk.send('key', 'l')
    text(expected)
    record('physical input reaches the editor using the selected layout with Fcitx enabled')

    keyboard, _ = wait(lambda: panel(desk, False), 'collapsed keyboard')
    desk.click(keyboard, dict(x=0, y=0, width=keyboard['width'], height=keyboard['height']))
    _, model = wait(lambda: panel(desk, True), 'expanded keyboard')
    positions = {(key['row'], key['x']): key['label'] for key in model['keys']}
    observed = tuple(positions[position] for position in locations)
    assert observed == labels, observed
    result['keycaps'] = [dict(row=row, x=x, label=positions[row, x]) for row, x in locations]
    record('visible keycaps match physical positions in the seat layout')

    capture(session['display'], session['xauthority'], run/'screen-keyboard-layout.png', session['host_window'])
    for label in keys:
        click(label)
    expected += inserted
    text(expected)
    record('the labeled keys type matching letters, punctuation and layout-specific characters')

    click('Shift')
    wait(lambda: symbols(shift_key.upper()) and symbols('Shift')[0]['latched'], 'one-shot Shift changes the keycaps')
    click(shift_key.upper())
    expected += shift_key.upper()
    text(expected)
    assert not symbols('Shift')[0]['latched'] and symbols(shift_key)
    keyboard, _ = wait(lambda: panel(desk, True), 'panel before hardware modifier change')
    scale = desk.state()['outputs'][0]['scale']
    offset = keyboard['geometry_offset']
    x, y = key_position(desk, caps_key)
    desk.send('mousemove', round((keyboard['x']-offset['x']+x)*scale),
              round((keyboard['y']-offset['y']+y)*scale), 'mousedown', 1)
    physical('Caps_Lock', 0xffe5)
    wait(lambda: symbols(caps_key.upper()), 'Caps Lock updates keycaps')
    desk.send('mouseup', 1)
    click(caps_key.upper())
    expected += caps_key.upper()
    text(expected)
    physical('Caps_Lock', 0xffe5)
    wait(lambda: symbols(caps_key), 'Caps Lock turns off')
    record('Shift and Caps Lock update keycaps and text, and a changed keycap cancels the old press')

    alt_gr = symbols('AltGr')[0]
    if layout == 'de':
        assert alt_gr['enabled']
        click('AltGr')
        wait(lambda: symbols('@') and symbols('AltGr')[0]['latched'], 'AltGr shows level three')
        click('@')
        expected += '@'
        text(expected)
        assert not symbols('AltGr')[0]['latched'] and not symbols('@')
        click('Shift')
        click('AltGr')
        wait(lambda: symbols('€') and symbols('AltGr')[0]['latched'] and symbols('Shift')[0]['latched'],
             'Shift and AltGr can be combined')
        click('€')
        expected += '€'
        text(expected)
        assert not symbols('AltGr')[0]['latched'] and not symbols('Shift')[0]['latched']
        record('AltGr and Shift+AltGr expose German symbols and release both modifiers after typing')
    else:
        assert not alt_gr['enabled']
        window, model = wait(lambda: panel(desk, True), 'Dvorak panel')
        desk.click(window, dict(x=(alt_gr['x']+.5)*window['width']/model['columns'],
                                y=(alt_gr['row']+.5)*window['height']/model['rows'], width=0, height=0))
        assert not symbols('AltGr')[0]['latched']
        click(caps_key)
        expected += caps_key
        text(expected)
        record('an unavailable AltGr does not alter the next letter')

    if layout != 'ru':
        click('中 / 英')
        for label in 'nihao':
            click(label)
        wait(lambda: notes().get('preedit', '').replace(' ', '') == 'nihao', 'screen keys feed Fcitx Pinyin')
        assert desk.window('org.luma.Probe')['input_popups']
        click('Space')
        expected += '你好'
        text(expected)
        record('switching to Pinyin from the panel shows candidates and commits Chinese')
    assert notes()['focused'] and desk.control.request('metrics')['keyboard_pressed_count'] == 0
    record('the editor keeps focus and the seat has no stuck keys')
    result['notes_text'] = expected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--layout', choices=('de', 'dvorak', 'ru'))
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='screen-keyboard-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run, commands = base/'home', base/'session', base/'lock-commands'
    home.mkdir(mode=0o700)
    commands.mkdir(mode=0o700)
    binary, _ = LOCK['build_fixture'](base)
    launcher = base/'locker'
    launcher.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
    launcher.chmod(0o700)
    sources = ('crates/luma-compositor/src/screen_keyboard.rs', 'shell/ScreenKeyboard.qml',
               'shell/Shell.qml', 'shell/main.py', 'scripts/run-session.py',
               'scripts/verify-screen-keyboard.py')
    result = dict(passed=False, remote_input=args.remote_input, layout=args.layout, checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)
    reference = (Path('/tmp/.X1-lock'), Path('/tmp/.X11-unix/X1'))
    identity = tuple(map(path_identity, reference))
    try:
        product, bundle, launch = ROOT, None, PROFILE['launch']
        if args.installed_bundle:
            product, bundle, launch = PROFILE['installed_launch'](*args.installed_bundle)
            result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        flags = ('--profile', 'release', '--with-screen-keyboard', '--with-ime', '--session-locker', str(launcher))
        if args.layout == 'dvorak':
            flags += ('--keyboard-layout', 'us', '--keyboard-variant', 'dvorak')
        elif args.layout:
            flags += ('--keyboard-layout', args.layout)
        with launch(run, home, None, remote=args.remote_input, extra_args=flags) as (process, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            if bundle:
                runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_compositor'](session, product, bundle)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = PROFILE['Desktop'](run, session, control, remote)
                    if args.layout:
                        exercise_layout(desk, args.layout, record, result)
                    else:
                        exercise(desk, commands, record, worktree=not bundle)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and tuple(map(path_identity, reference)) == identity
        record('the private session stops and the reference display retains its identity')
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
