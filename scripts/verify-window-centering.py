#!/usr/bin/env python3
"""Center actual Wayland and XWayland windows through Shell menus."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import tempfile

from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
FRAME = ('x', 'y', 'width', 'height')


def frame(row):
    return tuple(row[key] for key in FRAME)


def panel_center(desk, identity):
    def ui():
        return SESSION['read'](desk.run / 'shell-state.json')

    def panel():
        return ui()['top_panel']

    def menu():
        return panel()['menu']

    desk.send('keydown', 'Super_L', 'key', 'F2', 'keyup', 'Super_L')
    wait(lambda: panel()['desktop_focused'], 'real top panel keyboard entry')
    desk.send('key', 'Right')
    wait(lambda: panel()['window_focused'], 'Window menu header keyboard focus')
    desk.send('key', 'space')
    opened = wait(lambda: (m := menu())['visible'] and m['native_focused']
                  and m['page'] == 'window' and m['focused_action'] and m,
                  'the actual Window menu opens')
    assert opened['window'] == str(identity), opened
    for _ in opened['actions']:
        current = menu()
        assert current['opening'] == opened['opening']
        if current['focused_action'] == 'Center Window':
            desk.send('key', 'space')
            break
        desk.send('key', 'Tab')
        wait(lambda: menu()['focused_action'] != current['focused_action'], 'Window menu advances')
    else:
        raise AssertionError('Center Window is unreachable from the keyboard')

    def consumed():
        reply = ui()['window_actions'].get('last') or {}
        return (reply if not menu()['visible'] and reply.get('operation') == 'center'
                and reply.get('opening') == opened['opening'].split(':')[-1] else None)

    reply = wait(consumed, 'the original Window action is consumed')
    assert reply['window'] == str(identity) and reply['consumed'] and not reply['replayed'], reply
    assert reply['status'] == 'accepted' and reply['action_state'] == 'submitted', reply
    return reply


def exercise(desk, client, record):
    def window(identity):
        return next(w for w in desk.state()['windows'] if w['id'] == identity)

    def dock(identity, operation):
        result = activate_window_menu(desk.control, desk.run, identity, desk.send, operation=operation)
        if desk.state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
            wait(lambda: not desk.state()['dock_keyboard']['active'], 'Dock releases keyboard focus')
        return result['window_action']

    def ready(row):
        return row['visible'] and row['buffer'] and not row['layout_pending']

    def centered(identity, size, output):
        x, y, w, h = frame(output['work_area'])
        width, height = size
        expected = (x + (w - width) // 2, y + (h - height) // 2, width, height)

        def settled():
            row = window(identity)
            if not (ready(row) and not row['fullscreen'] and not row['maximized']
                    and row['tile'] is None and frame(row) == expected):
                return None
            scale = output['scale'] if row['backend'] == 'wayland' else 1
            return row if all(abs(row['buffer'][axis] - logical * scale) <= 1
                              for axis, logical in zip(FRAME[2:], size)) else None

        try:
            return wait(settled, f'window {identity} and buffer centered at {expected}')
        except AssertionError as error:
            raise AssertionError((expected, window(identity))) from error

    def check_center(label, identity, size, output, *, panel=False):
        before = window(identity)
        reply = panel_center(desk, identity) if panel else dock(identity, 'center')
        assert reply['action_state'] == 'submitted', reply
        row = centered(identity, size, output)
        record(label, before=frame(before), window=row, output=output, reply=reply)

    primary = wait(lambda: (s := desk.state())['dock_position'] == 'left' and s['outputs'][0],
                   'left Dock config is applied')
    assert primary['work_area']['x'] > primary['x'] and primary['work_area']['y'] > primary['y'], primary
    note = wait(lambda: next((w for w in desk.state()['windows'] if w['pid'] == desk.session['demo_pid']
                             and ready(w)), None), 'mapped Notes')
    note_id = note['id']
    note_size = frame(note)[2:]
    dock(note_id, 'activate')
    check_center('Window menu centers the Wayland window within both Shell reservations',
                 note_id, note_size, primary, panel=True)

    dock(note_id, 'tile_left')
    wait(lambda: ready(w := window(note_id)) and w['tile'] == 'left', 'Notes commits its tile')
    check_center('Dock centers tiled Wayland and restores its floating size', note_id, note_size, primary)
    dock(note_id, 'fullscreen')
    full = wait(lambda: ready(w := window(note_id)) and w['fullscreen'] and w, 'Notes commits fullscreen')
    assert full['can_center'] is False, full
    dock(note_id, 'unfullscreen')
    centered(note_id, note_size, primary)
    record('fullscreen disables Center and remembers the prior centered floating placement', fullscreen=full)

    xid = client.create('Luma window centering verification')
    client.map(xid)
    x11 = wait(lambda: next((w for w in desk.state()['windows'] if w.get('x11_id') == xid
                            and ready(w)), None), 'the real XWayland window maps')
    x11_id = x11['id']
    x11_size = frame(x11)[2:]
    check_center('Dock centers floating XWayland at its original size', x11_id, x11_size, primary)

    outputs = desk.state()['outputs']
    assert len(outputs) == (2 if desk.remote else 1), outputs
    destination = outputs[-1]
    if len(outputs) == 2:
        assert destination['scale'] == 1.5 and primary['scale'] != destination['scale'], outputs
        dock(x11_id, 'move_to_other_display')
        wait(lambda: ready(w := window(x11_id)) and w['x'] >= destination['x'],
             'XWayland moves to the 1.5× output')
        dock(note_id, 'move_to_other_display')
        transferred = wait(lambda: ready(w := window(note_id)) and w['x'] >= destination['x'] and w,
                           'Wayland moves to the 1.5× output')
        fitted_size = frame(transferred)[2:]
        assert fitted_size == (min(note_size[0], destination['work_area']['width']), note_size[1]), transferred
        dock(note_id, 'maximize')
        wait(lambda: ready(w := window(note_id)) and w['maximized'], 'Wayland fills the 1.5× output')
        check_center('Dock centers filled Wayland at its fitted floating size on the 1.5× output',
                     note_id, fitted_size, destination)
    dock(x11_id, 'maximize')
    wait(lambda: ready(w := window(x11_id)) and w['maximized'], 'XWayland fills its current output')
    check_center('Dock centers filled XWayland on its own output at its restored size',
                 x11_id, x11_size, destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    args = parser.parse_args()
    target = Path(tempfile.mkdtemp(prefix='window-centering-', dir=ROOT / '.local/verification'))
    print(target, flush=True)
    home, profile = target / 'home', target / 'profile'
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    preference = profile / 'config/luma/appearance.json'
    preference.parent.mkdir(mode=0o700)
    write_private_json(preference, dict(version=1, scheme='light', reduce_motion=True, dock_position='left'))
    product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
    result = dict(passed=False, remote_input=args.remote_input, bundle=manifest,
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), checks=[])
    flags = ['--profile', 'release', '--with-x11']
    if args.remote_input:
        flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']

    def record(label, **details):
        result['checks'].append(dict(name=label, **details))
        print(label, flush=True)

    try:
        run = target / 'live'
        with launch(run, home, profile, remote=args.remote_input, extra_args=flags) as (_, session):
            core = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
            assert core.is_relative_to(product)
            assert hashlib.sha256(core.read_bytes()).hexdigest() == session['compositor_build']['sha256']
            result['compositor_build'] = session['compositor_build']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = SESSION['Desktop'](run, session, control, remote)
                    client = X11Windows(session['xwayland_display'], session['xwayland_authority'])
                    try:
                        exercise(desk, client, record)
                    finally:
                        client.close()
                finally:
                    if remote:
                        remote.close(control)
        assert SESSION['installed_launch'](*args.installed_bundle)[:2] == (product, manifest)
        result['passed'] = True
    finally:
        (target / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
