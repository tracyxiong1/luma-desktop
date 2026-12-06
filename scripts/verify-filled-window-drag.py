#!/usr/bin/env python3
"""Restore real filled Qt and XWayland windows by dragging their title bars."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile

from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
FRAME = ('x', 'y', 'width', 'height')


def exercise(desk, client, record):
    def state():
        return desk.state()

    def metrics():
        return desk.control.request('metrics')

    def window(identity):
        return next((w for w in state()['windows'] if w['id'] == identity), None)

    def frame(row):
        return tuple(row[key] for key in FRAME)

    def activate(identity, operation='activate'):
        activate_window_menu(desk.control, desk.run, identity, desk.send, operation=operation)
        if state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
            wait(lambda: not state()['dock_keyboard']['active'], 'the real Dock releases keyboard focus')

    def create_x11():
        xid = client.create('Luma filled window verification')
        env = dict(os.environ, DISPLAY=desk.session['xwayland_display'],
                   XAUTHORITY=desk.session['xwayland_authority'])
        subprocess.run(['xprop', '-id', str(xid), '-f', '_MOTIF_WM_HINTS', '32c',
                        '-set', '_MOTIF_WM_HINTS', '3, 1, 1, 0, 0'],
                       env=env, check=True, timeout=5)
        client.map(xid)
        row = wait(lambda: next((w for w in state()['windows'] if w.get('x11_id') == xid
                                and w['visible'] and w['buffer']), None), 'the real decorated XWayland window is mapped')
        assert row['width'] == 300 and row['height'] == 230
        return row['id']

    outputs = state()['outputs']
    primary = outputs[0]
    secondary = outputs[-1]

    def pixel(x, y):
        offset = 0
        for output in outputs:
            if output['x'] <= x < output['x'] + output['width']:
                return offset + round((x - output['x']) * output['scale']), round(y * output['scale'])
            offset += output['physical_width']
        raise AssertionError((x, y, outputs))

    def max_frame(identity, output):
        area = frame(output['work_area'])
        return wait(lambda: (w := window(identity)) and w['maximized'] and not w['fullscreen']
                    and not w['layout_pending'] and frame(w) == area, 'the original window fills its work area')

    def maximize(identity, output):
        if not window(identity)['maximized']:
            activate(identity, 'maximize')
        max_frame(identity, output)

    def floating(identity, size, *, held=False, near=None):
        def settled():
            w = window(identity)
            if (w and w['visible'] and not w['maximized'] and not w['fullscreen'] and w['tile'] is None
                    and not w['layout_pending'] and frame(w)[2:] == size
                    and (w['buffer']['width'], w['buffer']['height']) == size):
                if near and (abs(w['x'] - near[0]) > 3 or abs(w['y'] - near[1]) > 3):
                    return None
                if not held or metrics()['pointer_move_window'] == identity:
                    return w
            return None

        return wait(settled, 'the same live window and matching buffer restore to the original floating size')

    def title(identity):
        w = window(identity)
        x = w['x'] + w['width'] * .58
        if w.get('x11_id'):
            return x, w['y'] + 15
        drag = wait(lambda: SESSION['read'](desk.run / 'qt-ime.json').get('chrome', {}).get('chrome', {}).get('drag'),
                    'the shared Notes title drag region is drawn')
        return x, w['y'] - w['geometry_offset']['y'] + drag['y'] + drag['height'] / 2

    def press_title(identity):
        activate(identity)
        start = title(identity)
        px = pixel(*start)
        desk.send('mousemove', *px)
        wait(lambda: metrics()['pointer_window'] == identity, 'the pointer is over the original title bar')
        return start, px

    def detach(identity, output, size):
        start, px = press_title(identity)
        x, y, width, height = frame(output['work_area'])
        target = x + round(width * .62), y + round(height * .43)
        desk.send('mousedown', 1, 'mousemove', px[0] + 24, px[1] + 10)
        wait(lambda: metrics()['pointer_move_window'] == identity, 'the original title bar takes the real move grab')
        desk.send('mousemove', *pixel(*target))
        proportion = (start[0] - x) / width
        expected = target[0] - (size[0] - 1) * proportion, target[1] - (start[1] - y)
        return frame(floating(identity, size, held=True, near=expected))

    def release():
        desk.send('mouseup', 1)
        wait(lambda: metrics()['pointer_move_window'] is None and metrics()['pointer_buttons_pressed'] == 0,
             'the real button and move grab are released')

    note = wait(lambda: next((w for w in state()['windows'] if w['pid'] == desk.session['demo_pid']
                              and w['buffer'] and w['visible']), None), 'the actual Notes window appears')
    note_id, note_size = note['id'], frame(note)[2:]
    x11_id = create_x11()
    x11_size = frame(window(x11_id))[2:]
    if desk.remote:
        assert len(outputs) == 2 and secondary['scale'] == 1.5
        activate(x11_id, 'move_to_other_display')
        wait(lambda: (w := window(x11_id)) and not w['layout_pending'] and w['x'] >= secondary['x'],
             'the same XWayland window moves to the mixed-scale secondary')

    for identity, output, size, backend in ((note_id, primary, note_size, 'Qt'),
                                          (x11_id, secondary, x11_size, 'XWayland')):
        maximize(identity, output)
        _, point = press_title(identity)
        desk.send('click', 1)
        max_frame(identity, output)
        desk.send('sleep', .45)
        restored = detach(identity, output, size)
        release()
        assert frame(floating(identity, size)) == restored
        assert identity in metrics()['presented_windows']
        record(f'{backend} restores its original buffer and follows the grabbed title position before and after release')

        maximize(identity, output)
        detach(identity, output, size)
        desk.send('key', 'Escape')
        max_frame(identity, output)
        release()
        max_frame(identity, output)
        record(f'{backend} Escape restores the same filled rectangle and drains the held button')

    maximize(note_id, primary)
    detach(note_id, primary, note_size)
    side = pixel(primary['x'] + 3, primary['y'] + primary['height'] // 2)
    desk.send('mousemove', *side)
    x, y, width, height = frame(primary['work_area'])
    left = x, y, width // 2, height
    wait(lambda: (p := state()['tile_preview']) and p['window'] == note_id and p['tile'] == 'left'
         and p['refusal'] is None and frame(p) == left, 'the detached filled window shows the side tile preview')
    release()
    wait(lambda: (w := window(note_id)) and w['tile'] == 'left' and not w['layout_pending']
         and frame(w) == left, 'the same window snaps to the previewed half')
    activate(note_id, 'untile')
    floating(note_id, note_size)
    record('a filled Qt window can drag directly into a side tile and retains its original floating size')

    maximize(note_id, primary)
    _, point = press_title(note_id)
    quick = pixel(x + width * .64, y + height * .48)
    desk.send('mousedown', 1, 'mousemove', point[0] + 24, point[1] + 10)
    wait(lambda: metrics()['pointer_move_window'] == note_id, 'the title drag has actually started')
    desk.send('mousemove', *quick, 'mouseup', 1)
    floating(note_id, note_size)
    wait(lambda: metrics()['pointer_move_window'] is None and metrics()['pointer_buttons_pressed'] == 0,
         'a quick release commits the floating move without leaving a grab')
    record('a quick Qt release still settles the original floating window')

    if desk.remote:
        maximize(x11_id, secondary)
        detach(x11_id, secondary, x11_size)
        desk.remote.close(desk.control)
        desk.remote = None
        max_frame(x11_id, secondary)
        wait(lambda: metrics()['pointer_buttons_pressed'] == 0, 'lease retirement drains the original button')
        desk.remote = RemoteInput(desk.session, desk.run, desk.control)
        record('retiring the authenticated lease mid-drag restores the filled XWayland window')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    args = parser.parse_args()
    target = Path(tempfile.mkdtemp(prefix='filled-window-drag-', dir=ROOT / '.local/verification'))
    print(target, flush=True)
    home, profile = target / 'home', target / 'profile'
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    preference = profile / 'config/luma/appearance.json'
    preference.parent.mkdir(mode=0o700)
    write_private_json(preference, dict(version=1, scheme='light', reduce_motion=True))
    product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
    result = dict(passed=False, remote_input=args.remote_input, bundle=manifest,
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), checks=[])
    flags = ['--profile', 'release', '--with-x11']
    if args.remote_input:
        flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    try:
        run = target / 'live'
        with launch(run, home, profile, remote=args.remote_input, extra_args=flags) as (_, session):
            assert Path('/proc', str(session['compositor_pid']), 'exe').resolve().is_relative_to(product)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                client = X11Windows(session['xwayland_display'], session['xwayland_authority'])
                desk = SESSION['Desktop'](run, session, control, remote)
                try:
                    exercise(desk, client, record)
                finally:
                    client.close()
                    if desk.remote:
                        desk.remote.close(control)
        assert [path_identity(path) for path in references] == before
        assert SESSION['installed_launch'](*args.installed_bundle)[:2] == (product, manifest)
        result['passed'] = True
    finally:
        (target / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
