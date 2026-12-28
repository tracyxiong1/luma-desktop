#!/usr/bin/env python3
"""Check the actual host cursor and authenticated RFB pixels in an isolated session."""
import argparse
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import runpy
import struct
import subprocess
import time

from capture import capture
from control_client import ControlClient
from qt_runtime import prepare
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
MAGENTA = (219, 35, 157)


class XCursorImage(C.Structure):
    _fields_ = [('x', C.c_short), ('y', C.c_short), ('width', C.c_ushort), ('height', C.c_ushort),
                ('xhot', C.c_ushort), ('yhot', C.c_ushort), ('serial', C.c_ulong),
                ('pixels', C.POINTER(C.c_ulong))]


class HostCursor:
    def __init__(self, session):
        if session.get('remote') and session.get('host_window'):
            # Remote input moves the Wayland pointer independently of Xvfb.
            # XFixes reports the root cursor until the X pointer enters our window.
            env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])
            subprocess.run(['xdotool', 'mousemove', '--window', str(session['host_window']), '40', '40'],
                           env=env, check=True, timeout=5)
        os.environ['XAUTHORITY'] = session['xauthority']
        self.x11 = C.CDLL('libX11.so.6')
        self.xfixes = C.CDLL('libXfixes.so.3')
        self.x11.XOpenDisplay.argtypes = [C.c_char_p]
        self.x11.XOpenDisplay.restype = C.c_void_p
        self.x11.XCloseDisplay.argtypes = [C.c_void_p]
        self.x11.XFree.argtypes = [C.c_void_p]
        self.xfixes.XFixesGetCursorImage.argtypes = [C.c_void_p]
        self.xfixes.XFixesGetCursorImage.restype = C.POINTER(XCursorImage)
        self.display = self.x11.XOpenDisplay(session['display'].encode())
        assert self.display

    def read(self):
        pointer = self.xfixes.XFixesGetCursorImage(self.display)
        assert pointer
        try:
            image = pointer.contents
            pixels = [pixel & 0xffffffff for pixel in image.pixels[:image.width * image.height]]
            if not any(pixel >> 24 for pixel in pixels):
                return 'hidden'
            return hashlib.sha256(struct.pack('!4H', image.width, image.height, image.xhot, image.yhot)
                                  + struct.pack(f'!{len(pixels)}I', *pixels)).hexdigest()
        finally:
            self.x11.XFree(pointer)

    def close(self):
        self.x11.XCloseDisplay(self.display)


class RemoteFrames:
    def __init__(self, remote):
        self.remote = remote
        self.cursor = None
        remote.send(b'\x00'*4 + struct.pack('!BBBBHHHBBB3x', 32, 24, 0, 1, 255, 255, 255, 16, 8, 0),
                    'RFB true-color BGRX')
        remote.send(struct.pack('!BBHii', 2, 0, 2, 0, -239), 'RFB raw pixels and RichCursor')

    def read(self, x, y, width, height):
        self.remote.send(struct.pack('!BBHHHH', 3, 0, x, y, width, height), 'RFB pixel sample')
        read = self.remote.socket.receive
        while True:
            message = read(1)[0]
            if message == 2:
                continue
            if message == 3:
                read(3)
                read(struct.unpack('!I', read(4))[0])
                continue
            assert message == 0, message
            _, count = struct.unpack('!BH', read(3))
            pixels = bytearray()
            for _ in range(count):
                left, top, w, h, encoding = struct.unpack('!HHHHi', read(12))
                if encoding == -239:
                    image = read(w*h*4)
                    mask = read((w+7)//8*h)
                    self.cursor = (hashlib.sha256(struct.pack('!4H', left, top, w, h) + image + mask).hexdigest()
                                   if any(mask) else 'hidden')
                else:
                    assert encoding == 0, encoding
                    pixels.extend(read(w*h*4))
            if pixels:
                return pixels


def probe_environment(session, run, home):
    env, _ = prepare(dict(os.environ, HOME=str(home), XDG_RUNTIME_DIR=session['runtime'],
                          WAYLAND_DISPLAY=session['wayland_display'], QT_QPA_PLATFORM='wayland',
                          DBUS_SESSION_BUS_ADDRESS=session['dbus_address'], WAYLAND_DEBUG='client',
                          XDG_CONFIG_HOME=str(run/'probe-config'), XDG_CACHE_HOME=str(run/'probe-cache'),
                          QT_WAYLAND_DISABLE_WINDOWDECORATION='1'), session['qt_wayland'])
    return env


def exercise(desk, native, frames, home, record):
    send, run, session = desk.send, desk.run, desk.session
    notes = wait(lambda: desk.window('org.luma.Probe'), 'real Notes window')
    chrome = wait(lambda: HELPERS['read'](run/'qt-ime.json').get('chrome'), 'Notes chrome')
    edge = next(row for row in chrome['resizeFrame']['handles'] if row['name'] == 'right')

    def point(window, x, y):
        scale = desk.state()['outputs'][0]['scale']
        return (round((window['x'] - window['geometry_offset']['x'] + x)*scale),
                round((window['y'] - window['geometry_offset']['y'] + y)*scale))

    def actual_cursor():
        return native.read()

    def remotely_visible(point, previous=None, *, hidden=False):
        if frames:
            def sample():
                frames.read(point[0]-25, point[1]-25, 50, 50)
                if hidden:
                    return frames.cursor == 'hidden'
                return frames.cursor if frames.cursor not in (None, 'hidden', previous) else None
            return wait(sample, 'distinct RichCursor from authenticated RFB')

    send('mousemove', *point(notes, 160, 25))
    resting = wait(lambda: (value := actual_cursor()) != 'hidden' and value, 'resting title cursor')
    remote_default = remotely_visible(point(notes, 160, 25))
    p = point(notes, edge['x'] + edge['w']/2, edge['y'] + edge['h']/2)
    send('mousemove', *p)
    horizontal = wait(lambda: (value := actual_cursor()) not in (resting, 'hidden') and value, 'real horizontal resize hover')
    remote_resize = remotely_visible(p, remote_default)
    send('mousedown', 1)
    try:
        for dx in (12, 27, 42):
            send('mousemove', p[0]+dx, p[1], 'sleep', .05)
        wait(lambda: desk.window('org.luma.Probe')['width'] > notes['width'], 'real Notes resize')
        assert actual_cursor() == horizontal
    finally:
        send('mouseup', 1)
    record('Notes horizontal cursor remains visible throughout an actual resize', host_cursor=horizontal)

    notes = desk.window('org.luma.Probe')
    p = point(notes, 160, 25)
    send('mousemove', *p)
    resting = wait(lambda: (value := actual_cursor()) not in (horizontal, 'hidden') and value, 'resting title cursor')
    remote_resting = remotely_visible(p, remote_resize)
    send('mousedown', 1)
    try:
        for dx in (18, 35, 50):
            send('mousemove', p[0]+dx, p[1]+12, 'sleep', .05)
        wait(lambda: desk.window('org.luma.Probe')['x'] > notes['x'], 'real Notes move')
        grabbing = wait(lambda: (value := actual_cursor()) not in (horizontal, resting, 'hidden') and value, 'grabbing cursor')
        remotely_visible((p[0]+50, p[1]+12), remote_resting)
    finally:
        send('mouseup', 1)
    wait(lambda: actual_cursor() == resting, 'release resets the operation cursor')
    record('real title bar movement uses a grabbing cursor and restores the resting cursor', host_cursor=grabbing)

    log = run/'cursor-client.log'
    with log.open('wb') as output:
        probe = subprocess.Popen([str(ROOT/'.local/venv/bin/python'), str(ROOT/'tests/clients/cursor_probe.py')],
                                 env=probe_environment(session, run, home), stdout=output, stderr=output)
    try:
        probe_window = wait(lambda: next((w for w in desk.state()['windows']
                             if w['pid'] == probe.pid and w['buffer'] and w['mapped']), None), 'cursor probe mapped')
        activate_window_menu(desk.control, run, probe_window['id'], send)
        p = point(probe_window, 50, 55)
        send('mousemove', *p)
        wait(lambda: actual_cursor() == resting, 'default cursor in the probe')
        remote_default = remotely_visible(p)

        def rendered_frames():
            return desk.control.request('metrics')['rendered_frames']

        def wait_for_idle():
            before = rendered_frames()
            time.sleep(.2)
            return before if before == rendered_frames() else None

        def delivered_motions():
            return sum('wl_pointer@' in line and '.motion(' in line for line in log.read_text().splitlines())

        before = wait(wait_for_idle, 'initial cursor change has settled')
        motions_before = delivered_motions()
        steps = 10
        for step in range(steps):
            send('mousemove', *point(probe_window, 60 + step*3, 55), 'sleep', .06)
        time.sleep(.2)
        after = rendered_frames()
        delivered = delivered_motions() - motions_before
        assert delivered == steps and actual_cursor() == resting, (delivered, actual_cursor())
        assert after == before, f'{delivered} host-cursor motions caused {after-before} compositor frames'
        record('named cursor motion reaches the client without repainting the unchanged scene',
               motions=delivered, rendered_frames=after-before)

        p = point(probe_window, 150, 55)
        send('mousemove', *p)
        loader = wait(lambda: (value := actual_cursor()) not in (horizontal, resting, 'hidden') and value, 'busy cursor')
        assert '.set_shape(' in log.read_text(), 'toolkit uses the named shape protocol'
        remotely_visible(p, remote_default)
        record('Qt busy cursor changes the displayed pointer', host_cursor=loader)

        def verify_bitmap(scale, label):
            window = next(w for w in desk.state()['windows'] if w['id'] == probe_window['id'])
            p = point(window, 250, 55)
            send('mousemove', *p)
            wait(lambda: actual_cursor() == 'hidden', 'custom cursor hides host cursor')
            left, top = p[0]-round(7*scale), p[1]-round(9*scale)
            width, height = round(23*scale), round(17*scale)
            path = run/f'{label}.png'

            def bitmap_visible():
                image = capture(session['display'], session['xauthority'], path, session['host_window'])
                return (image.getpixel((left+1, top+1)) == MAGENTA
                        and image.getpixel((left+width-2, top+height-2)) == MAGENTA
                        and image.getpixel((left-1, top+1)) != MAGENTA
                        and image.getpixel((left+1, top-1)) != MAGENTA)
            wait(bitmap_visible, 'client bitmap at its actual scaled hotspot')
            if frames:
                bgr = bytes(reversed(MAGENTA))

                def rfb_bitmap_visible():
                    pixels = frames.read(left-4, top-4, width+8, height+8)
                    return sum(pixels[i:i+3] == bgr for i in range(0, len(pixels), 4)) >= width * height / 2

                wait(rfb_bitmap_visible, 'authenticated RFB framebuffer contains custom cursor')
                remotely_visible(p, hidden=True)
            return p, path.name

        old, snapshot = verify_bitmap(1.0, 'custom-cursor')
        record('client cursor surface renders with its hotspot', capture=snapshot)
        moved = point(probe_window, 280, 75)
        send('mousemove', *moved)

        def moved_bitmap():
            frame = capture(session['display'], session['xauthority'], run/'custom-cursor-moved.png',
                            session['host_window'])
            return frame.getpixel(moved) == MAGENTA and frame.getpixel(old) != MAGENTA

        wait(moved_bitmap, 'client bitmap moves and leaves no residue')
        if frames:
            def rfb_bitmap_moved():
                bgr = bytes(reversed(MAGENTA))
                new_pixels = frames.read(moved[0], moved[1], 1, 1)
                old_pixels = frames.read(old[0], old[1], 1, 1)
                return new_pixels[:3] == bgr and old_pixels[:3] != bgr

            wait(rfb_bitmap_moved, 'authenticated RFB shows the new cursor and clears the old one')
        record('moving the same client cursor redraws the new position and erases the old one')
        p = point(probe_window, 350, 55)
        send('mousemove', *p)
        wait(lambda: 'nil' in log.read_text().split('set_cursor(')[-1] and actual_cursor() == 'hidden',
             'explicit hidden cursor')
        p = point(probe_window, 50, 55)
        send('mousemove', *p)
        wait(lambda: actual_cursor() == resting, 'default returns after hidden cursor')
        record('hidden cursor returns to default when the pointer leaves the region')

        if not frames:
            assert desk.control.request('set_scale', scale=1.5)['status'] == 'accepted'
            wait(lambda: desk.state()['outputs'][0]['scale'] == 1.5, '1.5x output')
            p, snapshot = verify_bitmap(1.5, 'custom-cursor-150')
            record('custom pointer bitmap and hotspot scale at 1.5x', capture=snapshot)
            send('mousemove', 1450, 850)

            def cursor_cleared_on_leave():
                image = capture(session['display'], session['xauthority'], run/'cursor-left.png', session['host_window'])
                return image.getpixel(p) != MAGENTA

            wait(cursor_cleared_on_leave, 'pointer exit clears the software cursor from the host window')
            verify_bitmap(1.5, 'custom-cursor-reentered')
            record('leaving the host window clears the bitmap and reentering restores it')
        else:
            send('mousemove', *point(probe_window, 350, 55))
            wait(lambda: actual_cursor() == 'hidden', 'closing probe owns a hidden cursor')
    finally:
        probe.terminate()
        probe.wait(timeout=5)
    wait(lambda: actual_cursor() not in ('hidden', loader, grabbing), 'closing owner retires the cursor')
    record('closing the active cursor owner restores a visible host pointer')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'cursor-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    sources = [Path(__file__).resolve(), ROOT/'tests/clients/cursor_probe.py',
               ROOT/'crates/luma-compositor/src/input.rs', ROOT/'crates/luma-compositor/src/cursor.rs',
               ROOT/'crates/luma-compositor/src/backend.rs', ROOT/'crates/luma-compositor/src/output.rs']
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})

    def record(name, **fields):
        result['checks'].append(dict(name=name, passed=True, **fields))
        print(name, flush=True)

    try:
        args_native = () if args.remote_input else ('--max-output-size', '3200x2400')
        with HELPERS['launch'](run, home, None, remote=args.remote_input, extra_args=args_native) as (process, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                host = HostCursor(session)
                try:
                    exercise(HELPERS['Desktop'](run, session, control, remote), host,
                             RemoteFrames(remote) if remote else None, home, record)
                finally:
                    host.close()
                    if remote:
                        remote.close(control)
        assert process.returncode == 0
        assert [path_identity(path) for path in references] == before
        record('isolated cursor session exits with the reference display intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
