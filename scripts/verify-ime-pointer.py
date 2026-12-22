#!/usr/bin/env python3
"""Verify Ctrl-click and stale text cancellation while Fcitx retires a grab."""
import json
import os
from pathlib import Path
import signal
import subprocess
import uuid

from control_client import ControlClient
from validation import paused_process, wait

ROOT = Path(__file__).resolve().parents[1]


def check(session, run, control):
    env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])

    def send(*events):
        subprocess.run(['xdotool', *map(str, events)], env=env, check=True)

    def metrics():
        return control.request('metrics')

    def editor():
        path = run / 'qt-ime.json'
        return json.loads(path.read_text()) if path.exists() else {}

    def window():
        return next((w for w in control.state()['state']['windows']
                     if w['pid'] == session['demo_pid'] and w['buffer']), None)

    send('search', '--name', '^Luma Desktop$', 'windowfocus', '--sync')
    w = wait(window, 'Notes mapped')
    if not w['active']:
        send('mousemove', w['x'] + 100, w['y'] + 180, 'click', 1)
    # Use physical X keycodes. xdotool can synthesize a second modifier for Control_R.
    for key in (37, 105, None):
        wait(lambda: editor().get('focused') and control.state()['state']['input_method_keyboard_grabbed'],
             'Notes owns the text input grab')
        before = editor()['text']
        with paused_process(session['ime_pid']):
            send('mousemove', 1200, 100, 'click', 1)
            wait(lambda: not editor()['focused'], 'focus left while Fcitx was paused')
            send('mousemove', w['x'] + 230, w['y'] + 180, 'click', 1)
            wait(lambda: window()['active'], 'Notes reactivated')
            if key:
                send('keydown', key)
            else:
                send('key', '--delay', 0, 'ctrl+space', 'type', '--delay', 0, 'stale')
            wait(lambda: metrics()['ime_gate']['pending_keys'] >= (1 if key else 12),
                 'events queued behind the retiring grab')
            send('mousemove', w['x'] + 80, w['y'] + 180, 'mousedown', 1)
            wait(lambda: metrics()['pointer_buttons_pressed'] == 1, 'pointer down')
            held = metrics()
            send('mouseup', 1)
            if key:
                send('keyup', key)
            print(key, held['keyboard_ctrl'], held['ime_gate'], flush=True)
            assert held['keyboard_ctrl'] == bool(key)
            assert held['keyboard_pressed_count'] == int(bool(key))
            assert held['ime_gate']['pending_keys'] == 0
            if not key:
                assert held['ime_gate']['counters']['pointer_canceled'] > 0

        def restored():
            m = metrics()
            return (m['keyboard_pressed_count'] == m['pointer_buttons_pressed'] == 0
                    and not m['keyboard_ctrl'] and not m['ime_gate']['suppressed_keys']
                    and editor()['focused'] and control.state()['state']['input_method_keyboard_grabbed'])

        wait(restored, 'fresh grab and released input')
        assert editor()['text'] == before and not editor()['preedit']


def main():
    run = ROOT / '.local/verification' / f'ime-pointer-{uuid.uuid4().hex[:12]}'
    print(run, flush=True)
    session = None
    with subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-demo', '--with-ime',
                           '--output-dir', run], cwd=ROOT, start_new_session=True) as process:
        try:
            wait(lambda: (run / 'session.json').exists() or process.poll() is not None, 'private session', 40)
            session = json.loads((run / 'session.json').read_text())
            with ControlClient(session['runtime']) as control:
                check(session, run, control)
        finally:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            process.wait(timeout=20)
    assert not Path(session['runtime']).exists()


if __name__ == '__main__':
    main()
