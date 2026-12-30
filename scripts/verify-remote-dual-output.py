#!/usr/bin/env python3
"""Exercise virtual dual output through an authenticated Chromium or Firefox viewer."""
import argparse
import base64
from functools import partial
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import runpy
import shlex
import signal
import subprocess
import time
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from network_fault import FaultProxy
from releasectl import Releases
from remote_measurement import ViewerMeasurement, check_capture, link_mode
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('mixed_dpi_validation', ROOT/'scripts/verify-mixed-dpi.py')
mixed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mixed)
dual, helpers = mixed.dual, mixed.helpers


class FirefoxViewport:
    scales = (1, 1.25, 1.5, 2)
    preferences = {
        'toolkit.zoomManager.zoomValues': ','.join(map(str, scales)),
        'browser.zoom.siteSpecific': False,
    }

    def __init__(self, browser):
        self.browser = browser
        self.page = browser.page
        self.page.set_content('<title>Luma Firefox Viewport Probe</title>')
        self.browser.focus('Luma Firefox Viewport Probe')
        self.window = self.xdotool('getwindowfocus')

    def xdotool(self, *args):
        return subprocess.check_output(['xdotool', *map(str, args)], env=self.browser.env,
                                       text=True, timeout=6).strip()

    def mouse_move(self, x, y):
        # Playwright Firefox drops synthetic moves outside the viewport.
        # Continue the captured drag on the fixture's own X11 display.
        sx, sy, dpr = self.page.evaluate('[mozInnerScreenX, mozInnerScreenY, devicePixelRatio]')
        self.xdotool('mousemove', round((sx + x) * dpr), round((sy + y) * dpr))

    def viewport_size(self):
        return self.page.evaluate("""() => new Promise(resolve => {
          requestAnimationFrame(() => requestAnimationFrame(() => resolve({
              css: [innerWidth, innerHeight],
              visual: [visualViewport.width, visualViewport.height], dpr: devicePixelRatio
          })));
        })""")

    def zoom(self, steps, scale, resize, attempt):
        key = 'ctrl+equal' if steps > 0 else 'ctrl+minus'
        canvas = self.page.evaluate_handle('document.activeElement.closest("canvas")')
        has_canvas_focus = canvas.as_element() is not None
        try:
            # noVNC forwards shortcuts from its canvas to the guest. Give
            # the browser its zoom shortcut from the local toolbar instead.
            if has_canvas_focus:
                self.page.locator('#display-options:visible, #fit:visible').first.focus()
            # Dispatch one compound native operation. Waiting for browser
            # layout between its parts leaves an intermediate viewport live.
            attempt['at_ns'] = time.monotonic_ns()
            self.xdotool('key', '--clearmodifiers', *([key] * abs(steps)), *resize)
            attempt['sent_ns'] = time.monotonic_ns()
            wait(lambda: self.page.evaluate('devicePixelRatio') == scale, 'Firefox applies real browser zoom')
            attempt['zoom_ns'] = time.monotonic_ns()
        finally:
            if has_canvas_focus:
                canvas.evaluate('(canvas) => canvas.focus({preventScroll: true})')
            canvas.dispose()

    def __call__(self, width, height, scale):
        self.attempts = []
        current_scale = self.page.evaluate('devicePixelRatio')
        steps = self.scales.index(scale) - self.scales.index(current_scale)
        requested = [width, height]
        actual = self.viewport_size()
        for _ in range(3):
            if not steps and actual['css'] == requested:
                return
            geometry = dict(line.split('=', 1) for line in self.xdotool(
                'getwindowgeometry', '--shell', self.window).splitlines())
            outer = [int(geometry['WIDTH']), int(geometry['HEIGHT'])]
            # Firefox rounds innerWidth/innerHeight to whole CSS pixels.
            # Use the fractional measurements where scrollbars haven't changed the visual viewport.
            target = []
            for size, css, visual, desired in zip(outer, actual['css'], actual['visual'], requested):
                measured = visual if abs(visual-css) <= .5 else css
                if steps:
                    # Native browser chrome remains in physical pixels as the page zooms.
                    chrome = size - round(measured * current_scale)
                    target.append(chrome + round(desired * scale))
                elif css == desired:
                    target.append(size)
                else:
                    pixels = round((desired-measured)*scale)
                    target.append(size + (pixels or (1 if desired > css else -1)))
            attempt = dict(before=actual, outer=outer, target=target, from_dpr=current_scale,
                           to_dpr=scale, zoom_steps=steps, stale=0)
            self.attempts.append(attempt)
            # --sync can block indefinitely if no native dimension changes.
            resize = ['windowsize', '--sync', self.window, *target] if target != outer else []
            if steps:
                self.zoom(steps, scale, resize, attempt)
            else:
                attempt['at_ns'] = time.monotonic_ns()
                self.xdotool(*resize)
                attempt['sent_ns'] = time.monotonic_ns()

            def resized():
                # X11 can be done while Firefox is still presenting the old
                # geometry or an intermediate zoom. Never apply that delta
                # again. Keep single-pixel retries for fractional rounding.
                sample = self.viewport_size()
                attempt['after'] = sample
                if any(abs(desired-current) > 1 and (steps != 0 or old == current)
                       for old, current, desired in zip(actual['css'], sample['css'], requested)):
                    attempt['stale'] += 1
                    return None
                return sample

            actual = wait(resized, f'Firefox layout after X11 resize to {target}', timeout=3)
            attempt['layout_ns'] = time.monotonic_ns()
            current_scale, steps = scale, 0
        assert actual['css'] == requested, (
            f'Firefox viewport {actual} differs from {requested} at {scale}×, X11 resize attempts: {self.attempts}'
        )


class Viewer(helpers.Desktop):
    def __init__(self, run, session, control, page, *, native_browser_zoom=False):
        super().__init__(run, session, control, remote=True)
        self.page = page
        self.canvas = page.locator('canvas')
        self.native_browser_zoom = native_browser_zoom

    def mouse_position(self, x, y):
        # Firefox's Playwright mouse uses coordinates before native browser zoom.
        scale = self.page.evaluate('devicePixelRatio') if self.native_browser_zoom else 1
        return x * scale, y * scale

    def mouse_click(self, x, y):
        self.page.mouse.click(*self.mouse_position(x, y))

    def mouse_move(self, x, y, *, steps=1):
        self.page.mouse.move(*self.mouse_position(x, y), steps=steps)

    def browser_click(self, locator):
        if self.native_browser_zoom:
            locator.scroll_into_view_if_needed()
            box = locator.bounding_box()
            assert box, 'browser control has no viewport rectangle'
            self.mouse_click(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
        else:
            locator.click()

    def browser_checked(self, locator, checked):
        if self.native_browser_zoom:
            if locator.is_checked() != checked:
                self.browser_click(locator)
            assert locator.is_checked() == checked
        else:
            locator.set_checked(checked)

    def point(self, x, y):
        box = self.canvas.bounding_box()
        pixels = self.canvas.evaluate('(canvas) => [canvas.width, canvas.height]')
        assert box and all(pixels)
        return box['x'] + x * box['width'] / pixels[0], box['y'] + y * box['height'] / pixels[1]

    def window_point(self, window, output, x, y):
        origin = 0 if output['primary'] else self.state()['outputs'][0]['physical_width']
        offset = window['geometry_offset']
        dx = (window['x'] - output['x'] - offset['x'] + x) * output['scale']
        dy = (window['y'] - output['y'] - offset['y'] + y) * output['scale']
        width, height = output['physical_width'], output['physical_height']
        px, py = {0: (dx, dy), 90: (width - dy, dx),
                  180: (width - dx, height - dy), 270: (dy, height - dx)}[output['rotation']]
        return self.point(origin + px, py)

    def click_probe(self, report, output, x, y, *, at=None, tolerance=2):
        probe = helpers.read(report)
        # Qt reports clicks relative to the content inside its frame.
        left, top = probe['content_origin']
        point = at or self.window_point(self.window(dual.APP), output, x + left, y + top)
        before = probe.get('click_count', 0)
        self.mouse_click(*point)

        def received():
            client = helpers.read(report)
            if ((pos := client.get('click')) and client['click_count'] > before
                    and abs(pos[0] - x) <= tolerance and abs(pos[1] - y) <= tolerance):
                return pos

        return wait(received, 'fresh browser click reaches the intended Qt logical coordinate')

    def window_after_drag(self, desktop_id):
        def released():
            pointer = self.control.request('metrics')
            if (not pointer['pointer_grabbed'] and pointer['pointer_buttons_pressed'] == 0
                    and pointer['pointer_internal_pressed_count'] == 0):
                return self.window(desktop_id)

        # The browser mouseup and Qt output notification can precede the
        # final motion and release reaching the compositor.
        return wait(released, 'compositor consumes the drag release and commits the window position')

    def click(self, window, box):
        primary = self.state()['outputs'][0]
        self.mouse_click(*self.window_point(window, primary, box['x'] + box['width'] / 2,
                                            box['y'] + box['height'] / 2))

    def send(self, command, *args):
        if command == 'mousemove' and len(args) == 2:
            return self.mouse_move(*self.point(*args))
        if command == 'key':
            for key in args:
                self.page.keyboard.press({'ctrl+a': 'Control+A', 'Return': 'Enter'}.get(key, key))
        elif command == 'type':
            self.page.keyboard.type(args[-1])
        else:
            raise AssertionError(command)

    def pixels(self, *points):
        return self.canvas.evaluate(
            '(canvas, points) => points.map(([x,y]) => Array.from(canvas.getContext("2d").getImageData(x,y,1,1).data).slice(0,3))',
            points,
        )


def wait_mode(desk, width, height, primary_scale, secondary_scale, rotation=0, *, browser_dpr=None):
    extent = [round(width * primary_scale), round(height * primary_scale)]
    dpr = primary_scale if browser_dpr is None else browser_dpr

    def matched():
        state = desk.state()
        if len(state['outputs']) != 2:
            return None
        left, right = state['outputs']
        canvas = state['output_canvas']
        view = desk.page.evaluate('''() => {
          const canvas = document.querySelector('canvas');
          return {state: document.body.dataset.state, dpr: devicePixelRatio,
                  pixels: canvas && [canvas.width, canvas.height]};
        }''')
        if (view != dict(state='connected', dpr=dpr, pixels=extent)
                or [canvas['width'], canvas['height'], canvas['scale']] != [width, height, primary_scale]
                or [canvas['physical_width'], canvas['physical_height']] != extent
                or [left['scale'], right['scale']] != [primary_scale, secondary_scale]
                or [left['rotation'], right['rotation']] != [0, rotation]
                or left['pending_configuration_id'] is not None
                or left['configuration_id'] != right['configuration_id']
                or left['configuration_id'] != canvas['configuration_id']
                or not canvas['configuration_id']):
            return None
        label = 'Desktop' if desk.page.locator('html').get_attribute('lang') == 'en' else '桌面'
        assert desk.page.locator('#desktop-size').inner_text() == f'{label} {width}×{height}'
        left_px = extent[0] // 2
        right_px = extent[0] - left_px
        assert dual.rect(left) == [0, 0, math.ceil(left_px / primary_scale), height]
        right_shape = (extent[1], right_px) if rotation in (90, 270) else (right_px, extent[1])
        assert dual.rect(right) == [left['width'], 0, *(math.ceil(side / secondary_scale) for side in right_shape)]
        assert [(o['physical_width'], o['physical_height']) for o in (left, right)] == [
            (left_px, extent[1]), (right_px, extent[1])]
        assert not any(output['virtual_scale_editable'] for output in (left, right))
        return canvas, left, right

    return wait(matched, 'browser, framebuffer and actual Wayland output modes settle', 18)


def qt_output_geometry(report, *outputs, window_dpr=None):
    expected = {output['name']: dual.rect(output) for output in outputs}

    def matched():
        data = helpers.read(report)
        actual = {screen['name']: screen['rect'] for screen in data.get('screens', [])}
        if actual == expected and (window_dpr is None or data.get('dpr') == window_dpr):
            return data

    return wait(matched, f'Qt output geometry matches the compositor: {expected}')


def notes_artwork(desk, x, y, scale):
    # Read the decoded pixels at the actual hit point. Both sides must show
    # the Notes gold binding above its white paper, not just the Dock glass.
    rows = desk.canvas.evaluate("""(canvas, [x, y, scale]) => {
        const dx = Math.round(5 * scale), width = 2*dx + 1;
        const top = y - Math.round(30 * scale), height = Math.round(39 * scale);
        const pixels = canvas.getContext('2d').getImageData(x-dx, top, width, height).data;
        const rgb = offset => Array.from(pixels.subarray(offset, offset+3));
        return Array.from({length: height}, (_, i) =>
            [top+i, rgb(4*i*width), rgb(4*((i+1)*width-1))]);
    }""", [x, y, scale])
    binding = [py for py, *pair in rows if py < y and all(r >= 220 and g >= 130 and b <= 120
                                                           for r, g, b in pair)]
    paper = [py for py, *pair in rows if abs(py-y) <= 5*scale and all(min(rgb) >= 225 for rgb in pair)]
    if len(binding) >= 2*scale and len(paper) >= 3*scale and binding[-1] < paper[0]:
        return dict(binding=[binding[0], binding[-1]], paper=[paper[0], paper[-1]])


def click_notes_pin(desk, note, serial, evidence):
    def click(*command):
        move, x, y, action, button = command
        assert (move, action, button) == ('mousemove', 'click', 1)
        state = desk.state()
        canvas = state['output_canvas']
        assert canvas['configuration_id'] == canvas['presented_configuration_id'] == serial
        active, = (w for w in state['windows'] if w['active'] and w['role'] == 'application')
        assert active['app_id'] == dual.APP and active['id'] != note['id']
        evidence.update(configuration_id=serial, from_window=active['id'], target=note['id'], physical=[x, y])
        evidence['artwork'] = wait(lambda: notes_artwork(desk, x, y, canvas['scale']),
                                   'Notes artwork at the Dock activation point in the browser')
        evidence['css'] = desk.point(x, y)
        desk.mouse_click(*evidence['css'])

    # Reuse the Shell's visible activation span, excluding its pin drag grip.
    hit = activate_window(desk.control, desk.run, note['id'], click)
    assert hit['clicks'] == 1 and not hit['drags']
    current = desk.window(note['app_id'])
    assert current['active'] and all(current[key] == note[key] for key in ('id', 'pid', 'window_generation'))
    assert desk.state()['output_canvas']['configuration_id'] == serial
    evidence.update(activated=current['id'], window_generation=current['window_generation'])


def text_difference(source, decoded):
    from PIL import ImageChops
    assert source.size == decoded.size and source.mode == decoded.mode == 'RGB'
    red, green, blue = ImageChops.difference(source, decoded).split()
    delta = ImageChops.lighter(red, ImageChops.lighter(green, blue))
    # Same dark-ink cutoff as x11_scroll_pixels.c. Also compare every RGB
    # channel to catch changes to antialiasing or subpixel edges.
    src = source.getchannel('G').point(lambda value: 255 if value < 128 else 0)
    dst = decoded.getchannel('G').point(lambda value: 255 if value < 128 else 0)
    ink = src.histogram()[255]
    assert ink, 'the source contains no text'
    return dict(ink=ink, lost_ink=ImageChops.subtract(src, dst).histogram()[255],
                added_ink=ImageChops.subtract(dst, src).histogram()[255],
                different_pixels=delta.width * delta.height - delta.histogram()[0],
                max_channel_error=delta.getextrema()[1])


def check_static_text(desk, report, canvas, right, row):
    from PIL import Image
    scale = int(canvas['scale'])
    assert scale in (1, 2) and right['scale'] == scale and not right['rotation']
    path = report.with_name(f'probe-text-{scale}x.png')
    def ready():
        current = helpers.read(report)
        return (current.get('fullscreen') and current.get('dpr') == scale and path.is_file()
                and current.get('surface_size') == [right['width'], right['height']]
                and current.get('content_origin') == [0, 0])

    wait(ready, 'unrotated fullscreen Qt text sample at the requested density')
    with Image.open(path) as original:
        source = original.convert('RGB')
    assert source.size == (210 * scale, 32 * scale)
    x = canvas['physical_width']//2 + 220*scale
    y = 180*scale
    region = [x, y, *source.size]
    row.update(scale=scale, source_sha256=hashlib.sha256(source.tobytes()).hexdigest(), region=region)

    def sample():
        data = desk.canvas.evaluate("""(canvas, region) => {
            const bytes = canvas.getContext('2d').getImageData(...region).data;
            let raw = '';
            for (let i=0; i<bytes.length; i+=8192) raw += String.fromCharCode(...bytes.subarray(i,i+8192));
            const box = canvas.getBoundingClientRect();
            return {pixels: btoa(raw), dpr: devicePixelRatio, width: canvas.width, height: canvas.height,
                    css: [box.width, box.height]};
        }""", region)
        assert data['dpr'] == scale
        assert [data['width'], data['height']] == [canvas['physical_width'], canvas['physical_height']]
        row.update(css=data['css'], css_to_frame=[extent * scale / data[key]
                                                for extent, key in zip(data['css'], ('width', 'height'))])
        decoded = Image.frombytes('RGBA', source.size, base64.b64decode(data['pixels'])).convert('RGB')
        row.update(decoded_sha256=hashlib.sha256(decoded.tobytes()).hexdigest(), **text_difference(source, decoded))
        return row['different_pixels'] == 0

    # Wait for the new buffer, then require a second exact sample at rest.
    wait(sample, 'lossless Qt text in browser', 5)
    desk.page.wait_for_timeout(200)
    assert sample() and row['css_to_frame'] == [1, 1], row


def exercise_churn(desk, report, viewport, leases, secondary_scale, click_probe, result):
    page = desk.page
    state = desk.state()
    canvas, right = state['output_canvas'], state['outputs'][1]
    dpr = page.evaluate('devicePixelRatio')
    browser_lease = leases[-1]
    note_id = 'org.luma.Probe'
    original_note = desk.window(note_id)
    original_probe = desk.window(dual.APP)
    sizes = ((1532, 760, 1.25), (1120, 620, 1.5), (1364, 720, 1),
             (1400, 740, 2), (1408, 650, 1.25))
    rotations = (90, 180, 270, 0)
    colors = [list(mixed.LEFT), list(dual.COLOR)]
    records = result['churn_cycles'] = []
    output_posts = []

    def record_output_post(request):
        if request.method == 'POST' and urlsplit(request.url).path == '/output':
            body = request.post_data_json
            output_posts.append(dict(at_ns=time.monotonic_ns(), width=body['width'], height=body['height'],
                                     scale=body['scale'], sequence=body['sequence']))

    def rotate(degrees):
        before = canvas['configuration_id']
        page.locator('#secondary-rotation').select_option(str(degrees))
        rotated, _, _ = wait_mode(desk, canvas['width'], canvas['height'], canvas['scale'],
                                  right['scale'], degrees, browser_dpr=dpr)
        assert rotated['presented_configuration_id'] == rotated['configuration_id'] == before + 1
        return rotated

    for index in range(result['requested_churn_cycles']):
        started = time.monotonic()
        target_rotation = rotations[(index // len(sizes)) % len(rotations)]
        requested = sizes[index % len(sizes)]
        check = dict(cycle=index + 1, viewport=list(requested), rotation=target_rotation, step='rotation')
        result['last_churn_attempt'] = check
        if target_rotation != right['rotation']:
            canvas = rotate(target_rotation)
            check['rotation_configuration_id'] = canvas['configuration_id']

        check['step'] = 'viewport'
        dpr = requested[2]
        old_serial = canvas['configuration_id']
        output_posts.clear()
        check['previous_configuration_id'] = old_serial
        page.on('request', record_output_post)
        try:
            viewport(*requested)
            box = page.locator('#desktop').bounding_box()
            assert box and page.evaluate('[innerWidth, innerHeight, devicePixelRatio]') == list(requested)
            width = max(1280, int(box['width']) // 4 * 4)
            height = max(480, int(box['height']) // 4 * 4)
            canvas, left, right = wait_mode(desk, width, height, dpr, secondary_scale or dpr, target_rotation)
        finally:
            page.remove_listener('request', record_output_post)
            check['output_posts'] = output_posts.copy()
            if isinstance(viewport, FirefoxViewport):
                check['native_resize_attempts'] = viewport.attempts
        serial = canvas['configuration_id']
        presented = canvas['presented_configuration_id']
        check.update(configuration_id=serial, presented_configuration_id=presented, canvas=[width, height, dpr],
                     physical=[canvas['physical_width'], canvas['physical_height']],
                     outputs=[dual.rect(left), dual.rect(right)])
        assert presented == serial == old_serial + 1, (
            f'viewport configuration {old_serial} -> {serial} (presented {presented}), posts: {output_posts}'
        )

        check['step'] = 'layouts and pixels'
        qt = qt_output_geometry(report, left, right, window_dpr=right['scale'])
        assert qt['window']['name'] == right['name']
        def committed():
            snapshot = desk.state()
            by_id = {window['id']: window for window in snapshot['windows']}
            note, probe = (by_id.get(original['id']) for original in (original_note, original_probe))
            if not all(w and w['mapped'] and w['visible'] and w['buffer'] and not w['layout_pending']
                       for w in (note, probe)):
                return None
            for window, original in ((note, original_note), (probe, original_probe)):
                assert (window['pid'], window['window_generation']) == (original['pid'], original['window_generation'])
            assert probe['fullscreen'] and dual.rect(probe) == dual.rect(right)
            assert note['x'] < right['x']
            panels = {w['shell_panel']: w for w in by_id.values() if w['pid'] == desk.session['shell_pid']
                      and w['mapped'] and w['visible'] and w['buffer'] and w['shell_panel'] in ('dock', 'menu_bar')}
            if set(panels) != {'dock', 'menu_bar'}:
                return None
            dock, bar = panels['dock'], panels['menu_bar']
            thickness = snapshot.get('dock_bottom_thickness', 88)
            if (dual.rect(dock) != [(left['width'] - dock['width']) // 2, left['height'] - snapshot.get('dock_bottom_edge_inset', 16) - thickness, dock['width'], thickness]
                    or dual.rect(bar) != [0, 0, left['width'], 28]):
                return None
            return note, dual.rect(dock), dual.rect(bar)

        note, dock, bar = wait(committed, 'the original windows, Dock and menu bar settle on both current outputs')
        # Sample the primary wallpaper below the Dock, beyond the work area
        # where Notes can obscure its usual upper-left sample on a short screen.
        sample_points = ((16, left['physical_height'] - 8),
                         (canvas['physical_width'] - 60, canvas['physical_height'] - 60))
        check.update(dock=dock, menu_bar=bar, left_note=dual.rect(note), pixel_points=sample_points,
                     right_qt=qt['window'], right_window_dpr=qt['dpr'])

        def colors_visible():
            check['pixels'] = desk.pixels(*sample_points)
            return check['pixels'] == colors

        wait(colors_visible, 'both current screen colors in the decoded browser canvas')

        if result['check_churn_text'] and target_rotation == 0 and dpr in (1, 2):
            check['step'] = 'static text'
            check['text'] = {}
            check_static_text(desk, report, canvas, right, check['text'])

        check['step'] = 'input'
        check['right_click'] = click_probe(right, 95 + (index % 7) * 6, 130)
        if result['check_churn_dock']:
            check['step'] = 'Dock activation'
            check['dock_click'] = {}
            click_notes_pin(desk, note, serial, check['dock_click'])
            check['step'] = 'Notes input'
        desk.mouse_click(*desk.window_point(note, left, 100, 180))
        notes_report = desk.run/'qt-ime.json'
        wait(lambda: helpers.read(notes_report).get('focused'), 'browser click focuses Notes on the primary output')
        page.keyboard.press('Control+a')
        text = f'dual-output-{index + 1}'
        page.keyboard.type(text)
        wait(lambda: helpers.read(notes_report).get('text') == text,
             'same Notes accepts the per-cycle browser text')
        assert leases == [browser_lease]
        assert desk.state()['output_canvas']['configuration_id'] == serial
        check.update(edited=text, elapsed_ms=round((time.monotonic() - started) * 1000, 2), step='finished')
        records.append(check)
        if (index + 1) % 25 == 0:
            print(f'{index + 1} dual-output cycles verified', flush=True)

    if right['rotation'] != 0:
        rotate(0)
    if result['check_churn_text']:
        assert {c['text']['scale'] for c in records if 'text' in c} == {1, 2}
    return original_note


def exercise_hotplug(desk, report, viewport, leases, input_frames, secondary_scale, click_probe, record, result):
    page = desk.page
    toggle = page.locator('#secondary-display')
    preview = page.locator('#preview-output')
    requests = []

    def track(request):
        path = urlsplit(request.url).path
        if request.method == 'POST' and path in ('/output', '/output/secondary'):
            requests.append((path, request.post_data_json))

    def post(path, payload):
        return page.evaluate('''async ([path, body]) => (await fetch(path, {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        })).status''', [path, payload])

    def wait_single(expected=None):
        def ready():
            state = desk.state()
            canvas = state['output_canvas']
            if state['virtual_secondary_connected'] is not False or len(state['outputs']) != 1:
                return None
            if canvas['presented_configuration_id'] != canvas['configuration_id']:
                return None
            if expected and (canvas['width'], canvas['height'], canvas['scale']) != expected:
                return None
            view = page.evaluate('''() => {
                const canvas = document.querySelector('canvas');
                return [document.body.dataset.state, canvas?.width, canvas?.height];
            }''')
            if view != ['connected', canvas['physical_width'], canvas['physical_height']]:
                return None
            return canvas, state['outputs'][0]
        return wait(ready, 'browser returns to input after the actual detached output is drawn')

    page.on('request', track)
    initial = desk.state()
    before, right = initial['output_canvas'], initial['outputs'][1]
    original = desk.window(dual.APP)

    def fullscreen(stage, output, *, cycle=None):
        expected = dual.rect(output)
        latest = {}

        def committed():
            nonlocal latest
            state = desk.state()
            window = next((w for w in state['windows'] if w['id'] == original['id']), None)
            probe = helpers.read(report)
            latest = dict(observed_ns=time.monotonic_ns(), client=probe,
                          compositor=dict(canvas=state['output_canvas'], outputs=state['outputs'], window=window))
            if (window and window['mapped'] and window['visible'] and window['buffer']
                    and window['fullscreen'] and not window['layout_pending']
                    and dual.rect(window) == expected and probe.get('fullscreen')
                    and probe.get('surface_size') == expected[2:]
                    and probe.get('dpr') == output['scale']
                    and probe.get('window', {}).get('name') == output['name']):
                return window, probe

        try:
            return wait(committed, f'original probe commits fullscreen geometry {expected} {stage}')
        except AssertionError:
            result['fullscreen_failure'] = dict(stage=stage, cycle=cycle, expected=expected,
                                                expected_output=output['name'], expected_dpr=output['scale'],
                                                **latest)
            raise

    page.keyboard.press('F11')
    fullscreen('before hot-unplug', right)
    assert toggle.is_visible() and toggle.inner_text() == '断开副屏'
    preview.select_option('secondary')
    assert page.locator('.preview-frame').get_attribute('data-cropped') is not None
    assert desk.control.request('set_virtual_secondary_connected', connected=False)['status'] == 'rejected'
    assert post('/output/secondary', dict(lease=leases[-1], sequence=300000, connected='false')) == 400

    process = os.pidfd_open(original['pid'])
    try:
        signal.pidfd_send_signal(process, signal.SIGSTOP)
        try:
            with page.expect_response(lambda res: res.url.endswith('/output/secondary') and res.request.method == 'POST') as response:
                desk.browser_click(toggle)
            assert response.value.status == 202
            serial = response.value.json()['configuration_id']
            pending = wait(lambda: state if (state := desk.state())['output_canvas']['configuration_id'] == serial
                           else None, 'gateway applies the actual topology request')
            assert not pending['virtual_secondary_connected'] and len(pending['outputs']) == 1
            assert pending['output_canvas']['presented_configuration_id'] < serial
            assert desk.window(dual.APP)['layout_pending']
            assert toggle.is_disabled() and page.evaluate('document.querySelector("#desktop").inert')
            at_pause = len(input_frames)
            desk.mouse_click(*desk.point(110, 160))
            page.keyboard.type('old geometry')
            assert len(input_frames) == at_pause
        finally:
            signal.pidfd_send_signal(process, signal.SIGCONT)
    finally:
        os.close(process)
    canvas, only = wait_single()
    assert canvas['configuration_id'] == serial
    assert [canvas[k] for k in ('physical_width', 'physical_height', 'scale')] == [
        before[k] for k in ('physical_width', 'physical_height', 'scale')]
    assert (only['width'], only['height']) == (canvas['width'], canvas['height'])
    assert toggle.inner_text() == '连接副屏'
    assert toggle.evaluate('(element) => document.activeElement === element')
    assert preview.is_hidden() and page.locator('.preview-frame').get_attribute('data-cropped') is None
    detached_screens = qt_output_geometry(report, only)['screens']
    restored = desk.window(dual.APP)
    assert (restored['id'], restored['pid']) == (original['id'], original['pid']) and not restored['fullscreen']
    primary_rgb = list(mixed.LEFT)
    wait(lambda: desk.pixels((65, 65), (canvas['physical_width'] - 60, 65)) == [primary_rgb, primary_rgb],
         'Chromium decodes the expanded primary wallpaper at the old seam')
    rejected = next(body for path, body in requests if path == '/output/secondary' and body['connected'] is False)
    assert post('/output/secondary', rejected) == 409
    assert post('/output', dict(lease=rejected['lease'], sequence=rejected['sequence'],
                               width=1280, height=800, scale=1.25)) == 409
    record('browser hot-unplug preserves the canvas, pauses input until client commit and rejects a replay',
           canvas=canvas, rect=dual.rect(restored), qt_screens=detached_screens)

    viewport(1356, 900, 1.25)
    box = page.locator('#desktop').bounding_box()
    width, height = (int(box[key]) // 4 * 4 for key in ('width', 'height'))
    detached, only = wait_single((width, height, 1.25))
    former = leases[-1]
    desk.browser_click(page.locator('#disconnect'))
    page.wait_for_selector('body[data-state=disconnected]', state='attached')
    wait(lambda: desk.control.request('remote_input_status')['remote_input']['phase'] == 'fenced',
         'old browser lease is fenced while the secondary is detached')
    desk.browser_click(page.locator('#reconnect'))
    wait_single((width, height, 1.25))
    assert leases[-1] != former and toggle.inner_text() == '连接副屏'
    assert post('/output/secondary', dict(lease=former, sequence=999, connected=True)) == 409
    assert not desk.state()['virtual_secondary_connected']
    record('browser resize and a fresh lease keep the secondary detached',
           canvas=detached)

    click_probe(only, 120, 138)
    page.keyboard.press('F11')
    fullscreen('while the secondary is detached', only)

    def replug_and_detach(cycle):
        keep_lease = result['keep_hotplug_lease']
        lease_count = len(leases)
        former = leases[-1]
        process = os.pidfd_open(original['pid'])
        try:
            signal.pidfd_send_signal(process, signal.SIGSTOP)
            try:
                count = len(requests)
                desk.browser_click(toggle)
                pending = wait(lambda: state if (state := desk.state())['virtual_secondary_connected'] else None,
                               'real replug applies while the fullscreen client is paused')
                assert pending['output_canvas']['presented_configuration_id'] < pending['output_canvas']['configuration_id']
                assert pending['outputs'][1]['scale'] == (secondary_scale or 1.25)
                viewport(1480, 900, 1.5)
                page.wait_for_timeout(300)  # Allow the viewer's resize debounce to expire while replug is pending.
                assert [path for path, _ in requests[count:]] == ['/output/secondary']
            finally:
                signal.pidfd_send_signal(process, signal.SIGCONT)
        finally:
            os.close(process)
        # The attached rotation control takes space in the toolbar. Measure the
        # reconnected viewer, after the queued viewport request finishes.
        def attached_viewport():
            canvas = desk.state()['output_canvas']
            return (canvas['presented_configuration_id'] > pending['output_canvas']['configuration_id']
                    and page.locator('body').get_attribute('data-state') == 'connected')

        wait(attached_viewport, 'the queued viewport finishes after replug')
        box = page.locator('#desktop').bounding_box()
        width, height = (int(box[key]) // 4 * 4 for key in ('width', 'height'))
        final, left, right = wait_mode(desk, width, height, 1.5, secondary_scale or 1.5)
        attached, qt_attached = fullscreen('after replug and queued resize', left, cycle=cycle)
        pending_replug = pending['output_canvas']['configuration_id']
        assert final['configuration_id'] > pending_replug
        assert [path for path, _ in requests[count:]] == ['/output/secondary', '/output']
        assert {key: requests[count + 1][1][key] for key in ('width', 'height', 'scale')} == {
            'width': width, 'height': height, 'scale': 1.5,
        }
        assert toggle.inner_text() == '断开副屏'
        assert toggle.evaluate('(element) => document.activeElement === element')
        assert preview.input_value() == 'secondary'
        assert page.locator('.preview-frame').get_attribute('data-cropped') is not None
        preview.select_option('all')
        replugged_screens = qt_output_geometry(report, left, right)['screens']
        colors = [list(dual.COLOR), list(mixed.RIGHT)]
        wait(lambda: desk.pixels((65, 65), (final['physical_width'] - 60, 65)) == colors,
             'decoded canvas shows the original fullscreen and restored right wallpaper')
        position = click_probe(left, 101, 122)
        record('browser reconnects the output before a queued viewport change, preserving layout and input',
               cycle=cycle, canvas=final, outputs=[dual.rect(left), dual.rect(right)], click=position, pixels=colors,
               qt_screens=replugged_screens)

        if cycle < result['requested_hotplug_cycles']:
            preview.select_option('secondary')

        disconnect = page.locator('#disconnect')
        process = os.pidfd_open(original['pid'])
        try:
            signal.pidfd_send_signal(process, signal.SIGSTOP)
            try:
                desk.browser_click(toggle)
                pending = wait(lambda: state if not (state := desk.state())['virtual_secondary_connected'] else None,
                               'the actual hot-unplug applies before the paused client presents')
                serial = pending['output_canvas']['configuration_id']
                assert pending['output_canvas']['presented_configuration_id'] < serial
                assert desk.window(dual.APP)['layout_pending']
                assert page.evaluate('document.querySelector("#desktop").inert')
                if keep_lease:
                    frame_count = len(input_frames)
                    desk.mouse_click(*desk.point(110, 160))
                    page.keyboard.type('unpresented layout')
                    assert len(input_frames) == frame_count
                else:
                    assert disconnect.is_enabled(), 'Disconnect is unavailable during a pending hot-unplug'
                    disconnect.focus()
                    page.keyboard.press('Enter')
                    page.wait_for_selector('body[data-state=disconnected]', state='attached')
                    wait(lambda: desk.control.request('remote_input_status')['remote_input']['phase'] == 'fenced',
                         'toolbar Disconnect fences the browser while the application is paused')
                    assert page.locator('#reconnect').evaluate('(element) => document.activeElement === element')
            finally:
                signal.pidfd_send_signal(process, signal.SIGCONT)
        finally:
            os.close(process)
        if not keep_lease:
            wait(lambda: desk.state()['output_canvas']['presented_configuration_id'] == serial,
                 'the accepted layout can present after the original browser disconnects')
            assert page.locator('body').get_attribute('data-state') == 'disconnected'
            assert desk.canvas.count() == 0
            page.keyboard.press('Enter')
        detached, only = wait_single((width, height, 1.5))
        active, qt_detached = fullscreen('after detaching the secondary', only, cycle=cycle)
        assert (active['id'], active['pid']) == (original['id'], original['pid'])
        if keep_lease:
            assert len(leases) == lease_count and leases[-1] == former
            assert detached['configuration_id'] == serial == final['configuration_id'] + 1
            assert [path for path, _ in requests[count:]] == ['/output/secondary', '/output', '/output/secondary']
            record('the same browser connection continues on the resized primary after detaching the secondary',
                   cycle=cycle, configuration=serial, click=click_probe(only, 135, 143))
        else:
            assert leases[-1] != former and detached['configuration_id'] >= serial
            assert post('/output/secondary', dict(lease=former, sequence=10000, connected=True)) == 409
            record('keyboard Disconnect retires a pending hot-unplug and reconnect keeps the accepted layout',
                   cycle=cycle, interrupted_configuration=serial, configuration=detached['configuration_id'],
                   click=click_probe(only, 135, 143))
        return dict(cycle=cycle, original_id=original['id'],
                    replug_configuration=pending_replug, resize_configuration=final['configuration_id'],
                    detach_configuration=serial, reconnect_configuration=detached['configuration_id'],
                    new_lease=leases[-1] != former, attached_rect=dual.rect(attached),
                    detached_rect=dual.rect(active), qt_attached_size=qt_attached['surface_size'],
                    qt_detached_size=qt_detached['surface_size'])

    cycles = result['hotplug_cycles'] = []
    for cycle in range(1, result['requested_hotplug_cycles'] + 1):
        result['last_hotplug_attempt'] = cycle
        if cycle > 1:
            viewport(1356, 900, 1.25)
            _, only = wait_single((detached['width'], detached['height'], 1.25))
            fullscreen('before the next replug', only, cycle=cycle)
            click_probe(only, 120, 138)
        cycles.append(replug_and_detach(cycle))

    if not result['interrupt_replug']:
        return

    viewport(1356, 900, 1.25)
    single, only = wait_single((detached['width'], detached['height'], 1.25))
    fullscreen('before disconnecting during replug', only)
    early_reconnect = result['reconnect_before_replug_presents']
    if early_reconnect:
        desk.browser_click(page.locator('#fixed-size-open'))
        panel = page.locator('#fixed-size-panel')
        desk.browser_click(panel.get_by_role('button', name='使用当前尺寸'))
        desk.browser_click(panel.get_by_role('button', name='应用'))
        page.wait_for_timeout(350)  # Let the fixed-size form's debounced output request finish.
        wait_single((single['width'], single['height'], 1.25))
        assert not page.locator('#resize').is_checked()
    former = leases[-1]
    first_request = len(requests)
    process = os.pidfd_open(original['pid'])
    try:
        signal.pidfd_send_signal(process, signal.SIGSTOP)
        try:
            with page.expect_response(lambda reply: urlsplit(reply.url).path == '/output/secondary'
                                      and reply.request.method == 'POST') as response:
                desk.browser_click(toggle)
            reply = response.value
            assert reply.status == 202
            replug_id = reply.json()['configuration_id']
            pending = wait(lambda: state if (state := desk.state())['virtual_secondary_connected'] else None,
                           'the reattached secondary is accepted while the fullscreen client is paused')
            canvas = pending['output_canvas']
            assert canvas['configuration_id'] == replug_id
            assert canvas['presented_configuration_id'] < replug_id
            assert desk.window(dual.APP)['layout_pending']
            if not early_reconnect:
                viewport(1480, 900, 1.5)
                wait(lambda: page.evaluate('devicePixelRatio') == 1.5, 'the interrupted viewer acquires its new DPR')
                page.wait_for_timeout(300)
            paths = [path for path, _ in requests[first_request:]]
            assert paths == ['/output/secondary'], paths
            page.locator('#disconnect').focus()
            page.keyboard.press('Enter')
            page.wait_for_selector('body[data-state=disconnected]', state='attached')
            wait(lambda: desk.control.request('remote_input_status')['remote_input']['phase'] == 'fenced',
                 'the interrupted replug loses its original browser lease')
            assert page.locator('#reconnect').evaluate('(element) => document.activeElement === element')
            assert desk.canvas.count() == 0
            viewport(1440, 920, 1.25 if early_reconnect else 1.5)
            if early_reconnect:
                with page.expect_response(lambda reply: urlsplit(reply.url).path == '/output'
                                          and reply.request.method == 'POST') as response:
                    page.keyboard.press('Enter')
                reply = response.value
                assert reply.status == 202 and leases[-1] != former
                new_configuration = reply.json()['configuration_id']
                page.wait_for_timeout(500)
                current = desk.state()['output_canvas']
                inert = page.evaluate('document.querySelector("#desktop").inert')
                frame_count = len(input_frames)
                desk.mouse_click(*desk.point(110, 160))
                page.keyboard.type('unpresented layout')
                result['reconnect_before_presentation'] = dict(
                    accepted_configuration=new_configuration, canvas=current,
                    viewer_state=page.locator('body').get_attribute('data-state'),
                    inert=inert, input_frames_sent=len(input_frames) - frame_count,
                    client=helpers.read(report))
                assert current['presented_configuration_id'] < new_configuration
                assert inert and len(input_frames) == frame_count, result['reconnect_before_presentation']
        finally:
            signal.pidfd_send_signal(process, signal.SIGCONT)
    finally:
        os.close(process)

    if not early_reconnect:
        wait(lambda: (canvas := desk.state()['output_canvas'])['presented_configuration_id'] == replug_id,
             'the accepted replug presents while its originating browser remains disconnected')
        assert page.locator('body').get_attribute('data-state') == 'disconnected'
        assert desk.canvas.count() == 0
        assert [path for path, _ in requests[first_request:]] == ['/output/secondary']

    if result['delay_replug_encodings']:
        page.evaluate('''() => {
            const original = WebSocket.prototype.send;
            const messages = [];
            let held = null;
            let released = false;
            WebSocket.prototype.send = function (message) {
                const bytes = ArrayBuffer.isView(message) ? new Uint8Array(
                    message.buffer, message.byteOffset, message.byteLength) : null;
                if (!released && !held && bytes?.length >= 8 && bytes[0] === 2 && bytes[1] === 0 &&
                    bytes.length === 4 + 4 * (bytes[2] * 256 + bytes[3])) {
                    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
                    for (let offset = 4; offset < bytes.length; offset += 4) {
                        if (view.getInt32(offset) === -223) held = this;
                    }
                }
                if (!released && held === this) {
                    messages.push(bytes ? bytes.slice() : message);
                    return;
                }
                return original.call(this, message);
            };
            window.replugProbe = {
                pending: () => messages.length,
                release() {
                    released = true;
                    WebSocket.prototype.send = original;
                    for (const message of messages) original.call(held, message);
                },
            };
        }''')
    if not early_reconnect:
        page.keyboard.press('Enter')
    handshake = result['replug_handshake'] = {'configuration_before_reconnect': replug_id}
    if result['delay_replug_encodings']:
        page.wait_for_function('() => window.replugProbe.pending() > 0')
        page.wait_for_timeout(500)
        handshake.update(submitted_while_encodings_held=[path for path, _ in requests[first_request + 1:]],
                         configuration_while_held=desk.state()['output_canvas']['configuration_id'])
        assert page.evaluate('document.querySelector("#desktop").inert')
        page.evaluate('window.replugProbe.release()')

    def viewer_finished():
        state = page.locator('body').get_attribute('data-state')
        return state if state in ('connected', 'failed', 'blocked', 'lost') else None

    state = wait(viewer_finished, 'the fresh viewer finishes its negotiated resize')
    handshake.update(state=state, status=page.locator('#status').inner_text(),
                     canvas=desk.canvas.evaluate('(canvas) => [canvas.width, canvas.height]') if desk.canvas.count() else None,
                     compositor=desk.state()['output_canvas'], client=helpers.read(report))
    assert state == 'connected', handshake
    assert not handshake.get('submitted_while_encodings_held'), handshake
    if early_reconnect:
        width, height, scale = single['width'], single['height'], 1.25
    else:
        box = page.locator('#desktop').bounding_box()
        width, height = (int(box[key]) // 4 * 4 for key in ('width', 'height'))
        scale = 1.5
    final, left, right = wait_mode(desk, width, height, scale, secondary_scale or scale)
    active, client = fullscreen('after a fresh lease reconnects the interrupted replug', left)
    assert (active['id'], active['pid']) == (original['id'], original['pid'])
    assert final['configuration_id'] >= replug_id and leases[-1] != former
    if not early_reconnect:
        assert final['configuration_id'] > replug_id
    assert desk.state()['output_canvas']['presented_configuration_id'] == final['configuration_id']
    new_requests = requests[first_request + 1:]
    assert new_requests and all(path == '/output' and body['lease'] == leases[-1] for path, body in new_requests)
    assert {key: new_requests[-1][1][key] for key in ('width', 'height', 'scale')} == {
        'width': width, 'height': height, 'scale': scale,
    }
    assert post('/output/secondary', dict(lease=former, sequence=10000, connected=False)) == 409
    assert toggle.inner_text() == '断开副屏'
    screens = qt_output_geometry(report, left, right)['screens']
    preview.select_option('all')
    colors = [list(dual.COLOR), list(mixed.RIGHT)]
    wait(lambda: desk.pixels((65, 65), (final['physical_width'] - 60, 65)) == colors,
         'fresh browser framebuffer shows both outputs and the original fullscreen client')
    position = click_probe(left, 101, 122)
    record('a fresh browser resumes the accepted replug and uses its latest viewport and original fullscreen window',
           interrupted_configuration=replug_id, configuration=final['configuration_id'],
           window=active['id'], qt_surface_size=client['surface_size'], qt_screens=screens,
           click=position, pixels=colors)


def exercise_fullscreen_desktop_close(desk, report, click_probe, record):
    page = desk.page
    start = desk.state()
    left, right = start['outputs']
    original = desk.window(dual.APP)
    note = desk.window('org.luma.Probe')
    note_report = desk.run/'qt-ime.json'
    original_text = helpers.read(note_report)['text']

    def snapshot():
        return helpers.read(desk.run/'shell-state.json')['top_panel']

    def workspace_menu():
        bar = next(window for window in desk.state()['windows'] if window['shell_panel'] == 'menu_bar')
        desk.click(bar, wait(lambda: snapshot().get('desktop_button'), 'actual Desktops button on the primary'))
        wait(lambda: (menu := snapshot()['menu'])['visible'] and menu['native_focused'],
             'the original native Desktops popup is focused')
        return bar

    def window(identity):
        return next(row for row in desk.state()['windows'] if row['id'] == identity)

    def wait_fullscreen(desktop):
        def settled():
            probe = window(original['id'])
            client = helpers.read(report)
            return probe if (probe['workspace'] == desktop and probe['active'] and probe['visible']
                             and probe['fullscreen'] and not probe['layout_pending']
                             and dual.rect(probe) == dual.rect(right) and client.get('fullscreen')
                             and client.get('surface_size') == dual.rect(right)[2:]
                             and client.get('dpr') == right['scale']) else None

        return wait(settled, f'the original window is active and fullscreen on the secondary in Desktop {desktop}')

    bar = workspace_menu()
    new = wait(lambda: next((row for row in snapshot()['menu']['actions']
                            if row['name'] == 'New Desktop' and row['visible'] and row['enabled']), None),
               'the real New Desktop action is available')
    desk.click(bar, new['geometry'])
    wait(lambda: desk.state()['workspaces']['active'] == '2' and not snapshot()['menu']['visible'],
         'the original native menu creates and enters Desktop 2')
    page.keyboard.press('Meta+ArrowLeft')
    wait(lambda: desk.state()['workspaces']['active'] == '1', 'the real shortcut returns to Desktop 1')
    click_probe(right, 133, 160)
    page.keyboard.press('F11')
    wait_fullscreen('1')
    page.keyboard.press('Meta+Shift+ArrowRight')
    wait(lambda: (probe := window(original['id']))['workspace'] == '2'
         and probe['fullscreen'] and not probe['visible'] and window(note['id'])['active'],
         'moving the right fullscreen window leaves the original primary Notes usable')
    page.keyboard.press('Meta+ArrowRight')
    wait(lambda: desk.state()['workspaces']['active'] == '2', 'the real shortcut enters Desktop 2')
    moved = wait_fullscreen('2')
    assert moved['pid'] == original['pid']
    assert not window(note['id'])['visible']
    record('a real workspace move preserves the fullscreen window on the mixed-scale secondary',
           window=moved['id'], geometry=dual.rect(moved), primary_scale=left['scale'], secondary_scale=right['scale'])

    workspace_menu()
    page.keyboard.press('End')
    wait(lambda: (menu := snapshot()['menu'])['focused_action'] == 'Close current Desktop'
         and any(row['name'] == 'Close current Desktop' and row['visible'] and row['enabled']
                 for row in menu['actions']), 'the native menu scrolls the close action into view')
    page.keyboard.press('Enter')
    wait(lambda: (model := desk.state()['workspaces'])['active'] == '1' and len(model['entries']) == 1
         and not snapshot()['menu']['visible'], 'close the current desktop by real keyboard input')
    migrated = wait_fullscreen('1')
    assert migrated['pid'] == original['pid'] and window(note['id'])['visible']
    assert helpers.read(note_report)['text'] == original_text
    page.keyboard.press('F11')
    restored = wait(lambda: w if (w := window(original['id']))['active'] and not w['fullscreen']
                    and not w['layout_pending'] else None, 'the migrated window receives F11 without a preceding click')
    assert restored['x'] >= right['x'], restored
    page.keyboard.press('F11')
    wait_fullscreen('1')
    position = click_probe(right, 101, 129)
    desk.mouse_click(*desk.window_point(window(note['id']), left, 100, 180))
    wait(lambda: helpers.read(note_report).get('focused'), 'the same Notes is focusable on the primary')
    page.keyboard.press('Control+a')
    page.keyboard.type('after closing the other desktop')
    wait(lambda: helpers.read(note_report)['text'] == 'after closing the other desktop',
         'the original primary Notes still accepts real browser input')
    record('closing the desktop keeps the original right fullscreen focus and leaves the primary usable',
           window=migrated['id'], geometry=dual.rect(migrated), click=position, note=note['id'])


def exercise_seam_drag_loss(desk, viewport, secondary_scale, record, proxy):
    page = desk.page
    app = 'org.luma.Probe'
    before = desk.state()
    left, right = before['outputs']
    original = desk.window(app)
    note_report = desk.run/'qt-ime.json'
    original_text = helpers.read(note_report)['text']
    canvas = before['output_canvas']

    def owner():
        return desk.control.request('remote_input_status')['remote_input']

    def begin_drag(window, left, right):
        desk.mouse_move(*desk.window_point(window, left, 146, 15))
        page.mouse.down()
        target = desk.point(left['physical_width'] + round(315 * right['scale']), round(175 * right['scale']))
        desk.mouse_move(*target, steps=12)

        def moved():
            metrics = desk.control.request('metrics')
            window = desk.window(app)
            if (metrics['pointer_move_window'] == original['id'] and metrics['pointer_buttons_pressed'] == 1
                    and window['x'] >= right['x']):
                return window

        return wait(moved, 'the real browser drag brings the original Notes window across the seam')

    page.keyboard.down('Shift')
    dragged = begin_drag(original, left, right)
    wait(lambda: desk.control.request('metrics')['keyboard_modifiers']['shift'], 'Shift is held on the remote seat')
    active = owner()
    viewport(1340, 880, 1.5)
    page.wait_for_timeout(350)  # The normal resize debounce must expire with the drag still held.
    assert desk.state()['output_canvas']['configuration_id'] == canvas['configuration_id']
    assert desk.control.request('metrics')['pointer_move_window'] == original['id']

    connection = proxy.latest()
    connection['blocked'] = {'up', 'down'}
    try:
        page.wait_for_selector('body[data-state=lost]', timeout=15000)
        fenced = wait(lambda: state if (state := owner())['phase'] == 'fenced' else None, 'the old browser is fenced')
        metrics = desk.control.request('metrics')
        restored = desk.window(app)
        assert fenced['terminal_count'] == active['expected_terminal']
        assert not any(metrics[key] for key in ('keyboard_pressed_count', 'pointer_buttons_pressed',
                                                'pointer_grabbed', 'pointer_move_window')), metrics
        assert not metrics['keyboard_modifiers']['shift']
        assert (restored['id'], restored['pid']) == (original['id'], original['pid'])
        assert dual.rect(restored) == dual.rect(original) and restored['tile'] == original['tile'], (
            dual.rect(original), dual.rect(dragged), dual.rect(restored))
        assert helpers.read(note_report)['text'] == original_text
        viewport(1440, 920, 1.25)
        page.keyboard.up('Shift')
        page.mouse.up()
        assert desk.state()['output_canvas']['configuration_id'] == canvas['configuration_id']
    finally:
        connection['blocked'] = set()
    record('a lost browser with Shift and a cross-screen drag held restores Notes and retires its input',
           window=original['id'], initial=dual.rect(original), dragged=dual.rect(dragged),
           restored=dual.rect(restored), terminal=fenced['terminal_count'])

    assert page.locator('#reconnect').evaluate('(element) => document.activeElement === element')
    page.keyboard.press('Enter')
    page.wait_for_selector('body[data-state=connected]', state='attached')
    box = page.locator('#desktop').bounding_box()
    width, height = (int(box[key]) // 4 * 4 for key in ('width', 'height'))
    final, left, right = wait_mode(desk, width, height, 1.25, secondary_scale or 1.25)
    old_id = active['lease_generation']
    assert owner()['lease_generation'] > old_id and final['configuration_id'] > canvas['configuration_id']
    restored = desk.window(app)
    assert (restored['id'], restored['pid']) == (original['id'], original['pid']) and restored['active']
    page.keyboard.press('Control+a')
    page.keyboard.type('fresh input after crossing displays')
    wait(lambda: helpers.read(note_report)['text'] == 'fresh input after crossing displays',
         'the original Notes accepts lowercase input immediately after reconnect')
    try:
        begin_drag(restored, left, right)
    finally:
        page.mouse.up()
    desk.window_after_drag(app)
    landed = wait(lambda: window if (window := desk.window(app))['x'] >= right['x']
                  and not window['layout_pending'] else None,
                  'the released window settles on the new secondary output')
    assert (landed['id'], landed['pid'], landed['tile']) == (original['id'], original['pid'], original['tile'])
    assert helpers.read(note_report)['text'] == 'fresh input after crossing displays'
    record('a fresh browser applies the latest viewport and can type and drag the same Notes window',
           configuration=final['configuration_id'], window=landed['id'], landed=dual.rect(landed))


def exercise_foreground_rotation(desk, canvas, right, viewport, leases, record, result):
    page = desk.page
    rotation = page.locator('#secondary-rotation')
    original_lease = leases[-1]
    original_geometry = canvas['width'], canvas['height'], canvas['scale'], right['scale']
    poll = re.compile(r'/output\?lease=')
    held = None
    requests = 0

    def hold_preflight(route):
        nonlocal held, requests
        requests += 1
        if requests == 1:
            held = route
        else:
            route.continue_()

    page.route(poll, hold_preflight)
    other = None
    sample = result['foreground_rotation'] = {}
    try:
        rotation.select_option('90')
        wait(lambda: page.evaluate('document.hidden') is False and held is not None,
             'secondary rotation starts its held capability request')
        sample['canvas_inert_during_capabilities'] = page.locator('#desktop').evaluate('node => node.inert')
        other = page.context.new_page()
        other.bring_to_front()
        page.wait_for_function('document.hidden', timeout=5000)
        page.bring_to_front()
        page.wait_for_function('!document.hidden', timeout=5000)
        sample['state_before_capabilities'] = page.locator('body').get_attribute('data-state')
        held.continue_()
        held = None
        before = canvas['configuration_id']
        rotated, _, _ = wait_mode(desk, *original_geometry, 90)
        assert rotated['presented_configuration_id'] == rotated['configuration_id'] == before + 1
        assert sample['canvas_inert_during_capabilities'] and sample['state_before_capabilities'] == 'resizing'
        assert leases[-1] == original_lease
        sample['rotation_configuration'] = rotated['configuration_id']
    finally:
        sample['capability_requests'] = requests
        sample['rotation'] = desk.state()['outputs'][1]['rotation']
        if held is not None:
            held.continue_()
        page.unroute(poll, hold_preflight)
        if other is not None:
            other.close()

    rotation.select_option('0')
    original, _, _ = wait_mode(desk, *original_geometry)
    resize = page.locator('#resize')
    # Let Core apply the first size but withhold its HTTP acknowledgement.
    # One more CSS pixel triggers ResizeObserver without changing the target.
    mutation = re.compile(r'/output$')
    posts = sample['resize_posts'] = []
    response = None

    def hold_resize(route):
        nonlocal held, response
        body = route.request.post_data_json
        posts.append({key: body[key] for key in ('width', 'height', 'scale', 'sequence')})
        if len(posts) == 1:
            response = route.fetch()
            held = route
        else:
            route.continue_()

    page.route(mutation, hold_resize)
    try:
        desk.browser_checked(resize, True)
        viewport(1280, 720, 1.25)
        box = page.locator('#desktop').bounding_box()
        assert box
        height = max(480, int(box['height']) // 4 * 4)
        assert height != canvas['height']
        wait(lambda: page.evaluate('document.body.dataset.state') == 'resizing' and held is not None,
             'first resize applied with the acknowledgement still in flight')
        assert response.ok and posts[0]['width'] == 1280 and posts[0]['height'] == height
        viewport(1281, 720, 1.25)
        assert page.locator('#desktop').bounding_box()['width'] == box['width']+1
        page.wait_for_timeout(450)  # exceed the viewer's 200 ms resize debounce
        assert len(posts) == 1 and page.locator('#desktop').evaluate('node => node.inert'), posts
        held.fulfill(response=response)
        held = None
        applied, _, _ = wait_mode(desk, original_geometry[0], height, *original_geometry[2:])
        assert applied['configuration_id'] == original['configuration_id']+1 and len(posts) == 1, posts
    finally:
        if held is not None:
            held.fulfill(response=response)
        page.unroute(mutation, hold_resize)
        if response is not None:
            response.dispose()
    record('a repeated viewport notification preserves the in-flight resize and input barrier')
    desk.browser_checked(resize, False)
    viewport(1520, 1020, 1.25)
    wait_mode(desk, *original_geometry)
    assert leases[-1] == original_lease
    record('background return preserves the original secondary rotation and later viewport updates')


def localized_link(url, language):
    parts = urlsplit(url)
    query = '&'.join(filter(None, (parts.query, 'lang=' + language)))
    return parts._replace(query=query).geturl()


def exercise_secondary_window(desk, report, right, viewport, leases, socket, record, focus, errors, language):
    page = desk.page
    preview = page.locator('#preview-output')
    button = page.locator('#secondary-window')
    assert page.locator('html').get_attribute('lang') == language
    english = language == 'en'
    assert button.text_content() == ('Open secondary in a new window' if english else '副屏独立窗口')
    commands = desk.run.parent/'locker-events'
    scale = right['scale']

    def activate(target):
        # Xvfb has no window manager to transfer keyboard focus on a CDP click.
        title = 'Luma test primary' if target == page else 'Luma test secondary'
        target.bring_to_front()
        target.evaluate('title => {document.title = title}', title)
        focus('.*' + title)
        target.wait_for_function('document.hasFocus()', timeout=5000)

    def display(control):
        activate(page)
        if not control.is_visible() and page.locator('#display-options').is_visible():
            page.locator('#display-options').click()
        return control

    def open_window():
        display(button)
        with page.context.expect_page(timeout=5000) as new:
            button.click()
        popup = new.value
        popup.on('pageerror', lambda error: errors.append(str(error)))
        popup.on('websocket', lambda _: errors.append('unexpected socket in the secondary window'))
        popup.locator('canvas').wait_for(state='visible', timeout=5000)
        title = 'Luma · Secondary display' if english else 'Luma · 副屏'
        assert popup.title() == title and popup.locator('canvas').get_attribute('aria-label') == title
        assert popup.locator('html').get_attribute('lang') == language
        assert button.text_content() == ('Return to one window' if english else '还原到一个窗口')
        assert popup.url == 'about:blank' and popup.evaluate('window.opener === null && !document.cookie')
        assert popup.evaluate("!document.referrer.includes('#') && !sessionStorage.length")
        assert preview.input_value() == 'primary'
        activate(popup)
        return popup

    def metrics():
        return desk.control.request('metrics')

    def released():
        state = metrics()
        return not any(state[key] for key in ('keyboard_pressed_count', 'pointer_buttons_pressed',
                                               'pointer_internal_pressed_count', 'pointer_grabbed'))

    def owner():
        return desk.control.request('remote_input_status')['remote_input']

    def settled(degrees=0):
        return wait_mode(desk, 1280, 800, 1.25, scale, degrees)

    viewport(390, 844, 1.25)
    settled()
    display(preview).select_option('secondary')
    page.evaluate('() => {window.savedOpen = window.open; window.open = () => null}')
    try:
        display(button).click()
        assert preview.input_value() == 'secondary'
        notice = page.locator('#secondary-window-status')
        assert notice.is_visible() and ('Allow pop-ups' if english else '允许弹出窗口') in notice.inner_text()
    finally:
        page.evaluate('() => {window.open = window.savedOpen; delete window.savedOpen}')
    popup = open_window()
    with popup.expect_event('close', timeout=5000):
        display(button).click()
    assert preview.input_value() == 'secondary'
    record('popup blocking preserves the previous view and the 390px toolbar can restore it after a retry')
    if page.locator('#display-tools:popover-open').count():
        page.locator('#display-options').click()
    viewport(1520, 1020, 1.25)
    settled()

    display(preview).select_option('all')
    popup = open_window()
    canvas = popup.locator('canvas')
    cdp = page.context.new_cdp_session(popup)
    for degrees, dpr in ((0, 1), (90, 2), (180, 1), (270, 2), (0, 2)):
        if degrees != right['rotation']:
            display(page.locator('#secondary-rotation')).select_option(str(degrees))
        _, left, right = settled(degrees)
        activate(popup)
        cdp.send('Emulation.setDeviceMetricsOverride', dict(width=390, height=590, deviceScaleFactor=dpr, mobile=False))
        w, h = right['physical_width'], right['physical_height']
        if degrees in (90, 270):
            w, h = h, w
        popup.wait_for_function("""([w, h, dpr, red]) => {
            const canvas = document.querySelector('canvas');
            return devicePixelRatio === dpr && canvas.width === w && canvas.height === h &&
              canvas.getContext('2d').getImageData(60, 60, 1, 1).data[0] === red;
        }""", arg=[w, h, dpr, dual.COLOR[0]])
        box = canvas.bounding_box()
        assert box and box['width'] <= 391 and box['height'] <= 591
        factor = box['width'] / w
        assert abs(box['height'] - h * factor) <= 1
        x, y = 121, 166
        # Chromium truncates fractional wheel coordinates before delivering
        # the event. Aim both devices at the same whole CSS pixel.
        point = round(box['x'] + x * scale * factor), round(box['y'] + y * scale * factor)
        wait(lambda: helpers.read(report).get('surface_size') == dual.rect(right)[2:],
             'Qt commits the fullscreen secondary size')
        before = helpers.read(report)['click_count']
        popup.mouse.click(*point)
        hit = wait(lambda: probe if (probe := helpers.read(report))['click_count'] > before else None,
                   'the fullscreen Qt client reports a new popup click')
        tolerance = math.ceil(1 / (factor * scale))
        assert hit['click_count'] == before + 1
        assert all(abs(a - b) <= tolerance for a, b in zip(hit['click'], (x, y))), hit['click']
        if degrees == 90:
            with socket.expect_event('framesent', lambda frame: isinstance(frame, bytes)
                    and len(frame) == 15 and frame[0] == 253 and frame[9:11] == b'\x05\x10',
                    timeout=3000) as wheel:
                popup.mouse.wheel(0, 120)
            expected = left['physical_width'] + h - y * scale, x * scale
            actual = [int.from_bytes(wheel.value[i:i+2], 'big') for i in (11, 13)]
            assert all(abs(a - b) <= math.ceil(1 / factor) for a, b in zip(actual, expected)), (
                actual, expected, point, box, scale)
        record('Qt receives one click from a narrow secondary window', rotation=degrees, dpr=dpr, click=hit['click'])

    # Background the main tab in its own window. Chromium suspends its
    # animation frames, but the visible secondary still needs fresh pixels.
    def background_primary():
        with page.context.expect_page(timeout=5000) as new:
            page.evaluate("() => {window.open('about:blank', '_blank')}")
        foreground = new.value
        foreground.bring_to_front()
        page.wait_for_function('document.hidden', polling=100, timeout=5000)
        activate(popup)
        assert page.evaluate('document.hidden') and not popup.evaluate('document.hidden')
        return foreground

    foreground = background_primary()
    warning = popup.locator('aside [role=timer]')
    warning.wait_for(state='visible', timeout=10000)
    assert warning.inner_text().strip() and popup.locator('aside [role=alert]').inner_text().strip()
    warning.click(timeout=2500)
    assert popup.evaluate("document.activeElement === document.querySelector('canvas')")
    popup.keyboard.press('F8')
    warning.wait_for(state='hidden', timeout=5000)
    record('the secondary shows the idle warning and its key resets the deadline with the main tab hidden')
    popup.wait_for_function("""() => {
        const pixel = document.querySelector('canvas').getContext('2d').getImageData(90, 90, 1, 1).data;
        return pixel[0] === 36 && pixel[1] === 179 && pixel[2] === 92;
    }""")
    record('secondary keyboard repaints the Qt client while the primary tab is hidden')
    foreground.close()
    settled()
    activate(popup)
    popup.locator('canvas').wait_for(state='visible', timeout=5000)
    keys = []

    def secondary_key(frame):
        if not isinstance(frame, bytes) or frame[:1] != b'\xfd':
            return
        event = frame[9:]
        if len(event) == 8 and event[0] == 4:
            keys.append((int.from_bytes(event[4:], 'big'), bool(event[1])))
        elif len(event) == 12 and event[:2] == b'\xff\0':
            keys.append((int.from_bytes(event[4:8], 'big'), bool(event[3])))

    socket.on('framesent', secondary_key)
    try:
        # Keep local viewer commands out of the desktop. No local clipboard
        # permission or data is needed, even for the primary shortcut.
        page.evaluate('''() => {
            window.testReads = 0;
            Object.defineProperty(navigator, 'clipboard', {configurable: true, value: {
                readText: async () => { window.testReads++; throw new Error(); }
            }});
        }''')
        for code in ('KeyP', 'KeyV', 'KeyC'):
            popup.keyboard.press('Control+Alt+Shift+' + code)
        popup.evaluate('document.hasFocus()')
        assert keys and not any(0 < sym < 128 for sym, _ in keys), keys
        assert page.evaluate('window.testReads') == 0
        wait(released, 'local combinations do not leave remote modifiers down')
        page.evaluate("Object.defineProperty(navigator, 'platform', {value:'MacIntel', configurable:true})")
        popup.keyboard.press('Meta+Alt+Shift+KeyV')
        popup.evaluate('document.hasFocus()')
        assert not any(0 < sym < 128 for sym, _ in keys), keys
        assert page.evaluate('window.testReads') == 0
        activate(page)
        page.locator('#desktop canvas').focus()
        page.keyboard.press('Meta+Alt+Shift+KeyV')
        assert page.evaluate('window.testReads') == 1
        page.evaluate('delete navigator.clipboard && delete navigator.platform')
        wait(released, 'the primary handles its local clipboard command')
        activate(popup)
        popup.locator('canvas').focus()
        keys.clear()
        record('viewer commands stay local and only the primary starts the clipboard shortcut')
        check = runpy.run_path(str(ROOT/'scripts/verify-browser-shortcut-send.py'))['check_command_keys']
        check(popup, keys, released, viewer=page)
        keys.clear()
        for kind in ('rawKeyDown', 'keyUp'):
            cdp.send('Input.dispatchKeyEvent', dict(type=kind, code='Period', key='。', windowsVirtualKeyCode=190))
        popup.evaluate('document.hasFocus()')
        assert keys == [(ord('.'), True), (ord('.'), False)], keys
        wait(released, 'period fallback releases the physical key')
    finally:
        socket.remove_listener('framesent', secondary_key)
    record('secondary Linux and simulated Mac key edges match the original canvas including missing releases')

    # Omit Shift-up and provide fresh physical state on the next trusted
    # event. The seat must see the release before clicking or scrolling.
    for kind in ('mousePressed', 'mouseWheel'):
        popup.keyboard.down('Shift')
        wait(lambda: metrics()['keyboard_modifiers']['shift'], 'Shift reaches the secondary')
        mouse = dict(x=point[0], y=point[1], modifiers=0)
        if kind == 'mousePressed':
            cdp.send('Input.dispatchMouseEvent', dict(mouse, type=kind, button='left', buttons=1, clickCount=1))
            wait(lambda: metrics()['pointer_buttons_pressed'] == 1, 'unmodified press reaches the secondary')
        else:
            cdp.send('Input.dispatchMouseEvent', dict(mouse, type=kind, deltaX=0, deltaY=80))
        wait(lambda: not metrics()['keyboard_modifiers']['shift'], 'the pointer clears stale Shift', timeout=3)
        if kind == 'mousePressed':
            cdp.send('Input.dispatchMouseEvent', dict(mouse, type='mouseReleased', button='left', buttons=0, clickCount=1))
        popup.keyboard.up('Shift')
        wait(released, 'the secondary releases all pointer buttons')
    record('secondary clicks and wheel events recover a missed modifier release')

    popup.mouse.move(*point)
    popup.keyboard.down('Shift')
    cdp.send('Input.dispatchMouseEvent', dict(type='mousePressed', x=point[0], y=point[1], button='left',
                                              buttons=1, modifiers=8, clickCount=1))
    wait(lambda: (s := metrics())['keyboard_modifiers']['shift'] and s['pointer_buttons_pressed'] == 1,
         'the popup holds a remote button and Shift')
    activate(page)
    wait(released, 'moving focus to the primary releases the popup drag and modifier')
    popup.keyboard.up('Shift')
    cdp.send('Input.dispatchMouseEvent', dict(type='mouseReleased', x=point[0], y=point[1], button='left',
                                              buttons=0, modifiers=0, clickCount=1))
    activate(page)
    if page.locator('#display-tools:popover-open').count():
        page.locator('#display-options').click()
    desk.mouse_click(*desk.window_point(desk.window('org.luma.Probe'), left, 100, 180))
    page.keyboard.type('primary')
    wait(lambda: helpers.read(desk.run/'qt-ime.json').get('text') == 'primary',
         'the primary Notes window receives lowercase input once')
    popup.close()
    page.wait_for_function("document.querySelector('#preview-output').value === 'all'")
    assert len(leases) == 1
    record('popup keyboard repaints the live Qt client, focus releases input and native close restores both outputs')

    popup = open_window()
    # Suppress the next permission reply while the RFB socket is still live.
    # Closing the popup must not depend on a successful response.
    def stall_check():
        page.evaluate('''() => {
            const fetch = window.fetch;
            window.fetch = (path, options) => {
                if (path !== '/output/secondary/window') return fetch(path, options);
                window.fetch = fetch;
                window.checkStalled = true;
                return new Promise((_, reject) => options.signal.addEventListener('abort', () => reject(options.signal.reason)));
            };
        }''')

    stall_check()
    with popup.expect_event('close', timeout=5000):
        popup.keyboard.down('Shift')
        wait(lambda: metrics()['keyboard_modifiers']['shift'], 'popup Shift reaches the seat')
    assert page.evaluate('window.checkStalled && document.body.dataset.state === "connected"')
    status = page.locator('#secondary-window-status').inner_text()
    assert ('The secondary window closed' if english else '副屏窗口已关闭') in status
    wait(released, 'permission timeout releases popup input')
    record('an unanswered output check closes the popup and releases its key without retiring the viewer')

    for previous in ('primary', 'all'):
        display(preview).select_option(previous)
        popup = open_window()
        activate(page)
        desk.canvas.focus()
        page.keyboard.down('Shift')
        wait(lambda: metrics()['keyboard_modifiers']['shift'], 'primary holds Shift')
        with popup.expect_event('close', timeout=5000):
            stall_check()
        assert page.evaluate('document.hasFocus()') and preview.input_value() == 'primary'
        assert metrics()['keyboard_modifiers']['shift'], 'a secondary timeout cancelled primary input'
        page.keyboard.up('Shift')
        wait(released, 'primary key releases normally after a secondary timeout')
        wait(lambda: preview.input_value() == previous, 'restore the former crop after the key release')
    record('a secondary timeout preserves held primary input and defers changing the crop until release')

    popup = open_window()
    page.evaluate('window.holdTestKey = true')
    popup.keyboard.press('x')
    page.evaluate('window.holdTestKey = false')
    activate(page)
    desk.canvas.focus()
    with popup.expect_event('close', timeout=6000):
        page.keyboard.press('Meta+l')
    wait(lambda: (commands/'locked').exists() and metrics()['session_lock'] == 'locked', 'the test locker owns the seat')
    (commands/'draw').touch()
    wait(lambda: (commands/'keyboard').exists(), 'locker keyboard focus')
    # The fixture accepts exactly one 'a' before Enter. If the delayed 'x'
    # reaches the locker first it will reject this unlock on the same socket.
    assert page.evaluate('window.deliverTestKey()') == 2
    desk.canvas.focus()
    page.keyboard.press('a')
    page.keyboard.press('Enter')
    wait(lambda: metrics()['session_lock'] == 'unlocked', 'primary window unlocks the fixture')
    assert len(leases) == 1 and popup.is_closed()
    assert not (commands/'rejected').exists()
    record('lock closes the popup and the locker ignores in-flight secondary input before primary unlock')

    popup = open_window()
    with popup.expect_event('close', timeout=6000):
        display(page.locator('#secondary-display')).click()
    wait(lambda: len(desk.state()['outputs']) == 1 and page.locator('#secondary-display').is_enabled(),
         'unplug leaves the primary interactive')
    assert button.is_hidden() and preview.input_value() == 'all'
    display(page.locator('#secondary-display')).click()
    settled()
    assert len(leases) == 1 and popup.is_closed()
    record('unplug closes the popup and replug keeps a single connection')

    # Use a separate native window for the handoff request. A hidden tab
    # cannot reliably interact with the pending request on a headful browser.
    popup = open_window()
    with page.context.expect_page(timeout=5000) as waiting:
        page.evaluate("() => {window.open('/', '_blank', 'popup,width=800,height=640')}")
    peer = waiting.value
    peer.wait_for_selector('body[data-state=busy]', timeout=8000)
    peer.bring_to_front()
    peer.evaluate("document.title = 'Luma test peer'")
    focus('.*Luma test peer')
    peer.locator('#request-control').click(timeout=8000)
    activate(page)
    with popup.expect_event('close', timeout=10000):
        page.locator('#allow-request').click()
    peer.wait_for_selector('body[data-state=available]')
    assert button.is_disabled() and owner()['phase'] == 'fenced'
    page.locator('#reclaim-control').click()
    page.wait_for_selector('body[data-state=available]')
    peer.close()
    page.locator('#reconnect').click()
    settled()
    assert len(leases) == 2 and leases[0] != leases[1]
    record('consenting to handoff fences the former viewer and closes the popup before reclaim')

    popup = open_window()
    with popup.expect_event('close', timeout=5000):
        activate(page)
        page.locator('#disconnect').click()
    page.wait_for_selector('body[data-state=disconnected]')
    wait(lambda: owner()['phase'] == 'fenced', 'disconnect retires the lease')
    page.locator('#reconnect').click()
    settled()
    assert len(set(leases)) == len(leases) == 3 and popup.is_closed()
    record('disconnect closes the popup and reconnect starts a fresh lease')

    popup = open_window()
    activate(page)
    if page.locator('#more-tools #logout').count():
        page.locator('#more-options').click()
    page.locator('#logout').click()
    with popup.expect_event('close', timeout=5000):
        page.locator('#logout-confirm').click()
    page.wait_for_selector('body[data-state=signed-out]')
    wait(lambda: owner()['phase'] == 'fenced' and released(), 'logout retires the lease')
    assert page.evaluate("async () => (await fetch('/session')).status") == 401
    record('logout closes the popup and revokes the browser login')

    page.goto('about:blank')
    page.goto(localized_link((desk.run/'remote-url').read_text().strip(), language))
    settled()
    assert len(set(leases)) == len(leases) == 4 and popup.is_closed()
    popup = open_window()
    # Keep the primary hidden past Chromium's first minute of background
    # throttling. A premature transport timeout also closes the popup.
    foreground = background_primary()
    popup.keyboard.down('Shift')
    wait(lambda: metrics()['keyboard_modifiers']['shift'], 'the secondary holds Shift through idle')
    popup.wait_for_event('close', timeout=85000)
    foreground.close()
    activate(page)
    page.wait_for_selector('body[data-health-reason=idle_timeout]', timeout=6000)
    wait(lambda: owner()['phase'] == 'fenced' and released(), 'idle expiry releases all input')
    assert json.loads((desk.run/'remote-transport.json').read_text())['reason'] == 'idle_timeout'
    assert len(leases) == 4
    record('idle expiry closes the secondary without a premature transport timeout or automatic reconnect')
    page.locator('#reconnect').click()
    settled()
    assert len(set(leases)) == len(leases) == 5
    popup = open_window()
    with popup.expect_event('close', timeout=5000):
        page.close()
    wait(lambda: owner()['phase'] == 'fenced' and released(), 'closing the primary retires all input')
    record('primary window exit closes the popup and releases ownership')


def exercise(desk, report, secondary_scale, record, *, hotplug, result, viewport=None, proxy=None, focus=None):
    page = desk.page
    leases = []
    sockets = []
    errors = []
    input_frames = []

    def socket_opened(socket):
        lease = parse_qs(urlsplit(socket.url).query).get('lease')
        if lease:
            leases.append(lease[0])
            sockets.append(socket)
            if hotplug:
                socket.on('framesent', lambda frame: input_frames.append(frame[0])
                          if isinstance(frame, bytes) and frame and frame[0] in (4, 5, 255) else None)

    if viewport is None:
        metrics = page.context.new_cdp_session(page)

        def viewport(width, height, scale):
            metrics.send('Emulation.setDeviceMetricsOverride', dict(width=width, height=height,
                         deviceScaleFactor=scale, mobile=False))

    page.on('websocket', socket_opened)
    page.on('pageerror', lambda error: errors.append(str(error)))
    viewport(1520, 1020, 1.25)
    url = (desk.run/'remote-url').read_text().strip()
    assert link_mode(url) == result['mode']
    if result['secondary_window']:
        result['viewer_language'] = 'en' if result['mode'] == 'hd' else 'zh-CN'
        url = localized_link(url, result['viewer_language'])
        # Install before ConnectionHealth binds send. Only delay the synthetic
        # secondary X key pair, leaving all other messages in normal order.
        page.add_init_script('''(() => {
            const send = WebSocket.prototype.send;
            const held = [];
            WebSocket.prototype.send = function (message) {
                if (window.holdTestKey && ArrayBuffer.isView(message)) {
                    const data = new Uint8Array(message.buffer, message.byteOffset, message.byteLength);
                    const key = (data.length === 17 && data[9] === 4) || (data.length === 21 && data[9] === 255);
                    if (data[0] === 253 && key && new DataView(data.buffer, data.byteOffset).getUint32(13) === 120) {
                        held.push([this, data.slice()]);
                        return;
                    }
                }
                send.call(this, message);
            };
            window.deliverTestKey = () => {
                const frames = held.splice(0);
                for (const [socket, data] of frames) send.call(socket, data);
                return frames.length;
            };
        })()''')
    measurement = ViewerMeasurement(page)
    with page.expect_response(lambda response: urlsplit(response.url).path == '/viewer.js') as viewer, \
            page.expect_response(lambda response: urlsplit(response.url).path == '/connection-health.js') as health:
        page.goto(proxy.url(url) if proxy else url)
    served = {}
    for source, response in [('remote/viewer.js', viewer.value), ('remote/connection-health.js', health.value)]:
        assert response.ok, (source, response.status)
        served[source] = hashlib.sha256(response.body()).hexdigest()
    result['served_source_sha256'] = served
    assert all(digest == result['source_sha256'][name] for name, digest in served.items()), served
    canvas, left, right = wait_mode(desk, 1280, 800, 1.25, secondary_scale or 1.25)
    measurement.close()
    result['viewer'] = measurement.read(result['mode'])
    assert len(leases) == 1
    assert desk.control.request('configure_output', width=1280, height=800, scale=1)['status'] == 'rejected'
    topology = page.evaluate('async lease => (await fetch("/output?lease=" + lease)).json()', leases[0])
    assert topology['output'] == left and topology['outputs'] == [left, right] and topology['secondary_connected'] is True
    assert topology['canvas']['configuration_id'] == canvas['configuration_id']
    record('authenticated viewer negotiates the complete canvas and two individual output modes',
           canvas=canvas, outputs=[dual.rect(left), dual.rect(right)])

    if result['foreground_rotation_requested']:
        exercise_foreground_rotation(desk, canvas, right, viewport, leases, record, result)

    colors = [list(mixed.LEFT), list(mixed.RIGHT)]
    wait(lambda: desk.pixels((60, 60), (1520, 60)) == colors, 'both wallpaper colors appear in decoded browser pixels')
    record('decoded browser framebuffer shows both wallpapers', pixels=colors)

    original = desk.open_app('Output Probe', dual.APP)
    initial_qt = qt_output_geometry(report, left, right, window_dpr=1.25)
    assert initial_qt['window']['name'] == left['name']
    desk.mouse_move(*desk.window_point(original, left, 30, 15))
    page.mouse.down()
    desk.mouse_move(*desk.point(1080, 290), steps=12)
    page.mouse.up()
    wait(lambda: (value := helpers.read(report)).get('window', {}).get('name') == right['name']
         and value.get('dpr') == right['scale'], 'browser drag crosses the physical seam and updates Qt DPR')
    shifted = desk.window_after_drag(dual.APP)
    assert shifted['id'] == original['id'] and shifted['x'] >= right['x']
    record('browser drag moves the original window across the seam and updates Qt DPR',
           dpr=right['scale'], rect=dual.rect(shifted), initial_qt_screens=initial_qt['screens'])

    click_probe = partial(desk.click_probe, report)
    position = click_probe(right, 75, 115)
    record('browser pointer hits the correct right logical coordinate', click=position)

    page.keyboard.press('F11')
    wait(lambda: (w := desk.window(dual.APP)) and w['fullscreen'] and not w['layout_pending']
         and dual.rect(w) == dual.rect(right), 'original probe is fullscreen on the right only')
    if result['secondary_window']:
        exercise_secondary_window(desk, report, right, viewport, leases, sockets[0], record, focus, errors,
                                  result['viewer_language'])
        assert not errors, errors
        return
    desk.browser_checked(page.locator('#fit'), True)
    desk.browser_checked(page.locator('#resize'), True)
    # Firefox rounds innerWidth, while the viewer floors the fractional
    # desktop width to a multiple of four. Aim inside [1532, 1536) so the
    # canvas is always 1915 pixels wide at 125%, even at fractional zoom.
    viewport(1534, 940, 1.25)
    measure = page.locator('#desktop').bounding_box()
    assert measure
    expanded_width, expanded_height = (int(measure[key]) // 4 * 4 for key in ('width', 'height'))
    result['expanded_viewport'] = dict(css_width=measure['width'], aligned_width=expanded_width)
    assert expanded_width == 1532, measure
    expanded, expanded_left, expanded_right = wait_mode(
        desk, expanded_width, expanded_height, 1.25, secondary_scale or 1.25)
    assert expanded_right['x'] > right['x']
    assert expanded_left['physical_width'] + 1 == expanded_right['physical_width']
    expanded_qt = qt_output_geometry(report, expanded_left, expanded_right)
    wait(lambda: (w := desk.window(dual.APP)) and w['fullscreen'] and not w['layout_pending']
         and dual.rect(w) == dual.rect(expanded_right), 'right fullscreen moves with the logical seam')
    position = click_probe(expanded_right, 112, 130)
    record('wider viewer viewport moves the logical seam and keeps both halves of an odd pixel width',
           canvas=expanded, outputs=[dual.rect(expanded_left), dual.rect(expanded_right)], click=position,
           qt_screens=expanded_qt['screens'])

    viewport(1132, 825, 1.5)
    measure = page.locator('#desktop').bounding_box()
    assert measure and measure['width'] < 1280
    new_height = max(480, int(measure['height']) // 4 * 4)
    after_canvas, after_left, after_right = wait_mode(desk, 1280, new_height, 1.5, secondary_scale or 1.5)
    resized_qt = qt_output_geometry(report, after_left, after_right)
    extent = after_canvas['physical_width'], after_canvas['physical_height']
    fullscreen = wait(lambda: w if (w := desk.window(dual.APP)) and w['fullscreen'] and not w['layout_pending']
                      and dual.rect(w) == dual.rect(after_right) else None,
                      'right fullscreen survives the viewer viewport and DPR change')
    assert fullscreen['id'] == original['id'] and after_canvas['configuration_id'] > expanded['configuration_id']
    samples = [list(mixed.LEFT), list(dual.COLOR)]
    wait(lambda: desk.pixels((65, 65), (extent[0] - 60, extent[1] - 60)) == samples,
         'decoded pixels keep fullscreen on the right after a dynamic viewer resize')
    click_probe(after_right, 129, 145)
    record('viewer minimum width and DPR change keep a usable right fullscreen surface',
           canvas=after_canvas, outputs=[dual.rect(after_left), dual.rect(after_right)], pixels=samples,
           qt_screens=resized_qt['screens'])

    # Firefox's native X11 window has a 500-device-pixel minimum width.
    compact_width = 333 if desk.native_browser_zoom else 320
    viewport(compact_width, 240, 1.5)
    compact, compact_left, compact_right = wait_mode(desk, 1280, 480, 1.5, secondary_scale or 1.5)
    compact_frame = desk.canvas.bounding_box()
    compact_area = page.locator('#desktop').bounding_box()
    assert compact_frame and compact_area
    factor = min(compact_area['width'] / compact['physical_width'],
                 compact_area['height'] / compact['physical_height'])
    assert all(abs(compact_frame[axis] - factor * compact[f'physical_{axis}']) <= 1
               for axis in ('width', 'height')), (compact_frame, compact_area)
    assert all(compact_area[pos] <= compact_frame[pos] and
               compact_frame[pos] + compact_frame[extent] <= compact_area[pos] + compact_area[extent]
               for pos, extent in (('x', 'width'), ('y', 'height'))), (compact_frame, compact_area)
    # As in the short-screen resize checks, sample wallpaper below the Dock.
    # A centered Notes window can cast a shadow on the upper-left margin.
    compact_points = ((16, compact_left['physical_height'] - 8), (compact['physical_width'] - 60, 65))
    sample = result['compact_sample'] = dict(configuration_id=compact['configuration_id'],
                                             pixel_points=compact_points, expected=samples)

    def compact_pixels():
        colors = desk.pixels(*compact_points)
        sample['pixels'] = colors
        return colors if colors == samples else None

    pixels = wait(compact_pixels, 'both outputs remain drawn in the compact viewer')
    rotation = page.locator('#secondary-rotation')
    preview = page.locator('#preview-output')
    fit = page.locator('#fit')

    def reach(control):
        # Use the public keyboard path in both the inline and popover toolbar.
        desk.canvas.focus()
        page.keyboard.press('Control+Alt+Shift+p')
        assert fit.evaluate('node => document.activeElement === node')
        for _ in range(12):
            if control.evaluate('node => document.activeElement === node'):
                break
            page.keyboard.press('Tab')
        assert control.evaluate("""node => {
          const tools = node.closest('[popover], .actions').getBoundingClientRect();
          const box = node.getBoundingClientRect();
          const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
          return document.activeElement === node && box.left >= tools.left &&
            box.right <= tools.right && hit === node;
        }"""), 'the keyboard-focused display control is visible and reachable'

    def focus_rotation():
        reach(page.locator('#secondary-display'))
        page.keyboard.press('Tab')
        assert rotation.evaluate("""node => {
          const box = node.getBoundingClientRect();
          return document.activeElement === node &&
            document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2) === node;
        }"""), 'Tab reaches the visible rotation control after the secondary display button'

    def back_to_canvas():
        page.keyboard.press('Escape')
        assert desk.canvas.evaluate('node => node === document.activeElement')
        assert not page.locator('#display-tools:popover-open').count()

    focus_rotation()
    page.keyboard.press('ArrowDown')
    rotated, rotated_left, rotated_right = wait_mode(desk, 1280, 480, 1.5, secondary_scale or 1.5, 90)
    assert rotation.evaluate('control => document.activeElement === control')
    assert rotated['configuration_id'] > compact['configuration_id']
    assert desk.canvas.bounding_box() == compact_frame
    qt_output_geometry(report, rotated_left, rotated_right)
    wait(lambda: (w := desk.window(dual.APP)) and w['id'] == original['id'] and w['fullscreen']
         and not w['layout_pending'] and dual.rect(w) == dual.rect(rotated_right),
         'right fullscreen survives rotation in the compact viewer')
    # At this compact fit, whole CSS-pixel pointer coordinates can span
    # several guest logical pixels. Bound Firefox by one displayed pixel.
    compact_tolerance = math.ceil(1 / (factor * rotated_right['scale'])) if desk.native_browser_zoom else 2
    back_to_canvas()
    click = click_probe(rotated_right, 96, 128, tolerance=compact_tolerance)
    assert preview.is_enabled() and preview.input_value() == 'all'
    local_requests = []

    def local_request(request):
        if request.method == 'POST' and urlsplit(request.url).path.startswith('/output'):
            local_requests.append(request.url)

    page.on('request', local_request)
    views = {}
    reach(preview)
    preview.press('End')
    back_to_canvas()
    assert preview.input_value() == 'secondary'
    for view_name, output in (('secondary', rotated_right), ('primary', rotated_left)):
        if view_name == 'primary':
            reach(preview)
            preview.press('ArrowUp')
            back_to_canvas()
            assert preview.input_value() == 'primary'
        visible = page.locator('.preview-frame').bounding_box()
        width, height = output['physical_width'], output['physical_height']
        if output['rotation'] in (90, 270):
            width, height = height, width
        factor = min(1 / output['scale'], compact_area['width'] / width, compact_area['height'] / height)
        assert abs(visible['width'] - factor * width) <= 1 and abs(visible['height'] - factor * height) <= 1, (
            view_name, output['rotation'], visible)
        assert visible['height'] > compact_frame['height']
        assert page.locator('.preview-frame').evaluate("""crop => {
          const bounds = crop.getBoundingClientRect();
          const y = bounds.y + bounds.height / 2;
          const canvas = crop.querySelector('canvas');
          return document.elementFromPoint(bounds.x + bounds.width / 2, y) === canvas &&
            document.elementFromPoint(bounds.x - 2, y) !== canvas &&
            document.elementFromPoint(bounds.right + 2, y) !== canvas;
        }""")
        views[view_name] = visible
        if view_name == 'secondary':
            logical_x, logical_y = 156, 160
            pixels_per_unit = factor * output['scale']
            x = visible['x'] + logical_x * pixels_per_unit
            y = visible['y'] + logical_y * pixels_per_unit
            # A browser pointer event may be rounded to a whole CSS pixel.
            tolerance = math.ceil(1 / pixels_per_unit)
            views['click'] = click_probe(rotated_right, logical_x, logical_y, at=(x, y), tolerance=tolerance)
            desk.mouse_move(x, y)
            with sockets[-1].expect_event('framesent', lambda frame: isinstance(frame, bytes)
                    and len(frame) == 6 and frame[:2] == b'\x05\x10', timeout=3000) as wheel:
                page.mouse.wheel(0, 120)
            wheel_point = [int.from_bytes(wheel.value[start:start + 2], 'big') for start in (2, 4)]
            expected_wheel = [rotated_left['physical_width'] + output['physical_width'] - logical_y * output['scale'],
                              logical_x * output['scale']]
            assert all(abs(actual - expected) <= math.ceil(1 / factor)
                       for actual, expected in zip(wheel_point, expected_wheel)), (wheel_point, expected_wheel)
            views['wheel'] = wheel_point
            if desk.native_browser_zoom:
                viewport.mouse_move(x, y)
                viewport.xdotool('mousedown', 1)
            else:
                page.mouse.down()
            try:
                seam = rotated_left['physical_width']
                with sockets[-1].expect_event('framesent', lambda frame:
                        isinstance(frame, bytes) and len(frame) == 6 and frame[:2] == b'\x05\x01'
                        and int.from_bytes(frame[2:4], 'big') == seam, timeout=3000):
                    move = viewport.mouse_move if desk.native_browser_zoom else desk.mouse_move
                    move(x, visible['y'] + visible['height'] + 10)
            finally:
                if desk.native_browser_zoom:
                    viewport.xdotool('mouseup', 1)
                else:
                    page.mouse.up()
            views['drag_min_x'] = seam
        else:
            desk.mouse_click(*desk.window_point(desk.window('org.luma.Probe'), rotated_left, 100, 180))
            page.keyboard.type('primary preview')
            wait(lambda: helpers.read(desk.run/'qt-ime.json').get('text') == 'primary preview',
                 'the primary preview sends keyboard input to the original Notes')
            page.keyboard.press('Control+a')
            page.keyboard.press('Backspace')
            wait(lambda: helpers.read(desk.run/'qt-ime.json').get('text') == '',
                 'clear primary preview fixture input')
    reach(fit)
    desk.browser_checked(fit, False)
    back_to_canvas()
    scroll = page.locator('.preview-scroll')
    scroll_positions = {'primary': [16, 24], 'secondary': [28, 36], 'all': [40, 48]}
    for view_name, pan in scroll_positions.items():
        reach(preview)
        preview.select_option(view_name)
        back_to_canvas()
        assert scroll.evaluate("""view => {
          const frame = view.querySelector('.preview-frame').getBoundingClientRect();
          return view.scrollWidth <= Math.ceil(Math.max(frame.width, view.clientWidth)) &&
            view.scrollHeight <= Math.ceil(Math.max(frame.height, view.clientHeight));
        }"""), 'native preview scroll is limited to the visible output'
        scroll.evaluate('(view, point) => view.scrollTo(...point)', pan)
    for view_name, pan in scroll_positions.items():
        reach(preview)
        preview.select_option(view_name)
        back_to_canvas()
        assert scroll.evaluate('view => [view.scrollLeft, view.scrollTop]') == pan, (view_name, pan)
    views['native_scroll'] = scroll_positions
    reach(fit)
    desk.browser_checked(fit, True)
    back_to_canvas()
    reach(preview)
    preview.select_option('all')
    back_to_canvas()
    assert desk.canvas.bounding_box() == compact_frame
    assert desk.state()['output_canvas']['configuration_id'] == rotated['configuration_id']
    assert len(leases) == 1 and not local_requests, local_requests
    page.remove_listener('request', local_request)
    record('viewing either monitor enlarges and clips the local picture with rotated input and the same remote layout',
           viewport=[compact_width, 240], all_displays=compact_frame, views=views, configuration=rotated['configuration_id'])

    focus_rotation()
    page.keyboard.press('Home')
    compact, compact_left, compact_right = wait_mode(desk, 1280, 480, 1.5, secondary_scale or 1.5)
    assert compact['configuration_id'] > rotated['configuration_id']
    assert rotation.evaluate('control => document.activeElement === control')
    back_to_canvas()
    record('compact dual preview keeps both outputs, keyboard rotation and original fullscreen pointer input',
           viewport=[compact_width, 240], frame=compact_frame, canvas=compact, rotated_canvas=rotated,
           outputs=[dual.rect(compact_left), dual.rect(compact_right)], pixels=pixels,
           rotated_outputs=[dual.rect(rotated_left), dual.rect(rotated_right)], click=click,
           click_target=[96, 128], click_tolerance=compact_tolerance)

    viewport(1132, 825, 1.5)
    after_canvas, after_left, after_right = wait_mode(desk, 1280, new_height, 1.5, secondary_scale or 1.5)
    assert after_canvas['configuration_id'] > compact['configuration_id']

    note = desk.window('org.luma.Probe')
    assert note and note['x'] < after_right['x']
    desk.mouse_click(*desk.window_point(note, after_left, 100, 180))
    page.keyboard.type('left after right fullscreen', delay=20)
    wait(lambda: helpers.read(desk.run/'qt-ime.json').get('text') == 'left after right fullscreen',
         'left Notes accepts actual browser typing while right remains fullscreen')
    assert desk.window(dual.APP)['fullscreen']
    record('left browser input remains usable alongside right fullscreen')

    note = desk.window('org.luma.Probe')
    px, py = desk.window_point(note, after_left, 150, 15)
    desk.mouse_move(px, py)
    page.mouse.down()
    try:
        desk.mouse_move(px + 22, py + 18, steps=8)

        def held_window():
            pointer = desk.control.request('metrics')
            if pointer['pointer_move_window'] == note['id'] and pointer['pointer_buttons_pressed'] == 1:
                return desk.window('org.luma.Probe')

        wait(held_window, 'actual browser title drag owns the pointer')
        def change_while_held(height):
            with page.expect_response(lambda res: res.request.method == 'GET'
                                      and urlsplit(res.url).path == '/output'):
                viewport(1132, height, 1.5)
            # Exercise a sustained press past the viewer's 200 ms resize debounce.
            page.wait_for_timeout(300)
            current = desk.state()['output_canvas']
            browser_state = page.locator('body').get_attribute('data-state')
            held = held_window()
            assert held and current['configuration_id'] == after_canvas['configuration_id'] and browser_state == 'connected', (
                'viewport resize interrupted the real held drag',
                after_canvas['configuration_id'], current['configuration_id'], browser_state, bool(held))
            return held

        change_while_held(905)
        held = change_while_held(950)
        px, py = desk.window_point(held, after_left, 150, 15)
        desk.mouse_move(px, py + 16)
        continued = wait(lambda: w if (w := held_window()) and w['y'] > held['y'] else None,
                         'the same browser drag continues on the old logical output')
    finally:
        page.mouse.up()

    viewport_height = int(page.locator('#desktop').bounding_box()['height']) // 4 * 4
    after_drop, _, _ = wait_mode(desk, 1280, viewport_height, 1.5, secondary_scale or 1.5)
    dropped = desk.window_after_drag('org.luma.Probe')
    assert after_drop['configuration_id'] == after_canvas['configuration_id'] + 1
    assert (dropped['id'], dropped['pid'], dropped['y']) == (note['id'], note['pid'], continued['y']), (
        dual.rect(held), dual.rect(continued), dual.rect(dropped))
    record('viewer viewport resize preserves the real title drag and applies the new canvas after release',
           previous_configuration=after_canvas['configuration_id'], configuration=after_drop['configuration_id'],
           previous_height=after_canvas['height'], height=after_drop['height'],
           held=dual.rect(held), dropped=dual.rect(dropped))

    viewport(1920, 1060, 2)
    wide_area = page.locator('#desktop').bounding_box()
    wide_height = int(wide_area['height']) // 4 * 4
    wide, wide_left, wide_right = wait_mode(desk, 1920, wide_height, 1.5, secondary_scale or 1.5,
                                           browser_dpr=2)
    frame = desk.canvas.bounding_box()
    assert [frame['width'], frame['height']] == [1920, wide_height]
    wait(lambda: (w := desk.window(dual.APP)) and w['id'] == original['id'] and w['fullscreen']
         and not w['layout_pending'] and dual.rect(w) == dual.rect(wide_right), 'right fullscreen on the wide canvas')
    wait(lambda: desk.pixels((65, 65), (wide['physical_width'] - 60, 65)) == samples,
         'both decoded outputs fill the wide high-DPR viewport')
    position = click_probe(wide_right, 87, 94)
    record('the high-DPR canvas uses the full width and preserves secondary scale and pointer mapping',
           canvas=wide, outputs=[dual.rect(wide_left), dual.rect(wide_right)], click=position)

    desk.browser_click(page.locator('#fixed-size-open'))
    panel = page.locator('#fixed-size-panel')
    desk.browser_click(panel.get_by_role('button', name='使用当前尺寸'))
    assert [int(panel.get_by_label(label).input_value()) for label in ('宽度', '高度')] == [1920, wide_height]
    desk.browser_click(panel.get_by_role('button', name='应用'))
    assert not page.locator('#resize').is_checked()
    viewport(1532, 940, 2)
    page.wait_for_timeout(450)
    fixed, _, _ = wait_mode(desk, 1920, wide_height, 1.5, secondary_scale or 1.5, browser_dpr=2)
    assert fixed['configuration_id'] == wide['configuration_id']
    assert desk.window(dual.APP)['id'] == original['id']
    record('using the current size fixes the whole dual canvas and preserves both outputs', canvas=fixed)
    viewport(1920, 1060, 2)
    desk.browser_checked(page.locator('#resize'), True)

    if result['requested_churn_cycles']:
        original_note = exercise_churn(desk, report, viewport, leases, secondary_scale, click_probe, result)
        record('repeated dual-output dimensions, DPR, rotation, layouts and browser input remain consistent',
               cycles=len(result['churn_cycles']))
    viewport(1132, 825, 1.5)
    _, after_left, after_right = wait_mode(desk, 1280, new_height, 1.5, secondary_scale or 1.5)

    desk.browser_click(page.locator('#disconnect'))
    page.wait_for_selector('body[data-state=disconnected]', state='attached')
    wait(lambda: desk.control.request('remote_input_status')['remote_input']['phase'] == 'fenced',
         'old authenticated browser input lease is fenced')
    desk.browser_click(page.locator('#reconnect'))
    wait_mode(desk, 1280, new_height, 1.5, secondary_scale or 1.5)
    assert len(leases) == 2 and leases[0] != leases[1]
    stale = page.evaluate('async lease => (await fetch("/output?lease=" + lease)).status', leases[0])
    assert stale == 409
    position = click_probe(after_right, 170, 180)
    if result['check_churn_dock']:
        serial = desk.state()['output_canvas']['configuration_id']
        result['reconnected_dock_click'] = {}
        click_notes_pin(desk, original_note, serial, result['reconnected_dock_click'])
        click_probe(after_right, 170, 180)
    await_restore = desk.window(dual.APP)['id']
    assert await_restore == original['id']
    page.keyboard.press('F11')
    restored = wait(lambda: w if (w := desk.window(dual.APP)) and not w['fullscreen']
                    and not w['layout_pending'] else None, 'same window restores after reconnect')
    assert restored['id'] == original['id'] and restored['x'] >= after_right['x']
    record('a fresh authenticated lease preserves both outputs and the original window',
           click=position, rect=dual.rect(restored))
    if result['fullscreen_desktop_close']:
        exercise_fullscreen_desktop_close(desk, report, click_probe, record)
        if hotplug:
            click_probe(after_right, 154, 168)
            page.keyboard.press('F11')
            wait(lambda: (w := desk.window(dual.APP)) and not w['fullscreen'] and not w['layout_pending'],
                 'restore the original window before the hotplug checks')
    if hotplug:
        exercise_hotplug(desk, report, viewport, leases, input_frames, secondary_scale, click_probe, record, result)
    if proxy:
        exercise_seam_drag_loss(desk, viewport, secondary_scale, record, proxy)
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--secondary-scale', type=float, choices=(1.0, 1.25, 1.5, 2.0))
    exercises = parser.add_mutually_exclusive_group()
    exercises.add_argument('--hotplug', action='store_true', help='also toggle the secondary from the browser')
    exercises.add_argument('--secondary-window', action='store_true',
                           help='run the Chromium two-window interaction and owner lifecycle checks')
    exercises.add_argument('--seam-drag-loss', action='store_true',
                           help='lose the browser connection while a title drag crosses the output seam')
    parser.add_argument('--fullscreen-desktop-close', action='store_true',
                        help='close a workspace with the original fullscreen client on the secondary')
    parser.add_argument('--hotplug-cycles', type=int, default=1,
                        help='repeat the queued fullscreen resize and reconnect under --hotplug')
    parser.add_argument('--keep-hotplug-lease', action='store_true',
                        help='keep the same browser connection across all repeated hotplug cycles')
    parser.add_argument('--interrupt-replug', action='store_true',
                        help='disconnect with a secondary replug and a viewport resize still pending')
    parser.add_argument('--delay-replug-encodings', action='store_true',
                        help='hold the fresh RFB SetEncodings briefly before releasing it in order')
    parser.add_argument('--reconnect-before-replug-presents', action='store_true',
                        help='reconnect at the same framebuffer size while the accepted replug is still pending')
    parser.add_argument('--check-churn-text', action='store_true',
                        help='compare fine Qt text with decoded pixels at native 1x and 2x in unrotated cycles')
    parser.add_argument('--check-churn-dock', action='store_true',
                        help='activate the original Notes via its visible Dock icon every cycle and after reconnect')
    parser.add_argument('--churn-cycles', type=int, default=0,
                        help='add repeated dual-output viewport, rotation and input checks')
    parser.add_argument('--foreground-rotation', action='store_true',
                        help='switch tabs during the secondary rotation capability request')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--headless', action='store_true', help='drive the virtual outputs without a host display')
    parser.add_argument('--direct-desktop', action='store_true', help='use HD direct mode for the virtual outputs')
    parser.add_argument('--trace-probe-wayland', action='store_true',
                        help="record the Qt output probe's Wayland events in its verification directory")
    browsers = parser.add_mutually_exclusive_group()
    browsers.add_argument('--firefox-executable', type=Path, help='use the selected Firefox with native X11 resize and zoom')
    browsers.add_argument('--chromium-executable', type=Path, help='use the selected Chromium for the CDP viewer')
    args = parser.parse_args()
    if args.secondary_window and (args.firefox_executable or args.churn_cycles or args.fullscreen_desktop_close
                                  or args.foreground_rotation):
        parser.error('--secondary-window is a standalone Chromium scenario')
    if args.hotplug_cycles < 1 or (args.hotplug_cycles > 1 and not args.hotplug):
        parser.error('--hotplug-cycles requires a positive count and --hotplug to repeat')
    if args.keep_hotplug_lease and not args.hotplug:
        parser.error('--keep-hotplug-lease requires --hotplug')
    if args.interrupt_replug and not args.hotplug:
        parser.error('--interrupt-replug requires --hotplug')
    if args.delay_replug_encodings and not args.interrupt_replug:
        parser.error('--delay-replug-encodings requires --interrupt-replug')
    if args.reconnect_before_replug_presents and (not args.interrupt_replug or args.delay_replug_encodings):
        parser.error('--reconnect-before-replug-presents requires --interrupt-replug without --delay-replug-encodings')
    if args.check_churn_text and (args.secondary_scale is not None or args.churn_cycles < 19):
        parser.error('--check-churn-text needs 1x and 2x on the unrotated secondary (at least 19 cycles, no fixed scale)')
    if args.check_churn_dock and not args.churn_cycles:
        parser.error('--check-churn-dock requires --churn-cycles')
    if args.churn_cycles < 0:
        parser.error('--churn-cycles must be non-negative')
    if args.foreground_rotation and args.firefox_executable is not None:
        parser.error('--foreground-rotation requires the Chromium fixture with actual tab visibility')
    base = ROOT/'.local/verification'/f'remote-dual-output-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile, run = base/'home', base/'profile', base/'session'
    home.mkdir(parents=True, mode=0o700)
    lease = SessionProfile(profile)
    config = Path(lease.environment()['XDG_CONFIG_HOME'])
    mixed.wallpaper.write_image(config/'wallpaper.png', mixed.LEFT)
    digest = hashlib.sha256(mixed.SECONDARY.encode()).hexdigest()
    mixed.wallpaper.write_image(config/f'wallpaper-output-{digest}.png', mixed.RIGHT)
    lease.close()

    result = dict(passed=False, checks=[], secondary_window=args.secondary_window, mode='hd' if args.direct_desktop else 'rfb',
                  fixed_secondary_scale=args.secondary_scale,
                  foreground_rotation_requested=args.foreground_rotation,
                  fullscreen_desktop_close=args.fullscreen_desktop_close,
                  keep_hotplug_lease=args.keep_hotplug_lease,
                  interrupt_replug=args.interrupt_replug,
                  delay_replug_encodings=args.delay_replug_encodings,
                  reconnect_before_replug_presents=args.reconnect_before_replug_presents,
                  seam_drag_loss=args.seam_drag_loss,
                  check_churn_text=args.check_churn_text,
                  requested_churn_cycles=args.churn_cycles, check_churn_dock=args.check_churn_dock,
                  requested_hotplug_cycles=args.hotplug_cycles if args.hotplug else 0,
                  profile=args.profile)

    def record(name, **evidence):
        result['checks'].append(dict(name=name, passed=True, **evidence))
        print(name, flush=True)

    try:
        product, launcher, bundle = ROOT, None, None
        if args.installed_bundle:
            store, name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle = releases.validate(name)
            launcher = ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                        'launch', '--bundle', name, '--']
            checks = runpy.run_path(str(ROOT/'scripts/verify-remote-release-bundle.py'))
            result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
            result['profile'] = bundle['profile']
        sources = dual.workspace.sources(product)
        sources.update({name: hashlib.sha256((product/name).read_bytes()).hexdigest() for name in (
            'scripts/wallpaper.py', 'shell/WallpaperWindow.qml', 'remote/input_owner.py', 'remote/gateway.py',
            'remote/index.html', 'remote/viewer.js', 'remote/style.css', 'remote/toolbar.js',
            'remote/connection-health.js', 'dependencies/smithay/source.json',
        )})
        sources.update({name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in (
            'scripts/verify-remote-dual-output.py', 'scripts/verify-mixed-dpi.py', 'scripts/verify-dual-output.py',
            'scripts/verify-dual-wallpaper.py', 'scripts/verify-wallpaper.py', 'scripts/browser_fixture.py',
            'scripts/network_fault.py', 'scripts/remote_measurement.py', 'scripts/verify-remote-release-bundle.py',
        )})
        result['source_sha256'] = sources
        flags = ['--profile', result['profile'], '--with-virtual-dual-output']
        if args.direct_desktop:
            # Start at the same known logical size, then enable viewport following in the UI.
            flags.extend(['--direct-desktop', '--remote-fixed-size'])
        elif args.headless:
            flags.append('--headless')
        if args.secondary_scale is not None:
            flags += ['--virtual-secondary-scale', str(args.secondary_scale)]
        if args.secondary_window:
            lock = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
            commands = base/'locker-events'
            commands.mkdir(mode=0o700)
            binary, _ = lock['build_fixture'](base)
            locker = base/'locker'
            locker.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
            locker.chmod(0o700)
            flags.extend(['--session-locker', str(locker), '--with-remote-clipboard',
                          '--remote-idle-timeout', '72', '--remote-idle-warning', '68'])
            for path in ('remote/secondary-window.js', 'remote/secondary-view.js', 'remote/canvas-damage.js',
                         'remote/i18n.js', 'remote/idle.js', 'remote/quick-clipboard.js', 'remote/text-input.js', 'remote/wheel-input.js',
                         'remote/rfb_capture.py', 'remote/transport.py'):
                sources[path] = hashlib.sha256((product/path).read_bytes()).hexdigest()
            for path in ('scripts/verify-session-lock.py', 'tests/clients/session-lock.c',
                         'scripts/verify-browser-shortcut-send.py'):
                sources[path] = hashlib.sha256((ROOT/path).read_bytes()).hexdigest()
        with helpers.launch(run, home, profile, remote=not args.direct_desktop, extra_args=flags,
                            session_root=product, launcher=launcher) as (_, session):
            result['host_backend'] = session['host_backend']
            if args.headless or args.direct_desktop:
                assert session['host_backend'] == 'headless' and session['display'] is None
                assert not (run/'backend-display.json').exists()
                result['capture'] = check_capture(session, 'headless', product, bundle)
            trace = base/'output-probe-wayland.log' if args.trace_probe_wayland else None
            if trace is not None:
                result['probe_wayland_trace'] = trace.name
            report = dual.install_probe(base, profile, run, paint_switch=args.secondary_window,
                                        session_root=product, wayland_trace=trace,
                                        text_reference=args.check_churn_text)
            result['running_core_sha256'] = session['compositor_build']['sha256']
            if bundle:
                result['installed_bundle']['runtime'] = checks['check_release'](session, product, bundle)
            with sync_playwright() as playwright, ControlClient(session['runtime']) as control:
                firefox = args.firefox_executable is not None
                browser = BrowserFixture(run, playwright, (1520, 1020), firefox=firefox,
                                         firefox_executable=args.firefox_executable,
                                         firefox_prefs=FirefoxViewport.preferences if firefox else None,
                                         firefox_native_viewport=firefox,
                                         chromium_executable=args.chromium_executable)
                proxy = None
                try:
                    result['browser'] = 'firefox' if firefox else 'chromium'
                    result['browser_version'] = browser.browser.version
                    if firefox:
                        result['browser_executable_sha256'] = hashlib.sha256(
                            args.firefox_executable.read_bytes()).hexdigest()
                    else:
                        running = Path('/proc', str(browser.children[-1].pid), 'exe').resolve(strict=True)
                        if args.chromium_executable is not None:
                            assert running == args.chromium_executable.resolve(strict=True)
                        with running.open('rb') as executable:
                            result['browser_executable_sha256'] = hashlib.file_digest(executable, 'sha256').hexdigest()
                    desk = Viewer(run, session, control, browser.page, native_browser_zoom=firefox)
                    if args.seam_drag_loss:
                        proxy = FaultProxy(session['remote']['port'], path='/websocket')
                    exercise(desk, report, args.secondary_scale, record,
                             hotplug=args.hotplug, result=result, proxy=proxy, focus=browser.focus,
                             viewport=FirefoxViewport(browser) if firefox else None)
                finally:
                    browser.close()
                    if proxy:
                        proxy.close()
        if bundle:
            assert releases.validate(name) == (product, bundle)
            result['installed_bundle']['sealed_after_run'] = True
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
