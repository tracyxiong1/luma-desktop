#!/usr/bin/env python3
"""Check live X11 decorations, client pixels and input in an isolated session."""
import argparse
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput
from x11_test_client import X11Windows


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
CLIENT_COLOR = (34, 102, 153)
CAPTION_COLOR = (219, 225, 233)


def exercise(desk, client, result):
    session = desk.session
    x11 = dict(os.environ, DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
    xid = client.create('Luma Live Decoration Probe')
    client.map(xid)

    def current():
        return next((window for window in desk.state()['windows'] if window.get('x11_id') == xid), None)

    def command(*args):
        return subprocess.check_output(args, env=x11, text=True, timeout=5)

    def properties():
        return command('xprop', '-id', str(xid), '_MOTIF_WM_HINTS', '_NET_FRAME_EXTENTS')

    def decorations(mask):
        if mask is None:
            command('xprop', '-id', str(xid), '-remove', '_MOTIF_WM_HINTS')
        else:
            command('xprop', '-id', str(xid), '-f', '_MOTIF_WM_HINTS', '32c',
                    '-set', '_MOTIF_WM_HINTS', f'2, 0, {mask}, 0, 0')
        result['last_properties'] = properties()

    def frame():
        return capture(session['display'], session['xauthority'], None, session['host_window'])

    def client_size():
        info = command('xwininfo', '-id', str(xid))
        return list(map(int, re.findall(r'^\s*(?:Width|Height):\s*(\d+)', info, re.M)))

    original = wait(lambda: w if (w := current()) and w['visible'] and w['buffer'] else None,
                    'the real X11 client maps')
    assert original['width'] == 300 and original['height'] == 200
    result['initial'] = original
    position = [original['x'], original['y']]
    width, height = original['width'], original['height']

    def presented(inset, rect, label, *, fullscreen=False, maximized=False):
        def settled():
            w = current()
            if not w or not w['visible'] or w['layout_pending'] or not w['buffer']:
                return None
            assert (w['id'], w['x11_id']) == (original['id'], xid)
            if [w[k] for k in ('x', 'y', 'width', 'height')] != rect:
                return None
            if [w['buffer'][k] for k in ('width', 'height')] != rect[2:]:
                return None
            if (w['fullscreen'] != fullscreen or w['maximized_horizontal'] != maximized
                    or w['maximized_vertical'] != maximized):
                return None
            attrs = properties()
            match = re.search(r'_NET_FRAME_EXTENTS\(CARDINAL\) = 0, 0, (\d+), 0', attrs)
            size = client_size()
            if (int(match[1]) if match else 0) != inset or size != [rect[2], rect[3]-inset]:
                return None
            snapshot = frame()
            x, y = rect[:2]
            color = CAPTION_COLOR if inset else CLIENT_COLOR
            if snapshot.getpixel((x+4, y+4)) != color or snapshot.getpixel((x+4, y+inset+4)) != CLIENT_COLOR:
                return None
            return dict(window=w, properties=attrs, client_size=size)

        result['last_observation'] = label
        result['checks'][label] = wait(settled, label, 8)
        print(label, flush=True)

    def floating(inset, label):
        presented(inset, [*position, width, height+inset], label)

    def input_letter(character, inset):
        desk.send('mousemove', position[0]+100, position[1]+inset+60)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == original['id'], 'pointer enters client')
        desk.send('click', 1)
        wait(lambda: current()['active'], 'the same X11 client has focus')
        desk.send('key', character)
        wait(lambda: client.keys(xid, character) == 1, 'the original X11 client receives the trusted key')

    floating(0, 'initial borderless window is painted')
    input_letter('a', 0)
    decorations(1)
    floating(30, 'adding decoration preserves the original floating content size')
    input_letter('b', 30)
    frame().crop((*position, position[0]+width, position[1]+32)).save(desk.run.parent/'caption.png')

    def state(action, mode, *extra):
        command(sys.executable, str(ROOT/'scripts/x11-modal-state.py'), str(xid), action, '--state', mode, *extra)

    output = desk.state()['outputs'][0]
    work = output['work_area']
    work_rect = [work[k] for k in ('x', 'y', 'width', 'height')]
    button = position[0]+width-45, position[1]+15

    def button_ink():
        x, y = button
        crop = frame().crop((x-6, y-6, x+7, y+7))
        return sum(count for count, pixel in crop.getcolors(169) if pixel != CAPTION_COLOR)

    wait(lambda: button_ink() > 0, 'the original maximize button is visible')
    desk.send('mousemove', *button)
    wait(lambda: desk.control.request('metrics')['pointer_window'] == original['id'], 'pointer enters caption')
    desk.send('mousedown', 1)
    try:
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1, 'caption press reaches Luma')
        desk.send('mousemove', position[0]+100, position[1]+80)
        decorations(8)
        wait(lambda: button_ink() == 0, 'title-only hint removes the maximize button without resizing')
        decorations(1)
        wait(lambda: button_ink() > 0, 'the maximize button has been repainted')
    finally:
        desk.send('mousemove', *button)
        desk.send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'caption release reaches Luma')
    floating(30, 'a press predating the button change does not maximize')
    desk.send('click', 1)
    presented(30, work_rect, 'a new click uses the repainted maximize button', maximized=True)
    state('remove', 'horizontal', '--second', 'vertical')
    floating(30, 'the new caption controls preserve the floating restore geometry')
    decorations(0)
    floating(0, 'removing decoration preserves the original floating content size')
    input_letter('c', 0)

    state('add', 'horizontal', '--second', 'vertical')
    presented(0, work_rect, 'the original borderless client maximizes', maximized=True)
    decorations(1)
    presented(30, work_rect, 'maximized frame stays inside the work area', maximized=True)
    state('remove', 'horizontal', '--second', 'vertical')
    floating(30, 'restoring from maximized preserves the original floating client size')

    output_rect = [output[k] for k in ('x', 'y', 'width', 'height')]
    state('add', 'fullscreen')
    presented(0, output_rect, 'decorated client enters fullscreen', fullscreen=True)
    decorations(None)
    state('remove', 'fullscreen')
    floating(0, 'a deleted hint during fullscreen stays borderless after restore')
    input_letter('d', 0)

    decorations(1)
    floating(30, 'the restored window can request decoration again')
    x, y = position[0]+70, position[1]+15
    desk.send('mousemove', x, y)
    wait(lambda: desk.control.request('metrics')['pointer_window'] == original['id'], 'pointer enters title')
    desk.send('mousedown', 1)
    try:
        wait(lambda: desk.control.request('metrics')['pointer_grabbed'], 'the title drag owns the pointer')
        decorations(0)
        dx, dy = 64, 36
        desk.send('mousemove', x+dx, y+dy)
        position = [position[0]+dx, position[1]+dy]
        floating(30, 'the live window keeps its original inset during a title drag')
    finally:
        desk.send('mouseup', 1)
    floating(0, 'the decoration update takes effect at the new position after release')
    input_letter('e', 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote', action='store_true')
    parser.add_argument('--report-dir', required=True, type=Path)
    args = parser.parse_args()
    report = args.report_dir.resolve()
    report.mkdir(mode=0o700)
    result = dict(passed=False, remote=args.remote, checks={})
    try:
        with tempfile.TemporaryDirectory(prefix='luma-x11-caption-') as home:
            with SESSION['launch'](report/'session', Path(home), None, demo=False, remote=args.remote,
                                   extra_args=('--profile', 'release', '--with-x11')) as (process, session):
                result['core_sha256'] = session['compositor_build']['sha256']
                with ControlClient(session['runtime']) as control:
                    peer = RemoteInput(session, report/'session', control) if args.remote else None
                    client = X11Windows(session['xwayland_display'], session['xwayland_authority'])
                    try:
                        desk = SESSION['Desktop'](report/'session', session, control, peer)
                        exercise(desk, client, result)
                    finally:
                        client.close()
                        if peer:
                            peer.close(control)
            assert process.returncode == 0
        result['passed'] = True
    finally:
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
