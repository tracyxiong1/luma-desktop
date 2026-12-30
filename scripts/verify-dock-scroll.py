#!/usr/bin/env python3
"""Check real Dock drag, wheel, and application activation."""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time

from PIL import ImageChops

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, record_bundle_seal, source_digests, supervised_shell_entry, verification_root, wait
from validation_dock import bottom_dock_width, side_dock_height, activate_window, drag_bottom_thumb
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
LONG_WORKSPACE_ID = 900000000000001
LONG_WORKSPACE_NAME = 'Workspace for Window Management Review'
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
DRAG_STEPS = 12
DRAG_STEP_PX = 7
MONOGRAMS = [f'org.luma.DockTile{i}.desktop' for i in range(12)]


def dock_drag_origin(ui, direction):
    """Find the nearest button body with room for the entire horizontal drag."""
    area = ui['dock_area']
    scroll = ui['dock_scroll']
    center = area['x'] + area['width'] / 2
    y = round(area['y'] + area['height'] / 2)
    # A pin grip keeps the pointer grab even when its button has scrolled
    # under the viewport center. Leave a pixel for coordinate rounding.
    handles = [row['pin_grip'] for row in ui['dock_buttons']] + [scroll['thumb'], scroll['track']]

    def contains(box, x, margin=0):
        return (box['visible'] and box['enabled']
                and box['x'] - margin <= x < box['x'] + box['width'] + margin
                and box['y'] - margin <= y < box['y'] + box['height'] + margin)

    candidates = range(round(area['x']), round(area['x'] + area['width']))
    for x in sorted(candidates, key=lambda point: abs(point - center)):
        end = x + direction * DRAG_STEPS * DRAG_STEP_PX
        if not contains(area, x) or not contains(area, end) or any(contains(box, x, 1) for box in handles):
            continue
        for row in ui['dock_buttons']:
            if contains(row['geometry'], x, -1):
                return dict(x=x, y=y, end_x=end, key=row['key'], area=area,
                            button=row['geometry'], pin_grip=row['pin_grip'])
    raise AssertionError('No full-length Dock drag fits outside the handles')


def exercise(desk, record, result):
    def view():
        return SESSION['read'](desk.run / 'shell-state.json').get('switcher_ui', {})

    def overflow():
        ui = view()
        scroll = ui.get('dock_scroll', {})
        return ui if len(ui.get('dock_buttons', [])) == 6 and scroll['content_width'] > scroll['viewport_width'] else None

    # The adaptive strip fits four entries even on narrow outputs. Add two
    # real applications so the last entry starts completely outside the viewport.
    desk.open_app('Files', 'org.luma.Files')
    desk.open_app('System Settings', 'org.luma.Settings')
    subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '552', '600'],
                   env=desk.env, check=True, timeout=5)
    wait(lambda: desk.state()['outputs'][0]['width'] == 552, 'narrow output for the scrolling Dock')
    ui = wait(overflow, 'six visible application entries overflow the Dock')
    dock = wait(lambda: next((w for w in desk.state()['windows'] if w['shell_panel'] == 'dock'
                              and w['visible'] and w['buffer']), None), 'live Dock')

    for direction in (-1, 1, -1, 1):
        before = ui['dock_scroll']['position']
        origin = dock_drag_origin(ui, direction)
        result['last_drag'] = dict(direction=direction, start=before, origin=origin)
        x = round(dock['x'] + origin['x'])
        y = round(dock['y'] + origin['y'])
        desk.send('mousemove', x, y)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == dock['id'], 'pointer enters the true Dock')
        desk.send('mousedown', 1)
        try:
            held = wait(lambda: m if (m := desk.control.request('metrics'))['pointer_buttons_pressed'] == 1 else None,
                        'the compositor received the original press')
            result['last_drag']['pressed'] = {k: held[k] for k in ('pointer_window', 'pointer_buttons_pressed')}
            assert held['pointer_window'] == dock['id']
            for step in range(1, DRAG_STEPS + 1):
                desk.send('mousemove', x + direction * step * DRAG_STEP_PX, y)
                time.sleep(.03)
            moved = wait(lambda: scroll if (scroll := view().get('dock_scroll', {})).get('dragging')
                         and (scroll['position'] - before) * -direction > 10 else None,
                         'Dock actually renders horizontal movement during the drag')
            result['last_drag']['while_pressed'] = moved
            assert not view()['dock_pin_drag']['active']
            # Hold still so release can end the drag without an inertial
            # animation to produce another frame or refresh diagnostics.
            time.sleep(.5)
        finally:
            desk.send('mouseup', 1)
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
             'the original release reached the compositor')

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

    revealed = drag_bottom_thumb(desk, dock, view, to_end=True)
    assert next(item['in_view'] for item in revealed['dock_controls'] if item['key'] == rightmost['key'])
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'dock-thumb.png', desk.session['host_window'])
    record('the scroll thumb reveals the last app without changing the active window', scroll=revealed['dock_scroll'])
    restored = drag_bottom_thumb(desk, dock, view, to_end=False)
    assert [row['geometry'] for row in restored['dock_buttons']] == [row['geometry'] for row in left['dock_buttons']]
    record('dragging the thumb back restores all six original hitboxes')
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

    key = rightmost['key']

    def control(ui):
        return next((item for item in ui.get('dock_controls', []) if item['key'] == key), {})

    desk.send('key', 'Super_L+F6')
    wait(lambda: view().get('dock_focus') == 'launcher', 'the Dock enters keyboard navigation')
    desk.send('key', 'End')
    wait(lambda: (item := control(view())).get('focused') and item['in_view'], 'the final app is visibly focused')
    generation = desk.state()['dock_keyboard']['generation']
    scrolled = wheel_position(0, 4)
    assert control(scrolled)['focused'] and not control(scrolled)['in_view']
    assert desk.state()['dock_keyboard']['generation'] == generation
    record('the wheel can scroll away from the focused app without moving keyboard focus', key=key)

    def original_menu():
        ui = view()
        return next((menu for menu in ui['window_menus'] if menu['visible'] and menu['native_focused']
                     and any(item['window'] == str(last_window['id']) and item['focused']
                             for item in menu['items'])), None)

    desk.send('key', 'shift+F10')
    opened = wait(original_menu, 'the keyboard opens the original app menu after the wheel')
    current = view()
    result['keyboard_menu_after_wheel'] = dict(opening=opened['opening'], window=last_window['id'],
                                             control=control(current), scroll=current['dock_scroll'])
    assert control(current)['in_view'], result['keyboard_menu_after_wheel']
    record('opening a keyboard menu reveals its scrolled-out Dock button', window=last_window['id'])

    desk.send('key', 'Escape')
    wait(lambda: not original_menu() and (item := control(view())).get('focused') and item['in_view'],
         'Escape returns to the original visible button')
    assert desk.state()['dock_keyboard']['generation'] == generation
    desk.send('key', 'space')
    wait(lambda: not desk.state()['dock_keyboard']['active'] and any(
        w['id'] == last_window['id'] and w['active'] for w in desk.state()['windows']),
        'the same window is activated from the revealed keyboard button')
    record('Escape restores the original visible button and Space activates its window', window=last_window['id'])

    samples = result['keyboard_activation_after_wheel'] = {}
    for label, modifier in (('Space', None), ('Shift+Space', 'Shift_L')):
        desk.send('key', 'Super_L+F6')
        wait(lambda: view().get('dock_focus') == 'launcher', 'a fresh keyboard entry focuses Launcher')
        desk.send('key', 'End')
        wait(lambda: (item := control(view())).get('focused') and item['in_view'],
             'the original last app is visibly focused again')
        scrolled = wheel_position(0, 4)
        assert control(scrolled)['focused'] and not control(scrolled)['in_view']
        generation = desk.state()['dock_keyboard']['generation']
        sample = samples[label] = dict(hidden=control(scrolled), window=last_window['id'])

        def shown_before_release():
            shell = SESSION['read'](desk.run / 'shell-state.json')
            current = shell['switcher_ui']
            keyboard = desk.state()['dock_keyboard']
            focused = control(current)
            pending = shell['dock_actions']['pending']
            sample['while_held'] = dict(control=focused, scroll=current['dock_scroll'], keyboard=keyboard,
                                        pending=pending)
            return (focused.get('focused') and focused['in_view'] and pending == 1
                    and keyboard['active'] and keyboard['generation'] == generation)

        if modifier:
            desk.send('keydown', modifier)
        desk.send('keydown', 'space')
        try:
            wait(shown_before_release, f'{label} shows the scrolled-out application button before release', 4)
        finally:
            desk.send('keyup', 'space')
            if modifier:
                desk.send('keyup', modifier)
        wait(lambda: not desk.state()['dock_keyboard']['active'] and any(
            w['id'] == last_window['id'] and w['active'] for w in desk.state()['windows']),
            f'releasing {label} activates the newly shown application button')
        record(f'{label} shows the focused offscreen application before release and activates the same window on release',
               window=last_window['id'])


def exercise_monogram_overflow(desk, record):
    def view():
        return SESSION['read'](desk.run/'shell-state.json').get('switcher_ui', {})

    def frame(name):
        return capture(desk.session['display'], desk.session['xauthority'], desk.run/name, desk.session['host_window'])

    options = dict(width=640, height=480, scale=1)
    change = (desk.remote.configure_output(**options) if desk.remote
              else desk.control.request('configure_output', **options))
    wait(lambda: desk.state()['outputs'][0]['presented_configuration_id'] == change['configuration_id'],
         'the compact output is presented')
    desk.send('mousemove', 120, 100)

    def ready():
        dock = next((w for w in desk.state()['windows'] if w['shell_panel'] == 'dock'
                     and w['visible'] and w['buffer'] and not w['layout_pending']), None)
        ui = view()
        rows = ui.get('dock_buttons', [])
        if (dock and len(rows) == len(MONOGRAMS) + 1 and ui['dock_width'] == dock['width'] <= options['width']
                and [row['desktop_id'] for row in rows[:-1]] == MONOGRAMS
                and ui['dock_scroll']['content_width'] > 2 * ui['dock_scroll']['viewport_width']
                and ui['dock_scroll']['position'] == 0):
            return dock, ui

    dock, ui = wait(ready, 'the pinned monograms and Notes appear in the Dock')
    area = ui['dock_area']
    controls = {row['key']: row['geometry'] for row in ui['dock_controls']}
    x, y = dock['x'] - dock['geometry_offset']['x'], dock['y'] - dock['geometry_offset']['y']
    left = round(x + controls['launcher']['x'])
    right = round(x + controls['trash']['x'] + controls['trash']['width'])
    tools = (left, y, right, y + dock['height'])
    # Inspect the center of the colored tiles, excluding the scroll thumb and focus border.
    apps = (round(x + area['x']), round(y + area['y'] + area['height'] / 4),
            round(x + area['x'] + area['width']), round(y + area['y'] + area['height'] * 3 / 4))

    def artwork(image):
        tiles = image.crop(apps)
        saturation = tiles.convert('HSV').getchannel('S').histogram()
        assert sum(saturation[50:]) > tiles.width * tiles.height / 3, 'monograms missing from the Dock'
        return tiles

    desk.send('mousemove', *desk.hit_point(dock, ui['dock_buttons'][0]['geometry']))
    wait(lambda: view()['dock_name_hint'].get('text') == 'Tile 0' and view()['dock_name_hint'].get('name_presented'),
         'the first monogram and its name are presented')
    initial = frame('monograms-start.png')
    assert 0 <= x + area['x'] + area['width'] <= left < right <= initial.width
    assert 0 <= y < y + dock['height'] <= initial.height
    first_tiles = artwork(initial)
    for _ in range(5):
        before = view()['dock_scroll']['position']
        desk.send('click', 5)
        wait(lambda: view()['dock_scroll']['position'] > before, 'wheel advances over another monogram')
    desk.send('mousemove', 120, 100)
    wait(lambda: not any(row['hovered'] for row in view()['dock_buttons']), 'pointer leaves the Dock')

    def last_focused():
        current = view()
        return (current['dock_name_hint'].get('name_presented') and current['dock_name_hint'].get('source') == 'keyboard'
                and any(row['focused'] and row['in_view'] and row['key'] == ui['dock_buttons'][-1]['key']
                        for row in current['dock_controls']))

    for name in ('scrolled', 'end'):
        if name == 'end':
            desk.send('key', 'Super_L+F6', 'key', 'End')
            wait(last_focused, 'Notes is focused at the end')
        current = frame(f'monograms-{name}.png')
        assert ImageChops.difference(first_tiles, artwork(current)).getbbox(), name
        delta = ImageChops.difference(initial.crop(tools), current.crop(tools)).getbbox()
        assert delta is None, (name, tools, delta)
    desk.send('key', 'Escape')
    record('scrolling monograms and focusing the last app leave the fixed Dock tools unchanged', tools=tools)


def exercise_keyboard_resize(desk, record, result):
    def view():
        return SESSION['read'](desk.run/'shell-state.json').get('switcher_ui', {})

    def dock_state():
        return next((window for window in desk.state()['windows'] if window['shell_panel'] == 'dock'
                     and window['visible'] and window['buffer']), None)

    def resize(width, height):
        # Resize the private host window. The browser's dual-output sizing API
        # has a larger minimum; RFB still supplies all keyboard input here.
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                       env=desk.env, check=True, timeout=5)
        def applied():
            outputs = desk.state()['outputs']
            return (len(outputs) == 2 and outputs[0]['width'] == width // 2 and outputs[0]['height'] == height
                    and outputs[1]['scale'] == 1.25)
        wait(applied, 'the two real output modes apply')
        dock_width = bottom_dock_width(desk.state(), width // 2)
        wait(lambda: (dock := dock_state()) and dock['width'] == dock_width and dock['buffer']['width'] == dock_width,
             'the original Dock renders at the new width')

    def control(key):
        return next((row for row in view().get('dock_controls', []) if row['key'] == key), None)

    ui = wait(lambda: state if len((state := view()).get('dock_buttons', [])) == 4 else None,
              'four original apps are on the Dock')
    target = ui['dock_buttons'][2]
    window = next(window for window in desk.state()['windows'] if window['role'] == 'application'
                  and window['application'] == target['application'])
    dock_id = dock_state()['id']
    focus = target['key']

    def focus_app():
        desk.send('key', 'Super_L+F6')
        wait(lambda: view().get('dock_focus') == 'launcher', 'keyboard enters the real Dock')
        selected = 'launcher'
        for _ in range(len(ui['dock_controls'])):
            if selected == focus:
                break
            desk.send('key', 'Tab')
            selected = wait(lambda: value if (value := view().get('dock_focus')) and value != selected else None,
                            'Tab moves to the next Dock control')
        assert selected == focus

    def activate():
        desk.send('key', 'space')
        def activated():
            state = desk.state()
            return not state['dock_keyboard']['active'] and any(
                current['id'] == window['id'] and current['active'] for current in state['windows'])
        wait(activated, 'Space returns focus to the same original application')

    focus_app()
    original = wait(lambda: row if (row := control(focus)) and row['focused'] and row['in_view'] else None,
                    'the original app has fully visible keyboard focus')
    generation = desk.state()['dock_keyboard']['generation']

    for width, height in ((832, 600), (640, 480), (1280, 800)):
        resize(width, height)
        def visible():
            row = control(focus)
            state = view()
            result['last_resize'] = dict(canvas=[width, height], control=row, viewport=state.get('dock_area'),
                                         scroll=state.get('dock_scroll'))
            if row and row['focused'] and row['in_view']:
                app = next(item['geometry'] for item in state['dock_buttons'] if item['key'] == focus)
                area = state['dock_area']
                return (row['name'] == original['name'] and app['x'] >= area['x']
                        and app['x'] + app['width'] <= area['x'] + area['width'])
        wait(visible, 'the same Dock app fits the resized strip and keeps visible focus', 5)
        assert dock_state()['id'] == dock_id and desk.state()['dock_keyboard']['generation'] == generation
        record('the original focused Dock app remains visible after resizing', **result['last_resize'])
        if width == 640:
            if not desk.remote:
                image = desk.run/'compact-dock.png'
                capture(desk.session['display'], desk.session['xauthority'], image, desk.session['host_window'])
                result['compact_screenshot'] = str(image.relative_to(ROOT))
            activate()
            record('Space activates the original application at the minimum host viewport', window=window['id'])
            focus_app()
            generation = desk.state()['dock_keyboard']['generation']

    assert control(focus)['geometry']['width'] == original['geometry']['width']
    activate()
    record('Space activates the original application after the layout roundtrip', window=window['id'])


def exercise_keyboard_pages(desk, record, result, position, medium):
    vertical = position != 'bottom'
    coordinate, extent = ('y', 'height') if vertical else ('x', 'width')

    def view():
        return SESSION['read'](desk.run/'shell-state.json').get('switcher_ui', {})

    def geometry_ready(width, height, scale, count):
        def presented():
            state = desk.state()
            output = state['outputs'][0]
            if (output['width'], output['height'], output['scale']) != (width, height, scale):
                return None
            ui = view()
            rows = ui.get('dock_buttons', [])
            dock = next((w for w in state['windows'] if w['shell_panel'] == 'dock'
                         and w['visible'] and w['buffer']), None)
            if medium and (not dock or dock['layout_pending'] or ui.get('dock_width') != dock['width']
                           or ui.get('dock_height') != dock['height'] or dock['width'] != bottom_dock_width(state, width)):
                return None
            if (dock and len(rows) == count and ui.get('dock_scroll', {}).get('vertical') == vertical
                    and dock['buffer']['width'] == dock['width'] * scale
                    and dock['buffer']['height'] == dock['height'] * scale and ui['dock_area'][extent] > 0):
                return ui
            return None

        return wait(presented, 'the real Dock presents its application controls at the requested scale')

    def focus(key):
        def visible():
            ui = view()
            row = next((control for control in ui.get('dock_controls', []) if control['key'] == key), None)
            return row if row and row['focused'] and row['in_view'] else None
        try:
            return wait(visible, f'keyboard focus is fully visible on {key}', 5)
        except AssertionError:
            ui = view()
            result['focus_failure'] = dict(target=key, area=ui.get('dock_area'),
                                           controls=ui.get('dock_controls'), scroll=ui.get('dock_scroll'))
            raise

    def page_layout(initial):
        rows = initial['dock_buttons']
        boxes = [row['geometry'] for row in rows]
        spacing = boxes[1][coordinate] - boxes[0][coordinate] - boxes[0][extent]
        page_size = max(1, int((initial['dock_area'][extent] + spacing) // (boxes[0][extent] + spacing)))
        return [row['key'] for row in rows], page_size

    def release_after_navigation(key, selected, *, held='space'):
        desk.send('keydown', held)
        try:
            wait(lambda: SESSION['read'](desk.run/'shell-state.json')['dock_actions']['pending'] == 1,
                 f'held {held} prepares an activation for the focused application')
            desk.send('key', key)
            focus(selected)
        finally:
            desk.send('keyup', held)
        wait(lambda: SESSION['read'](desk.run/'shell-state.json')['dock_actions']['pending'] == 0,
             f'no pending activation after releasing {held}')

    def check_pages(width, height, scale):
        initial = geometry_ready(width, height, scale, 5 if medium else 4)
        last = initial['dock_buttons'][-1]['key']
        if medium and width == 320:
            dock = next(w for w in desk.state()['windows'] if w['shell_panel'] == 'dock')
            wait(lambda: view()['dock_scroll']['track']['visible'], 'the narrow Dock exposes its scroll track')
            drag_bottom_thumb(desk, dock, view, to_end=True)
            drag_bottom_thumb(desk, dock, view, to_end=False)
            record('the compact thumb drags to both ends before keyboard paging')
        desk.send('key', 'Super_L+F6')
        focus('launcher')
        desk.send('key', 'End')
        focus(last)
        if medium and width == 320:
            ui = view()
            track = ui['dock_scroll']['track']
            assert track['visible'] and track['height'] >= 6, track
            assert track['y'] + track['height'] <= ui['dock_height'], track
            for row in ui['dock_buttons']:
                box = row['geometry']
                assert box['y'] >= 0 and box['y'] + box['height'] <= track['y'], (box, track)
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'page-end.png',
                    desk.session['host_window'])
            record('the full hover thumb fits below the application buttons', track=track)
        keys, page_size = page_layout(view())
        desk.send('key', 'Home')
        focus('launcher')
        notes, = [row['key'] for row in initial['dock_buttons'] if row['desktop_id'] == 'org.luma.Notes.desktop']
        first, second = [row['key'] for row in initial['dock_buttons'] if row['desktop_id'] == 'org.luma.GtkProbe.desktop']
        generation = desk.state()['dock_keyboard']['generation']
        desk.send('key', 'n')
        focus(notes)
        release_after_navigation('g', first)
        desk.send('key', 'g')
        focus(second)
        assert desk.state()['dock_keyboard']['generation'] == generation
        record('typing reveals Notes, cancels held Space and cycles the two GTK probes', scale=scale)
        previous = SESSION['read'](desk.run/'shell-state.json')['dock_actions']['last']
        release_after_navigation('space', second, held='Return')
        release_after_navigation('Return', second)
        release_after_navigation('Home', 'launcher', held='KP_Enter')
        assert SESSION['read'](desk.run/'shell-state.json')['dock_actions']['last'] == previous
        assert desk.state()['dock_keyboard']['active'] and desk.state()['dock_keyboard']['generation'] == generation
        record('overlapping activation keys and moving away from held keypad Enter cancel the press', scale=scale)
        desk.send('key', 'Home')
        focus('launcher')
        desk.send('key', 'Page_Up')
        desk.send('key', 'Page_Down')
        focus(keys[0])
        path = [0]
        result.setdefault('page_trace', []).append(dict(scale=scale, page_size=page_size, keys=keys, visited=path))
        while path[-1] < len(keys)-1:
            index = min(len(keys)-1, path[-1] + page_size)
            desk.send('key', 'Page_Down')
            focus(keys[index])
            path.append(index)
        release_after_navigation('Page_Down', keys[-1])
        index = len(keys)-1
        while index > 0:
            index = max(0, index - page_size)
            desk.send('key', 'Page_Up')
            focus(keys[index])
            path.append(index)
        release_after_navigation('Page_Up', keys[0])
        desk.send('key', 'Page_Down')
        focus(keys[min(len(keys)-1, page_size)])
        assert desk.state()['dock_keyboard']['generation'] == generation
        record('Page keys move by the visible Dock rows and stop at each end', scale=scale,
               page_size=page_size, visited=path)

        desk.send('key', 'Home')
        focus('launcher')
        desk.send('keydown', 'space')
        try:
            wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 1,
                 'Space is held on the Launcher button')
            desk.send('key', 'Home')
            focus('launcher')
        finally:
            desk.send('keyup', 'space')
        desk.send('key', 'End')
        focus(keys[-1])
        assert desk.state()['dock_keyboard']['generation'] == generation
        assert not view()['catalog_popup_native_focused']
        record('staying at a Dock boundary revokes held Space on applications and the Launcher', scale=scale)
        current = view()
        last = next(row for row in current['dock_buttons'] if row['key'] == keys[-1])
        original = next(w['id'] for w in desk.state()['windows']
                        if w['role'] == 'application' and w['application'] == last['application'])
        desk.send('key', 'space')
        wait(lambda: not desk.state()['dock_keyboard']['active'] and any(
            w['id'] == original and w['active'] for w in desk.state()['windows']),
            'Space activates the exact application selected in the Dock')
        record('the paged Dock still activates the original application', scale=scale, window=original)
        key = 'Return' if scale == 1 else 'KP_Enter'
        target = next(row['application'] for row in initial['dock_buttons'] if row['key'] == notes)
        window, = [w['id'] for w in desk.state()['windows']
                   if w['role'] == 'application' and w['application'] == target]
        desk.send('key', 'Super_L+F6')
        focus('launcher')
        desk.send('key', 'n')
        focus(notes)
        desk.send('key', key)
        wait(lambda: not desk.state()['dock_keyboard']['active'] and any(
            w['id'] == window and w['active'] for w in desk.state()['windows']),
            f'{key} activates the window selected by name')
        record('Return activates the original Notes window after typing', key=key, scale=scale, window=window)
        return page_size

    subprocess.run(['xdotool','windowsize','--sync',str(desk.session['host_window']),'320','240'],
                   env=desk.env,check=True,timeout=5)
    if medium:
        # The dense strip fits the four original apps. Open a fifth for real overflow.
        fitted = geometry_ready(320, 240, 1, 4)
        assert not fitted['dock_scroll']['track']['visible'] and page_layout(fitted)[1] == 4
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'page-fit.png', desk.session['host_window'])
        record('four applications fit the narrow Medium Dock without scrolling')
        desk.open_app('Files', 'org.luma.Files')
    compact = check_pages(320, 240, 1)
    # At 640px the full-size Medium icons still span four slots.
    width = 800 if medium else 640
    change = desk.remote.configure_output(width, 480, 2) if desk.remote else desk.control.request(
        'configure_output', width=width, height=480, scale=2)
    assert change['configuration_id']
    expanded = check_pages(width, 480, 2)
    assert expanded > compact
    result['keyboard_pages'] = dict(position=position, compact_step=compact, expanded_step=expanded)


def compact_tools_ready(layout, dock):
    """The short sidebar and the default 320px bottom Dock share a row of tools."""
    width, height = dock['width'], dock['height']
    if (layout.get('dock_width'), layout.get('dock_height')) != (width, height):
        return False
    left, right = (layout['buttons'].get(key) for key in ('apps', 'windows'))
    return (all(button and button['visible'] and button['enabled'] and min(button['width'], button['height']) >= 24
                and 0 <= button['x'] <= width - button['width'] and 0 <= button['y'] <= height - button['height']
                for button in (left, right))
            and left['y'] == right['y'] and left['x'] + left['width'] <= right['x'])


def chromium_labels(snapshot, window, catalog_name, dock_key):
    """An external browser can borrow a display name without acquiring a launcher identity."""
    expected = catalog_name or window['title']
    # A catalog name will already match in the last snapshot before the rename.
    ui = snapshot['switcher_ui']
    if not any(row['id'] == window['id'] and row['active'] and row['title'] == window['title']
               and row['application'] == window['application'] for row in snapshot['state']['windows']):
        return None
    if not any(row['key'] == dock_key and row['application'] == window['application'] for row in ui['dock_buttons']):
        return None
    entry = next((row for row in snapshot['dock_applications'] if row.get('application_id') == window['application']), None)
    button = next((row for row in ui['dock_controls'] if row['key'] == dock_key), None)
    if (not entry or not button or entry['name'] != expected or entry['desktop_id'] or entry['pin_id']
            or entry.get('external_browser', False) != bool(catalog_name)
            or button['name'] != 'Activate ' + expected or snapshot['top_panel'].get('name') != expected):
        return None
    return dict(title=window['title'], application=window['application'], label=expected, key=dock_key)


def exercise_compact_switcher(desk, record, result, *, sidebar=None):
    def view():
        return SESSION['read'](desk.run/'shell-state.json').get('switcher_ui', {})

    def dock_frame():
        return next((w for w in desk.state()['windows'] if w['shell_panel'] == 'dock'
                     and w['visible'] and w['buffer']), None)

    def resize(width, height):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: (out := desk.state()['outputs'][0])['width'] == width and out['height'] == height,
             'the private output resizes')
        size = (104, side_dock_height(desk.state(), height, 'large')) if sidebar else (bottom_dock_width(desk.state(), width), desk.state().get("dock_bottom_thickness", 88))
        return wait(lambda: dock if (dock := dock_frame()) and (dock['width'], dock['height']) == size
                    and (dock['buffer']['width'], dock['buffer']['height']) == size else None,
                    'the Dock presents at the new dimensions')

    def click(name):
        preview = switcher() if name in ('previous', 'next', 'confirm', 'cancel') else None

        def target():
            snapshot = SESSION['read'](desk.run/'shell-state.json')
            layout = snapshot.get('switcher_ui', {})
            box = layout.get('buttons', {}).get(name)
            dock = dock_frame()
            if not dock or not box or not box['visible'] or not box['enabled']:
                return None
            # A resized Wayland buffer can precede the Shell's updated hit boxes.
            published = next((w for w in snapshot['state']['windows'] if w['id'] == dock['id']), None)
            if not published or any(published[k] != dock[k] for k in ('x', 'y', 'width', 'height')):
                return None
            if (name in ('apps', 'windows') and (dock['height'] < 280 if sidebar else dock['width'] < 400)
                    and not compact_tools_ready(layout, dock)):
                return None
            if preview is not None:
                if (not layout['active'] or layout['generation'] != preview['generation']
                        or layout['selected'] != preview['selected']):
                    return None
                # The current generation can appear in diagnostics before the
                # compact grid has finished positioning its action row.
                track = layout['motion']['track']
                if dock['width'] < 400 and (not track['visible'] or track['y'] + track['height'] > box['y']):
                    return None
            return dock, box

        desk.click(*wait(target, 'the actual ' + name + ' button is available'))

    def switcher():
        return desk.state()['switcher']

    def start(button='apps', minimum=3):
        click(button)
        mode = 'applications' if button == 'apps' else 'windows'

        def started():
            state = switcher()
            if not state['active'] or state['mode'] != mode:
                return None
            result['last_preview_start'] = state
            return state if len(state['entries']) >= minimum else None

        return wait(started, f'the real {mode} switcher opens with several choices')

    def active_application_window():
        return next((w['id'] for w in desk.state()['windows'] if w['role'] == 'application' and w['active']), None)

    def choose_window(preview, window):
        for _ in preview['entries']:
            selected = next(entry for entry in preview['entries'] if entry['id'] == preview['selected'])
            if selected['window'] == window:
                return preview
            click('next')
            preview = wait(lambda: current if (current := switcher())['selected'] != selected['id'] else None,
                           'Next selects another real application')
        raise AssertionError(f'window {window} is absent from the switcher')

    def application(window):
        return next(row for row in desk.state()['applications'] if row['id'] == window['application'])

    notes = wait(lambda: desk.window('org.luma.Probe'), 'the original Notes window is mapped')
    wait(lambda: len(view().get('dock_buttons', [])) == 4, 'four real apps populate the Dock')
    chromium = wait(lambda: next((w for w in desk.state()['windows'] if w['title'] == 'Luma Chromium Probe'
                                     and w['visible'] and w['buffer']), None), 'the original Chromium window is mapped')
    browser_application = application(chromium)
    assert browser_application['identity_source'] == 'window' and browser_application['desktop_id'] is None
    dock_key = next(row['key'] for row in view()['dock_buttons'] if row['application'] == chromium['application'])
    origin = notes['id']
    activate_window(desk.control, desk.run, origin, desk.send, overflow='keyboard')
    wait(lambda: active_application_window() == origin, 'the original Notes window has focus')
    original = choose_window(start(), chromium['id'])
    original_dock = dock_frame()
    dock = resize(320, 240 if sidebar else 360)
    assert (dock['id'], dock['pid']) == (original_dock['id'], original_dock['pid'])
    if sidebar:
        assert dock['x'] == (16 if sidebar == 'left' else 320 - 104 - 16)
    names = ('previous', 'next', 'confirm', 'cancel')

    def fit(preview, *, two_rows=False, single_column=False):
        current = view()
        if (not current.get('active') or current['generation'] != preview['generation']
                or current['selected'] != preview['selected']):
            return None
        controls = {name: current['buttons'][name] for name in names}
        track = current['motion']['track']
        result['compact_switcher'] = dict(track=track, controls=controls, dock_width=dock['width'],
                                          dock_height=dock['height'], dock_id=dock['id'],
                                          selected_name=current['name'], scope=current['scopeText'],
                                          scope_truncated=current.get('scopeTruncated'),
                                          confirm_label_fits=current.get('confirmLabelFits'),
                                          generation=current['generation'], selected=current['selected'])
        if not (current['name'] and track['width'] >= (70 if sidebar else 160)
                and all(box['enabled'] and box['visible']
                        and 0 <= box['x'] < box['x']+box['width'] <= dock['width']
                        and 0 <= box['y'] < box['y']+box['height'] <= dock['height']
                        and track['y']+track['height'] <= box['y'] for box in controls.values())):
            return False
        if sidebar:
            mode = 'Windows' if preview['mode'] == 'windows' else 'Apps'
            position = f"{current['position']}/{len(preview['entries'])}"
            if current.get('scopeTruncated') is not False or current['scopeText'] != f'{mode} · {position}':
                return False
        previous, following, confirm, cancel = controls.values()
        if two_rows:
            return (current.get('confirmLabelFits') is True
                    and previous['y'] == following['y'] < confirm['y'] == cancel['y']
                    and previous['x'] == confirm['x'] < following['x'] == cancel['x']
                    and previous['x'] + previous['width'] <= following['x']
                    and previous['y'] + previous['height'] <= confirm['y'])
        if single_column:
            return (len({box['x'] for box in controls.values()}) == 1
                    and previous['y'] < following['y'] < confirm['y'] < cancel['y'])
        return True

    shot = desk.run/'compact-switcher.png'
    try:
        wait(lambda: fit(original, two_rows=bool(sidebar)),
             'the compact switcher has a readable status row and four visible actions', 5)
        assert view()['name'] == browser_application['name'] == chromium['title'], (
            view()['name'], browser_application['name'], chromium['title'])
    except (AssertionError, KeyError):
        capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
        raise
    assert switcher()['selected'] == original['selected']
    record('the same switcher selection survives narrowing with a full-width status and four fitted actions',
           **result['compact_switcher'])
    if sidebar:
        dock = resize(320, 360)
        wait(lambda: fit(original, single_column=True), 'the taller sidebar returns to one column')
        dock = resize(320, 240)
        wait(lambda: fit(original, two_rows=True), 'the shorter sidebar returns to two rows')
        assert (dock['id'], dock['pid']) == (original_dock['id'], original_dock['pid'])
        record('the same active Dock and selection survive a height roundtrip', **result['compact_switcher'])

    click('next')
    wait(lambda: switcher()['selected'] != original['selected'], 'real Next advances the compact selection')
    click('previous')
    wait(lambda: switcher()['selected'] == original['selected'], 'real Previous restores the selection')
    wait(lambda: view()['name'] == chromium['title'], 'the displayed browser label returns after Previous')
    capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
    click('cancel')
    wait(lambda: not switcher()['active'] and active_application_window() == origin,
         'real Cancel closes the compact preview and keeps the original window')
    record('compact pointer Next, Previous and Cancel preserve the originating window')

    click('desktops')
    wait(lambda: view().get('workspace_menu', {}).get('native_focused'), 'the original Desktops menu is reachable again')
    desk.send('key', 'Escape')
    wait(lambda: not view().get('workspace_menu', {}).get('visible'), 'Escape closes the Desktops menu')
    preview = choose_window(start(), chromium['id'])
    selected = next(e for e in preview['entries'] if e['id'] == preview['selected'])
    click('confirm')
    wait(lambda: not switcher()['active'] and active_application_window() == selected['window'],
         'real Switch activates the compact preview target')
    record('normal Dock controls return and compact Switch activates the chosen original application',
           target=selected['window'])

    resize(800, 600)
    browser = next(w for w in desk.state()['windows'] if w['id'] == chromium['id'])
    executable = Path('/proc', str(browser['pid']), 'exe').resolve(strict=True)
    catalog_name = None
    if executable == Path('/usr/lib/chromium/chromium').resolve():
        catalog_name = next((row['name'] for row in SESSION['read'](desk.run/'shell-state.json')['application_catalog']
                             if row['desktop_id'] == 'chromium.desktop'), None)

    def labels(window):
        return chromium_labels(SESSION['read'](desk.run/'shell-state.json'), window, catalog_name, dock_key)

    before = wait(lambda: labels(browser), 'the original Dock button and menu bar identify the active browser')
    desk.click(browser, {'x': 110, 'y': 125, 'width': 20, 'height': 20})
    desk.send('key', 'ctrl+a')
    desk.send('type', '--clearmodifiers', '<b>Tag</b>')
    title = 'Luma Chromium | <b>Tag</b>'
    renamed = wait(lambda: next((w for w in desk.state()['windows']
                                 if w['id'] == chromium['id'] and w['title'] == title), None),
                   'real Chromium input updates the original window title')
    assert renamed['app_id'] == chromium['app_id'] and renamed['application'] == chromium['application']
    assert application(renamed)['name'] == title and application(renamed)['identity_source'] == 'window'
    after = wait(lambda: labels(renamed), 'the same Dock button and menu bar identify the renamed browser')
    preview = choose_window(start(), chromium['id'])
    wait(lambda: view()['generation'] == preview['generation'] and view()['name'] == title,
         'the reopened switcher uses the literal updated label')
    click('cancel')
    wait(lambda: not switcher()['active'] and active_application_window() == chromium['id'],
         'cancel keeps the renamed browser focused')
    record('the switcher follows the Chromium title while the Dock and menu bar retain the application identity',
           before=before, after=after)

    if sidebar:
        dock = resize(320, 240)
        # The compositor can already have the short Dock buffer while the
        # Shell's diagnostics still report the tall Launcher's hitbox.
        wait(lambda: view().get('buttons', {}).get('launcher', {}).get('height') == 38,
             'the Launcher hitbox uses the short sidebar layout')
        first = desk.open_app('Files', 'org.luma.Files')
        wait(lambda: active_application_window() == first['id'], 'the original Files window has focus')
        desk.send('key', 'ctrl+n')
        second = wait(lambda: next((w for w in desk.state()['windows'] if w['pid'] == first['pid']
                                    and w['id'] != first['id'] and w['active'] and w['buffer']), None),
                      'the Files shortcut opens a second window')
        roots = {first['id'], second['id']}
        group = wait(lambda: next((app for app in desk.state()['applications']
                                   if set(app['root_window_ids']) == roots), None),
                     'both Files roots are registered under the same live application')
        result['window_preview_app'] = dict(id=group['id'], windows=group['root_window_ids'])
        preview = start('windows', 2)
        assert {entry['window'] for entry in preview['entries']} == roots
        preview = choose_window(preview, first['id'])
        wait(lambda: fit(preview, two_rows=True), 'the same-application preview fits in the short Dock')
        click('confirm')
        wait(lambda: not switcher()['active'] and active_application_window() == first['id'],
             'the compact window switcher activates the original Files window')
        record('the short sidebar also switches between two windows of one application', target=first['id'],
               **result['compact_switcher'])

    resize(800, 600)
    destination = LONG_WORKSPACE_NAME
    activate_window(desk.control, desk.run, chromium['id'], desk.send, overflow='keyboard')
    desk.send('key', 'Super_L+Shift_L+Right')
    wait(lambda: any(w['id'] == chromium['id'] and w['workspace'] == str(LONG_WORKSPACE_ID)
                     and not w['visible'] for w in desk.state()['windows']),
         'the original Chromium window moves to the saved desktop with a long label')
    activate_window(desk.control, desk.run, origin, desk.send, overflow='keyboard')
    wait(lambda: active_application_window() == origin, 'Notes is active on the original desktop')
    if sidebar:
        dock = resize(320, 240)
    else:
        # At 520px the default Dock first reaches its full 76px height.
        dock = resize(520, 600)
    preview = choose_window(start(), chromium['id'])

    def check_ordinal(key, screenshot, *, expect_compact, expect_truncated=True):
        def presented():
            ui = view()
            track = ui.get('motion', {}).get('track', {})
            if (not ui.get('active') or ui.get('generation') != preview['generation']
                    or ui.get('selected') != preview['selected'] or ui.get('workspaceLabel') != destination
                    or (ui.get('dock_width'), ui.get('dock_height')) != (dock['width'], dock['height'])
                    or not track or not track['visible'] or ui.get('scopeTruncated') is not expect_truncated):
                return None
            for name in names:
                box = ui['buttons'][name]
                if (not box['visible'] or not box['enabled']
                        or not 0 <= box['x'] < box['x'] + box['width'] <= dock['width']
                        or not 0 <= box['y'] < box['y'] + box['height'] <= dock['height']):
                    return None
                if expect_compact:
                    if box['y'] < track['y'] + track['height']:
                        return None
                elif box['x'] < track['x'] + track['width']:
                    return None
            return ui

        current = wait(presented, 'the switcher presents the original Chromium destination in the requested layout')
        expected = f"{current['position']}/{len(preview['entries'])}"
        layout = result[key] = {field: current.get(field) for field in
            ('scopeText', 'scopeTruncated', 'workspaceLabel', 'scopePosition', 'scopePositionFits', 'scopePositionGeometry')}
        layout.update(width=dock['width'], height=dock['height'], track=current['motion']['track'],
                      controls={name: current['buttons'][name] for name in names})
        capture(desk.session['display'], desk.session['xauthority'], desk.run/screenshot, desk.session['host_window'])
        assert current['scopeTruncated'] is expect_truncated and current.get('scopePosition') == expected, layout
        assert current['scopePositionFits'] is True
        marker, track = current['scopePositionGeometry'], current['motion']['track']
        assert marker['visible'] and 0 < marker['width'] and track['x'] <= marker['x']
        assert marker['x'] + marker['width'] <= track['x'] + track['width'] <= dock['width']
        assert 0 <= marker['y'] < marker['y'] + marker['height'] <= track['y']

    if not sidebar:
        check_ordinal('normal_workspace_ordinal_layout', 'workspace-ordinal-normal.png', expect_compact=False)
        record('the normal bottom switcher keeps the position beside the long desktop label',
               **result['normal_workspace_ordinal_layout'])
        dock = resize(450, 600)
        check_ordinal('trimmed_workspace_ordinal_layout', 'workspace-ordinal-trimmed.png',
                      expect_compact=True, expect_truncated=False)
        record('the trimmed bottom Dock shows the full label and position above all four controls',
               **result['trimmed_workspace_ordinal_layout'])
        dock = resize(320, 360)
    check_ordinal('workspace_ordinal_layout', 'workspace-ordinal.png', expect_compact=True)
    click('confirm')
    wait(lambda: not switcher()['active'] and active_application_window() == chromium['id']
         and desk.state()['workspaces']['active'] == str(LONG_WORKSPACE_ID),
         'the actual button activates Chromium on its saved destination desktop')
    record('the compact switcher keeps the full position visible with an elided desktop name',
           **result['workspace_ordinal_layout'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--monogram-overflow', action='store_true', help='check the visible clip of iconless pins')
    modes.add_argument('--keyboard-resize', action='store_true', help='verify the focused Dock while resizing a dual output')
    modes.add_argument('--compact-switcher', action='store_true', help='verify the active switcher at 320×360')
    modes.add_argument('--short-sidebar', choices=('left', 'right'), help='verify a Large side Dock switcher at 320×240')
    modes.add_argument('--keyboard-pages', choices=('bottom', 'left', 'right'),
                       help='page through actual application controls at compact 1× and expanded 2×')
    parser.add_argument('--medium', action='store_true', help='check bottom Dock paging at the default size')
    args = parser.parse_args()
    if args.medium and args.keyboard_pages != 'bottom':
        parser.error('--medium requires --keyboard-pages bottom')
    base = Path(tempfile.mkdtemp(prefix='dock-scroll-', dir=verification_root(ROOT)))
    print(base, flush=True)
    home, run = base / 'home', base / 'live'
    home.mkdir(mode=0o700)
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    result = dict(passed=False, remote_input=args.remote_input, sidebar=args.short_sidebar, checks=[])

    def record(name, **details):
        print(name, flush=True)
        result['checks'].append(dict(name=name, **details))

    flags = ('--with-gtk', '--with-x11', '--with-chromium', '--profile', args.profile)
    if args.monogram_overflow:
        flags = ('--profile', args.profile)
    if args.keyboard_resize:
        flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
    if args.keyboard_pages and not args.remote_input:
        flags += ('--max-output-size', '3200x2400')
    try:
        launcher, product = None, ROOT
        if args.installed_bundle:
            store, name = args.installed_bundle
            release = Releases(Path(store))
            product, result['bundle'] = release.validate(name)
            launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(release.store),
                        'launch', '--bundle', name, '--']
        artwork = ('shell/MonogramTile.qml', 'shell/NotificationBadge.qml') if args.monogram_overflow else ()
        navigation = ('shell/MenuNameJump.qml', 'ui/Luma/NameJump.qml') if args.keyboard_pages else ()
        result['source_sha256'] = source_digests(
            ROOT, product, drivers=('scripts/verify-dock-scroll.py', 'scripts/verify-session-profile.py',
                                    'scripts/application_model.py', 'scripts/capture.py', 'scripts/validation.py',
                                    'scripts/validation_dock.py', 'scripts/validation_remote.py'),
            runtime=('shell/Shell.qml', *artwork, *navigation, 'shell/main.py', supervised_shell_entry(product), 'scripts/run-session.py'))
        result['product_shell_sha256'] = result['source_sha256']['shell/Shell.qml']
        profile = None
        if args.short_sidebar or args.keyboard_pages or args.compact_switcher or args.monogram_overflow:
            profile = base/'profile'
            SessionProfile(profile).close()
        if args.monogram_overflow:
            config = profile/'config/luma'
            config.mkdir(mode=0o700)
            write_private_json(config/'appearance.json', dict(version=1, scheme='light', dock_magnification=True))
            write_private_json(config/'dock-pins.json', dict(version=1, entries=MONOGRAMS))
            for index, identity in enumerate(MONOGRAMS):
                install_fixture_entry(profile/'data', identity, f'Tile {index}', ['/usr/bin/true'], visible=True)
        if args.short_sidebar or args.keyboard_pages:
            config = profile/'config/luma'
            config.mkdir(mode=0o700)
            write_private_json(config/'appearance.json', dict(version=1, scheme='light', dock_size='medium' if args.medium else 'large',
                                                               dock_position=args.short_sidebar or args.keyboard_pages))
        if args.short_sidebar or args.compact_switcher:
            write_private_json(profile/'state/workspaces.json', dict(version=1, ids=[1, LONG_WORKSPACE_ID],
                                                                    active=1, next=LONG_WORKSPACE_ID + 1))
            write_private_json(profile/'state/workspace-names.json',
                               dict(version=1, names={str(LONG_WORKSPACE_ID): LONG_WORKSPACE_NAME}))
        with SESSION['launch'](run, home, profile, remote=args.remote_input, extra_args=flags,
                               launcher=launcher, session_root=product) as (process, session):
            result['compositor_build'] = session['compositor_build']
            if args.installed_bundle:
                assert Path('/proc', str(session['shell_pid']), 'cwd').resolve() == product
                core = Path('/proc', str(session['compositor_pid']), 'exe').resolve()
                assert core.is_relative_to(product)
                result['running_core_sha256'] = hashlib.sha256(core.read_bytes()).hexdigest()
            with ControlClient(session['runtime']) as control, ExitStack() as stack:
                remote = None
                if args.remote_input:
                    remote = RemoteInput(session, run, control)
                    stack.callback(remote.close, control)
                desk = SESSION['Desktop'](run, session, control, remote)
                if args.monogram_overflow:
                    exercise_monogram_overflow(desk, record)
                elif args.keyboard_resize:
                    exercise_keyboard_resize(desk, record, result)
                elif args.keyboard_pages:
                    exercise_keyboard_pages(desk, record, result, args.keyboard_pages, args.medium)
                elif args.compact_switcher or args.short_sidebar:
                    exercise_compact_switcher(desk, record, result, sidebar=args.short_sidebar)
                else:
                    exercise(desk, record, result)
        assert process.returncode == 0 and [path_identity(path) for path in refs] == before
        record('the private session stops with the reference display intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error) or repr(error)
        raise
    finally:
        if 'bundle' in result:
            record_bundle_seal(result, *args.installed_bundle, product, result['bundle'])
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    if not result['passed']:
        raise SystemExit(result.get('seal_error', 'Installed bundle changed during verification'))


if __name__ == '__main__':
    main()
