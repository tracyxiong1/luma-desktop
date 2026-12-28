#!/usr/bin/env python3
"""Verify the session's recently closed Dock apps through live desktop input."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import signal
import tempfile
import time

from PIL import Image, ImageColor

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu, side_dock_height, open_dock_options
from validation_remote import RemoteInput
from validation_shell_supervision import presented_shell, send_owned


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
APP_ID = 'org.luma.LauncherProbe'
SETTINGS = 'org.luma.Settings'
ENTRIES = tuple(f'org.luma.RecentDockProbe{number}.desktop' for number in range(1, 5))
HEADLESS = 'org.luma.RecentDockHeadless.desktop'


def recent_target(desk, desktop_id):
    state = SESSION['read'](desk.run/'shell-state.json')
    row = next((row for row in state.get('dock_applications', [])
                if row['desktop_id'] == desktop_id and row['recent']), None)
    if not row:
        return None
    controls = state.get('switcher_ui', {}).get('dock_controls', [])
    button = next((item['geometry'] for item in controls
                   if item['key'] == f'application:{row["id"]}' and item['in_view']), None)
    dock = next((item for item in desk.state()['windows'] if item['shell_panel'] == 'dock'
                 and item['visible'] and item['buffer']), None)
    ui = state.get('switcher_ui', {})
    if not dock or not button or dock.get('layout_pending'):
        return None
    if 'dock_width' in ui and (ui['dock_width'], ui['dock_height']) != (dock['width'], dock['height']):
        return None
    return row, button, dock


def reopen_files_placement(desk, profile, record):
    placement = runpy.run_path(str(ROOT/'scripts/verify-window-placement.py'))
    desktops = placement['workspace']
    files_id = 'org.luma.Files.desktop'
    state_log = desk.run/'shell-state.json'

    def ui():
        return SESSION['read'](state_log).get('switcher_ui', {})

    wait(lambda: presented_shell(desk.control, desk.run), 'the initial Dock is presented')
    desk.send('key', 'Super_L+F6')
    wait(lambda: desk.state()['dock_keyboard']['active'] and ui().get('dock_focus') == 'launcher',
         'the Dock keyboard session focuses Launcher')
    desk.send('key', 'space')
    wait(lambda: ui().get('catalog_popup_native_focused'), 'the keyboard opens the actual Launcher')
    desk.send('type', '--clearmodifiers', '--', files_id)
    wait(lambda: ui().get('catalog_actions', {}).get('result_desktop_id') == files_id, 'Launcher selects Files')
    desk.send('key', 'Return')
    original = wait(lambda: desk.window('org.luma.Files'), 'Launcher starts Files')
    workspace = original['workspace']
    path = profile/'state/window-placements.json'
    area = desk.state()['outputs'][0]['work_area']

    def move_and_close(window, dx, dy):
        x, y, width, height = placement['rect'](window)
        preferred = [x+dx, y+dy, width, height]
        title = wait(lambda: placement['diagnostic'](desk).get('chrome', {}).get('drag'), 'the Files titlebar is presented')
        placement['drag'](desk, title, dx, dy, window=window)
        wait(lambda: (moved := placement['current'](desk)) and moved['id'] == window['id']
             and placement['rect'](moved) == preferred, 'the original Files window moves through its actual titlebar')
        saved = placement['saved'](desk, path, lambda p: str(p['workspace']) == workspace
                                   and placement['rect'](p) == preferred)
        wait(lambda: any(item['desktop_id'] == files_id and window['id'] in item['window_ids']
                         for item in SESSION['read'](state_log).get('launches', [])),
             'the worker observes the managed Files window')
        desk.send('key', 'ctrl+q')
        wait(lambda: not placement['current'](desk), 'Files closes its original window')
        wait(lambda: recent_target(desk, files_id), 'Files appears as a recently closed app')
        return saved

    def reopen(old_id, expected):
        _, button, dock = wait(lambda: recent_target(desk, files_id), 'the recent target is available on the other workspace')
        desk.click(dock, button)
        restored = wait(lambda: new if (new := placement['current'](desk)) and new['active']
                        and desk.state()['workspaces']['active'] == workspace else None,
                        'the recent launch activates Files on the saved workspace')
        assert restored['id'] != old_id and restored['workspace'] == workspace
        assert placement['rect'](restored) == expected, (placement['rect'](restored), expected)
        return restored

    saved = move_and_close(original, 73, 21)
    x, y, width, height = placement['rect'](saved)
    fitted = [max(area['x'], min(x, area['x']+area['width']-width)),
              max(area['y'], min(y, area['y']+area['height']-height)), width, height]
    assert fitted != placement['rect'](saved)
    desktops.choose(desk, 'New Desktop')
    other = wait(lambda: active if (active := desk.state()['workspaces']['active']) != workspace else None,
                 'the actual desktops menu selects the new workspace')
    restored = reopen(original['id'], fitted)
    placement['saved'](desk, path, lambda current: current == saved)
    record('a recent launch returns to the saved workspace and fits an off-edge rectangle without replacing the preference',
           origin_workspace=workspace, launch_workspace=other, saved=saved, fitted=fitted)

    saved = move_and_close(restored, -73, -21)
    desktops.choose(desk, f'Switch to Desktop {other}')
    wait(lambda: desk.state()['workspaces']['active'] == other, 'the other workspace is active again')
    reopened = reopen(restored['id'], placement['rect'](saved))
    record('a recent launch restores the exact floating geometry when the saved rectangle fits',
           origin_workspace=workspace, launch_workspace=other, saved=saved,
           original_window=restored['id'], reopened_window=reopened['id'])


def exercise(desk, preferences, pin_file, record, *, dock_position, separator_color, separate_preview, preview_scale):
    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def rows():
        return shell().get('dock_applications', [])

    def recents():
        return [row['desktop_id'] for row in rows() if row['recent']]

    def view():
        return shell().get('switcher_ui', {})

    def separators():
        return [row for row in view().get('dock_buttons', []) if row.get('recent_separator', {}).get('visible')]

    def window_for(desktop_id):
        state = desk.state()
        matches = {app['id'] for app in state['applications'] if app['desktop_id'] == desktop_id}
        return next((window for window in state['windows'] if window['application'] in matches
                     and window['visible'] and window['mapped'] and window['buffer']), None)

    def launch(desktop_id):
        desk.request_app(desktop_id)
        return wait(lambda: window_for(desktop_id), f'{desktop_id} opens its managed window')

    def quit_app(desktop_id, window):
        wait(lambda: (current := window_for(desktop_id)) and current['id'] == window['id'] and current['active'],
             'the intended window has actual input focus')
        wait(lambda: any(item['desktop_id'] == desktop_id and window['id'] in item['window_ids']
                         for item in shell().get('launches', [])), 'the application service observes the mapped window')
        desk.send('key', 'ctrl+q')
        wait(lambda: not window_for(desktop_id) and any(item['desktop_id'] == desktop_id and item['state'] == 'exited'
             for item in shell().get('launches', [])), f'{desktop_id} exits normally')

    def settings():
        return SESSION['read'](desk.run/'display-settings.json').get('ui', {})

    def toggle(expected):
        desk.control_click('display-settings.json', SETTINGS, 'appearance')
        wait(lambda: settings().get('section') == 'appearance', 'Appearance is presented')
        for _ in range(20):
            state = wait(lambda: value if not (value := settings()).get('scrolling') else None,
                         'Appearance stops scrolling')
            button, viewport = state['dock_recent_apps_control'], state['viewport']
            window = desk.window(SETTINGS)
            if viewport['y'] <= button['y'] and button['y']+button['height'] <= viewport['y']+viewport['height']:
                desk.click(window, button)
                break
            step = 4 if button['y'] < viewport['y'] else 5
            offset, scale = window['geometry_offset'], desk.state()['outputs'][0]['scale']
            desk.send('mousemove', round((window['x']-offset['x']+viewport['x']+viewport['width']/2)*scale),
                      round((window['y']-offset['y']+viewport['y']+viewport['height']/2)*scale), 'click', step)
            wait(lambda: settings()['content_y'] != state['content_y'], 'Appearance scrolls toward the Dock option')
        else:
            raise AssertionError('The Dock option is clipped')
        wait(lambda: settings()['dock_recent_apps'] is expected
             and SESSION['read'](preferences).get('dock_recent_apps', False) is expected,
             'the visible option applies and saves its value')

    wait(lambda: presented_shell(desk.control, desk.run), 'the initial Dock is presented')
    assert not separators()
    first=launch(ENTRIES[0])
    quit_app(ENTRIES[0], first)
    assert not recents() and 'dock_recent_apps' not in SESSION['read'](preferences)
    desk.open_app('System Settings', SETTINGS)
    toggle(True)
    wait(lambda: recents() == [ENTRIES[0]], 'the closed app is shown after enabling the option')
    record('older profiles default to off and the real Appearance control reveals the closed app')

    for desktop_id in ENTRIES[1:]:
        quit_app(desktop_id, launch(desktop_id))
    latest = list(reversed(ENTRIES[-3:]))
    wait(lambda: recents() == latest, 'only the last three closed apps appear, newest first')
    assert [row['desktop_id'] for row in rows()[-3:]] == latest
    side = dock_position != 'bottom'

    if separate_preview:
        settings_id = desk.window(SETTINGS)['id']
        preview_key = f'minimized:{settings_id}'

        def preview_control():
            return next((item for item in view()['dock_controls']
                         if item['key'] == preview_key and item['in_view']), None)

        if not side:
            activate_window_menu(desk.control, desk.run, settings_id, desk.send, operation='minimize')
            wait(lambda: preview_control() and recent_target(desk, latest[0]),
                 'the Settings preview and the first recent app fit in the same Dock')

    # A no-window launch temporarily adds one icon before the recent group.
    # The row model can shrink a frame before its panel. Track that geometry
    # as well as the final, clickable divider.
    layouts = []

    def track_divider():
        state = shell()
        ui = state.get('switcher_ui', {})
        buttons = ui.get('dock_buttons', [])
        if dock_position == 'bottom' and len(buttons) == 4:
            item = buttons[1]
            marker = item['recent_separator']
            if item['desktop_id'] == latest[0] and marker['visible']:
                sample = [ui['dock_width'], marker['x'], item['geometry']['width']]
                if separate_preview:
                    card = next(control for control in ui['dock_controls'] if control['key'] == preview_key)
                    assert card['in_view'], card
                    sample.extend([card['geometry']['x'], card['geometry']['width']])
                if not layouts or layouts[-1] != sample:
                    layouts.append(sample)
        return state

    track_divider()
    desk.request_app(HEADLESS)
    # Sample faster than the default 50 ms polling interval so a short
    # mismatch between the Shell and the panel has a chance to be observed.
    deadline = time.monotonic() + 15
    while True:
        snapshot = track_divider()
        if any(item['desktop_id'] == HEADLESS and item['state'] == 'exited'
               for item in snapshot.get('launches', [])):
            if len(snapshot['switcher_ui']['dock_buttons']) == 4:
                break
        assert time.monotonic() < deadline, layouts
        time.sleep(.005)
    assert recents() == latest
    record('four real windowed app exits are deduplicated and bounded; a headless exit leaves the order intact', order=latest)

    def first_recent_divider(expected):
        def sole_divider():
            matches = separators()
            if len(matches) == 1 and matches[0]['desktop_id'] == expected:
                return matches[0]
            return None

        return wait(sole_divider, 'the only visible separator precedes the first recent app')

    divider = first_recent_divider(latest[0])
    ordered = view()['dock_buttons']
    divider_index = next(i for i, row in enumerate(ordered) if row['key'] == divider['key'])
    previous = ordered[divider_index - 1]
    axis, extent = ('x', 'width') if dock_position == 'bottom' else ('y', 'height')
    divider_box = divider['recent_separator']
    assert divider_index > 0
    assert previous['geometry'][axis] + previous['geometry'][extent] <= divider_box[axis]
    assert divider_box[axis] + divider_box[extent] <= divider['geometry'][axis]
    scale = desk.state()['outputs'][0]['scale']

    def separator_pixels():
        # The Dock can still resize after the last application exits.
        target = recent_target(desk, latest[0])
        if not target:
            return None
        dock = target[2]
        current = view()
        item = next((row for row in current['dock_buttons'] if row['key'] == divider['key']), None)
        if not item or not item['recent_separator']['visible']:
            return None
        box = item['recent_separator']
        offset = dock['geometry_offset']
        left = dock['x'] - offset['x'] + box['x']
        top = dock['y'] - offset['y'] + box['y']
        bounds = (round(left * scale), round(top * scale),
                  round((left + box['width']) * scale), round((top + box['height']) * scale))
        frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        region = frame.crop(bounds)
        if separator_color is None:
            if axis == 'y':
                region = region.transpose(Image.Transpose.TRANSPOSE)
            assert region.width == 2, bounds
            contrasts = [region.getpixel((1, i))[0] - region.getpixel((0, i))[0]
                         for i in range(region.height)]
            if axis == 'y':
                contrasts = [-value for value in contrasts]
            middle = contrasts[len(contrasts)//2]
            if middle > 35 and max(contrasts[0], contrasts[-1]) < middle / 2:
                frame.save(desk.run/'recent-divider.png')
                return sum(value > 35 for value in contrasts), bounds, dock, box
            return None
        matching = sum(max(abs(channel - expected) for channel, expected in zip(pixel, separator_color)) <= 4
                       for pixel in (region.getpixel((x, y)) for y in range(region.height) for x in range(region.width)))
        return (matching, bounds, dock, box) if matching >= max(region.size) // 2 else None

    pixels, bounds, dock, divider_box = wait(separator_pixels, 'the separator is rendered at the group boundary')
    if dock_position == 'bottom':
        track_divider()
        record('recent divider geometry during row retirement', layouts=layouts)
        assert layouts and all(entry[1:] == layouts[0][1:] for entry in layouts), layouts
    work_area = desk.state()['outputs'][0]['work_area']
    # Check every painted pixel across the divider, including the edge next
    # to the first recent app. An accidental launch can arrive after mouse-up.
    before = {entry['instance'] for entry in shell()['launches']}
    x0, y0, x1, y1 = bounds
    points = ([(x, (y0+y1)//2) for x in range(x0, x1)] if axis == 'x'
              else [((x0+x1)//2, y) for y in range(y0, y1)])
    for point in points:
        desk.send('mousemove', *point, 'mousedown', 1)
        try:
            time.sleep(0.15)
            depressed = [row['key'] for row in view()['dock_buttons'] if row.get('down')]
            assert not depressed, (point, depressed)
        finally:
            desk.send('mouseup', 1)
    deadline = time.monotonic() + 0.5
    while True:
        launches = {entry['instance'] for entry in shell()['launches']}
        assert launches <= before and recents() == latest, (points, before, launches, recents())
        if time.monotonic() >= deadline:
            break
        time.sleep(0.025)
    assert desk.state()['outputs'][0]['work_area'] == work_area
    assert not any(window_for(entry) for entry in latest)
    for point in points:
        desk.send('mousemove', *point, 'click', 3)
        deadline = time.monotonic() + 0.3
        while True:
            opened = [m for m in view()['window_menus'] if m['visible']]
            assert not opened, (point, opened)
            if time.monotonic() >= deadline:
                break
            time.sleep(0.025)
    record('right-clicking the divider does not open an adjacent application menu', points=points)
    desk.send('key', 'Super_L+F6')
    wait(lambda: desk.state()['dock_keyboard']['active'] and view().get('dock_focus') == 'launcher',
         'keyboard navigation enters the Dock')
    step = 'Right' if dock_position == 'bottom' else 'Down'
    for control in view()['dock_controls'][1:]:
        desk.send('key', step)
        wait(lambda: view().get('dock_focus') == control['key'], 'focus advances to the next Dock control')
        if control['key'] == divider['key']:
            break
    assert view().get('dock_focus') == divider['key']
    desk.send('key', 'Escape')
    wait(lambda: not desk.state()['dock_keyboard']['active'], 'Escape returns from the Dock')
    record('the rendered divider fits between groups and does not become a pointer or keyboard target',
           position=dock_position, pixels=pixels, scale=scale, bounds=bounds)

    next_recent = ordered[divider_index + 1]
    _, button, dock = wait(lambda: recent_target(desk, latest[0]), 'the first recent app is visible after keyboard navigation')
    offset = dock['geometry_offset']
    desk.send('mousemove', round((dock['x'] - offset['x'] + button['x'] + button['width']/2)*scale),
              round((dock['y'] - offset['y'] + button['y'] + button['height']/2)*scale))

    def magnified_group():
        scales = {row['key']: row['icon_scale'] for row in view()['dock_buttons']}
        return scales if scales[divider['key']] > 1 and scales[next_recent['key']] > 1 else None

    scales = wait(magnified_group, 'hover grows the recent app and the next app in the same group')
    assert scales[previous['key']] == 1
    record('recent-app magnification stays within its group',
           previous_scale=scales[previous['key']], hovered_scale=scales[divider['key']],
           neighbor_scale=scales[next_recent['key']])

    if separate_preview:
        if side:
            # A side Dock may scroll even before the first thumbnail.
            # Finish the divider clicks before changing its visible rows.
            activate_window_menu(desk.control, desk.run, settings_id, desk.send, operation='minimize')
            wait(lambda: any(c['key'] == preview_key for c in view()['dock_controls']), 'Settings has a side preview')
        pitch = desk.state()['dock_icon_pitch']
        restored_width = dock['width'] if side else dock['width'] - pitch
        opened = []

        def preview_layout():
            count = 1 + len(opened)
            # Opening a recent app can reveal another, older entry.
            ui = view()
            expected = restored_width + pitch * (count + len(ui['dock_buttons']) - 4)
            cards = [c for c in ui['dock_controls'] if c['key'].startswith('minimized:')]
            target = recent_target(desk, latest[-1])
            if not target or len(cards) != count or ui['dock_width'] != expected or target[2]['width'] != expected:
                return None
            tools = next(c['geometry'] for c in ui['dock_controls'] if c['key'] == 'apps')
            last = cards[-1]['geometry']
            gap = tools['x'] - last['x'] - last['width']
            return target[2], cards, gap, ui['dock_buttons'][0]['geometry']['width']

        for desktop_id in latest[:2]:
            app = launch(desktop_id)
            opened.append((desktop_id, app))
            activate_window_menu(desk.control, desk.run, app['id'], desk.send, operation='minimize')
            if side:
                wait(lambda: any(c['key'] == f"minimized:{app['id']}" for c in view()['dock_controls']),
                     'the new side preview has been laid out')
                continue
            first_recent_divider(latest[len(opened)])
            panel, cards, gap, app_width = wait(preview_layout, 'the panel expands to include another preview')
            record('the last preview leaves less than half a slot before the next tool',
                   cards=len(cards), gap=gap, app_width=app_width, panel_width=panel['width'])
            assert all(c['in_view'] for c in cards) and 0 < gap < pitch / 2, (cards, gap)

        if desk.remote:
            original_output = desk.state()['outputs'][0]

            def resize(width, height, scale=preview_scale):
                response = desk.remote.configure_output(width, height, scale)
                output = wait(lambda: out if (out := desk.state()['outputs'][0])['presented_configuration_id']
                              == response['configuration_id'] else None, 'the remote output presents the requested dimensions')
                assert output['scale'] == scale and (output['width'], output['height']) == (width, height), output
                assert (output['physical_width'], output['physical_height']) == (width * scale, height * scale), output

            extent = 'height' if side else 'width'

            def narrow_panel(length):
                return next((w for w in desk.state()['windows'] if w['shell_panel'] == 'dock'
                             and w['visible'] and w['buffer'] and not w.get('layout_pending')
                             and w[extent] == view()['dock_'+extent] == length - (60 if side else 32)), None)

            def trailing_card():
                ui = view()
                scroll = ui['dock_scroll']
                cards = [c for c in ui['dock_controls'] if c['key'].startswith('minimized:')]
                if len(cards) != 1 + len(opened) or not cards[-1]['in_view']:
                    return None
                # The model can remove a row before the grid has placed
                # the remaining cards. Check the actual hit target as well.
                axis = 'y' if side else 'x'
                area, last = ui['dock_area'], cards[-1]['geometry']
                content = scroll['content_'+extent]
                viewport = scroll['viewport_'+extent]
                edge = area[axis] + min(content, viewport)
                if (abs(scroll['position'] - max(0, content - viewport)) < .01
                        and abs(last[axis] + last[extent] - edge) < .01):
                    return scroll['position'], cards

            start_width = 720 if pitch < 62 else 800
            # The large side Dock pairs its utilities at 480p, so a
            # 600p starting panel would already have the same row count.
            start_height = 780 if side and pitch > 62 else 600
            resize(start_width, start_height)
            panel = wait(lambda: narrow_panel(start_height if side else start_width), 'the Dock fits the first narrow desktop')
            area = view()['dock_area']
            desk.send('mousemove', *desk.hit_point(panel, area))
            for _ in range(10 if side else 5):
                desk.send('click', 5)
            start, _ = wait(trailing_card, 'the wheel reaches the last window preview')
            resize(640, 480)
            panel = wait(lambda: narrow_panel(480 if side else 640), 'the Dock fits the smaller desktop')
            end, cards = wait(trailing_card, 'the last preview remains visible without another wheel event')
            assert end > start > 0
            record('shrinking the desktop keeps the preview strip at its trailing edge',
                   axis=extent, lengths=[start_height, 480] if side else [start_width, 640], positions=[start, end])

        points = []

        def click_preview(panel, card):
            if not side:
                desk.click(panel, card['geometry'])
                return
            # A retired row changes the model before the next layout pass.
            # Confirm the new last button really moves under the pointer.
            point = desk.hit_point(panel, card['geometry'])
            if not points:
                desk.send('mousemove', *point)
            assert point == desk.remote.position, (points, point, desk.remote.position)
            points.append(dict(key=card['key'], point=point))
            desk.send('click', 1)

        while opened:
            if desk.remote:
                _, cards = wait(trailing_card, 'the remaining preview stays reachable after restoring a window')
            else:
                panel, cards, _, _ = wait(preview_layout, 'the remaining cards fit after each restoration')
            desktop_id, app = opened.pop()
            card = next(c for c in cards if c['key'] == f"minimized:{app['id']}")
            click_preview(panel, card)
            quit_app(desktop_id, app)

        wait(lambda: recents() == latest, 'restoring and closing in reverse order preserves recent order')
        if desk.remote:
            wait(trailing_card, 'the last Settings card is fully visible on the narrow output')
            dock = next(w for w in desk.state()['windows'] if w['shell_panel'] == 'dock' and w['visible'])
        else:
            dock = wait(lambda: target[2] if (target := recent_target(desk, latest[0]))
                        and target[2]['width'] == restored_width + pitch else None, 'the single-preview bounds return')
        preview = wait(preview_control, 'the Settings preview is still visible after the divider clicks')
        click_preview(dock, preview)
        wait(lambda: (item := desk.window(SETTINGS)) and item['id'] == settings_id and item['active']
             and not preview_control(), 'the actual thumbnail restores Settings')
        if side:
            record('three distinct previews restore in turn without moving the pointer', targets=points)
        if desk.remote:
            resize(original_output['width'], original_output['height'], original_output['scale'])
        record('the separate minimized thumbnail remains clickable after a row retires')

    # The first surface after a restart can still be the 520x76 bootstrap
    # buffer. Reopen at the same four-entry geometry the old Shell presented.
    def settled_target():
        target = recent_target(desk, latest[0])
        if separate_preview and target and target[2]["width"] != restored_width:
            return None
        if not target or target[1]['width'] <= 0:
            return None
        state = desk.state()
        if state['dock_items'] != 4:
            return None
        # A side panel keeps the same width while its rows are being
        # restored. Wait for its original height before capturing bounds.
        if side and separate_preview and target[2]['height'] != side_dock_height(
                state, original_output['height'], state['dock_size']):
            return None
        return target

    original = wait(settled_target, 'the four-entry Dock settles before Shell replacement')[2]
    old, _, _, generation = wait(lambda: presented_shell(desk.control, desk.run), 'the original Dock is presented')
    send_owned(old['shell_pid'], signal.SIGKILL)
    replacement, _, _, new_generation = wait(
        lambda: presented_shell(desk.control, desk.run, previous=old['shell_pid']), 'the replacement Dock is presented', 20)
    assert int(new_generation) > int(generation) and replacement['compositor_pid'] == old['compositor_pid']
    wait(lambda: recents() == latest, 'the replacement Dock restores the live session history')
    record('the current session keeps its order across a Shell replacement')

    row, button, dock = wait(lambda: target if (target := settled_target()) and all(
        original[key] == target[2][key] for key in ('x', 'y', 'width', 'height')) else None,
        'the replacement Dock restores its original bounds and shows the newest closed app')
    record('reopen recent entry after Shell replacement', point=desk.hit_point(dock, button),
           button=button, dock_width=dock['width'])
    desk.click(dock, button)
    reopened = wait(lambda: window_for(latest[0]), 'clicking the recent entry opens the original application')
    wait(lambda: latest[0] not in recents() and sum(item['desktop_id'] == latest[0] for item in rows()) == 1,
         'reopening leaves only the running app')
    first_recent_divider(latest[1])
    assert any(item['desktop_id'] == latest[0] and item['id'] == row['id'] for item in rows())
    record('a real click reopens the exact app and keeps its Dock identity without duplication')
    quit_app(latest[0], reopened)

    def choose_recent_action(action):
        row, _, _ = wait(lambda: recent_target(desk, latest[0]), 'the app has a recent Dock entry')
        points = []

        def hovered():
            target = recent_target(desk, latest[0])
            if not target or target[0]['id'] != row['id']:
                return False
            point = desk.hit_point(target[2], target[1])
            if not points or points[-1] != point:
                points.append(point)
                desk.send('mousemove', *point)
                return False
            owner = next((item for item in view()['dock_buttons'] if item['desktop_id'] == latest[0]), None)
            return owner and owner.get('hovered', True)

        wait(hovered, 'the pointer settles on the intended recent application')
        desk.send('click', 3)

        def menu():
            return next((item for item in view().get('window_menus', [])
                         if item['dock_id'] == row['id'] and item['native_focused']), None)

        opened = wait(menu, 'the recent app menu opens')
        pin_key = 'options_action' if 'options_action' in opened else 'pin_action'
        assert opened['open_action']['visible'] and opened[pin_key]['visible']
        if 'truncated' in opened[pin_key]:
            for name in (pin_key, 'open_action'):
                assert not opened[name]['truncated'] and opened[name]['in_view'], opened[name]
            def mapped_bounds():
                geometry = desk.control.request('metrics')['shell_popup_geometry']
                return geometry if geometry['width'] and geometry['height'] == 80 else None

            bounds = wait(mapped_bounds, 'the compositor maps the recent menu buffer')
            assert 168 <= bounds['width'] < 220 and bounds['height'] == 80, bounds
            if dock_position == 'bottom':
                assert abs(bounds['x'] + bounds['width']/2 - points[-1][0]) <= 1, (bounds, points)
            else:
                assert abs(bounds['y'] + bounds['height']/2 - points[-1][1]) <= 1, (bounds, points)
            record('short commands fit a compact recent menu', bounds=bounds)

        def marked():
            return [item['desktop_id'] for item in view()['dock_buttons'] if item.get('icon_opacity', 1) < 1]

        if 'icon_opacity' in view()['dock_buttons'][0]:
            # Move off the Dock entirely to distinguish menu ownership from hover.
            desk.send('mousemove', 640, 200)
            wait(lambda: marked() == [latest[0]] and not any(item['hovered'] for item in view()['dock_buttons']),
                 'only the application owning the menu stays pressed')
            capture(desk.session['display'], desk.session['xauthority'], desk.run/(action+'.png'),
                    desk.session['host_window'])
            record('one right click marks the intended menu owner', action=action, pointer_path=points)
        if action == 'pin_action':
            open_dock_options(desk, menu, opened)
        for _ in range(4):
            current = menu()
            if current and current[action]['focused']:
                break
            desk.send('key', 'Tab')
            wait(lambda: (item := menu()) and any(item[key]['focused'] != current[key]['focused']
                 for key in ('open_action', pin_key)), 'the next menu action gets focus')
        wait(lambda: (item := menu()) and item[action]['focused'], f'{action} has focus')
        desk.send('key', 'Return')
        wait(lambda: not menu() and not marked(), 'closing the menu restores the Dock artwork')

    choose_recent_action('open_action')
    opened = wait(lambda: window_for(latest[0]), 'Open in the original recent menu starts the application')
    assert opened['id'] != reopened['id']
    quit_app(latest[0], opened)
    choose_recent_action('pin_action')
    wait(lambda: rows() and rows()[0]['desktop_id'] == latest[0] and rows()[0]['pinned']
         and latest[0] not in recents(), 'pinning moves the entry to the pinned section')
    assert SESSION['read'](pin_file)['entries'] == [latest[0]]
    record('keyboard Open in the recent-entry menu starts the exact app; Pin leaves only the persistent entry')
    toggle(False)
    wait(lambda: not recents() and rows()[0]['pinned'], 'disabling recents leaves the persistent pin')
    wait(lambda: not separators(), 'the separator disappears when the recent section is hidden')
    record('turning off recent apps hides the session entries and keeps the explicit pin')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--preview-scale', type=float, choices=(1, 1.25, 1.5), default=1,
                        help='output scale for the remote preview scrolling and restore sequence')
    parser.add_argument('--glass', action='store_true')
    parser.add_argument('--separate-preview', action='store_true',
                        help='keep Settings minimized beside the recent apps during row retirement')
    parser.add_argument('--dock-size', choices=('small', 'medium', 'large'))
    parser.add_argument('--dock-position', choices=('bottom', 'left', 'right'), default='right')
    parser.add_argument('--restore-files-position', action='store_true',
                        help='open a recently closed Files window from a different workspace')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE','NAME'))
    args=parser.parse_args()
    if args.preview_scale != 1 and not (args.remote_input and args.separate_preview):
        parser.error('--preview-scale requires --remote-input and --separate-preview')
    if args.separate_preview and (args.restore_files_position or (args.dock_position != 'bottom' and not args.remote_input)):
        parser.error('--separate-preview requires a recent-app layout and --remote-input for side Docks')
    product,bundle,launch=(SESSION['installed_launch'](*args.installed_bundle) if args.installed_bundle
                           else (ROOT,None,SESSION['launch']))
    base=Path(tempfile.mkdtemp(prefix='dock-recent-apps-',dir=ROOT/'.local/verification'))
    print(base,flush=True)
    sources = ['scripts/application_service.py', 'scripts/appearance_preferences.py', 'scripts/appearance.py',
               'shell/main.py', 'shell/Shell.qml', 'settings/Displays.qml']
    if args.restore_files_position:
        sources.extend(['files/main.py', 'crates/luma-compositor/src/window_placement.rs',
                        'crates/luma-compositor/src/window_layout.rs', 'crates/luma-compositor/src/focus.rs'])
    result=dict(passed=False, checks=[], glass=args.glass, remote=args.remote_input, dock_position=args.dock_position,
                restore_files_position=args.restore_files_position, sources={
        name:hashlib.sha256((product/name).read_bytes()).hexdigest() for name in sources})
    if args.separate_preview:
        result['separate_preview'] = True
        result['preview_scale'] = args.preview_scale
    if bundle:
        result['bundle']={key:bundle[key] for key in ('name','commit','payload')}

    def record(message, **details):
        result['checks'].append(dict(message=message,**details))
        print(message,flush=True)

    refs=(Path('/tmp/.X11-unix/X1'),Path('/tmp/.X1-lock'))
    before=tuple(map(path_identity,refs))
    try:
        with tempfile.TemporaryDirectory(prefix='profile-',dir=base) as temporary:
            home,profile=(Path(temporary)/name for name in ('home','profile'))
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            config=profile/'config/luma'
            config.mkdir(mode=0o700)
            preferences,pin_file=(config/name for name in ('appearance.json','dock-pins.json'))
            appearance=dict(version=1,translucent_dock=args.glass,translucent_popups=args.glass,scheme='light',dock_position=args.dock_position)
            if args.separate_preview:
                appearance['dock_separate_minimized'] = True
            if args.dock_size:
                appearance['dock_size'] = args.dock_size
                result['dock_size'] = args.dock_size
            if args.restore_files_position:
                appearance['dock_recent_apps']=True
            else:
                appearance.update(dock_magnification=True, reduce_motion=True)
                command=[ROOT/'.local/venv/bin/python',ROOT/'tests/clients/launcher_probe.py']
                for index,desktop_id in enumerate(ENTRIES,1):
                    install_fixture_entry(profile/'data', desktop_id, f'Dock History Probe {index}', command,
                                          visible=True,app_ids=(APP_ID,))
                install_fixture_entry(profile/'data', HEADLESS, 'Dock Headless Probe', [*command,'--no-window',
                                      '--exit-after-ms','500'],visible=True,app_ids=(APP_ID,))
            write_private_json(preferences,appearance)
            run=base/'session'
            with launch(run,home,profile,demo=False,remote=args.remote_input,
                        extra_args=('--profile','release')) as (process,session), ControlClient(session['runtime']) as control:
                result['compositor'] = session['compositor_build']
                if bundle:
                    binary = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
                    assert binary == product/'target'/bundle['profile']/'luma-compositor'
                remote=RemoteInput(session,run,control) if args.remote_input else None
                try:
                    desk=SESSION['Desktop'](run,session,control,remote)
                    if args.restore_files_position:
                        reopen_files_placement(desk,profile,record)
                    else:
                        color = ImageColor.getrgb(SESSION['read'](product/'ui/tokens.json')['colors']['light']['muted'])
                        exercise(desk, preferences, pin_file, record, dock_position=args.dock_position,
                                 separator_color=None if args.glass else color, separate_preview=args.separate_preview,
                                 preview_scale=args.preview_scale)
                finally:
                    if remote:
                        remote.close(control)
            assert process.returncode==0
        assert tuple(map(path_identity,refs))==before
        result['passed']=True
    except Exception as error:
        result['error']=repr(error)
        raise
    finally:
        result['verifier_sha256']=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        (base/'result.json').write_text(json.dumps(result,indent=2)+'\n')


if __name__=='__main__':
    main()
