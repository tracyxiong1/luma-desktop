#!/usr/bin/env python3
"""Exercise the actual on-screen keyboard in an isolated native or authenticated RFB session."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import shlex
import tempfile

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput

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


def exercise(desk, lock_commands, record):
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
    window, _ = open_keyboard()
    assert not window['active']
    click('a')
    text('a')
    click('Shift')
    wait(lambda: any(k['latched'] for k in desk.state()['screen_keyboard']['keys']), 'one-shot Shift')
    click('B')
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
    wait(lambda: (lock_commands/'painted').exists(), 'the real lock surface takes keyboard focus')
    desk.send('key', 'a', 'Return')
    wait(lambda: control.request('metrics')['session_lock'] == 'unlocked', 'fixture unlocks')
    open_keyboard()
    click('7')
    text(expected+'7')
    assert notes()['focused'] and control.request('metrics')['keyboard_pressed_count'] == 0
    record('lock removes the keyboard and cancels held presses before the original editor can resume')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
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
    result = dict(passed=False, remote_input=args.remote_input, checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)
    try:
        flags = ('--with-screen-keyboard', '--with-ime', '--session-locker', str(launcher))
        with PROFILE['launch'](run, home, None, remote=args.remote_input, extra_args=flags) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(PROFILE['Desktop'](run, session, control, remote), commands, record)
                finally:
                    if remote:
                        remote.close(control)
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
