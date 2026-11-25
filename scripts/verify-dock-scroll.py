#!/usr/bin/env python3
"""Check real Dock drag, wheel, and application activation."""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))


def exercise(desk, record, result):
    def view():
        return SESSION['read'](desk.run / 'shell-state.json').get('switcher_ui', {})

    def overflow():
        ui = view()
        scroll = ui.get('dock_scroll', {})
        return ui if len(ui.get('dock_buttons', [])) == 4 and scroll['content_width'] > scroll['viewport_width'] else None

    ui = wait(overflow, 'four visible application entries overflow the Dock')
    dock = wait(lambda: next((w for w in desk.state()['windows'] if w['shell_panel'] == 'dock'
                              and w['visible'] and w['buffer']), None), 'live Dock')

    for direction in (-1, 1, -1, 1):
        before = ui['dock_scroll']['position']
        area = ui['dock_area']
        x = round(dock['x'] + area['x'] + area['width'] / 2)
        y = round(dock['y'] + area['y'] + area['height'] / 2)
        desk.send('mousemove', x, y)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == dock['id'], 'pointer enters the true Dock')
        desk.send('mousedown', 1)
        try:
            for step in range(1, 13):
                desk.send('mousemove', x + direction * step * 7, y)
                time.sleep(.03)
            moved = wait(lambda: scroll if (scroll := view().get('dock_scroll', {})).get('dragging')
                         and (scroll['position'] - before) * -direction > 10 else None,
                         'Dock actually renders horizontal movement during the drag')
            # Hold still so release can end the drag without an inertial
            # animation to produce another frame or refresh diagnostics.
            time.sleep(.5)
        finally:
            desk.send('mouseup', 1)
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
             'the original release reached the compositor')
        result['last_drag'] = dict(direction=direction, start=before, while_pressed=moved)

        def stopped():
            current = view()
            scroll = current.get('dock_scroll', {})
            result['last_drag']['after_release'] = scroll
            if not scroll.get('dragging', True) and not scroll.get('moving', True):
                if (scroll['position'] - before) * -direction > 10:
                    return current
            return None

        ui = wait(stopped, 'settled position is published without further input', 4)
        record('the released drag publishes the settled position and hitboxes', **result['last_drag'])

    target = min(ui['dock_buttons'], key=lambda row: row['geometry']['x'])
    selected = next(w for w in desk.state()['windows'] if w['application'] == target['application']
                    and w['role'] == 'application')
    action = activate_window(desk.control, desk.run, selected['id'], desk.send)
    assert not action['drags']
    record('the exposed Dock hitbox activates its original application with one click', window=selected['id'])

    def wheel_position(expected, button):
        area = view()['dock_area']
        x = round(dock['x'] + area['x'] + area['width'] / 2)
        y = round(dock['y'] + area['y'] + area['height'] / 2)
        desk.send('mousemove', x, y)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == dock['id'], 'wheel targets the real Dock')
        for _ in range(6):
            before = view()['dock_scroll']['position']
            desk.send('click', button)
            if before == expected:
                time.sleep(.15)
                current = view()
                assert current['dock_scroll']['position'] == expected
                return current
            wait(lambda: view()['dock_scroll']['position'] != before, 'Dock presents each wheel step')
        raise AssertionError(f'Dock wheel did not stop at position {expected}')

    left = wheel_position(0, 4)
    rightmost = max(left['dock_buttons'], key=lambda row: row['geometry']['x'])
    assert rightmost['geometry']['x'] >= left['dock_area']['x'] + left['dock_area']['width']
    last_window = next(w for w in desk.state()['windows'] if w['application'] == rightmost['application']
                       and w['role'] == 'application')
    scroll = left['dock_scroll']
    extent = scroll['content_width'] - scroll['viewport_width']
    right = wheel_position(extent, 5)
    assert [w['id'] for w in desk.state()['windows'] if w['role'] == 'application' and w['active']] == [selected['id']]
    exposed = next(row['geometry'] for row in right['dock_buttons'] if row['application'] == rightmost['application'])
    assert exposed['x'] >= right['dock_area']['x']
    assert exposed['x'] + exposed['width'] <= right['dock_area']['x'] + right['dock_area']['width']
    record('vertical wheel reaches the far edge without activating a window', extent=extent)

    action = activate_window(desk.control, desk.run, last_window['id'], desk.send)
    assert not action['drags'] and action['clicks'] == 1
    record('a single click activates the original window revealed by the wheel', window=last_window['id'])

    wheel_position(0, 4)
    record('reverse vertical wheel reaches the start of the strip')
    desk.send('click', 7)
    wait(lambda: view()['dock_scroll']['position'] > 0, 'horizontal wheel still scrolls the Dock')
    record('horizontal wheel events still reach the Flickable')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='dock-scroll-', dir=ROOT / '.local/verification'))
    print(base, flush=True)
    home, run = base / 'home', base / 'live'
    home.mkdir(mode=0o700)
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    files = [Path(__file__), *(ROOT/path for path in ('shell/Shell.qml', 'shell/main.py',
             'scripts/validation_dock.py', 'scripts/validation_remote.py', 'scripts/run-session.py'))]
    result = dict(passed=False, remote_input=args.remote_input, checks=[],
                  source_sha256={str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                                 for path in files})

    def record(name, **details):
        print(name, flush=True)
        result['checks'].append(dict(name=name, **details))

    flags = ('--with-gtk', '--with-x11', '--with-chromium', '--profile', args.profile)
    try:
        with SESSION['launch'](run, home, None, remote=args.remote_input, extra_args=flags) as (process, session):
            result['compositor_build'] = session['compositor_build']
            with ControlClient(session['runtime']) as control, ExitStack() as stack:
                remote = None
                if args.remote_input:
                    remote = RemoteInput(session, run, control)
                    stack.callback(remote.close, control)
                exercise(SESSION['Desktop'](run, session, control, remote), record, result)
        assert process.returncode == 0 and [path_identity(path) for path in refs] == before
        record('the private session stops with the reference display intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error) or repr(error)
        raise
    finally:
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
