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
GREEN = (40, 200, 64)
RED = (255, 95, 87)


def gray_button(crop):
    # Disabled controls are drawn at half alpha over the light caption.
    return sum(count for count, (r, g, b) in crop.getcolors(crop.width*crop.height)
               if 201 <= r <= 211 and 203 <= g <= 213 and 207 <= b <= 217) >= 30


def exercise(desk, client, result, *, mixed_dpi=False, resize_edges=False,
             resize_cancel=False, resize_hints=False, resize_reflow=False):
    legacy = result['legacy_caption']
    caption_color = (219, 225, 233) if legacy else (250, 250, 252)
    session = desk.session

    def zoom_click():
        if not legacy:
            desk.send('keydown', 'alt')
        try:
            desk.send('click', 1)
        finally:
            if not legacy:
                desk.send('keyup', 'alt')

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
    outputs = desk.state()['outputs']
    result['initial'] = original
    result['outputs'] = outputs
    position = [original['x'], original['y']]
    width, height = original['width'], original['height']

    def pixel(x, y):
        # This fixture uses unrotated outputs arranged left to right at y=0.
        origin = 0
        for output in outputs:
            if output['x'] <= x < output['x']+output['width']:
                scale = output['scale']
                return origin+round((x-output['x'])*scale), round(y*scale)
            origin += output['physical_width']
        raise AssertionError(f'Point {(x, y)} falls outside the fixture outputs')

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
            color = caption_color if inset else CLIENT_COLOR
            if (snapshot.getpixel(pixel(x+40, y+4)) != color
                    or snapshot.getpixel(pixel(x+4, y+inset+4)) != CLIENT_COLOR):
                return None
            return dict(window=w, properties=attrs, client_size=size)

        result['last_observation'] = label
        result['checks'][label] = wait(settled, label, 8)
        print(label, flush=True)

    def floating(inset, label):
        presented(inset, [*position, width, height+inset], label)

    def input_letter(character, inset):
        desk.send('mousemove', *pixel(position[0]+100, position[1]+inset+60))
        wait(lambda: desk.control.request('metrics')['pointer_window'] == original['id'], 'pointer enters client')
        desk.send('click', 1)
        wait(lambda: current()['active'], 'the same X11 client has focus')
        desk.send('key', character)
        wait(lambda: client.keys(xid, character) == 1, 'the original X11 client receives the trusted key')

    def title_zoom(work):
        def title(rect):
            point = pixel(rect[0]+100, rect[1]+15)
            desk.send('mousemove', *point)
            wait(lambda: desk.control.request('metrics')['pointer_window'] == original['id'],
                 'the pointer enters the original title')
            return point

        def released():
            wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
                 'the last title release reaches Luma')

        rect = [*position, width, height+30]
        x, y = title(rect)
        desk.send('mousedown', 1, 'mousemove', x+2, y, 'mouseup', 1, 'sleep', .08, 'click', 1)
        presented(30, work, 'double-clicking the title fills its output', maximized=True)
        title(work)
        desk.send('sleep', .5, 'click', 1, 'sleep', .08, 'click', 1)
        floating(30, 'double-clicking the filled title restores the same client')
        x, y = title(rect)
        desk.send('click', 1, 'sleep', .5, 'click', 1)
        released()
        floating(30, 'two separate clicks outside the interval leave the window floating')

        desk.send('sleep', .5, 'mousedown', 1)
        try:
            wait(lambda: desk.control.request('metrics')['pointer_grabbed'], 'the title press starts a grab')
            desk.send('mousemove', x+24, y)
            wait(lambda: current()['x'] >= position[0]+12, 'the held title actually moves the frame')
            desk.send('mousemove', x, y)
            wait(lambda: current()['x'] == position[0], 'the same drag returns to its starting point')
        finally:
            desk.send('mouseup', 1)
        desk.send('click', 1)
        released()
        floating(30, 'a drag that returns to its starting point cannot start a double-click')

    def resize_by_edges():
        def ordinary_drag(start, end, label):
            desk.send('mousemove', *pixel(*start), 'mousedown', 1)
            try:
                wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1,
                     'the original press reaches Luma')
                desk.send('mousemove', *pixel(*end))
            finally:
                desk.send('mouseup', 1)
            wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
                 'the original release reaches Luma')
            floating(30, label)

        if not mixed_dpi:
            # The session's GTK probe overlaps the initial Xlib frame.
            x, y = position
            start = (x+width+2, y+100)
            desk.send('mousemove', *pixel(*start))
            gtk = next(w for w in desk.state()['windows'] if w['title'] == 'Luma X11 Probe')
            wait(lambda: desk.control.request('metrics')['pointer_window'] == gtk['id'],
                 'the other X11 app owns the live pixels beside the frame')
            result['overlap_pointer_target'] = {'id': gtk['id'], 'title': gtk['title']}
            desk.send('mousemove', *pixel(x+100, y+15))
            wait(lambda: desk.control.request('metrics')['pointer_window'] == original['id'],
                 'the pointer enters the original title')
            desk.send('mousedown', 1)
            try:
                wait(lambda: desk.control.request('metrics')['pointer_grabbed'],
                     'the title grab starts')
                dx, dy = 580, 52
                desk.send('mousemove', *pixel(x+100+dx, y+15+dy))
                position[:] = [x+dx, y+dy]
                floating(30, 'the original Xlib frame moves onto unobstructed desktop')
            finally:
                desk.send('mouseup', 1)
            wait(lambda: not desk.control.request('metrics')['pointer_grabbed'],
                 'the title grab releases before testing the outer grips')

        def edge_drag(rect, horizontal, vertical, dx, dy, label):
            x, y, w, h = rect
            point = (x-2 if horizontal < 0 else x+w+2 if horizontal > 0 else x+w//2,
                     y-2 if vertical < 0 else y+h+2 if vertical > 0 else y+h//2)
            expected = [x+min(horizontal, 0)*dx, y+min(vertical, 0)*dy,
                        w+dx, h+dy]
            desk.send('mousemove', *pixel(*point))
            wait(lambda: desk.control.request('metrics')['pointer_window'] != original['id'],
                 'the pointer has crossed outside the existing frame')
            desk.send('mousedown', 1)
            try:
                wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1,
                     'the edge receives the original press')
                metrics = desk.control.request('metrics')
                result['last_edge_press'] = {field: metrics[field] for field in
                                             ('pointer_window', 'pointer_grabbed', 'pointer_internal_pressed_count')}
                target = next((w for w in desk.state()['windows']
                               if w['id'] == metrics['pointer_window']), None)
                result['last_edge_target'] = {field: target[field] for field in
                                              ('app_id', 'title', 'x', 'y', 'width', 'height')} if target else None
                desk.send('mousemove', *pixel(point[0]+horizontal*dx, point[1]+vertical*dy))
                presented(30, expected, label)
            finally:
                result['last_edge_frame'] = current()
                desk.send('mouseup', 1)
            wait(lambda: not desk.control.request('metrics')['pointer_grabbed'],
                 'the edge drag releases the pointer')
            return expected

        base = [*position, width, height+30]
        if resize_hints:
            x, y, w, h = base

            def hints(tag, **limits):
                client.set_size_hints(xid, **limits)
                command('xprop', '-id', str(xid), '-f', '_NET_WM_NAME', '8u', '-set', '_NET_WM_NAME', tag)
                wait(lambda: current()['title'] == tag, 'the XWM applies the earlier size hints')

            def begin(point):
                desk.send('mousemove', *pixel(*point), 'mousedown', 1)
                wait(lambda: desk.control.request('metrics')['pointer_grabbed'], 'the constrained drag starts')

            def end():
                desk.send('mouseup', 1)
                wait(lambda: not desk.control.request('metrics')['pointer_grabbed'], 'the constrained drag releases')

            limits = dict(minimum=(100, 100), maximum=(340, 240), base=(0, 0))
            hints('Resize increments', **limits, increments=(20, 10))
            point = (x+w+2, y+h//2)
            begin(point)
            try:
                for dx, expected, name in ((14, 320, 'step up'), (6, 300, 'same step'),
                                           (44, 340, 'maximum'), (-240, 100, 'minimum')):
                    desk.send('mousemove', *pixel(point[0]+dx, point[1]))
                    presented(30, [x, y, expected, h], f'live X11 width matches its {name}')
                hints('Updated increments', **limits, increments=(30, 10))
                desk.send('mousemove', *pixel(point[0]+24, point[1]))
                presented(30, [x, y, 330, h], 'the held resize uses the new width increment')
                desk.send('mousemove', *pixel(*point))
                floating(30, 'the original width is reachable on the new grid')
            finally:
                result['last_hinted_frame'] = current()
                end()

            limits['base'] = (100, 0)
            hints('Resize base and aspect', **limits, increments=(20, 10), aspect=(1, 1, 1, 1))
            begin(point)
            try:
                desk.send('mousemove', *pixel(point[0]+24, point[1]), 'sleep', .15)
                floating(30, 'one edge preserves its other axis at the exact aspect ratio')
            finally:
                end()
            point = (x-2, y-2)
            begin(point)
            try:
                desk.send('mousemove', *pixel(point[0]-38, point[1]-24))
                presented(30, [x-40, y-40, w+40, h+40],
                          'the corner follows the base-adjusted aspect and both increments')
                desk.send('mousemove', *pixel(*point))
                floating(30, 'the opposite corner stays anchored while returning on the hinted grid')
            finally:
                end()
            point = (x+w+2, y+h//2)
            begin(point)
            try:
                hints('Contradictory resize limits', minimum=(360, 100), maximum=(340, 240))
                desk.send('mousemove', *pixel(point[0]+24, point[1]), 'sleep', .15)
                floating(30, 'contradictory bounds retain the last usable frame')
            finally:
                end()
            hints('Luma Live Decoration Probe')
            input_letter('m', 30)

        if resize_cancel:
            x, y, w, h = base
            point = (x-2, y-2)

            def start_resize(label):
                desk.send('mousemove', *pixel(*point), 'mousedown', 1)
                wait(lambda: desk.control.request('metrics')['pointer_grabbed'],
                     'a top-left resize grab starts')
                desk.send('mousemove', *pixel(x-22, y-18))
                presented(30, [x-20, y-16, w+20, h+16], label)

            def drained():
                wait(lambda: (m := desk.control.request('metrics'))['pointer_buttons_pressed'] == 0
                     and m['pointer_internal_pressed_count'] == 0 and not m['pointer_grabbed'],
                     'the old release drains the cancelled resize')

            def cancel_while_held(action, trigger):
                try:
                    start_resize(f'the held corner changes the frame before {trigger}')
                    action()
                    floating(30, f'{trigger} restores the original frame and X11 client area while held')
                    desk.send('mousemove', *pixel(x-34, y-30), 'sleep', .15)
                    floating(30, f'motion after {trigger} cannot change the restored frame')
                finally:
                    if trigger == 'Escape':
                        result['cancelled_frame'] = current()
                    desk.send('mouseup', 1)
                drained()

            cancel_while_held(lambda: desk.send('key', 'Escape'), 'Escape')
            input_letter('p', 30)
            if desk.remote:
                cancel_while_held(desk.remote.cancel_pointer, 'browser pointer cancellation')
                input_letter('q', 30)
                start_resize('the held corner changes the frame before disconnect')
                terminal = desk.remote.close(desk.control)
                assert terminal['phase'] == 'fenced'
                result['resize_disconnect_terminal'] = terminal['terminal_count']
                floating(30, 'disconnect restores the original frame before the next lease')
                drained()
                desk.remote = RemoteInput(session, desk.run, desk.control)
                input_letter('r', 30)
            else:
                peer = X11Windows(session['display'], session['xauthority'])
                try:
                    other = peer.create('Luma isolated resize focus target')
                    peer.map(other)
                    cancel_while_held(lambda: desk.send('windowfocus', '--sync', other),
                                      'host focus loss')
                finally:
                    desk.send('windowfocus', '--sync', session['host_window'])
                    peer.close()
                input_letter('q', 30)

        for name, horizontal, vertical in (
            ('right', 1, 0), ('left', -1, 0), ('top', 0, -1), ('bottom', 0, 1),
            ('top-left', -1, -1), ('top-right', 1, -1),
            ('bottom-left', -1, 1), ('bottom-right', 1, 1),
        ):
            dx = 20 if horizontal else 0
            dy = 16 if vertical else 0
            resized = edge_drag(base, horizontal, vertical, dx, dy, f'{name} grows the frame')
            restored = edge_drag(resized, horizontal, vertical, -dx, -dy, f'{name} restores the frame')
            assert restored == base
        input_letter('z', 30)
        x, y, w, h = base

        ordinary_drag((x+w-2, y+h-2), (x+w+16, y+h+12),
                      'the client pixels inside the corner keep their normal input')
        command('xprop', '-id', str(xid), '-f', '_MOTIF_WM_HINTS', '32c',
                '-set', '_MOTIF_WM_HINTS', '3, 3, 1, 0, 0')
        marker = 'Luma Fixed Frame Probe'
        command('xprop', '-id', str(xid), '-f', '_NET_WM_NAME', '8u', '-set', '_NET_WM_NAME', marker)
        wait(lambda: current()['title'] == marker, 'XWM has processed the earlier resize hint')
        ordinary_drag((x+w+2, y+h//2), (x+w+22, y+h//2),
                      'the Motif resize exclusion disables its outer grip')
        decorations(1)
        input_letter('y', 30)

    floating(0, 'initial borderless window is painted')
    input_letter('a', 0)
    decorations(1)
    floating(30, 'adding decoration preserves the original floating content size')
    input_letter('b', 30)
    frame().crop((*position, position[0]+width, position[1]+32)).save(desk.run.parent/'caption.png')

    if resize_reflow:
        def change_output(w, h):
            dimensions = dict(width=w, height=h, scale=1.0)
            reply = (desk.remote.configure_output(**dimensions) if desk.remote else
                     desk.control.request('configure_output', **dimensions))
            assert reply['status'] == 'accepted', reply
            output = wait(lambda: o if (o := desk.state()['outputs'][0])['presented_configuration_id']
                          == reply['configuration_id'] else None, f'the {w}x{h} output is presented')
            outputs[:] = [output]
            return output['work_area']

        def resize(rect, dw, dh):
            x, y, w, h = rect
            px, py = pixel(x+w+2, y+h+2)
            desk.send('mousemove', px, py, 'mousedown', 1)
            wait(lambda: desk.control.request('metrics')['pointer_grabbed'], 'the outer grip owns the drag')
            desk.send('mousemove', *pixel(x+w+2+dw, y+h+2+dh))
            target = [x, y, w+dw, h+dh]
            presented(30, target, f'the held grip paints {target[2:]}')
            return target

        change_output(1280, 800)
        x, y = position
        desk.send('mousemove', *pixel(x+100, y+15), 'mousedown', 1)
        try:
            wait(lambda: desk.control.request('metrics')['pointer_grabbed'], 'the title drag begins')
            desk.send('mousemove', *pixel(460, 245))
            position[:] = [360, 230]
            floating(30, 'the real Xlib title drag positions the resize fixture')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not desk.control.request('metrics')['pointer_grabbed'], 'the title drag ends')
        start = [*position, width, height+30]

        for w, h, action in ((640, 480, 'release'), (940, 700, 'release'), (640, 480, 'cancel')):
            dw, dh = (420, 180) if start[2] == width else (32, 20)
            try:
                dragged = resize(start, dw, dh)
                work = change_output(w, h)
                assert desk.control.request('metrics')['pointer_grabbed']
                if action == 'cancel':
                    desk.send('key', 'Escape')
            finally:
                desk.send('mouseup', 1)
            wait(lambda: not desk.control.request('metrics')['pointer_grabbed'], 'the resize press is drained')
            wanted = start if action == 'cancel' else dragged
            fit_w = min(wanted[2], work['width'])
            fit_h = min(wanted[3], work['height'])
            final = [min(wanted[0], work['x']+work['width']-fit_w),
                     min(wanted[1], work['y']+work['height']-fit_h), fit_w, fit_h]
            result.setdefault('resize_output_changes', []).append(dict(
                action=action, work_area=work, preferred=wanted, fit=final, actual=current()))
            presented(30, final, f'{action} fits the frame within the {w}x{h} output')
            change_output(1280, 800)
            presented(30, wanted, f'wide output restores the {wanted[2:]} frame after {action}')
            start = wanted

        width, height = start[2], start[3]-30
        input_letter('r', 30)
        return

    if mixed_dpi:
        assert [o['scale'] for o in outputs] == [1, 1.5]
        assert all(o['y'] == 0 and o['rotation'] == 0 for o in outputs)

        def drag_to(target):
            nonlocal position
            start = pixel(position[0]+100, position[1]+15)
            end = pixel(target['x']+145, target['work_area']['y']+140)
            desk.send('mousemove', *start)
            wait(lambda: desk.control.request('metrics')['pointer_window'] == original['id'],
                 'the pointer enters the title on its current output')
            desk.send('mousedown', 1)
            try:
                wait(lambda: desk.control.request('metrics')['pointer_grabbed'], 'the title drag starts')
                desk.send('mousemove', *end)
                def on_target():
                    w = current()
                    result['last_drag_rect'] = [w[k] for k in ('x', 'y', 'width', 'height')]
                    return target['x'] <= w['x'] <= target['x']+target['width']-width
                wait(on_target, 'the same dragged window crosses fully onto the target output')
            finally:
                desk.send('mouseup', 1)
            wait(lambda: not desk.control.request('metrics')['pointer_grabbed'], 'the title drag releases')
            w = current()
            position = [w['x'], w['y']]

        def click_maximize(rect, label):
            x = rect[0]+(rect[2]-45 if legacy else 62)
            y = rect[1]+15
            px, py = pixel(x, y)
            def button():
                crop = frame().crop((px-8, py-8, px+9, py+9))
                if not legacy:
                    return any(color == GREEN for _, color in crop.getcolors(289))
                return any(max(color) < 120 for _, color in crop.getcolors(289))
            wait(button, label)
            desk.send('mousemove', px, py)
            wait(lambda: desk.control.request('metrics')['pointer_window'] == original['id'],
                 'the scaled maximize button is inside the original window')
            zoom_click()

        primary, secondary = outputs
        drag_to(secondary)
        floating(30, 'the same title is painted at 1.5x after the drag')
        input_letter('c', 30)
        if resize_edges:
            resize_by_edges()
        x, y = position
        image = frame()
        left, top = pixel(x+12, y)
        _, bottom = pixel(x+12, y+30)
        # The new face includes a one-device-pixel separator at its lower edge.
        colors = {caption_color} if legacy else {caption_color, (214, 219, 227)}
        band = [row for row in range(top-2, bottom+2) if image.getpixel((left, row)) in colors]
        assert abs(len(band) - 45) <= 2, band
        result['secondary_caption_rows'] = len(band)
        a = pixel(x, y)
        b = pixel(x+width, y+32)
        image.crop((*a, *b)).save(desk.run.parent/'caption-secondary.png')

        work = secondary['work_area']
        work_rect = [work[k] for k in ('x', 'y', 'width', 'height')]
        title_zoom(work_rect)
        click_maximize([*position, width, height+30], 'the floating secondary maximize glyph is painted')
        presented(30, work_rect, 'the secondary maximize button fills only its output', maximized=True)
        desk.send('mousemove', *pixel(work['x']+100, work['y']+90))
        click_maximize(work_rect, 'the maximized secondary restore glyph is painted')
        floating(30, 'the secondary restore button returns the original floating geometry')
        decorations(0)
        floating(0, 'the secondary drops decoration without resizing its client')
        input_letter('d', 0)
        decorations(1)
        floating(30, 'the title returns at the secondary scale')
        drag_to(primary)
        floating(30, 'the original window returns to the 1x output')
        input_letter('e', 30)
        return

    def state(action, mode, *extra):
        command(sys.executable, str(ROOT/'scripts/x11-modal-state.py'), str(xid), action, '--state', mode, *extra)

    output = desk.state()['outputs'][0]
    work = output['work_area']
    work_rect = [work[k] for k in ('x', 'y', 'width', 'height')]
    if resize_edges:
        resize_by_edges()
    title_zoom(work_rect)
    button = pixel(position[0]+(width-45 if legacy else 62), position[1]+15)

    def button_painted(enabled):
        x, y = button
        crop = frame().crop((x-6, y-6, x+7, y+7))
        if not legacy:
            return any(color == GREEN for _, color in crop.getcolors(169)) if enabled else gray_button(crop)
        return any(pixel != caption_color for _, pixel in crop.getcolors(169)) == enabled

    wait(lambda: button_painted(True), 'the original maximize button is visible')
    def caption_controls(enabled):
        if 'installed_bundle' in result and 'can_maximize' not in original:
            return
        def settled():
            w = current()
            if w['can_minimize'] == w['can_maximize'] == enabled:
                return {key: value for key, value in w.items() if key.startswith('can_')}
        label = 'caption controls enabled' if enabled else 'caption controls disabled'
        result['checks'][label] = wait(settled, label)

    decorations(8)
    caption_controls(False)
    if not legacy:
        for offset, label in ((42, 'yellow'), (62, 'green')):
            x, y = pixel(position[0]+offset, position[1]+15)
            wait(lambda: gray_button(frame().crop((x-6, y-6, x+7, y+7))), label+' button is gray')
            desk.send('mousemove', x, y, 'click', 1, 'sleep', .15)
            floating(30, 'the title-only hint blocks '+label)
    wait(lambda: button_painted(False), 'the title-only hint disables maximize')
    desk.send('mousemove', *pixel(position[0]+100, position[1]+15),
              'click', 1, 'sleep', .08, 'click', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
         'the title-only click pair reaches Luma')
    floating(30, 'a title-only hint disallows maximizing by double-click')
    decorations(1)
    caption_controls(True)
    wait(lambda: button_painted(True), 'the full hint restores the maximize glyph')
    desk.send('mousemove', *button)
    wait(lambda: desk.control.request('metrics')['pointer_window'] == original['id'], 'pointer enters caption')
    desk.send('mousedown', 1)
    try:
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1, 'caption press reaches Luma')
        desk.send('mousemove', position[0]+100, position[1]+80)
        decorations(8)
        wait(lambda: button_painted(False), 'title-only hint disables maximize without resizing')
        decorations(1)
        wait(lambda: button_painted(True), 'the maximize button has been repainted')
    finally:
        desk.send('mousemove', *button)
        desk.send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'caption release reaches Luma')
    floating(30, 'a press predating the button change does not maximize')
    zoom_click()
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
    if not legacy:
        desk.send('mousemove', *button, 'click', 1)
        presented(0, output_rect, 'plain green enters fullscreen and removes the frame', fullscreen=True)
        state('remove', 'fullscreen')
        floating(30, 'leaving green fullscreen returns to the original frame')
    state('add', 'fullscreen')
    presented(0, output_rect, 'decorated client enters fullscreen', fullscreen=True)
    decorations(None)
    state('remove', 'fullscreen')
    floating(0, 'a deleted hint during fullscreen stays borderless after restore')
    input_letter('d', 0)

    decorations(1)
    floating(30, 'the restored window can request decoration again')
    x, y = position[0]+100, position[1]+15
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

    decorations(1)
    floating(30, 'a decorated client without a close protocol is painted')
    close = pixel(position[0]+(width-15 if legacy else 22), position[1]+15)

    def close_ink(enabled):
        x, y = close
        crop = frame().crop((x-6, y-6, x+7, y+7))
        if not legacy:
            return any(color == RED for _, color in crop.getcolors(169)) if enabled else gray_button(crop)
        color = (32, 40, 56) if enabled else (135, 146, 163)
        return any(pixel == color for _, pixel in crop.getcolors(169))

    def set_close(enabled):
        client.set_close_protocol(xid, enabled)
        wait(lambda: (w := current()) and w['can_close'] == enabled and close_ink(enabled),
             f'the same caption repaints Close enabled={enabled}')

    def capture_close(label):
        x, y = close
        left = x-76 if legacy else x-22
        frame().crop((left, y-15, left+91, y+15)).save(desk.run.parent/f'close-{label}.png')

    def press_close():
        desk.send('mousemove', *close)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == original['id'],
             'the original caption is under the pointer')
        desk.send('mousedown', 1)
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1,
             'the caption press reaches Luma')

    def release_close():
        desk.send('mouseup', 1)
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
             'the caption release reaches Luma')

    press_close()
    release_close()
    desk.send('sleep', .4)
    result['legacy_after_caption_click'] = current()
    floating(30, 'clicking unavailable Close leaves the original X11 window open')
    assert close_ink(False)
    capture_close('disabled')
    assert client.close_requests(xid) == 0
    input_letter('f', 30)

    press_close()
    try:
        set_close(True)
    finally:
        release_close()
    desk.send('sleep', .15)
    assert client.close_requests(xid) == 0
    floating(30, 'a press started on disabled Close cannot be applied after enabling it')
    capture_close('enabled')

    press_close()
    try:
        set_close(False)
        set_close(True)
    finally:
        release_close()
    desk.send('sleep', .15)
    assert client.close_requests(xid) == 0
    floating(30, 'revoking then restoring Close invalidates the held press')

    press_close()
    release_close()
    wait(lambda: client.close_requests(xid) == 1, 'the original client receives one WM_DELETE_WINDOW')
    floating(30, 'a new Close click leaves closure to the client after sending the request')
    client.destroy(xid)
    wait(lambda: current() is None, 'the window exits when the client closes it')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='release')
    parser.add_argument('--mixed-dpi', action='store_true')
    parser.add_argument('--legacy-caption', action='store_true', help='check historical right-side X11 glyphs')
    parser.add_argument('--resize-edges', action='store_true')
    parser.add_argument('--resize-cancel', action='store_true')
    parser.add_argument('--resize-hints', action='store_true')
    parser.add_argument('--resize-reflow', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--report-dir', required=True, type=Path)
    args = parser.parse_args()
    if args.resize_reflow and args.mixed_dpi:
        parser.error('--resize-reflow requires a single output')
    report = args.report_dir.resolve()
    report.mkdir(mode=0o700)
    result = dict(passed=False, legacy_caption=args.legacy_caption, remote=args.remote, mixed_dpi=args.mixed_dpi, checks={})
    launch = SESSION['launch']
    profile = args.profile
    if args.installed_bundle:
        product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
        profile = manifest['profile']
        result['installed_bundle'] = {key: manifest[key] for key in ('name', 'commit', 'profile', 'payload')}
    flags = ('--profile', profile, '--with-x11')
    if args.mixed_dpi:
        flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.5')
    try:
        with tempfile.TemporaryDirectory(prefix='luma-x11-caption-') as home:
            with launch(report/'session', Path(home), None, demo=False, remote=args.remote,
                        extra_args=flags) as (process, session):
                result['core_sha256'] = session['compositor_build']['sha256']
                if args.installed_bundle:
                    executable = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
                    assert executable == product/'target'/profile/'luma-compositor'
                with ControlClient(session['runtime']) as control:
                    peer = RemoteInput(session, report/'session', control) if args.remote else None
                    client = X11Windows(session['xwayland_display'], session['xwayland_authority'])
                    desk = None
                    try:
                        desk = SESSION['Desktop'](report/'session', session, control, peer)
                        exercise(desk, client, result, mixed_dpi=args.mixed_dpi,
                                 resize_edges=args.resize_edges or args.resize_cancel or args.resize_hints,
                                 resize_cancel=args.resize_cancel, resize_hints=args.resize_hints,
                                 resize_reflow=args.resize_reflow)
                    finally:
                        client.close()
                        peer = desk.remote if desk is not None else peer
                        if peer:
                            peer.close(control)
            assert process.returncode == 0
        result['passed'] = True
    finally:
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
