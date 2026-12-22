#!/usr/bin/env python3
"""Verify Dock magnification with actual pointer input and presented icon pixels."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import runpy
import subprocess
import tempfile

from PIL import Image, ImageChops, ImageColor

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import side_dock_height
from validation_motion import first_frame
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
APP = 'org.luma.MagnificationProbe.desktop'
SETTINGS = 'org.luma.Settings'
COLOR = (226, 39, 161)
NEIGHBORS = {
    'org.luma.MagnifierFarStart.desktop': (34, 201, 186),
    'org.luma.MagnifierStart.desktop': (246, 142, 45),
    'org.luma.MagnifierEnd.desktop': (41, 143, 240),
    'org.luma.MagnifierFarEnd.desktop': (126, 214, 54),
}


def check_detail(frame, run, record, name='magnified-detail.png'):
    assert frame is not None and frame.size == (142, 142)
    frame.save(run/name)
    values = [frame.getpixel((x, 70))[1] for x in range(48, 94)]
    contrast = min(abs(a-b) for a, b in zip(values, values[1:]))
    record('contrast between adjacent one-pixel stripes', minimum=contrast, screenshot=name)
    assert contrast >= 200, values


def browser_detail(run, control, record, chrome):
    from contextlib import closing
    from io import BytesIO
    from urllib.parse import urlsplit
    from playwright.sync_api import sync_playwright
    from network_fault import FaultProxy

    url = (run/'remote-url').read_text().strip()
    with closing(FaultProxy(urlsplit(url).port, delay=.045, bits_per_second=4000000,
                            path='/websocket')) as proxy, sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
        try:
            page = browser.new_page(viewport={'width': 640, 'height': 854}, device_scale_factor=2)
            page.goto(proxy.url(url).replace('/#', '/?lite=1&hd=1#'))
            page.wait_for_function("""() => document.body.dataset.state === 'connected'
                && document.querySelector('#desktop canvas')?.width === 1280""", timeout=25000)
            canvas = page.locator('#desktop canvas').first
            connection = proxy.latest()
            bounds = canvas.bounding_box()
            assert bounds['width'] == 640 and page.locator('#preview-hd').is_checked()

            def target(desktop_id=APP):
                state = control.state()['state']
                panel = next((w for w in state['windows'] if w['shell_panel'] == 'dock' and w['visible']), None)
                ui = SESSION['read'](run/'shell-state.json').get('switcher_ui', {})
                row = next((r for r in ui.get('dock_buttons', []) if r['desktop_id'] == desktop_id), None)
                if panel and row and state['outputs'][0]['scale'] == 2 and row['icon_size'] == 57:
                    box = row['geometry']
                    return tuple(panel[k] - panel['geometry_offset'][k] + box[k] + box[extent]/2
                                 for k, extent in [('x', 'width'), ('y', 'height')])

            x, y = wait(target, 'large Dock on the HD output')

            def presented(edge):
                # Sample the browser screenshot, including any CSS resampling.
                frame = Image.open(BytesIO(canvas.screenshot())).convert('RGB')
                left, top = round(2*x)-85, round(2*y)-86
                tile = frame.crop((left, top, left+170, top+172))
                diff = ImageChops.difference(tile, Image.new('RGB', tile.size, COLOR))
                r, g, b = diff.split()
                rect = ImageChops.lighter(r, ImageChops.lighter(g, b)).point(
                    lambda v: 255 if v <= 4 else 0).getbbox()
                if rect and tile.crop(rect).size == (edge, edge):
                    return tile.crop(rect)
                return None

            wait(lambda: presented(114), 'decoded resting icon')
            page.mouse.move(bounds['x'] + x, bounds['y'] + y + 20)
            wait(lambda: presented(142), 'decoded magnified icon')
            # Rounding can produce the target bounds one frame before the
            # magnification animation has actually settled.
            page.wait_for_timeout(700)
            check_detail(presented(142), run, record)
            page.mouse.move(bounds['x'] + 100, bounds['y'] + 100)
            wait(lambda: presented(114), 'decoded icon after pointer exit')
            hd = page.locator('#preview-hd')
            for enabled, width in ((False, 640), (True, 1280)):
                hd.set_checked(enabled)
                page.wait_for_function('''width => document.querySelector('#desktop canvas')?.width === width''',
                                       arg=width, timeout=20000)
            x, y = wait(target, 'Dock after returning to HD')
            wait(lambda: presented(114), 'resting icon after returning to HD')
            bounds = canvas.bounding_box()
            page.mouse.move(bounds['x'] + x, bounds['y'] + y + 20)
            wait(lambda: presented(142), 'magnified icon after returning to HD')
            page.wait_for_timeout(700)
            check_detail(presented(142), run, record, 'restored-detail.png')
            if chrome:
                x, y = wait(lambda: target('google-chrome.desktop'), 'system Chrome pin')
                page.mouse.move(bounds['x'] + x, bounds['y'] + y + 20)
                page.wait_for_timeout(1000)
                screen = Image.open(BytesIO(canvas.screenshot())).convert('RGB')
                left, top = round(2*x)-71, round(2*y)-86
                icon = screen.crop((left, top, left+142, top+142))
                icon.save(run/'chrome-detail.png')
                colors = [icon.getpixel(point) for point in ((71,71), (71,30), (31,85), (111,85))]
                blue, red, green, yellow = colors
                assert blue[2] > blue[1] > blue[0] and red[0] > max(red[1:]) + 80, colors
                assert green[1] > max(green[0], green[2]) + 50 and yellow[0] > yellow[1] > yellow[2] + 80, colors
                record('system Chrome artwork in the HD viewer', colors=colors)
            assert connection is proxy.latest()
            record('HD viewer preserves Dock detail and restores the icon on the same connection',
                   rtt_ms=90, bits_per_second=4000000)
        finally:
            browser.close()


def exercise(desk, scale, preference, marker, record, *, settings_round_trip, empty_desktop, compact, focus_color,
             live_reduced_motion, neighbors, worktree, large_hidpi, relogin):
    def ui():
        return SESSION['read'](desk.run/'shell-state.json').get('switcher_ui', {})

    def entry(snapshot=None):
        view = ui() if snapshot is None else snapshot
        return next((row for row in view.get('dock_buttons', []) if row['desktop_id'] == APP), {})

    def dock():
        return next((w for w in desk.state()['windows']
                     if w['shell_panel'] == 'dock' and w['visible'] and w['buffer']), None)

    def move(x, y):
        desk.send('mousemove', round(x*scale), round(y*scale))

    request = desk.remote.configure_output if desk.remote else lambda w, h, s: desk.control.request(
        'configure_output', width=w, height=h, scale=s)
    width, height = (640, 480) if scale == 2 else (800, 600)
    if neighbors:
        width, height = 1024, 768
    response = request(width, height, scale)
    assert response['status'] == 'accepted', response
    wait(lambda: desk.state()['outputs'][0]['presented_configuration_id'] == response['configuration_id'],
         'the compositor presents the requested scale')
    if compact:
        width, height = 320, 240
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                        str(round(width*scale)), str(round(height*scale))],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: (out := desk.state()['outputs'][0])['width'] == width and out['height'] == height
             and out['scale'] == scale, 'the host window presents the compact output at the same scale')
    if empty_desktop:
        assert not any(w['role'] == 'application' and w['visible'] for w in desk.state()['windows'])
        outside = (width/2, height/2)
    else:
        notes_id = 'org.luma.Probe'
        notes = wait(lambda: desk.window(notes_id), 'the original Notes is visible')
        desk.click(notes, dict(x=96, y=102, width=8, height=8))
        wait(lambda: desk.window(notes_id)['active'], 'Notes owns the original application focus')
        outside = (notes['x']+100, notes['y']+106)

    def ready_dock():
        view = ui()
        row = entry(view)
        box = row.get('geometry', {})
        if not box.get('visible'):
            return None
        if compact and not (box['height'] < 54 and box['height'] == view['dock_scroll']['viewport_height']):
            return None
        panel = dock()
        if worktree and view['dock_scroll']['vertical']:
            # A resize or a newly mapped app can recenter the side surface.
            # Wait for the Shell's matching rows before fixing the crop.
            state = desk.state()
            expected = side_dock_height(state, height, state['dock_size'])
            if (not panel or panel['layout_pending'] or panel['height'] != expected
                    or panel['x'] != (16 if state['dock_position'] == 'left' else width - panel['width'] - 16)
                    or (neighbors and state['dock_items'] != len(NEIGHBORS) + 1 + int(not empty_desktop))
                    or panel['y'] != 28 + (height - 28 - expected)//2
                    or len(view['dock_buttons']) != state['dock_items']
                    or (neighbors and view['dock_scroll']['content_height'] > view['dock_scroll']['viewport_height'])):
                return None
        activation = next((control['geometry'] for control in view['dock_controls']
                           if control['key'] == row['key']), None)
        return (panel, box, activation) if panel and activation else None

    def locate_icon():
        panel, box, activation = wait(ready_dock, 'mapped Dock and icon at the requested height')
        offset = panel['geometry_offset']
        x, y = panel['x']-offset['x']+box['x'], panel['y']-offset['y']+box['y']
        # Keep a compact-row pointer clear of the icon and the separate menu button.
        hover_x = panel['x'] - offset['x'] + activation['x'] + activation['width'] - 4 if compact else x + box['width']/2
        hover = (hover_x, y + box['height'] - 5)
        # Include both physical pixels touched by a fractional logical edge.
        crop = (math.floor(x*scale), math.floor(y*scale),
                math.ceil((x+box['width'])*scale), math.ceil((y+box['height'])*scale))

        return panel, box, activation, offset, hover, crop

    panel, box, activation, offset, hover, crop = locate_icon()

    work_area = desk.state()['outputs'][0]['work_area']

    def capture_frame():
        return capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])

    def capture_crop():
        return capture_frame().crop(crop)

    def color_pixels(rgb, color):
        diff = ImageChops.difference(rgb, Image.new('RGB', rgb.size, color))
        red, green, blue = diff.split()
        return ImageChops.lighter(red, ImageChops.lighter(green, blue)).point(
            lambda value: 255 if value <= 4 else 0).getbbox()

    centered = ui()['dock_scroll']['vertical'] and not compact and worktree

    def magnified_pixels(normal):
        # Large rounds the 48px base and 12px headroom separately to 57+14.
        target = (142, 142) if large_hidpi else tuple(1.25*(normal[i+2]-normal[i]) for i in (0, 1))
        def grown():
            frame = capture_frame()
            pixels = color_pixels(frame.crop(crop), COLOR)
            if (pixels and pixels[2]-pixels[0] >= target[0]
                    and pixels[3]-pixels[1] >= target[1]
                    and (abs(pixels[1]+pixels[3]-normal[1]-normal[3]) <= 2 if centered
                         else abs(pixels[3]-normal[3]) <= 1)):
                if compact:
                    assert color_pixels(frame, COLOR) == tuple(value + crop[i % 2] for i, value in enumerate(pixels))
                return pixels
            return None

        try:
            return wait(grown, f'the visible icon reaches {target} without shifting its anchor')
        except AssertionError as error:
            frame = capture_crop()
            frame.save(desk.run/'dock-magnification-failure.png')
            latest = color_pixels(frame, COLOR)
            outline = color_pixels(frame, focus_color)
            raise AssertionError(f'{error}; original={normal}, latest={latest}, '
                                 f'focus_outline={outline}, last_reported_scale={entry().get("icon_scale")}') from error

    if settings_round_trip:
        assert 'dock_magnification' not in SESSION['read'](preference)
        move(*hover)
        assert entry()['icon_scale'] == 1
        desk.open_app('System Settings', SETTINGS)

        def settings():
            return SESSION['read'](desk.run/'display-settings.json').get('ui', {})

        def toggle(key='dock_magnification_control'):
            for _ in range(18):
                wait(lambda: not settings().get('scrolling'), 'Appearance stops scrolling')
                view = settings()
                control, viewport = view[key], view['viewport']
                window = desk.window(SETTINGS)
                if viewport['y'] <= control['y'] and control['y']+control['height'] <= view['window_height']:
                    desk.click(window, control)
                    return
                direction = 4 if control['y'] < viewport['y'] else 5
                offset = window['geometry_offset']
                move(window['x']-offset['x']+viewport['x']+viewport['width']/2,
                     window['y']-offset['y']+viewport['y']+viewport['height']/2)
                desk.send('click', direction)
                wait(lambda: settings()['content_y'] != view['content_y'], 'scroll to the Dock setting')
            raise AssertionError(f'{key} was not visible after scrolling')

        desk.click(desk.window(SETTINGS), wait(lambda: settings().get('appearance'), 'Appearance navigation'))
        wait(lambda: settings()['section'] == 'appearance', 'the Appearance page opens')
        def running_mark():
            return next((r['status_mark'] for r in ui()['dock_buttons']
                         if r['status_mark']['kind'] == 'running'), None)

        assert settings()['dock_indicators'] and wait(running_mark, 'running app')['geometry']['visible']
        mark = running_mark()
        rect = mark['geometry']
        surface = dock()
        left = (surface['x'] - surface['geometry_offset']['x'] + rect['x']) * scale
        top = (surface['y'] - surface['geometry_offset']['y'] + rect['y']) * scale
        bounds = (round(left), round(top), round(left+rect['width']*scale), round(top+rect['height']*scale))
        def mark_pixels(enabled):
            frame = capture_frame().crop(bounds)
            if bool(color_pixels(frame, ImageColor.getrgb(mark['color']))) == enabled:
                frame.save(desk.run/f'indicator-{enabled}.png')
                return True
        wait(lambda: mark_pixels(True), 'original running indicator pixels')
        for enabled in (False, True):
            toggle('dock_indicators_control')
            wait(lambda: settings()['dock_indicators'] is enabled
                 and SESSION['read'](preference).get('dock_indicators', True) is enabled
                 and running_mark()['geometry']['visible'] is enabled, 'Dock running indicator visibility')
            wait(lambda: mark_pixels(enabled), 'running indicator pixels follow the setting')
        assert 'dock_indicators' not in SESSION['read'](preference)
        record('running indicators default on and toggle live without closing the app')
        toggle()
        wait(lambda: settings()['dock_magnification'] and SESSION['read'](preference).get('dock_magnification'),
             'Settings applies and saves the preference')
        record('an old profile defaults to off and Appearance can turn magnification on')

    move(*outside)
    wait(lambda: ui().get('dock_magnification'), 'the independent Shell adopts the preference')
    if settings_round_trip:
        # Opening Settings adds an unpinned running entry and recenters the Dock.
        panel, box, activation, offset, hover, crop = locate_icon()
    bottom = round((panel['y']-offset['y']+entry()['icon_bottom'])*scale)-crop[1]
    def normal_icon():
        frame = capture_frame()
        pixels = color_pixels(frame.crop(crop), COLOR)
        if pixels and abs(pixels[3]-bottom) <= 1:
            return pixels
        return None
    try:
        normal = wait(normal_icon, 'the real unscaled fixture icon is painted at its updated position')
    except AssertionError as error:
        frame = capture_frame()
        frame.save(desk.run/'normal-icon-failure.png')
        raise AssertionError(f'{error}, crop={crop}, bottom={bottom}, pixels={color_pixels(frame, COLOR)}') from error
    assert entry()['icon_scale'] == 1

    def neighbors_at_rest():
        return all(row['icon_scale'] == 1 for row in ui()['dock_buttons'] if row['desktop_id'] in NEIGHBORS)

    if neighbors:
        start, near_start, near_end, end = NEIGHBORS
        vertical = ui()['dock_scroll']['vertical']
        if vertical and worktree:
            expected_height = side_dock_height(desk.state(), height)
            assert panel['height'] == expected_height and panel['y'] == 28 + (height - 28 - expected_height)//2
            assert ui()['dock_scroll']['content_height'] <= ui()['dock_scroll']['viewport_height']
            record('the side Dock fits the entire application group below the menu bar', height=expected_height)
        expected = tuple(NEIGHBORS) if vertical else (near_end, end)
        painted_apps = expected if vertical else (near_end,)

        def rows():
            return {row['desktop_id']: row for row in ui()['dock_buttons'] if row['desktop_id'] in NEIGHBORS}

        initial = wait(lambda: visible if (visible := rows()).keys() == set(expected) else None,
                       'the surrounding Dock entries exist')
        axis, extent_key = ('y', 'height') if vertical else ('x', 'width')

        # The launcher artwork can contain the probe color too. Measure the
        # entire app strip together so any overlap between neighbors is visible.
        bounds = [box] + [row['geometry'] for row in initial.values()]
        strip = (math.floor((panel['x'] - offset['x'] + min(b['x'] for b in bounds))*scale),
                 math.floor((panel['y'] - offset['y'] + min(b['y'] for b in bounds))*scale),
                 math.ceil((panel['x'] - offset['x'] + max(b['x']+b['width'] for b in bounds))*scale),
                 math.ceil((panel['y'] - offset['y'] + max(b['y']+b['height'] for b in bounds))*scale))

        def dimensions(frame, app):
            pixels = color_pixels(frame, NEIGHBORS[app])
            if pixels:
                return (pixels[2]-pixels[0], pixels[3]-pixels[1])
            return None

        def painted_neighbors():
            frame = capture_frame().crop(strip)
            visible = {app: dimensions(frame, app) for app in painted_apps}
            return visible if all(visible.values()) else None

        before = wait(painted_neighbors, 'all surrounding application icons are painted')
        changed = {}
        for direction, fraction in (('start', 0.32), ('end', 0.68)):
            pointer = {a: activation[a] + activation[length]/2 for a,length in (('x','width'),('y','height'))}
            pointer[axis] = activation[axis] + activation[extent_key]*fraction
            move(panel['x']-offset['x']+pointer['x'], panel['y']-offset['y']+pointer['y'])

            def directed_growth():
                state = rows()
                assert {app: row['geometry'] for app,row in state.items()} == {
                    app: row['geometry'] for app,row in initial.items()}
                assert state[end]['icon_scale'] == 1
                right = state[near_end]['icon_scale']
                if not 1 < right < entry()['icon_scale']:
                    return None
                if vertical:
                    assert state[start]['icon_scale'] == 1
                    left = state[near_start]['icon_scale']
                    toward, away = (left, right) if direction == 'start' else (right, left)
                    if not 1 < away < toward < entry()['icon_scale'] or toward-away < 0.02:
                        return None
                elif direction == 'end' and right-changed['start']['near_end'] < 0.02:
                    return None
                frame = capture_frame().crop(strip)
                after = {app: dimensions(frame, app) for app in painted_apps}
                if not all(after[app] and after[app][0] >= before[app][0]+2
                           for app in (near_start, near_end) if app in after):
                    return None
                if vertical and (after[start] != before[start] or after[end] != before[end]):
                    return None
                return dict(scales={app: row['icon_scale'] for app,row in state.items()}, near_end=right, pixels=after)

            changed[direction] = wait(directed_growth, 'adjacent icons scale toward the real pointer', 6)
        assert desk.state()['outputs'][0]['work_area'] == work_area
        record('the real pointer favors its nearer neighbor while nonadjacent icons stay at their normal size',
               axis=axis, before=before, directions=changed)
        if worktree and not vertical:
            right = initial[near_end]['geometry']
            boundary = (box['x'] + box['width'] + right['x']) / 2
            move(panel['x'] - offset['x'] + boundary, hover[1])

            def balanced():
                frame = capture_frame()
                icons = frame.crop(strip)
                left_pixels = color_pixels(icons, COLOR)
                right_pixels = color_pixels(icons, NEIGHBORS[near_end])
                if not left_pixels or not right_pixels:
                    return None
                widths = [p[2]-p[0] for p in (left_pixels, right_pixels)]
                if min(widths) < 55*scale or abs(widths[0]-widths[1]) > 2:
                    return None
                assert left_pixels[2] < right_pixels[0], (left_pixels, right_pixels)
                if worktree:
                    # At the shared peak both shadows follow the shifted
                    # artwork centers, fading towards the glass on each side.
                    depths = []
                    for left, _, right_edge, bottom in (left_pixels, right_pixels):
                        center = (left+right_edge)//2
                        row = bottom + round(scale)
                        wing = round(21*scale)
                        middle = icons.getpixel((center, row))[0]
                        depths.append(min(icons.getpixel((center+dx, row))[0]
                                          for dx in (-wing, wing)) - middle)
                    if min(depths) < 8 or abs(depths[0]-depths[1]) > 10:
                        return None
                    record('both magnified icons cast balanced shadows below their bases', depths=depths)
                frame.save(desk.run/'between-icons.png')
                return widths

            widths = wait(balanced, 'adjacent icons share magnification inside the gutter')
            assert rows()[near_end]['geometry'] == right and entry()['geometry'] == box
            record('icons stay apart and share the peak across the gap', widths=widths)
        move(*outside)
        wait(neighbors_at_rest, 'the adjacent icons settle after pointer exit')

    move(*hover)
    large = magnified_pixels(normal)
    assert entry()['geometry'] == box and desk.state()['outputs'][0]['work_area'] == work_area
    record('the rendered icon grows with stable hit target and work area',
           normal=normal, magnified=large, dock_button=box)

    if large_hidpi:
        assert (normal[2]-normal[0], normal[3]-normal[1]) == (114, 114)
        frame = capture_crop().crop(large)
        check_detail(frame, desk.run, record)

    if live_reduced_motion:
        saved = SESSION['read'](preference)
        write_private_json(preference, dict(saved, reduce_motion=False))
        wait(lambda: ui().get('motion', {}).get('reduced') is False, 'the original Shell allows animation')
        incoming = preference.with_name('.reduce-motion-next.json')
        write_private_json(incoming, dict(saved, reduce_motion=True))
        previous = entry()['icon_scale']
        move(*outside)
        intermediate = first_frame(entry, lambda row: 1 < row['icon_scale'] < previous,
                                   'the original icon is shrinking')
        incoming.replace(preference)
        reduced = first_frame(ui, lambda view: view.get('motion', {}).get('reduced') is True,
                              'the first Dock frame with reduced motion')
        stopped = entry(reduced)['icon_scale']
        assert stopped == 1, (intermediate['icon_scale'], stopped)
        wait(lambda: color_pixels(capture_crop(), COLOR) == normal, 'reduced motion presents the original icon size')
        move(*hover)
        magnified_pixels(normal)
        assert entry()['geometry'] == box and desk.state()['outputs'][0]['work_area'] == work_area
        record('turning on reduced motion settles the ongoing Dock animation in its first frame',
               intermediate=intermediate['icon_scale'], first_reduced=stopped)
        write_private_json(preference, saved)
        wait(lambda: ui().get('motion', {}).get('reduced') is bool(saved.get('reduce_motion')),
             'the original appearance preference is restored')

    desk.send('click', 3)
    menu_id = int(entry()['key'].split(':')[1])
    def active_menu():
        return next((menu for menu in ui().get('window_menus', []) if menu['dock_id'] == menu_id), {})

    wait(lambda: active_menu().get('native_focused')
         and entry()['icon_scale'] == 1, 'the actual Dock menu opens and dismisses magnification')
    if neighbors:
        wait(neighbors_at_rest, 'an open menu resets all neighboring icons')
    desk.send('key', 'Escape')
    wait(lambda: not active_menu().get('visible'), 'Escape closes the actual menu')
    wait(lambda: desk.control.request('metrics').get('shell_popup_geometry') is None, 'the native popup is retired')
    move(*outside)
    wait(lambda: desk.control.request('metrics')['pointer_window'] != panel['id'],
         'the compositor moves the pointer out of the Dock')
    wait(lambda: color_pixels(capture_crop(), COLOR) == normal, 'the original icon pixels return')
    move(hover[0]-4, hover[1]-3)
    wait(lambda: desk.control.request('metrics')['pointer_window'] == panel['id'],
         'the compositor routes the pointer back to the Dock')
    move(*hover)
    returned = magnified_pixels(normal)
    assert color_pixels(capture_crop(), focus_color) is None, 'pointer reentry paints a keyboard focus outline'
    desk.send('key', 'Super_L+F6')
    wait(lambda: desk.state()['dock_keyboard']['active'] and color_pixels(capture_crop(), COLOR) == normal,
         'real Dock keyboard navigation restores the normal icon size')
    if empty_desktop and not neighbors:
        desk.send('key', 'End')
        wait(lambda: ui().get('dock_focus') == entry()['key'], 'End focuses the only app')
        def focused_frame():
            frame = capture_crop()
            return color_pixels(frame, focus_color) if color_pixels(frame, COLOR) == normal else None
        try:
            outline = wait(focused_frame, 'the focused icon is normal size with a visible keyboard outline')
        except AssertionError as error:
            frame = capture_crop()
            frame.save(desk.run/'dock-focus-failure.png')
            raise AssertionError(f'{error}; original={normal}, focused={color_pixels(frame, COLOR)}, '
                                 f'outline={color_pixels(frame, focus_color)}') from error
        record('the keyboard focus outline remains visible on the pinned app', outline=outline)
    desk.send('key', 'Escape')
    wait(lambda: not desk.state()['dock_keyboard']['active'], 'Escape leaves Dock keyboard navigation')
    record('keyboard navigation suppresses the pointer effect until Escape', magnified_again=returned)
    assert desk.control.request('metrics')['pointer_window'] == panel['id']
    desk.send('click', 1)
    wait(marker.is_file, 'the first click without moving after Escape launches the pinned target')
    record('the first stationary pointer click after Escape launches the pinned target')

    if settings_round_trip:
        wait(lambda: desk.window(SETTINGS)['active'], 'Settings keeps focus after the fixture exits')
        toggle()
        wait(lambda: not settings()['dock_magnification'] and 'dock_magnification' not in SESSION['read'](preference),
             'Settings turns the effect off and removes the optional key')
        wait(lambda: ui().get('dock_magnification') is False, 'the independent Shell sees the off setting')
        move(*hover)
        wait(lambda: entry()['icon_scale'] == 1, 'the icon returns to its normal size with the setting off')
        record('the same setting disables magnification again')
        if relogin:
            toggle('dock_indicators_control')
            wait(lambda: SESSION['read'](preference).get('dock_indicators') is False
                 and not running_mark()['geometry']['visible'], 'save hidden indicators before logout')


def check_relogin(desk, preference, record):
    def settings():
        return SESSION['read'](desk.run/'display-settings.json').get('ui', {})

    def running_control(desktop_id, visible):
        dock = next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock'
                     and w['visible'] and w['buffer'] and not w.get('layout_pending')), None)
        ui = SESSION['read'](desk.run/'shell-state.json').get('switcher_ui', {})
        if not dock or (dock['width'], dock['height']) != (ui.get('dock_width'), ui.get('dock_height')):
            return None
        row = next((r for r in ui['dock_buttons'] if r['desktop_id'] == desktop_id), None)
        if not row or row['status_mark']['kind'] != 'running' or row['status_mark']['geometry']['visible'] is not visible:
            return None
        return next(((dock, c['geometry']) for c in ui['dock_controls'] if c['key'] == row['key']
                     and c['geometry']['visible'] and c['geometry']['enabled']), None)

    assert SESSION['read'](preference)['dock_indicators'] is False
    notes = wait(lambda: desk.window('org.luma.Probe'), 'Notes is mapped in the next session')
    wait(lambda: running_control('org.luma.Notes.desktop', False), 'fresh Shell hides the running dot')
    original = desk.open_app('Settings', SETTINGS)
    desk.appearance_click(SETTINGS, 'appearance')
    wait(lambda: settings().get('section') == 'appearance' and settings().get('dock_indicators') is False,
         'new Settings process reads the saved preference')
    desk.click(*wait(lambda: running_control('org.luma.Notes.desktop', False), 'Notes remains available in the Dock'))
    wait(lambda: (w := desk.window('org.luma.Probe')) and w['active'] and w['id'] == notes['id'],
         'clicking Notes activates its existing window without an indicator')
    record('hidden indicators survive login and the original Notes window activates from the Dock')
    desk.click(*wait(lambda: running_control(SETTINGS+'.desktop', False), 'Settings remains available in the Dock'))
    wait(lambda: (w := desk.window(SETTINGS)) and w['active'] and w['id'] == original['id'],
         'the Dock restores the same Settings window')
    desk.appearance_click(SETTINGS, 'dock_indicators_control')
    wait(lambda: settings()['dock_indicators'] and 'dock_indicators' not in SESSION['read'](preference)
         and running_control('org.luma.Notes.desktop', True) and running_control(SETTINGS+'.desktop', True),
         'both open apps regain indicators and the saved override is removed')
    record('re-enabling indicators restores both dots on the existing windows')



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dock-position', choices=('bottom', 'left', 'right'), default='bottom')
    parser.add_argument('--scale', choices=(1, 1.5, 2), type=float, default=1)
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument('--remote-input', action='store_true')
    inputs.add_argument('--browser-hd', action='store_true', help='check the large Dock through the HD browser viewer')
    parser.add_argument('--relogin', action='store_true', help='reopen the same profile after hiding running indicators in Settings')
    parser.add_argument('--chrome', action='store_true', help='also inspect the installed Chrome pin in --browser-hd')
    scenario = parser.add_mutually_exclusive_group()
    scenario.add_argument('--settings', action='store_true', help='enable and disable through the Appearance UI')
    scenario.add_argument('--empty-desktop', action='store_true', help='start with no open application window')
    parser.add_argument('--reduced-motion', action='store_true')
    parser.add_argument('--live-reduced-motion', action='store_true',
                        help='change the motion preference during the icon animation')
    parser.add_argument('--compact', action='store_true', help='exercise a large side Dock on a 320×240 output')
    scenario.add_argument('--large-hidpi', action='store_true', help='check fine detail on a large 2x bottom Dock')
    parser.add_argument('--neighbors', action='store_true', help='measure the two neighboring icons as the pointer moves')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.relogin and not args.settings:
        parser.error('--relogin requires --settings')
    if args.chrome and not args.browser_hd:
        parser.error('--chrome requires --browser-hd')
    if args.browser_hd:
        if args.settings or args.live_reduced_motion:
            parser.error('--browser-hd checks the decoded icon only')
        args.large_hidpi = True
    if args.large_hidpi:
        if args.dock_position != 'bottom' or args.neighbors:
            parser.error('--large-hidpi uses one app in the bottom Dock')
        args.scale = 2
        args.empty_desktop = True
    if args.compact and (args.dock_position == 'bottom' or args.settings):
        parser.error('--compact requires a side Dock and a preconfigured preference')
    if args.compact and args.neighbors:
        parser.error('--neighbors requires multiple Dock rows or columns in view')
    result = dict(args=vars(args), passed=False, checks=[],
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    base = Path(tempfile.mkdtemp(prefix='dock-magnification-', dir=ROOT/'.local/verification'))
    print(base, flush=True)

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    references = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = tuple(map(path_identity, references))
    try:
        product, bundle, launch = ROOT, None, SESSION['launch']
        if args.installed_bundle:
            product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
            result['installed_bundle'] = {k: bundle[k] for k in ('name', 'commit', 'profile')}
        profile_name = bundle['profile'] if bundle else 'release'
        result['shell_sha256'] = hashlib.sha256((product/'shell/Shell.qml').read_bytes()).hexdigest()
        focus_color = ImageColor.getrgb(SESSION['read'](product/'ui/tokens.json')['colors']['light']['focus'])
        with tempfile.TemporaryDirectory(prefix='luma-dock-magnification-') as private:
            home, profile, icon, marker = (Path(private)/name for name in ('home', 'profile', 'icon.png', 'launched'))
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            config = profile/'config/luma'
            config.mkdir(mode=0o700)
            appearance = dict(version=1, scheme='light', dock_position=args.dock_position, reduce_motion=args.reduced_motion)
            if args.compact or args.large_hidpi:
                appearance['dock_size'] = 'large'
            if not args.settings:
                appearance['dock_magnification'] = True
            preference = config/'appearance.json'
            write_private_json(preference, appearance)
            pins = [APP]
            if args.chrome:
                pins.append('google-chrome.desktop')
            if args.neighbors:
                start, near_start, near_end, end=NEIGHBORS
                pins=[APP, near_end, end] if args.dock_position == 'bottom' else [start, near_start, APP, near_end, end]
                for index,(entry_id,color) in enumerate(NEIGHBORS.items(),1):
                    sample=Path(private)/f'neighbor-{index}.png'
                    Image.new('RGB',(96,96),color).save(sample)
                    install_fixture_entry(profile/'data',entry_id,f'Neighbor {index}', ['/usr/bin/true'],
                                          visible=True,icon=str(sample))
            write_private_json(config/'dock-pins.json', dict(version=1, entries=pins))
            fixture = Image.new('RGB', (142, 142) if args.large_hidpi else (96, 96), COLOR)
            if args.large_hidpi:
                for x in range(40, 102):
                    fixture.paste('white' if x % 2 else 'black', (x, 50, x+1, 90))
            fixture.save(icon)
            install_fixture_entry(profile/'data', APP, 'Magnification Probe', ['/usr/bin/touch', marker],
                                  visible=True, icon=str(icon))
            run = base/'session'
            extra_args = ('--profile', profile_name)
            # Neighbors use 1024×768 logical pixels, already 1536×1152 at 150%.
            if args.browser_hd:
                extra_args += ('--headless',)
            elif not args.remote_input and (args.scale == 2 or (args.neighbors and args.scale > 1)):
                extra_args += ('--max-output-size', '3200x2400')
            with launch(run, home, profile, remote=args.remote_input or args.browser_hd, demo=not args.empty_desktop,
                        extra_args=extra_args) as (proc, session), \
                    ControlClient(session['runtime']) as control:
                if bundle:
                    assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
                result['compositor'] = session['compositor_build']
                if args.browser_hd:
                    browser_detail(run, control, record, args.chrome)
                else:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        exercise(SESSION['Desktop'](run, session, control, remote), args.scale, preference, marker,
                                 record, settings_round_trip=args.settings, empty_desktop=args.empty_desktop,
                                 compact=args.compact, focus_color=focus_color, live_reduced_motion=args.live_reduced_motion,
                                 neighbors=args.neighbors, worktree=not bundle, large_hidpi=args.large_hidpi, relogin=args.relogin)
                    finally:
                        if remote:
                            remote.close(control)
            assert proc.returncode == 0
            if args.relogin:
                run = base/'relogin'
                with launch(run, home, profile, remote=args.remote_input, demo=True,
                            extra_args=extra_args) as (proc, session), ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        check_relogin(SESSION['Desktop'](run, session, control, remote), preference, record)
                    finally:
                        if remote:
                            remote.close(control)
                assert proc.returncode == 0
        assert tuple(map(path_identity, references)) == before
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
