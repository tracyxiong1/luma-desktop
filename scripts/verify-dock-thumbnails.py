#!/usr/bin/env python3
"""Check actual Dock thumbnail pixels, window identity, and popup retirement."""
import argparse
from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from PIL import Image

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import bottom_dock_width, activate_window_menu, open_window_menu, window_control_point
from validation_remote import RemoteInput
from validation_shell_supervision import presented_shell, send_owned


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('validation_helpers', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)
APP = 'org.luma.DockThumbnailProbe'
PALETTES = (((213, 44, 74), (232, 125, 56)),
            ((46, 115, 197), (32, 159, 127)),
            ((127, 58, 194), (214, 180, 62)))
TOP_LEFT = (44, 43, 36)
APP_ICON_COLOR = (242, 24, 213)


def has_buffer(window):
    return bool((window['buffer'] or {}).get('width'))


def exercise(base, run, desk, record, backend, dual_output=False, minimized_strip=False,
             launch_handoff=None, card_app_icon=False, application_actions=True, sibling_exit=False, large_previews=False):
    state = desk.state

    def resize_dual(width, height, scale):
        if desk.remote:
            desk.remote.configure_output(width, height, scale)
        else:
            desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
        physical = (round(width*scale), round(height*scale))

        def ready():
            snapshot = state()
            canvas = snapshot.get('output_canvas') or {}
            outputs = snapshot['outputs']
            if (len(outputs) == 2 and outputs[0]['scale'] == scale and outputs[1]['scale'] == 1.5
                    and (canvas.get('physical_width'), canvas.get('physical_height')) == physical):
                return outputs

        return wait(ready, 'the real mixed-DPI dual output is published')

    def remote_output_change(endpoint, **values):
        desk.remote.sequence += 1
        code, _, body = desk.remote.http(endpoint, dict(
            lease=desk.remote.lease, sequence=desk.remote.sequence, **values))
        assert code == 202, body

    if dual_output:
        if desk.remote:
            resize_dual(1280, 720, 1.25)
        else:
            resize_dual(1600, 900, 1)
    fixture = ROOT/'tests/clients/dock_thumbnail_probe.py'
    application = [ROOT/'.local/venv/bin/python', fixture]
    app_id = APP
    if backend == 'x11':
        application += ['-platform', 'xcb']
        app_id = fixture.name
    if launch_handoff:
        application.append('--defer-map')
    icon = None
    if card_app_icon:
        icon = base/'thumbnail-app.png'
        Image.new('RGB', (32, 32), APP_ICON_COLOR).save(icon)
    install_fixture_entry(base/'profile/data', APP+'.desktop', 'Thumbnail Probe',
                          application, visible=True, app_ids=[app_id], icon=str(icon) if icon else None)
    if launch_handoff:
        desk.send('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
        wait(lambda: state()['dock_keyboard']['active'], 'the real Dock starts with borrowed keyboard focus')
        desk.request_app(APP+'.desktop')
        started = wait(lambda: next((slot for slot in helpers.read(run/'application-service-state.json').get('launches', [])
                                    if slot['desktop_id'] == APP+'.desktop' and slot.get('pid')), None),
                       'the real Launcher starts the deferred XWayland fixture')
        directory = run/'applications'/started['instance']

        def show(index):
            (directory/'command.json').write_text(json.dumps(dict(operation='show', window=index, sequence=index+1)))

        def dock_ready():
            shell = helpers.read(run/'shell-state.json')
            return (shell.get('shell_root_focused')
                    and not shell['switcher_ui'].get('catalog_popup_native_focused')
                    and not any(w['pid'] == started['pid'] and w['mapped'] for w in state()['windows']))

        wait(dock_ready, 'the launch is accepted and the Dock still holds focus before the first map')
        previous = int(state()['dock_keyboard']['generation'])
        desk.send('keydown', 'Super_L')
        try:
            wait(lambda: desk.control.request('metrics')['system_keys']['pending_prefix'] == 1,
                 'the physical Super press is buffered on the original Dock surface')
            show(0)
            root = wait(lambda: next((w for w in state()['windows'] if w['pid'] == started['pid']
                                      and w['backend'] == backend and w['mapped'] and w['active']), None),
                        'the accepted launch transfers real focus while Super is still held')
            desk.send('key', 'F6' if launch_handoff == 'dock' else 'Tab')
            if launch_handoff == 'dock':
                def entered():
                    keyboard = state()['dock_keyboard']
                    shell = helpers.read(run/'shell-state.json')
                    notice = shell['dock_entry']['last'] or {}
                    if (keyboard['active'] and int(keyboard['generation']) > previous
                            and shell['shell_root_focused'] and notice.get('entry_generation') == keyboard['generation']):
                        return keyboard

                entry = wait(entered, 'the same original Super press completes a new real Dock entry after the launch')
                assert entry['return_window'] == root['id']
                record('the held shortcut enters the Dock after the accepted launch gains focus',
                       entry=entry, window=root['id'])
            else:
                def drained():
                    keys = desk.control.request('metrics')['system_keys']
                    return not keys['pending_prefix'] and keys['gesture'] and keys['physical_keys'] == 1

                wait(drained, 'the unsupported chord drains the old modifier')
                assert not state()['switcher']['active'] and any(w['id'] == root['id'] and w['active']
                                                                 for w in state()['windows'])
                record('the original Super press cannot start the application switcher across the launch',
                       window=root['id'])
        finally:
            desk.send('keyup', 'Super_L')
        show(1)
    else:
        desk.open_app('Thumbnail Probe', app_id, desktop_id=APP+'.desktop')

    def windows():
        return {window['title']: window for window in state()['windows']
                if window['app_id'] == app_id and window['backend'] == backend and window['mapped']}

    def grouped():
        value = windows()
        applications = {window['application'] for window in value.values()}
        if (len(value) == 2 and len(applications) == 1 and all(applications)
                and all(map(has_buffer, value.values()))):
            return value

    original = wait(grouped, f'two painted {backend} roots with proven application association')
    first, second = (original[f'Thumbnail probe {index}'] for index in (0, 1))
    assert first['pid'] == second['pid'] and first['application'] == second['application']

    def ui():
        return helpers.read(run/'shell-state.json')['switcher_ui']

    def menu():
        choices = ui()['window_menus']
        return next((row for row in choices if row['application'] == first['application']
                     and row['visible'] and row['opening'] and row['native_focused']), None)

    def open_menu():
        def dock_entry():
            scene = state()
            output = scene['outputs'][0]
            dock = next((w for w in scene['windows'] if w.get('shell_panel') == 'dock'
                         and w['visible'] and w['buffer'] and not w['layout_pending']), None)
            # A scale change can precede both the new Dock buffer and the
            # corresponding button layout. Never click the former coordinates.
            if not dock or dock['width'] != bottom_dock_width(scene, output['width']):
                return None
            if abs(dock['buffer']['width'] - dock['width'] * output['scale']) > 1:
                return None
            snapshot = helpers.read(run/'shell-state.json')
            panel = next((w for w in snapshot['state']['windows'] if w['id'] == dock['id']), None)
            if not panel or panel['buffer'] != dock['buffer']:
                return None
            view = snapshot['switcher_ui']
            entry = next((row for row in view['dock_buttons'] if row['application'] == first['application']
                          and row['geometry']['visible']), None)
            if entry:
                chooser = 'chooser:' + entry['key'].split(':', 1)[1]
                button = next((c['geometry'] for c in view['dock_controls'] if c['key'] == chooser and c['in_view']), None)
                if button or entry['window_count'] == 1:
                    return dock, button, output['scale']

        dock, entry, scale = wait(dock_entry, 'scaled Dock preview chooser')
        if entry:
            desk.send('mousemove', round((dock['x']+entry['x']+entry['width']/2)*scale),
                      round((dock['y']+entry['y']+entry['height']/2)*scale), 'click', 1)
        else:
            # A single unpinned survivor has no separate chooser badge.
            open_window_menu(desk.control, run, second['id'], desk.send)
        return wait(menu, 'actual focused Dock popup')

    def select(window):
        current = wait(menu, 'original Dock menu still open')
        target = next(item['index'] for item in current['items'] if item['window'] == str(window['id']))
        while current['current_index'] != target:
            prior = current['current_index']
            step = 1 if prior < target else -1
            desk.send('key', 'Down' if step > 0 else 'Up')
            current = wait(lambda: row if (row := menu()) and row['current_index'] == prior+step else None,
                           'real keyboard selection advances toward the original window')

    def pixels(name, original_window, palette):
        def correct():
            snapshot = state()
            preview = snapshot.get('dock_thumbnail')
            if not preview or preview['window'] != original_window['id']:
                return
            scale = snapshot['outputs'][0]['scale']
            width, height = (preview[key] for key in ('width', 'height'))
            ratio = min(width/original_window['width'], height/original_window['height'])
            offset_x = (width - original_window['width']*ratio)/2
            xs = [round((preview['x']+offset_x+original_window['width']*ratio*fraction)*scale)
                  for fraction in (.25, .75)]
            y = round((preview['y']+height/2)*scale)
            marker_y = round((preview['y']+height/2-original_window['height']*ratio*.375)*scale)
            points = [(x, y) for x in xs] + [(xs[0], marker_y)]
            image = capture(desk.session['display'], desk.session['xauthority'], run/f'{name}.png',
                            desk.session['host_window'])
            colors = [image.getpixel(point)[:3] for point in points]
            if colors == [*PALETTES[palette], TOP_LEFT]:
                return dict(viewport=preview, pixels=colors, points=points)
        return wait(correct, 'actual window pixels at the fitted Dock thumbnail: '+name)

    launch = wait(lambda: next((slot for slot in helpers.read(run/'application-service-state.json').get('launches', [])
                                if slot.get('pid') == first['pid'] and slot['desktop_id'] == APP+'.desktop'),
                               None), 'original application identity')
    process_directory = run/'applications'/launch['instance']
    sequence = 2 if launch_handoff else 0

    def command(operation, index, **values):
        nonlocal sequence
        sequence += 1
        (process_directory/'command.json').write_text(json.dumps(dict(operation=operation, window=index,
                                                                     sequence=sequence, **values)))
        wait(lambda: (process_directory/'processed').is_file()
             and (process_directory/'processed').read_text() == str(sequence), 'paint fixture acts: '+operation)

    if sibling_exit:
        _, opened, _ = open_window_menu(desk.control, run, first['id'], desk.send)
        opening = opened['opening']
        wait(lambda: menu() and menu()['current_index'] >= 0, 'initial row focus')
        select(first)
        target = str(first['id'])

        def focused():
            row = menu()
            return row and row['opening'] == opening and any(
                item['window'] == target and item['focused'] and item['in_view'] for item in row['items'])

        def snapshot():
            return dict(menu=menu(), actions=helpers.read(run/'shell-state.json')['window_actions'],
                        popup=desk.control.request('metrics').get('shell_popup_geometry'))

        wait(focused, 'first window has focus')
        desk.send('keydown', 'Return')
        try:
            wait(lambda: snapshot()['actions']['pending'] == 1, 'first row owns the press')
            before = snapshot()
            command('close', 1)
            wait(lambda: second['title'] not in windows() and focused() and len(menu()['items']) == 1,
                 'same target retains focus as its sibling exits')
            after = wait(lambda: row if (row := snapshot())['popup']
                         and row['popup']['height'] < before['popup']['height'] and focused() else None,
                         'popup shrinks before key release')
        finally:
            desk.send('keyup', 'Return')
        try:
            wait(lambda: not menu() and windows()[first['title']]['active'], 'release activates original window', 5)
        finally:
            released = snapshot()
            (run/'reflow.json').write_text(json.dumps(dict(before=before, after=after, released=released), indent=2))
        assert after['actions']['pending'] == 1
        reply = released['actions']['last']
        assert reply['status'] == 'accepted'
        assert reply['window'] == target and reply['operation'] == 'activate' and reply['consumed'] and not reply['replayed']
        assert reply['popup'] == opening.split(':')[0] and reply['opening'] == opening.split(':')[-1]
        record('Return activates the same window after its sibling exits', reply=reply)
        return

    if minimized_strip:
        def configure(width, height, scale):
            reply = desk.remote.configure_output(width, height, scale)
            return wait(lambda: (output := state()['outputs'][0])['presented_configuration_id']
                        == reply['configuration_id'] and output['scale'] == scale and output,
                        'the remote Dock receives the requested output scale')

        def minimize(w):
            activate_window_menu(desk.control, run, w['id'], desk.send, operation='minimize')
            wait(lambda: (row := windows().get(w['title'])) and row['minimized'] and not row['visible']
                 and (backend != 'x11' or not has_buffer(row)), 'the actual client is minimized')

        def focus(w):
            key = 'minimized:' + str(w['id'])
            desk.send('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')

            def entered():
                info = helpers.read(run / 'shell-state.json')
                keyboard = state()['dock_keyboard']
                entry = info['dock_entry']['last'] or {}
                return (info['shell_root_focused'] and keyboard['active']
                        and entry.get('entry_generation') == keyboard['generation'])

            wait(entered, 'the real Dock keyboard entry is active')
            desk.send('key', 'End')
            for _ in range(4):
                active = wait(lambda: next((c for c in ui()['dock_controls'] if c['focused']
                                            and c['key'].startswith('minimized:')), None),
                              'a minimized Dock item is active')
                if active['key'] == key:
                    wait(lambda: any(c['key'] == key and c['focused'] and c['in_view'] for c in ui()['dock_controls']),
                         'the real minimized entry is inside the strip')
                    return
                desk.send('key', 'Up' if state()['dock_position'] != 'bottom' else 'Left')
                wait(lambda: not any(c['key'] == active['key'] and c['focused'] for c in ui()['dock_controls']),
                     'the vertical or horizontal navigation advances')
            raise AssertionError(f'Minimized window {key} could not be reached')

        def preview(w):
            return next((row for row in state()['minimized_dock_previews'] if row['window'] == str(w['id'])), None)

        def pixels_in_strip(w, palette, label, *, suffix=""):
            def painted():
                row = preview(w)
                if not row:
                    return None
                scale = state()['outputs'][0]['scale']
                x, y, width, height = row['viewport']
                clip_x, clip_y, clip_w, clip_h = row['clip']
                ratio = min(width / w['width'], height / w['height'])
                center_y = y + height/2
                center_x = x + width/2
                positions = [(center_x + fraction*w['width']*ratio, center_y) for fraction in (-.25, .25)]
                if not all(clip_x <= x < clip_x+clip_w and clip_y <= y < clip_y+clip_h for x, y in positions):
                    return None
                points = [(round(x*scale), round(y*scale)) for x, y in positions]
                image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
                colors = [image.getpixel(point)[:3] for point in points]
                if colors != list(PALETTES[palette]):
                    return None
                frame = dict(preview=row, points=points, colors=colors, scale=scale)
                if card_app_icon:
                    icon_left = round((x+width)*scale)
                    icon_right = min(round((x+width+30)*scale), image.width)
                    center = round(center_y*scale)
                    icon_points = [(column, center) for column in range(icon_left, icon_right)
                                   if image.getpixel((column, center))[:3] == APP_ICON_COLOR]
                    if len(icon_points) < round(8*scale):
                        return None
                    frame['app_icon'] = dict(color=APP_ICON_COLOR, point=icon_points[len(icon_points)//2],
                                             painted_width=len(icon_points))
                image.save(run/f'strip-{palette}{suffix}.png')
                return frame

            try:
                return wait(painted, label + (' alongside the app icon' if card_app_icon else ''))
            except AssertionError:
                capture(desk.session['display'], desk.session['xauthority'], run/'strip-failure.png',
                        desk.session['host_window'])
                (run/'strip-failure.json').write_text(json.dumps(dict(preview=preview(w), ui=ui(), window=w)))
                raise

        if desk.remote:
            configure(800, 600, 1.5)
        minimize(first)
        minimize(second)
        focus(second)
        if large_previews and not desk.remote:
            def named_preview():
                hint = ui().get('dock_name_hint', {})
                row = preview(second)
                return (hint.get('text') == second['title'] and not hint['truncated']
                        and row and row['viewport'][3] >= 32)
            try:
                wait(named_preview, 'large bottom preview has the full focused title')
            except AssertionError:
                capture(desk.session['display'], desk.session['xauthority'], run/'strip-title-failure.png',
                        desk.session['host_window'])
                (run/'strip-title-failure.json').write_text(json.dumps(dict(
                    preview=preview(second), ui=ui(), title=second['title'])))
                raise
        frame = pixels_in_strip(second, 1, 'the second minimized window supplies its own colored pixels')
        if large_previews and not desk.remote and backend != 'x11':
            # The wide fixture leaves three rows above and below its fitted
            # buffer. The old rectangular frame outlined the entire viewport.
            x, y, width, height = frame['preview']['viewport']
            with Image.open(run/'strip-1.png') as image:
                column = x + width//4
                # Compare against glass on the same scanline. The rim can
                # be lighter than the wallpaper or darker than a solid Dock.
                def shadow(offset):
                    return image.getpixel((x-5, y+offset))[0] - image.getpixel((column, y+offset))[0]
                upper = [shadow(i) for i in (-1, 0, 1)]
                lower = [shadow(height+i) for i in (-2, 0, 1, 2)]
                assert abs(upper[0]) <= 3 and upper[1] > 5 and upper[2] > upper[1], upper
                assert all(a > b for a, b in zip(lower, lower[1:])) and abs(lower[-1]) <= 3, lower
                assert image.getpixel((column, y+2)) == image.getpixel((column, y+height-3))
                record('the fitted preview casts a longer shadow below the window', upper=upper, lower=lower)
        record('the second minimized card paints the same original client', **frame)
        focus(first)
        frame = pixels_in_strip(first, 0, 'the first minimized window supplies different pixels')
        record('scrolling to the first card paints a different client from the same application', **frame)
        desk.send('key', 'space')
        wait(lambda: (live := windows()[first['title']])['active'] and not live['minimized'] and not preview(first),
             'the original window is restored and its thumbnail disappears')
        record('keyboard restoration removes only the activated thumbnail')

        command('paint', 0, palette=2)
        def new_window_pixels():
            w = windows()[first['title']]
            scale = state()['outputs'][0]['scale']
            point = (round((w['x'] + w['width']/4)*scale), round((w['y'] + w['height']/2)*scale))
            image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            return image.getpixel(point)[:3] == PALETTES[2][0]
        wait(new_window_pixels, 'the restored window paints the next distinct buffer')
        minimize(first)
        focus(first)
        frame = pixels_in_strip(first, 2, 'minimizing again paints the newer frame')
        record('minimizing again displays the updated original window pixels', **frame)

        old, _, _, old_generation = wait(lambda: presented_shell(desk.control, run), 'the original Dock is presented')
        send_owned(old['shell_pid'], signal.SIGKILL)
        replacement, _, _, generation = wait(
            lambda: presented_shell(desk.control, run, previous=old['shell_pid']),
            'the replacement Dock is presented', 20)
        assert int(generation) > int(old_generation) and replacement['compositor_pid'] == old['compositor_pid']
        focus(first)
        frame = pixels_in_strip(first, 2, 'the replacement Dock paints the same minimized surface')
        record('a replacement Shell recomputes the card geometry and reuses the original window pixels', **frame)

        if desk.remote:
            configure(720, 560, 1.25)
            # Changing the scale retires the original Dock entry context.
            focus(first)
            frame = pixels_in_strip(first, 2, 'the updated thumbnail is clipped in the resized right Dock')
            record('changing scale recomputes the placement for the same original client', **frame)
            desk.remote.close(desk.control)
            wait(lambda: not state()['minimized_dock_previews'], 'the inactive remote lease hides the previews')

            def icons_replace_previews():
                image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
                return [image.getpixel(tuple(point))[:3] for point in frame['points']] != frame['colors']

            wait(icons_replace_previews, 'the retired lease also removes the actual thumbnail pixels')
            desk.remote = RemoteInput(desk.session, run, desk.control)
            focus(first)
            frame = pixels_in_strip(first, 2, 'a new remote lease displays the current thumbnail')
            record('remote lease retirement hides previews and a fresh lease displays the same current image', **frame)
        command('close', 0)
        wait(lambda: first['title'] not in windows() and not preview(first)
             and all(c['key'] != 'minimized:' + str(first['id']) for c in ui()['dock_controls']),
             'withdrawing the minimized window removes its thumbnail and card')
        record('the withdrawn window leaves no thumbnail or restore target')
        if large_previews and not desk.remote and not dual_output:
            desk.send('key', 'Escape', 'windowsize', '--sync', desk.session['host_window'], 432, 480)
            wait(lambda: state()['outputs'][0]['width'] == 432 and
                 any(w.get('shell_panel') == 'dock' and w['width'] == 400 for w in state()['windows']),
                 'the narrow Dock is presented')
            focus(second)
            frame = pixels_in_strip(second, 1, 'the remaining card is legible on the narrow Dock', suffix='-narrow')
            view = ui()
            sizes = [row['icon_size'] for row in view['dock_buttons']]
            scroll = view['dock_scroll']
            card = next(c for c in view['dock_controls'] if c['key'] == 'minimized:' + str(second['id']))
            assert card['in_view'] and card['geometry']['width'] == 76, card
            assert sizes and 32 <= min(sizes) <= max(sizes) < 48, sizes
            if len(sizes) == 1:
                assert scroll['content_width'] <= scroll['viewport_width'] and not scroll['track']['visible'], scroll
                record('narrow Dock shows the app and entire card without scrolling')
            else:
                assert backend == 'x11' and scroll['track']['visible'], scroll
                def focused(key):
                    return any(c['key'] == key and c['focused'] and c['in_view'] for c in ui()['dock_controls'])
                for entry in reversed(view['dock_buttons']):
                    desk.send('key', 'Left')
                    wait(lambda: focused(entry['key']), 'keyboard reveals each preceding app')
                desk.send('key', 'End')
                wait(lambda: focused(card['key']), 'keyboard returns to the full preview')
                pixels_in_strip(second, 1, 'the original preview is visible again', suffix='-return')
                record('all XWayland app entries and the preview are reachable across the overflow')
            record('narrow Dock preserves the full separate preview',
                   sizes=sizes, area=view['dock_area'], card=card['geometry'], **frame)
            desk.send('key', 'space')
            wait(lambda: (live := windows().get(second['title'])) and live['id'] == second['id']
                 and live['active'] and not live['minimized'] and not preview(second),
                 'the narrow Dock restores the remaining client')
            record('restoring the final narrow card keeps its original window')
        return

    activate_window_menu(desk.control, run, second['id'], desk.send, operation='minimize')
    wait(lambda: (w := windows().get(second['title'])) and w['minimized'] and not w['visible']
         and (backend != 'x11' or not has_buffer(w)),
         'second real window stays minimized')
    if dual_output:
        left, right = state()['outputs']
        assert first['x'] < right['x']
        scale = left['scale']
        sx, sy = round((first['x']+35)*scale), round((first['y']+15)*scale)
        desk.send('mousemove', sx, sy, 'mousedown', 1, 'sleep', '.10',
                  'mousemove', sx+30, sy, 'sleep', '.12',
                  'mousemove', left['physical_width']+155, 220, 'mouseup', 1)

        def on_secondary():
            window = windows()[first['title']]
            fitted = window['x'] >= right['x'] and window['x']+window['width'] <= right['x']+right['width']
            buffer = (window.get('buffer') or {}).get('width', 0)
            if fitted and window['visible'] and (backend == 'x11' or buffer > window['width']):
                return window

        moved = wait(on_secondary, 'actual window and its scaled buffer move fully onto the secondary output')
        assert moved['id'] == first['id']
        record('the same test window moves to the fractional-scale secondary output', source=moved['buffer'],
               output=right, x=moved['x'], width=moved['width'])
    elif desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: state()['outputs'][0]['scale'] == 1.5, 'real fractional RFB output')

    opening = open_menu()['opening']
    select(first)
    frame = pixels('first-preview', first, 0)
    assert not frame['viewport']['minimized']
    record('the first Dock selection contains its actual fitted window pixels', **frame)

    if backend == 'wayland' and not dual_output:
        def available_operations():
            return [item['operation'] for item in (menu() or {}).get('state_controls', [])
                    if item['visible'] and item['geometry']['enabled']
                    and not item['operation'].startswith('tile_') and item['operation'] != 'untile']

        def docking_actions():
            return helpers.read(run/'shell-state.json')['window_actions']

        def expected_operations(fill):
            window = windows()[first['title']]
            expected = ['minimize', fill, 'fullscreen']
            if window.get('can_center'):
                expected.append('center')
            # This fixture has one visible window and one minimized sibling.
            if application_actions:
                expected.extend(['application_overview', 'minimize_application', 'restore_application'])
            if window.get('can_close'):
                expected.append('close')
            return expected

        assert available_operations() == expected_operations('maximize'), available_operations()
        desk.send('key', 'Right', 'key', 'Right')
        wait(lambda: any(item['operation'] == 'maximize' and item['focused'] for item in menu()['state_controls']),
             'the real Fill action has focus')
        previous_action = docking_actions()['last']
        desk.send('keydown', 'Return')
        try:
            wait(lambda: docking_actions()['pending'] == 1, 'the original Fill press is held')
            command('maximize', 0)
            wait(lambda: (window := windows()[first['title']])['maximized'] and not window['layout_pending'],
                 'the actual application fills itself while the menu is open')
            wait(lambda: menu() and menu()['opening'] == opening and available_operations() ==
                 expected_operations('unmaximize') and docking_actions()['pending'] == 0
                 and any(item['focused'] and item['window'] == str(first['id']) for item in menu()['items']),
                 'the disabled Fill returns focus to the same window and cancels the held press')
        finally:
            desk.send('keyup', 'Return')
        assert docking_actions()['last'] == previous_action
        desk.send('key', 'Right', 'key', 'Right')
        wait(lambda: any(item['operation'] == 'unmaximize' and item['focused'] for item in menu()['state_controls']),
             'keyboard navigation skips the disabled Fill and reaches Restore from Fill')
        desk.send('key', 'Return')
        wait(lambda: not menu() and (window := windows()[first['title']])['id'] == first['id']
             and not window['maximized'] and not window['layout_pending'], 'fresh Restore returns the original window')
        record('a window that fills itself cancels the old held Fill and stays reachable by keyboard')
        opening = open_menu()['opening']
        select(first)

    if desk.remote and backend == 'x11' and not dual_output:
        actions = [item['operation'] for item in menu()['state_controls']
                   if item['visible'] and item['geometry']['enabled']]
        assert any(action.startswith('tile_') for action in actions), actions

        def tab_to_action(key, action):
            desk.send('key', key)
            focused = wait(lambda: next((item for item in (menu() or {}).get('state_controls', [])
                                        if item['operation'] == action and item['focused'] and item['in_view']), None),
                           f'{key} focuses the visible {action} action in the short menu')
            assert focused['window'] == str(first['id'])

        tab_to_action('Right', actions[0])
        for action in actions[1:]:
            tab_to_action('Tab', action)
        wait(lambda: state().get('dock_thumbnail') is None, 'the clipped preview retires while the focused action is visible')
        for action in reversed(actions[:-1]):
            tab_to_action('shift+Tab', action)
        desk.send('key', 'Left')
        wait(lambda: (row := menu()) and any(item['window'] == str(first['id']) and item['focused']
             and item['in_view'] for item in row['items']), 'the original row returns to view')
        restored = pixels('after-returning-from-actions', first, 0)
        assert menu()['opening'] == opening
        record('the short XWayland menu scrolls through all actions and returns to the same live thumbnail',
               actions=actions, **restored)

    command('paint', 0, palette=2)
    frame = pixels('repainted-preview', first, 2)
    assert menu()['opening'] == opening
    record('repainting the actual window updates pixels in the same open Dock menu', **frame)

    if dual_output:
        left, right = state()['outputs']
        assert all(x < left['physical_width'] for x, _ in frame['points'])
        record('the primary Dock paints the secondary window without changing its output', **frame)
        if desk.remote:
            remote_output_change('/output/secondary/rotation', rotation=180)
            wait(lambda: state()['outputs'][1]['rotation'] == 180, 'authorized secondary rotation applies')
            if menu():
                desk.send('key', 'Escape')
            wait(lambda: menu() is None, 'previous menu closes before reopening on rotated outputs')
            opening = open_menu()['opening']
            select(first)
            command('paint', 0, palette=0)
            frame = pixels('after-secondary-rotation', first, 0)
            assert menu()['opening'] == opening and windows()[first['title']]['x'] >= right['x']
            record('the primary Dock still paints an upright live thumbnail from a rotated secondary', **frame)

        resize_dual(1400 if desk.remote else 1280, 760, left['scale'])
        wait(lambda: (row := menu()) and row['opening'] == opening
             and any(item['window'] == str(first['id']) and item['focused'] and item['in_view']
                     for item in row['items']), 'the original menu preserves its selection at the new canvas size')
        frame = pixels('after-dual-resize', windows()[first['title']], 0 if desk.remote else 2)
        assert all(x < state()['outputs'][0]['physical_width'] for x, _ in frame['points'])
        assert windows()[second['title']]['minimized']
        record('resizing both outputs at the same scale keeps the original menu and secondary window preview', **frame)

        if desk.remote:
            resize_dual(1400, 760, 1)
            wait(lambda: menu() is None and not state().get('dock_thumbnail')
                 and not desk.control.request('metrics')['pointer_grabbed'],
                 'primary scale change dismisses the old Dock popup and its preview')
            opening = open_menu()['opening']
            select(first)
            frame = pixels('reopened-after-primary-scale', first, 0)
            assert all(x < state()['outputs'][0]['physical_width'] for x, _ in frame['points'])
            assert windows()[second['title']]['minimized']
            record('changing primary scale retires the old menu, and reopening targets the same window', **frame)
            for connected, name in ((False, 'unplug'), (True, 'replug')):
                wait(lambda: desk.control.request('metrics')['keyboard_pressed_count'] == 0,
                     'no confirmation is held when changing the connector')
                remote_output_change('/output/secondary', connected=connected)
                wait(lambda: len(state()['outputs']) == (2 if connected else 1)
                     and (row := menu()) and row['opening'] == opening
                     and any(item['window'] == str(first['id']) and item['focused'] and item['in_view']
                             for item in row['items']), f'the same menu retains its live selected window on {name}')
                window = windows()[first['title']]
                assert (window['id'], window['pid']) == (first['id'], first['pid'])
                frame = pixels('after-secondary-'+name, window, 0)
                assert frame['viewport']['window'] == first['id']
                assert all(x < state()['outputs'][0]['physical_width'] for x, _ in frame['points'])
                if connected:
                    assert state()['outputs'][1]['rotation'] == 180
                record(f'secondary {name} keeps the original menu and paints the same window on the resized primary',
                       **frame)

    select(second)
    frame = pixels('minimized-preview', second, 1)
    assert frame['viewport']['minimized'] and not windows()[second['title']]['visible']
    record('selection shows the minimized original window pixels without restoring it',
           live_buffer=has_buffer(windows()[second['title']]), **frame)

    select(first)
    pixels('selected-before-close', first, 0 if dual_output and desk.remote else 2)

    def survivor_focused():
        row = menu()
        return row and row['opening'] == opening and len(row['items']) == 1 and any(
            item['window'] == str(second['id']) and item['focused'] and item['in_view'] for item in row['items'])

    desk.send('keydown', 'Return')
    try:
        command('close', 0)
        wait(lambda: first['title'] not in windows() and menu() and len(menu()['items']) == 1,
             'open menu removes the original withdrawn target')
        frame = pixels('survivor-preview', second, 1)
        wait(survivor_focused, 'the surviving original row takes keyboard focus in the same menu')
    finally:
        desk.send('keyup', 'Return')
    can_close = windows()[second['title']]['can_close']
    assert [item['operation'] for item in menu()['state_controls'] if item['geometry']['enabled']] == (
        ['close'] if can_close else [])

    def focused_close():
        row = menu()
        return row and row['opening'] == opening and any(
            item['operation'] == 'close' and item['window'] == str(second['id'])
            and item['focused'] and item['in_view'] for item in row['state_controls'])

    if can_close:
        desk.send('key', 'Tab')
        wait(focused_close, 'Tab reaches the available Close action for the original minimized window')
    desk.send('key', 'Tab')
    wait(lambda: (row := menu()) and row['opening'] == opening and row.get('options_action', row['pin_action'])['focused'],
         'Tab skips disabled operations on the minimized window and reaches pin preferences')
    if can_close:
        desk.send('key', 'shift+Tab')
        wait(focused_close, 'reverse navigation reaches the original Close action again')
    desk.send('key', 'shift+Tab')
    wait(survivor_focused, 'reverse navigation returns to the original surviving row')
    assert windows()[second['title']]['minimized']
    record('withdrawn selection transfers focus and preview without reusing a held confirmation', **frame)

    desk.send('key', 'Return')
    wait(lambda: menu() is None and (window := windows()[second['title']])
         and window['active'] and not window['minimized'], 'fresh Enter restores the survivor from the same menu')
    record('the surviving original window takes a fresh confirmation without reopening the menu')
    activate_window_menu(desk.control, run, second['id'], desk.send, operation='minimize')
    wait(lambda: windows()[second['title']]['minimized'], 'the survivor is minimized again for reconnect checks')
    opening = open_menu()['opening']
    frame = pixels('before-retiring-menu', second, 1)

    if desk.remote:
        desk.remote.close(desk.control)
        wait(lambda: not state().get('dock_thumbnail') and menu() is None, 'lease retirement clears preview and grab')
        desk.remote = RemoteInput(desk.session, run, desk.control)
        open_menu()
        frame = pixels('after-reconnect', second, 1)
        record('RFB disconnect removes the preview and a new lease opens a new one', **frame)

    desk.send('key', 'Escape')
    wait(lambda: not state().get('dock_thumbnail') and menu() is None, 'Escape retires preview state')
    image = capture(desk.session['display'], desk.session['xauthority'], run/'after-escape.png',
                    desk.session['host_window'])
    assert [image.getpixel(tuple(point))[:3] for point in frame['points']] != [*PALETTES[1], TOP_LEFT]
    assert windows()[second['title']]['minimized']
    record('Escape removes thumbnail pixels and keeps the original window minimized')

    open_menu()
    pixels('before-restore', second, 1)
    desk.send('key', 'Return')
    wait(lambda: not state().get('dock_thumbnail') and (window := windows()[second['title']])
         and window['active'] and window['visible'] and not window['minimized'], 'real action restores the same window')
    record('confirmation restores the original minimized window and retires its preview')

    if backend == 'x11':
        command('paint', 1, palette=0)
        open_menu()
        frame = pixels('restored-repaint', second, 0)
        assert not frame['viewport']['minimized']
        record('the restored XWayland window supplies new pixels after its Wayland surface is replaced', **frame)
        desk.send('key', 'Escape')
        wait(lambda: menu() is None, 'restored window menu closes')
        activate_window_menu(desk.control, run, second['id'], desk.send, operation='minimize')
        wait(lambda: (w := windows().get(second['title'])) and w['minimized'] and not has_buffer(w),
             'restored XWayland window is minimized again')
        open_menu()
        frame = pixels('minimized-again', second, 0)
        assert frame['viewport']['minimized']
        command('close', 1)
        wait(lambda: second['title'] not in windows() and not state().get('dock_thumbnail'),
             'withdrawn minimized XWayland window retires its retained preview')
        record('a second minimization captures the new pixels, and close removes the retained preview', **frame)


def exercise_compact(base, desk, record, result):
    # Leave four offscreen targets even when eleven compact rows fit.
    count = 16
    app_id = 'org.luma.LauncherProbe'
    desktop_id = app_id+'.desktop'
    install_fixture_entry(base/'profile/data', desktop_id, 'Window Menu Probe',
                          [ROOT/'.local/venv/bin/python', ROOT/'tests/clients/launcher_probe.py'],
                          visible=True, app_ids=[app_id])

    def resize(width, height):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                       env=desk.env, check=True, timeout=5)
        def presented():
            outputs = desk.state()['outputs']
            tray = dock()
            if len(outputs) != 2 or (outputs[0]['width'], outputs[0]['height']) != (width//2, height) or not tray:
                return False
            area_width = ui()['dock_area']['width']
            return (tray['buffer']['width'] == bottom_dock_width(desk.state(), width // 2)
                    and (area_width >= 120 if width == 1280 else 0 < area_width < 120))
        wait(presented, 'the private output and the real Dock hitboxes settle after resizing')

    def ui():
        return helpers.read(desk.run/'shell-state.json')['switcher_ui']

    def dock():
        return next((row for row in desk.state()['windows'] if row.get('shell_panel') == 'dock'
                     and row['visible'] and row['buffer']), None)

    def popup():
        return desk.control.request('metrics').get('shell_popup_geometry')

    def windows():
        return [row for row in desk.state()['windows'] if row['pid'] == first['pid'] and row['mapped']]

    def focused_menu():
        return next((row for row in ui()['window_menus'] if row['application'] == application
                     and row['visible'] and row['native_focused']), None)

    def menu():
        row = focused_menu()
        return row if row and len(row['items']) == count else None

    def open_menu():
        def target():
            state = ui()
            entry = next((row for row in state['dock_buttons'] if row['application'] == application
                          and row['window_count'] == count), None)
            if not entry:
                return None
            chooser = 'chooser:' + entry['key'].split(':', 1)[1]
            button = next((control['geometry'] for control in state['dock_controls']
                           if control['key'] == chooser and control['in_view']), None)
            if not button:
                # The default pins can put this fixture
                # outside the 320px output's initial viewport.
                area = state['dock_area']
                scroll = state['dock_scroll']
                if not scroll['moving'] and scroll['position'] < scroll['content_width'] - scroll['viewport_width']:
                    desk.send('mousemove', *desk.hit_point(dock(), area), 'click', 5)
                return None
            grip = entry['pin_grip']
            left = max(button['x'], grip['x'] + grip['width']) if grip['visible'] else button['x']
            right = button['x'] + button['width']
            if left < right:
                return ((left + right) / 2, button['y'] + button['height'] / 2)

        x, y = wait(target, 'the real activation area for the Dock entry with all its windows')
        tray = wait(dock, 'the actual Dock is visible')
        offset = tray['geometry_offset']
        desk.send('mousemove', round(tray['x'] - offset['x'] + x),
                  round(tray['y'] - offset['y'] + y), 'click', 1)
        opened = wait(lambda: row if (row := menu()) and row['items'][0]['focused'] else None,
                      'the native Dock window menu focuses its first actual row')

        # This 16-window fixture has room for the preview at both sizes.
        # Check its actual location before using the first two row positions.
        observation = dict(opening=opened['opening'])
        result.setdefault('initial_rows', []).append(observation)

        def presented_rows():
            row, box, tray = menu(), popup(), dock()
            if not row or row['opening'] != opened['opening'] or not box or not tray:
                return None
            page = row['desktop_action_toggle'].get('pageHeight')
            if page is not None and round(page) != box['height']:
                return None
            preview = desk.state().get('dock_thumbnail')
            first, second = row['items'][:2]
            observation.update(popup=box, preview=preview, windows=[first['window'], second['window']])
            if (not first['focused'] or not row['thumbnail_enabled'] or not preview
                    or str(preview['window']) != first['window']):
                return None
            points = [window_control_point(item, tray, box, 1, below_preview=preview)
                      if item['in_view'] else None for item in (first, second)]
            observation['points'] = points
            if all(points) and points[0][1] < points[1][1]:
                return row

        return wait(presented_rows, 'the original window menu presents both initial rows below its preview')

    def bounds(label, width):
        def fitted():
            box, tray = popup(), dock()
            if box and tray:
                result['compact_bounds'][label] = dict(popup=box, dock_top=tray['y'])
                if (0 <= box['x'] < box['x']+box['width'] <= width
                        and 28 <= box['y'] < box['y']+box['height'] <= tray['y']):
                    return box
        return wait(fitted, label, 4)

    def verify_pages(opened, *, hold_return=False, preview=False):
        def selected(index):
            def focused():
                row = menu()
                if row:
                    result['last_page_observed'] = dict(expected=index, index=row['current_index'],
                                                        opening=row['opening'])
                    item = row['items'][index]
                    if row['opening'] == opened['opening'] and item['focused'] and item['in_view']:
                        return item
            return wait(focused, f'the unchanged window menu focuses visible row {index}')

        selected(0)
        first_page = menu()['items']
        step = next((item['index'] for item in first_page if not item['in_view']), len(first_page))
        assert step > 0
        last = len(first_page) - 1
        desk.send('key', 'Page_Up')
        if hold_return:
            desk.send('keydown', 'Return')
        try:
            desk.send('key', 'Page_Down')
            target = selected(min(step, last))
        finally:
            if hold_return:
                desk.send('keyup', 'Return')
        if preview:
            wait(lambda: str((desk.state().get('dock_thumbnail') or {}).get('window')) == target['window'],
                 'the live preview follows the paged window')

        visited = [0, target['index']]
        while visited[-1] < last:
            desk.send('key', 'Page_Down')
            visited.append(selected(min(last, visited[-1] + step))['index'])
        desk.send('key', 'Page_Down')
        desk.send('key', 'Page_Up')
        visited.append(selected(max(0, last - step))['index'])
        while visited[-1] > 0:
            desk.send('key', 'Page_Up')
            visited.append(selected(max(0, visited[-1] - step))['index'])
        desk.send('key', 'Page_Up')
        desk.send('key', 'Page_Down')
        selected(min(step, last))
        desk.send('key', 'Home')
        selected(0)
        record('Page Up and Page Down follow the visible window rows and stop at both ends',
               step=step, visited=visited, retired_confirmation=hold_return, live_preview_checked=preview)

    resize(1280, 800)
    first = desk.open_app('Window Menu Probe', app_id, desktop_id=desktop_id)
    launch = wait(lambda: next((row for row in helpers.read(desk.run/'application-service-state.json')['launches']
                                if row['desktop_id'] == desktop_id and row['pid'] == first['pid']), None),
                  'the application service owns the fixture process')
    command_path = desk.run/'applications'/launch['instance']/'command.json'
    for index in range(1, count):
        staged = command_path.with_suffix('.tmp')
        staged.write_text(json.dumps(dict(sequence=index, command='new_window')))
        staged.replace(command_path)
        wait(lambda: len(windows()) == index+1 and any(
            row['title'] == f'Luma Launcher Probe {index}' and row['buffer'] for row in windows()),
            'the next real window maps and draws a buffer')
    application = wait(lambda: next((row['application'] for row in windows() if row['id'] == first['id']
                                     and row['application']), None), 'the real windows belong to the same application')

    resize(640, 480)
    opened = open_menu()
    compact = bounds('compact', 320)
    tray = dock()
    record('the native Dock window menu fits above the Dock on the primary', **result['compact_bounds']['compact'])

    second = opened['items'][1]
    x, y = result['initial_rows'][-1]['points'][1]
    assert result['initial_rows'][-1]['popup'] == compact
    desk.send('mousemove', x-8, y, 'mousemove', x, y)

    def selected_row():
        row = menu()
        if not row:
            return False
        result['motion_selection'] = dict(point=[x, y], opening=row['opening'], index=row['current_index'],
                                          target=second['window'], focused=[r['window'] for r in row['items'] if r['focused']])
        return (row['opening'] == opened['opening'] and row['items'][1]['window'] == second['window']
                and row['items'][1]['focused'])

    wait(selected_row, 'real native motion selects the actual row')
    desk.send('key', 'Up')
    wait(lambda: (row := menu()) and row['items'][0]['focused'],
         'keyboard control returns to the first row with the pointer still in the list')
    record('real pointer motion and keyboard input each select the intended original row')
    verify_pages(menu(), hold_return=True)

    def select_row(index):
        for step in range(1, index+1):
            desk.send('key', 'Down')
            def focused():
                row = menu()
                if row:
                    result['last_selection_observed'] = dict(
                        expected=step, index=row['current_index'],
                        focused=[item['index'] for item in row['items'] if item['focused']])
                    if row['items'][step]['focused']:
                        return row['items'][step]
            wait(focused, f'real keyboard focus advances to row {step}')
        return wait(lambda: item if (item := menu()['items'][index])['in_view'] else None,
                    'the focused row fits in both viewports')

    opening = menu()['opening']
    select_row(2)
    desk.send('keydown', 'Return')
    try:
        desk.send('key', 'End')
        wait(lambda: (row := menu()) and row['items'][-1]['focused'] and row['items'][-1]['in_view'],
             'End focuses and reveals the last real window while Return is held')
    finally:
        desk.send('keyup', 'Return')
    desk.send('key', 'Home')
    wait(lambda: (row := menu()) and row['opening'] == opening
         and row['items'][0]['focused'] and row['items'][0]['in_view'],
         'Home returns to the first row in the same menu after the stale release')
    desk.send('key', 'End')
    last = wait(lambda: (row := menu()) and row['opening'] == opening and
                (item := row['items'][-1])['focused'] and item['in_view'] and item,
                'End reveals the original last window again')
    record('Home and End reveal the first and last windows without triggering the held confirmation')
    rect = last['geometry']
    assert compact['y'] <= tray['y']+rect['y'] <= compact['y']+compact['height']-rect['height'], last
    assert not any(str(row['id']) == last['window'] and row['active'] for row in windows())
    if not desk.remote:
        shot = desk.run/'compact-window-menu.png'
        capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
        result['compact_screenshot'] = str(shot.relative_to(ROOT))
    if desk.remote:
        desk.send('key', 'KP_Enter')
    else:
        desk.click(tray, rect)
    wait(lambda: not popup() and any(str(row['id']) == last['window'] and row['active'] for row in windows()),
         'the final visible row activates its exact window')
    record('the last scrolled row activates the original window',
           window=last['window'], confirmation='KP_Enter' if desk.remote else 'click')

    current = open_menu()
    index = next(item['index'] for item in current['items'] if item['window'] == last['window'])
    select_row(index)

    def focused_action(key, operation):
        desk.send('key', key)
        action = wait(lambda: next((item for item in (menu() or {}).get('state_controls', [])
                                   if item['operation'] == operation and item['focused'] and item['in_view']), None),
                      f'{key} focuses the visible {operation} action')
        assert action['window'] == last['window']

    focused_action('Tab', 'minimize')
    desk.send('key', 'Page_Down')
    wait(lambda: (row := menu()) and row['items'][-1]['focused'] and row['items'][-1]['in_view'],
         'paging from the action grid at the lower limit returns to its selected window')
    focused_action('Tab', 'minimize')
    desk.send('key', 'Home')
    wait(lambda: (row := menu()) and row['items'][0]['focused'] and row['items'][0]['in_view'],
         'Home returns from the action grid to the first window')
    select_row(index)
    focused_action('Tab', 'minimize')
    desk.send('key', 'shift+Tab')
    wait(lambda: (row := menu()) and row['items'][index]['focused'] and row['items'][index]['in_view'],
         'reverse Tab returns to the last visible window row')
    focused_action('Right', 'minimize')
    operations = [item['operation'] for item in menu()['state_controls']
                  if item['visible'] and item['geometry']['enabled']]
    assert operations[:2] == ['minimize', 'maximize']
    for operation in operations[1:]:
        focused_action('Tab', operation)
    desk.send('key', 'Tab')
    wait(lambda: (row := menu()) and row.get('options_action', row['pin_action'])['focused'] and row.get('options_action', row['pin_action'])['in_view'],
         'Tab leaves the action grid and reveals pin preferences')
    for operation in reversed(operations[1:]):
        focused_action('shift+Tab', operation)
    record('forward and reverse Tab traverse scrolled window rows, state actions and the pin control',
           window=last['window'], operations=operations)
    desk.send('key', 'Return')
    wait(lambda: not popup() and any(str(row['id']) == last['window'] and row['maximized']
                                     and not row['layout_pending'] for row in windows()),
         'the same window fills the compact work area')
    record('the compact action grid can fill the selected original window', window=last['window'])

    resize(1280, 800)
    wide = open_menu()
    assert bounds('expanded', 640)['width'] == 280
    wait(lambda: str((desk.state().get('dock_thumbnail') or {}).get('window')) == wide['items'][0]['window'],
         'the original preview returns at the larger size')
    verify_pages(wide, preview=True)
    desk.send('key', 'Escape')
    wait(lambda: not popup() and any(str(row['id']) == last['window'] and row['active'] for row in windows()),
         'Escape returns focus to the original window')
    record('the wide window menu restores the preview and Escape returns focus')

    resize(640, 480)
    opened = open_menu()
    initial_rows = opened['items']
    page_size = sum(item['in_view'] for item in initial_rows)
    assert 2 <= page_size <= count - 4, page_size
    select_row(page_size + 2)
    first_visible = next(item for item in menu()['items'] if item['in_view'])
    assert first_visible['index'] >= 2, first_visible
    for _ in range(page_size + 2 - first_visible['index']):
        desk.send('key', 'Up')
    survivor = wait(lambda: (row := menu()) and (item := row['items'][first_visible['index']])['focused']
                    and item['in_view'] and item, 'the first visible row holds keyboard focus')
    removed = {item['window'] for item in initial_rows[:2]}
    staged = command_path.with_suffix('.tmp')
    staged.write_text(json.dumps(dict(sequence=count, command='hide_windows', indices=[0, 1])))
    staged.replace(command_path)

    def revealed_survivor():
        row = focused_menu()
        if not row or len(row['items']) != count - len(removed):
            return None
        item = next(item for item in row['items'] if item['window'] == survivor['window'])
        result['live_removal_observed'] = dict(opening=row['opening'], window=item['window'],
                                              focused=item['focused'], in_view=item['in_view'],
                                              index=item['index'])
        assert row['opening'] == opened['opening']
        assert not removed.intersection(item['window'] for item in row['items'])
        return item if item['focused'] and item['in_view'] else None

    revealed = wait(revealed_survivor, 'the same focused window stays in view after earlier rows close')
    assert revealed['index'] == survivor['index'] - len(removed)
    desk.send('key', 'Return')
    wait(lambda: not popup() and any(str(row['id']) == survivor['window'] and row['active'] for row in windows()),
         'Return activates the surviving window by identity')
    record('the compact menu keeps the focused window visible and activates it after earlier windows close',
           window=survivor['window'], previous_index=survivor['index'], new_index=revealed['index'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sibling-exit', action='store_true', help='hold Return while a sibling window closes')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--xwayland', action='store_true')
    parser.add_argument('--dual-output', action='store_true')
    parser.add_argument('--with-material', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--compact-menu', action='store_true', help='exercise a large Wayland window menu on a compact dual output')
    parser.add_argument('--minimized-strip', action='store_true', help='verify visible thumbnails of separate minimized Dock entries')
    parser.add_argument('--card-app-icon', action='store_true',
                        help='check the painted app icon alongside a live minimized thumbnail')
    parser.add_argument('--launch-handoff', choices=('dock', 'unsupported'),
                        help='hold Super across the real first map of the XWayland fixture')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.sibling_exit and (args.compact_menu or args.minimized_strip or args.dual_output or args.xwayland):
        parser.error('--sibling-exit uses the single-output Wayland window pair')
    if args.compact_menu and (args.xwayland or args.dual_output):
        parser.error('--compact-menu supplies its own Wayland dual-output fixture')
    if args.minimized_strip and (args.compact_menu or args.dual_output):
        parser.error('--minimized-strip uses a single output')
    if args.card_app_icon and not args.minimized_strip:
        parser.error('--card-app-icon requires --minimized-strip')
    if args.launch_handoff and not (args.minimized_strip and args.xwayland):
        parser.error('--launch-handoff requires --minimized-strip and --xwayland')
    product, launcher, manifest = ROOT, None, None
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, manifest = releases.validate(name)
        launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
    profile = manifest['profile'] if manifest else args.profile
    base = ROOT/'.local/verification'/f'dock-thumbnails-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    harness = [Path(__file__), ROOT/'tests/clients/dock_thumbnail_probe.py', ROOT/'tests/clients/launcher_probe.py',
               ROOT/'scripts/validation_dock.py', ROOT/'scripts/capture.py']
    sources = [product/'shell'/name for name in ('Shell.qml', 'WorkspaceMenu.qml', 'main.py', 'popup_authority.py')]
    sources.extend(sorted((product/'crates/luma-compositor/src').rglob('*.rs')))
    result = dict(passed=False, checks=[], source_sha256={
        **{str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in harness},
        **{str(path.relative_to(product)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources},
    },
        input_mode='authenticated RFB' if args.remote_input else 'native XTEST',
        window_backend='x11' if args.xwayland else 'wayland', dual_output=args.dual_output,
        with_material=args.with_material, compact_menu=args.compact_menu,
        minimized_strip=args.minimized_strip, launch_handoff=args.launch_handoff,
        card_app_icon=args.card_app_icon, compact_bounds={})
    if manifest:
        result['bundle'] = manifest

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    try:
        flags = ['--profile', profile]
        if args.xwayland:
            flags += ['--with-x11']
        if args.dual_output or args.compact_menu:
            flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.25' if args.compact_menu else '1.5']
            if not args.remote_input:
                flags += ['--max-output-size', '3200x2400']
        if args.with_material or args.minimized_strip:
            with closing(SessionProfile(base/'profile')) as session_profile:
                config = session_profile.path/'config/luma'
                config.mkdir(mode=0o700)
                appearance = dict(version=1, scheme='light', translucent_dock=args.with_material,
                                  translucent_popups=args.with_material)
                if args.with_material:
                    # A known midtone keeps the tint probe independent of the default landscape.
                    wallpaper = config.parent/'wallpaper.png'
                    Image.new('RGB', (1280, 800), (130, 94, 60)).save(wallpaper)
                    wallpaper.chmod(0o600)
                if args.minimized_strip:
                    appearance.update(dock_separate_minimized=True, reduce_motion=True,
                                      dock_position='right' if args.remote_input else 'bottom')
                (config/'appearance.json').write_text(json.dumps(appearance) + '\n')
        with helpers.launch(run, home, base/'profile', remote=args.remote_input, demo=False,
                            session_root=product, launcher=launcher, extra_args=flags) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            if manifest:
                core = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
                shell_root = Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True)
                assert core == product/'target'/profile/'luma-compositor' and shell_root == product
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                try:
                    if args.with_material:
                        def visible_material():
                            state = desk.state()
                            dock = next((w for w in state['windows']
                                         if w['shell_panel'] == 'dock' and has_buffer(w)), None)
                            if not dock:
                                return None
                            scale = state['outputs'][0]['scale']
                            point = round((dock['x']+dock['width']/2)*scale), round((dock['y']+8)*scale)
                            image = capture(session['display'], session['xauthority'],
                                            run/'translucent-dock.png', session['host_window'])
                            pixel = image.getpixel(point)
                            return pixel if 140 <= pixel[0] < 207 and pixel[0] > pixel[2]+18 else None
                        record('saved Dock material is visibly active before opening the menu',
                               pixel=wait(visible_material, 'painted translucent Dock at startup'))
                    if args.compact_menu:
                        exercise_compact(base, desk, record, result)
                    else:
                        exercise(base, run, desk, record, result['window_backend'],
                                 args.dual_output, minimized_strip=args.minimized_strip,
                                 launch_handoff=args.launch_handoff, card_app_icon=args.card_app_icon,
                                 sibling_exit=args.sibling_exit, large_previews=not manifest,
                                 application_actions=not manifest or 'minimize_application' in (product/'shell/Shell.qml').read_text())
                finally:
                    if desk.remote:
                        desk.remote.close(control)
        assert [path_identity(path) for path in references] == before
        if manifest:
            assert releases.validate(name) == (product, manifest)
        record('isolated session retires and reference display identity remains intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error) or repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
