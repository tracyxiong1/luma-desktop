#!/usr/bin/env python3
"""Exercise adjacent window alignment with actual Wayland and XWayland pointer grabs."""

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
from validation import wait
from validation_remote import RemoteInput
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]
BASE = runpy.run_path(str(ROOT / 'scripts/verify-window-top-bottom.py'))
SESSION = BASE['SESSION']
frame, dock, find_window = (BASE[name] for name in ('frame', 'dock', 'find_window'))


def exercise(desk, client, record, *, resize):
    outputs = desk.state()['outputs']
    primary = outputs[0]
    side = outputs[-1]

    def metrics():
        return desk.control.request('metrics')

    def window(identity):
        return find_window(desk, identity=identity)

    def pixel(x, y):
        offset = 0
        for output in outputs:
            if output['x'] <= x < output['x'] + output['width']:
                return (offset + round((x - output['x']) * output['scale']),
                        round((y - output['y']) * output['scale']))
            offset += output['physical_width']
        raise AssertionError((x, y, outputs))

    def at(identity, x=None, y=None, *, tolerance=0, size=None):
        def settled():
            w = window(identity)
            return (w and not w['layout_pending'] and
                    (x is None or abs(w['x'] - x) <= tolerance) and
                    (y is None or abs(w['y'] - y) <= tolerance) and
                    (size is None or (w['width'], w['height']) == size and
                     (w['buffer']['width'], w['buffer']['height']) == size) and w)
        try:
            return wait(settled, f'window {identity} draws at {(x, y)}')
        except AssertionError as error:
            raise AssertionError((x, y, size, window(identity))) from error

    def create(title, size=(190, 124)):
        xid = client.create(title, size=size)
        env = dict(os.environ, DISPLAY=desk.session['xwayland_display'],
                   XAUTHORITY=desk.session['xwayland_authority'])
        subprocess.run(['xprop', '-id', str(xid), '-f', '_MOTIF_WM_HINTS', '32c',
                        '-set', '_MOTIF_WM_HINTS', '3, 1, 1, 0, 0'],
                       env=env, check=True, timeout=5)
        client.map(xid)
        return wait(lambda: find_window(desk, xid=xid), 'the actual decorated XWayland window maps')

    def begin(identity):
        dock(desk, identity, 'activate')
        w = window(identity)
        if w['x11_id']:
            caption = 30
            buttons = min(3, max(0, (w['width']-caption)//caption))
            dx, dy = min((w['width']-caption*buttons)//2, 42), caption//2
        else:
            drag = wait(lambda: SESSION['read'](desk.run / 'qt-ime.json')
                        .get('chrome', {}).get('chrome', {}).get('drag'), 'rendered Notes title target')
            dx = round(drag['x'] + min(drag['width']/2, 55) - w['geometry_offset']['x'])
            dy = round(drag['y'] + drag['height']/2 - w['geometry_offset']['y'])
        start = w['x'] + dx, w['y'] + dy
        desk.send('mousemove', *pixel(*start))
        wait(lambda: metrics()['pointer_window'] == identity, 'real pointer targets the title')
        desk.send('mousedown', 1, 'mousemove', *pixel(start[0]+22, start[1]+5))
        wait(lambda: metrics()['pointer_move_window'] == identity, 'title obtains a real move grab')
        return dx, dy

    def aim(x, y, offset):
        desk.send('mousemove', *pixel(x+offset[0], y+offset[1]))

    def release():
        desk.send('mouseup', 1)
        wait(lambda: not metrics()['pointer_buttons_pressed'], 'the matching pointer release ends the grab')

    def place(identity, x, y, *, tolerance=0):
        aim(x, y, begin(identity))
        at(identity, x, y, tolerance=tolerance)
        release()
        return at(identity, x, y, tolerance=tolerance)

    def create_on_side(title, size):
        w = create(title, size)
        if desk.remote:
            dock(desk, w['id'], 'move_to_other_display')
            wait(lambda: (row := window(w['id'])) and row['arrange_output'] == side['name']
                 and not row['layout_pending'], 'actual XWayland window transfers to the second output')
        return w

    def resize_windows(note):
        def begin_resize(w, point):
            dock(desk, w['id'], 'activate')
            desk.send('mousemove', *pixel(*point), 'mousedown', 1)
            wait(lambda: metrics()['pointer_resize_window'] == w['id'], 'real pointer obtains the resize grab')

        def send_delta(point, dx=0, dy=0):
            desk.send('mousemove', *pixel(point[0]+dx, point[1]+dy))

        def shown(w, x, y, width, height):
            return at(w['id'], x, y, size=(width, height))

        def settled(w):
            return shown(w, *frame(w))

        x, y, width, height = frame(note)
        anchor = create('Luma resize alignment neighbor', (100, 105))
        anchor = place(anchor['id'], x+width-160, y+130, tolerance=1 if desk.remote else 0)
        target = anchor['x'] + anchor['width'] - x
        point = (x+width-2, y+105)
        begin_resize(note, point)
        send_delta(point, target-width+5)
        acquired = shown(note, x, y, target, height)
        send_delta(point, target-width+11)
        retained = shown(note, x, y, target, height)
        send_delta(point, target-width+22)
        detached = shown(note, x, y, target+22, height)
        send_delta(point, target-width+4)
        shown(note, x, y, target, height)
        record('Wayland resizing holds and releases only the dragged edge',
               anchor=anchor, acquired=acquired, retained=retained, detached=detached)
        desk.send('key', 'Escape')
        release()
        record('Escape after a snapped resize restores the original Wayland rectangle', window=settled(note))

        begin_resize(note, point)
        send_delta(point, target-width+5)
        shown(note, x, y, target, height)
        client.destroy(anchor['x11_id'])
        wait(lambda: window(anchor['id']) is None, 'the held neighbor withdraws')
        release()
        record('releasing a resize after the neighbor disappears commits the raw size',
               window=shown(note, x, y, target+5, height))
        dock(desk, note['id'], 'minimize')

        side_x, side_y = frame(side['work_area'])[:2]
        scale = side['scale']
        anchor = create_on_side('Luma resize corner neighbor', (148, 129))
        anchor = place(anchor['id'], side_x+174, side_y+200, tolerance=1)
        mover = create_on_side('Luma resize corner mover', (120, 100))
        mover = place(mover['id'], side_x+30, side_y+32, tolerance=1)
        x, y, width, height = frame(mover)
        target_width, target_height = anchor['x']-x, anchor['y']-y
        point = (x+width+2, y+height+2)
        begin_resize(mover, point)
        send_delta(point, target_width-width+4, target_height-height+4)
        snapped = shown(mover, x, y, target_width, target_height)
        release()
        settled(snapped)
        record('XWayland bottom-right corner meets both near edges with the opposite corner fixed',
               anchor=anchor, window=snapped, scale=scale)

        client.set_size_hints(mover['x11_id'], base=(target_width % 16, 0), increments=(16, 1))
        env = dict(os.environ, DISPLAY=desk.session['xwayland_display'],
                   XAUTHORITY=desk.session['xwayland_authority'])
        title = 'Luma resize corner mover with grid'
        subprocess.run(['xprop', '-id', str(mover['x11_id']), '-f', '_NET_WM_NAME', '8u',
                        '-set', '_NET_WM_NAME', title], env=env, check=True, timeout=5)
        wait(lambda: window(mover['id'])['title'] == title, 'the XWM processes the size hints')
        point = (x+target_width+2, y+target_height//2)
        begin_resize(snapped, point)
        # The far edge is 148 pixels beyond the seam. Its exact size is off
        # the grid. Drag five pixels past it, where ordinary resizing uses 160.
        send_delta(point, anchor['width']+5)
        gridded = shown(mover, x, y, target_width+160, target_height)
        release()
        settled(gridded)
        record('an unreachable edge leaves the natural XWayland grid size intact',
               anchor=anchor, window=gridded, scale=scale)
        client.destroy(mover['x11_id'])
        wait(lambda: window(mover['id']) is None, 'the first resize client exits')

        anchor = place(anchor['id'], side_x+32, side_y+35, tolerance=1)
        mover = create_on_side('Luma resize leading corner mover', (130, 100))
        mover = place(mover['id'], side_x+205, side_y+220, tolerance=1)
        x, y, width, height = frame(mover)
        left = anchor['x'] + anchor['width']
        top = anchor['y'] + anchor['height']
        point = (x-2, y-2)
        begin_resize(mover, point)
        send_delta(point, left-x+4, top-y+4)
        snapped = shown(mover, left, top, x+width-left, y+height-top)
        release()
        settled(snapped)
        record('XWayland top-left corner snaps while preserving the bottom-right anchor',
               anchor=anchor, window=snapped, scale=scale)

    note = wait(lambda: next((w for w in desk.state()['windows'] if w['pid'] == desk.session['demo_pid']
                             and w['visible'] and w['buffer']), None), 'the real Wayland Notes window maps')
    identity = note['id']
    probe = wait(lambda: next((w for w in desk.state()['windows'] if w['title'] == 'Luma X11 Probe'
                              and w['visible'] and w['buffer']), None), 'the built-in X11 demo is present')
    dock(desk, probe['id'], 'minimize')
    wait(lambda: window(probe['id']) is None, 'the built-in demo does not supply alignment edges')
    if resize:
        resize_windows(note)
        return
    native_x, native_y = frame(primary['work_area'])[:2]
    peer = create('Luma vertical alignment anchor')
    peer = place(peer['id'], native_x+55, native_y+44)
    x = note['x']
    shared_y = peer['y'] + peer['height']
    offset = begin(identity)
    aim(x, shared_y-5, offset)
    snapped = at(identity, x, shared_y)
    aim(x, shared_y+11, offset)
    retained = at(identity, x, shared_y)
    aim(x, shared_y+21, offset)
    detached = at(identity, x, shared_y+21)
    aim(x, shared_y+4, offset)
    at(identity, x, shared_y)
    release()
    at(identity, x, shared_y)
    record('Wayland stays flush to the XWayland neighbor until the pointer clears the release distance',
           anchor=peer, acquired=snapped, retained=retained, detached=detached)

    offset = begin(identity)
    aim(x+25, shared_y+4, offset)
    at(identity, x+25, shared_y)
    desk.send('key', 'Escape')
    release()
    at(identity, x, shared_y)
    record('Escape restores the original window even while an edge is held')

    offset = begin(identity)
    aim(x, shared_y+5, offset)
    at(identity, x, shared_y)
    client.destroy(peer['x11_id'])
    wait(lambda: window(peer['id']) is None, 'the exact neighbor withdraws during the held drag')
    release()
    resolved = at(identity, x, shared_y+5)
    record('releasing after the neighbor disappears uses the raw pointer location', window=resolved)
    dock(desk, identity, 'minimize')
    wait(lambda: window(identity) is None, 'the Wayland window no longer supplies horizontal alignment edges')

    if desk.remote:
        assert side['scale'] == 1.5
    anchor = create_on_side('Luma horizontal alignment anchor', (148, 129))
    side_x, side_y = frame(side['work_area'])[:2]
    # RFB quantizes the setup motion to physical pixels. Verify subsequent
    # alignment exactly against the actual position this produced.
    anchor = place(anchor['id'], side_x+(34 if desk.remote else 90), side_y+68,
                   tolerance=1 if desk.remote else 0)
    mover = create_on_side('Luma horizontal alignment mover', (177, 122))
    seam = anchor['x'] + anchor['width']
    level = anchor['y']
    offset = begin(mover['id'])
    # The windows differ in height by seven pixels. Test closer to the top edge
    # so that their bottom edges are also eligible but farther away.
    aim(seam+5, level+1, offset)
    attached = at(mover['id'], seam, level)
    release()
    at(mover['id'], seam, level)
    record('both XWayland axes align within the same output in logical coordinates',
           anchor=anchor, window=attached, scale=side['scale'])

    offset = begin(mover['id'])
    aim(seam+5, level+1, offset)
    at(mover['id'], seam, level)
    desk.send('mousemove', *pixel(side['x']+side['width']-2, side['y']+side['height']//2))
    preview = wait(lambda: (p := desk.state()['tile_preview']) and p['tile'] == 'right'
                   and not p['refusal'] and p, 'the screen edge keeps the ordinary tile preview')
    release()
    tiled = at(mover['id'], preview['x'], preview['y'])
    assert tiled['tile'] == 'right'
    record('the outer display edge still commits its own tile instead of the adjacent-window alignment',
           preview=preview, window=tiled)

    offset = begin(mover['id'])

    def restored():
        w = window(mover['id'])
        return (w and w['tile'] is None and not w['layout_pending']
                and frame(w)[2:] == frame(mover)[2:] and w)

    wait(restored, 'dragging the tiled caption restores the original XWayland buffer')
    raw_dx = offset[0] / tiled['width'] * (mover['width']-1)
    far = (seam+30+raw_dx, level+37+offset[1])
    desk.send('mousemove', *pixel(*far))
    moved = wait(lambda: (w := restored()) and w['x'] >= seam+20 and w['y'] >= level+20 and w,
                 'the detached pointer anchor is measured away from alignment')
    aim(seam+4, level+1, (far[0]-moved['x'], far[1]-moved['y']))
    attached = at(mover['id'], seam, level)
    assert attached['tile'] is None
    release()
    at(mover['id'], seam, level)
    record('a window aligns normally after its tile has detached and the original buffer returns', window=attached)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--resize', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    args = parser.parse_args()
    target = Path(tempfile.mkdtemp(prefix='window-alignment-', dir=ROOT / '.local/verification'))
    print(target, flush=True)
    home, profile, run = (target / name for name in ('home', 'profile', 'live'))
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    appearance = profile / 'config/luma/appearance.json'
    appearance.parent.mkdir(mode=0o700)
    write_private_json(appearance, dict(version=1, scheme='light', reduce_motion=True, dock_position='left'))
    product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
    result = dict(passed=False, remote_input=args.remote_input, resize=args.resize, bundle=manifest, checks=[],
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    flags = ['--with-x11']
    if args.remote_input:
        flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']

    def record(label, **details):
        result['checks'].append(dict(name=label, **details))
        print(label, flush=True)

    try:
        with launch(run, home, profile, remote=args.remote_input, extra_args=flags) as (_, session):
            core = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
            assert core.is_relative_to(product)
            assert hashlib.sha256(core.read_bytes()).hexdigest() == session['compositor_build']['sha256']
            result['core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                client = X11Windows(session['xwayland_display'], session['xwayland_authority'])
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), client, record, resize=args.resize)
                finally:
                    client.close()
                    if remote:
                        remote.close(control)
        assert SESSION['installed_launch'](*args.installed_bundle)[:2] == (product, manifest)
        result['passed'] = True
    finally:
        (target / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
