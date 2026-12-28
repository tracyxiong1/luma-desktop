#!/usr/bin/env python3
"""Exercise first-login Dock pins, actual app launch and persistent removal."""
import argparse
import json
import math
import os
from pathlib import Path
import runpy
import struct
import tempfile

from PIL import Image, ImageChops, ImageColor, ImageStat

from capture import capture
from control_client import ControlClient
from desktop_catalog import SESSION_BROWSER_ID
from session_profile import SessionProfile
from profile_record import read_private_json, write_private_json
from validation import wait
from validation_dock import bottom_dock_width, drag_bottom_thumb
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
PINS = ['org.luma.'+app+'.desktop' for app in ('Files', 'Terminal', 'Notes', 'Settings')]
CHROME = Path('/opt/google/chrome/chrome')


def remote_frame(remote):
    # Full requests can be answered repeatedly from the capture adapter's
    # previous buffer. A normal incremental pull lets a paced adapter resume
    # sampling. Keep exactly one outstanding pull when the desktop is idle.
    if not hasattr(remote, 'dock_frame'):
        frame = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))['remote_strip']
        size = remote.handshake
        remote.dock_frame = frame(remote, 0, size['width'], size['height'])
        remote.dock_pull = False
    canvas = remote.dock_frame
    if not remote.dock_pull:
        remote.send(struct.pack('!BBHHHH', 3, 1, 0, 0, *canvas.size), 'pull changed desktop pixels')
        remote.dock_pull = True
    connection = remote.socket
    with connection.condition:
        if not connection.condition.wait_for(lambda: connection.data or connection.error, timeout=.12):
            return canvas
    kind, _, count = struct.unpack('!BBH', connection.receive(4))
    assert kind == 0
    for _ in range(count):
        x, y, w, h, encoding = struct.unpack('!HHHHi', connection.receive(12))
        assert encoding == 0 and w and h and x+w <= canvas.width and y+h <= canvas.height
        pixels = connection.receive(w*h*4)
        canvas.paste(Image.frombytes('RGB', (w, h), pixels, 'raw', 'BGRX'), (x, y))
    remote.dock_pull = False
    return canvas


def snapshot(desk, image):
    if desk.remote:
        remote_frame(desk.remote).save(image)
    else:
        session = desk.session
        capture(session['display'], session['xauthority'], image, session['host_window'])


def exercise(desk, phase, path, base, record, system_chrome, *, home, installed=False, chinese=False, keyboard_export=False):
    tool_names = {
        'apps': '切换应用' if chinese else 'Switch applications',
        'windows': '应用窗口' if chinese else 'App Windows',
        'desktops': '桌面空间' if chinese else 'Desktops',
        'top-menus': '空间菜单' if chinese else 'Spaces Menu',
        'launcher': '应用程序' if chinese else 'Applications',
    }

    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def rows():
        return shell().get('dock_applications', [])

    def ui():
        return shell().get('switcher_ui', {})

    def named(name, source):
        hint = ui().get('dock_name_hint', {})
        return hint.get('source') == source and hint['text'] == name and not hint['truncated']

    def panel():
        return next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock'
                     and w['mapped'] and w['visible'] and w['buffer']), None)

    def layout(expected):
        def ready():
            snapshot = shell()
            apps = snapshot.get('dock_applications')
            ui = snapshot.get('switcher_ui', {})
            buttons = ui.get('dock_buttons', [])
            # The model change can precede the next QML layout pass.
            if buttons and buttons[0]['geometry']['x'] != ui['dock_area']['x']:
                return False
            return (apps is not None and [r['pin_id'] for r in apps] == expected
                    and all(r['pinned'] and r['launch_state'] == 'stopped' and r['icon_url'] for r in apps)
                    and ui.get('dock_controls') and [b['pin_id'] for b in buttons] == expected)
        wait(ready, 'visible stopped pins '+str(expected))
        assert not ui()['dock_scroll']['track']['visible'], 'unexpected overflow under a complete row'
        if phase == 'legacy':
            assert not path.exists()
        else:
            assert read_private_json(path, 4096) == dict(version=1, entries=expected)

    def target(entry):
        snapshot = shell()
        row = next(r for r in snapshot['dock_applications'] if r['pin_id'] == entry)
        button = next(b for b in snapshot['switcher_ui']['dock_controls']
                      if b['key'] == 'application:'+str(row['id']))
        assert button['in_view'], button
        return row['id'], button['geometry']

    def settled_panel(count):
        def ready():
            state = desk.state()
            width = state['outputs'][0]['width']
            if state.get('dock_items', count) != count:
                return None
            expected = bottom_dock_width(state, width)
            current = panel()
            if (current and current['width'] == expected and current['buffer']['width'] == round(expected * scale)
                    and abs(2 * current['x'] + expected - width) <= 1):
                return current
        return wait(ready, 'centered Dock presents the current pin count')

    wait(panel, 'mapped Dock')
    scale = desk.state()['outputs'][0]['scale']
    if phase in ('empty', 'legacy'):
        layout([])
        empty_dock = settled_panel(0)
        if not installed:
            wait(lambda: ui()['buttons']['launcher']['x'] < 32, 'empty strip gives space back to utilities')
            snapshot(desk, base/(phase+'.png'))
        if phase == 'empty' and not installed:
            launcher_center = desk.hit_point(empty_dock, ui()['buttons']['launcher'])
            desk.open_app('Files', 'org.luma.Files')
            dock = settled_panel(1)
            grid = ui()['buttons']['launcher']
            first = ui()['dock_buttons'][0]['geometry']
            boundary = (grid['x'] + grid['width'] + first['x']) / 2
            assert grid['x'] + grid['width'] <= boundary <= first['x']

            def shared_edge():
                view = ui()
                app = view['dock_buttons'][0]
                tool = next(c for c in view['dock_controls'] if c['key'] == 'launcher')
                assert app['geometry'] == first and view['buttons']['launcher'] == grid
                return (min(app['icon_scale'], tool['tool_scale']) > 1.16
                        and abs(app['icon_scale'] - tool['tool_scale']) < .03)

            # open_app leaves the pointer at the old launcher center.
            # Check the stationary hover before moving to the shared edge.
            current = desk.hit_point(dock, grid)
            assert abs(launcher_center[0] - current[0]) < 12 * scale, (launcher_center, current)

            def launcher_hover():
                view = ui()
                tool = next(c for c in view['dock_controls'] if c['key'] == 'launcher')
                return tool['tool_scale'] > 1.2 and tool['tool_scale'] > view['dock_buttons'][0]['icon_scale']

            wait(launcher_hover, 'stationary pointer still magnifies Applications', 4)
            record('the stationary pointer stays over Applications')
            target = (round((dock['x'] + boundary)*scale), round((dock['y'] + dock['height']/2)*scale))
            desk.send('mousemove', *target)
            wait(shared_edge, 'Applications and unpinned Files grow together at their shared edge', 4)
            snapshot(desk, base/'launcher-first.png')
            record('Applications and the first running app share magnification without pins')
        record(phase+' profile stays unpinned')
        return
    layout(PINS)
    dock = settled_panel(len(PINS))
    assert not any(w['role'] == 'application' for w in desk.state()['windows'])
    if phase == 'menu-entry':
        tokens = json.loads((ROOT/'ui/tokens.json').read_text())
        identity, box = target(PINS[0])
        point = desk.hit_point(dock, box)
        def menu():
            return next((m for m in ui()['window_menus'] if m['dock_id'] == identity and m['visible']
                         and m.get('native_focused') and len(m['desktop_actions']) == 3), None)

        def row_point(index, right=False):
            popup = desk.control.request('metrics').get('shell_popup_geometry')
            item = menu()
            if not popup or not item or dock['y'] - popup['y'] - popup['height'] != 8:
                return None
            row = item['desktop_actions'][index]['popup_geometry']
            x = row['width'] - 16 if right else row['width']/2
            return (round((popup['x'] + row['x'] + x)*scale),
                    round((popup['y'] + row['y'] + row['height']/2)*scale))

        def painted(name, index, palette):
            color = ImageColor.getrgb(tokens[palette]['light']['accent'])
            def matches():
                at = row_point(index, True)
                if not at:
                    return False
                output = base/(name+'.png')
                snapshot(desk, output)
                with Image.open(output) as frame:
                    return frame.getpixel(at)[:3] == color
            wait(matches, name)

        def top_edge(frame):
            # Sample the glass between the Dock rim and the icon.
            x, y = point
            y -= round((box['height']/2 - 6)*scale)
            with Image.open(frame) as image:
                return ImageStat.Stat(image.crop((x-4, y, x+4, y+2))).mean[:3]

        snapshot(desk, base/'before-hold.png')
        trash = next(b['geometry'] for b in ui()['dock_controls'] if b['key'] == 'trash')
        tx, ty = desk.hit_point(dock, trash)
        tools = {b['key']: b['geometry'] for b in ui()['dock_controls']}

        def centered_divider(frame, midpoint):
            # The glass divider is a single bright pixel between two darker gaps.
            with Image.open(frame) as image:
                def bright(x):
                    return image.getpixel((x, ty))[0] > 95
                peaks = [x for x in range(midpoint-7, midpoint+8)
                         if bright(x) and not bright(x-1) and not bright(x+1)]
                if len(peaks) != 1:
                    return False
                gaps = [next((d for d in range(1, 24) if bright(peaks[0]+sign*d)), 0)
                        for sign in (-1, 1)]
                return min(gaps) >= 6 and abs(gaps[0] - gaps[1]) <= 2

        for key, other in [('top-menus', trash), ('launcher', target(PINS[-1])[1])]:
            cx, cy = desk.hit_point(dock, tools[key])
            midpoint = (cx + desk.hit_point(dock, other)[0]) // 2
            assert centered_divider(base/'before-hold.png', midpoint), key
            desk.send('mousemove', cx, cy)

            def magnified():
                button = next(b for b in ui()['dock_controls'] if b['key'] == key)
                assert button['geometry'] == tools[key]
                if button['tool_scale'] <= 1.24:
                    return False
                frame = base/(key+'-divider.png')
                snapshot(desk, frame)
                return centered_divider(frame, midpoint)

            wait(magnified, 'divider follows the artwork beside '+key, 4)
            record(key+' divider stays centered at rest and under magnification')
        desk.send('mousemove', tx, ty-120, 'sleep', .25)
        edge = tx - round((trash['width']/2 - 4)*scale)

        def trash_feedback(name):
            snapshot(desk, base/name)
            with Image.open(base/'before-hold.png') as idle, Image.open(base/name) as frame:
                diff = ImageChops.difference(idle.convert('RGB'), frame.convert('RGB')).convert('L')
                center = ImageStat.Stat(diff.crop((tx-10, ty-10, tx+10, ty+10))).mean[0]
                rim = ImageStat.Stat(diff.crop((edge, ty-6, edge+2, ty+6))).mean[0]
                return center > 6 and rim < 12

        desk.send('mousemove', tx, ty, 'mousedown', 1)
        try:
            wait(lambda: trash_feedback('trash-held.png'), 'Trash dims without a button plate', 3)
        finally:
            desk.send('mousemove', tx, ty-120, 'mouseup', 1)
        desk.send('mousemove', tx, ty, 'click', 3)
        wait(lambda: ui()['trash_menu'].get('native_focused'), 'Trash menu opens')
        wait(lambda: trash_feedback('trash-menu.png'), 'Trash remains dimmed under its menu', 3)
        desk.send('key', 'Escape')
        wait(lambda: not ui()['trash_menu'].get('visible'), 'Trash menu closes')
        record('Trash press and context menu dim the icon without painting the button')

        desk.send('mousemove', *point, 'mousedown', 1)
        try:
            wait(menu, 'primary hold opens the Files commands')
            at = wait(lambda: row_point(1), 'Open Trash row is mapped')
            desk.send('mousemove', *at)
            wait(lambda: (item := menu()) and item['desktop_actions'][1]['focused'],
                 'held pointer enters Open Trash', 3)
            painted('hold-hover', 1, 'colors')
            idle, held = map(top_edge, [base/'before-hold.png', base/'hold-hover.png'])
            assert max(abs(a-b) for a, b in zip(idle, held)) < 24, (idle, held)
            record('holding the icon keeps the glass above it clear')
        finally:
            desk.send('mouseup', 1)
        wait(menu, 'the opening press does not activate a command')
        assert not desk.window('org.luma.Files')
        desk.send('key', 'Escape')
        wait(lambda: not menu(), 'the held menu closes')
        record('holding Files tracks the pointer without spending the opening press twice')
        desk.send('mousemove', *point, 'click', 3)
        wait(menu, 'right click opens the Files commands')
        preference = path.with_name('appearance.json')
        write_private_json(preference, dict(read_private_json(preference, 4096), high_contrast=True))
        painted('contrast-open', 0, 'highContrastColors')
        record('enabling high contrast reveals the focused row in the open menu')
        desk.send('mousemove', *row_point(0), 'click', 1)
        wait(lambda: desk.window('org.luma.Files'), 'a new click opens Files')
        record('a fresh click opens Files')
        return
    if phase == 'create':
        appearance = read_private_json(path.with_name('appearance.json'), 4096)
        assert all(appearance[key] is True for key in (
            'translucent_menu_bar', 'translucent_dock', 'translucent_popups', 'application_blur', 'dock_magnification'))
        # --headless alone is also the opt-in RFB test route. Only a new
        # --direct-desktop profile changes its default to static icons.
        assert ui()['dock_magnification']
        record('a new desktop enables translucent surfaces and Dock magnification')
        if not installed:
            assert dock['height'] == 76 and dock['buffer']['height'] == round(76*scale)
            output = desk.state()['outputs'][0]
            assert dock['y'] == output['height'] - 82
            assert output['work_area']['height'] == output['height'] - 126
            record('76px Dock leaves 6px at the edge and 16px above')
            buttons = ui()['dock_buttons']
            assert all(b['icon_size'] == 48 and b['geometry']['width'] >= 60 for b in buttons), buttons
            controls = ui()['dock_controls']
            assert controls[0]['key'] == buttons[0]['key'] and controls[-1]['key'] == 'trash'
            assert all(a['geometry']['x'] < b['geometry']['x'] for a, b in zip(controls, controls[1:]))
            assert buttons[0]['geometry']['x'] <= 10
            # Inline window choosers are keyboard stops within app cells.
            icons = buttons + controls[next(i for i, c in enumerate(controls) if c['key'] == 'launcher'):]
            centers = [box['x'] + box['width']/2 for box in (c['geometry'] for c in icons)]
            pitches = [b-a for a, b in zip(centers, centers[1:])]
            assert len(pitches) == 9 and all(abs(p - expected) <= 1 for p, expected in
                zip(pitches, [62, 62, 62, 66, 62, 62, 62, 62, 67])), pitches
            record(f'first-login icon center distances including both dividers: {pitches}')
            record('Files leads the strip and keyboard order follows the icons through Trash')
        snapshot(desk, base/'desktop.png')
        with Image.open(base/'desktop.png') as frame:
            # Inspect the first frame with all four pins, without a settling sleep.
            middle = frame.crop((0, frame.height//4, frame.width, 3*frame.height//4))
            assert max(high-low for low, high in middle.convert('RGB').getextrema()) > 30, 'blank desktop behind Dock'
            if not installed:
                # Between Terminal and Notes, clear of the divider and artwork.
                gap_x = round((dock['x'] + (centers[1]+centers[2])/2)*scale)
                def glass_green(offset):
                    return frame.getpixel((gap_x, round((dock['y']+offset)*scale)))[1]
                top, body, shade, lip = map(glass_green, (4, 38, 66, 73))
                assert top > body+10 and body > shade+14 and lip > shade+10, (top, body, shade, lip)
                record(f'Dock glass top, body, shade and lower reflection: {top}, {body}, {shade}, {lip}')
                # Measure inward from each end, clear of Files and Trash.
                mid_y = round((dock['y'] + dock['height']/2)*scale)
                ends = []
                for edge, direction in ((dock['x'], 1), (dock['x'] + dock['width'], -1)):
                    glint, shoulder, trough = [frame.getpixel((int((edge + direction*d)*scale), mid_y))[1]
                                               for d in (1.5, 4.5, 10.5)]
                    assert glint > shoulder+20 and shoulder > trough+15, (glint, shoulder, trough)
                    # The curved compositor bevel should fade back into clear glass.
                    assert trough >= body - 3, (edge, trough, body)
                    ends.append((glint, shoulder, trough))
                record(f'Dock reflections taper inward at both rounded ends: {ends}')
                # Sample inside each launcher cell, away from the bright gutters.
                grid = ui()['buttons']['launcher']
                cx = dock['x'] + grid['x'] + grid['width']/2
                cy = dock['y'] + grid['y'] + grid['height']/2
                marks = []
                for dy in (-11, 0, 11):
                    for dx in (-11, 0, 11):
                        x, y = cx + dx, cy + dy
                        cell = frame.crop(tuple(round(t*scale) for t in (x-3, y-3, x+3, y+3))).convert('RGB')
                        colors = cell.getcolors(cell.width * cell.height)
                        marks.append(sum(n for n, rgb in colors if min(rgb) > 190))
                assert min(marks) >= 3*scale*scale, marks
                record(f'launcher glyphs visible in all nine cells: {marks}')
        record('four installed pins on the first desktop, no application windows')
        if not installed:
            if not desk.remote:
                previous_size = 0
                for width in (320, 360, 399, 400, 431, 432, 453, 454, 480, 519, 520, 528, 600, 720, output['width']):
                    height = output['height'] if width == output['width'] else 480
                    desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
                    if width < 600:
                        top = wait(lambda: t if (t := shell()['top_panel'])['width'] == width
                                   and t['go_button']['visible'] and t['file_button']['visible'] else None,
                                   'desktop commands fit before Spaces')
                        assert top['desktop_title']['visible'] and not top['truncated'], top['application_geometry']
                        headers = [top[key] for key in ('system_button', 'desktop_title', 'file_button', 'go_button',
                                   'desktop_button', 'window_button', 'notification_button',
                                   'control_button', 'clock_geometry')]
                        if top['view_button']['visible']:
                            headers.insert(3, top['view_button'])
                        assert all(a['x'] + a['width'] <= b['x'] for a,b in zip(headers, headers[1:])), headers
                        if width >= 360:
                            assert top['view_button']['visible'], (width, headers)
                        if width == 528:
                            view = top['view_button']
                            assert view['visible'] and view['width'] > 0, top
                            desk.send('mousemove', round(view['x'] + view['width']/2), 0, 'click', 1)
                            def painted_view():
                                bounds = desk.control.request('metrics').get('shell_popup_geometry')
                                if (not bounds or not ui()['catalog_popup_native_focused']
                                        or shell()['top_panel']['selected_menu'] != 'view'
                                        or ui()['catalog_actions']['result_desktop_id'] != 'system:desktop_items.show'):
                                    return False
                                snapshot(desk, base/'compact-view.png')
                                x, y = bounds['x'], bounds['y']
                                with Image.open(base/'compact-view.png') as frame:
                                    row = frame.crop((x+8, y+6, x+180, y+32)).convert('L')
                                    lo, hi = row.getextrema()
                                    return hi - lo > 95
                            wait(painted_view, 'View shows desktop items on a compact desktop')
                            desk.send('key', 'Escape')
                            wait(lambda: not shell()['catalog_popup_visible'], 'compact View closes')
                            record('528px desktop exposes View directly at the top edge')
                            # Reuse the focus returned by Escape. Toggling Super+F2
                            # during the native handoff can dismiss the bar instead.
                            wait(lambda: shell()['top_panel']['native_focused'], 'View returns focus to the menu bar')
                            desk.send('mousemove', 250, 200, 'key', 'Home')
                            wait(lambda: shell()['top_panel']['desktop_focused'], 'Spaces has keyboard focus')
                            desk.send('key', 'Left', 'Left')
                            wait(lambda: shell()['top_panel']['selected_menu'] == 'view', 'keyboard reaches View')
                            desk.send('key', 'Return')
                            wait(painted_view, 'keyboard opens View')
                            desk.send('windowsize', '--sync', desk.session['host_window'], 320, height)
                            wait(lambda: (t := shell()['top_panel'])['width'] == 320 and not t['view_button']['visible']
                                 and not shell()['catalog_popup_visible'], 'hidden View dismisses its popup', 4)
                            wait(lambda: (t := shell()['top_panel'])['native_focused'] and t['selected_menu'] == 'go',
                                 'keyboard focus follows the next visible header', 3)
                            desk.send('key', 'Left')
                            wait(lambda: shell()['top_panel']['selected_menu'] == 'file', 'Left skips hidden View')
                            desk.send('key', 'Escape')
                            desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
                            wait(lambda: shell()['top_panel']['view_button']['visible'], 'View returns after resizing')
                            record('hiding View returns keyboard focus to Go and Left reaches File')
                        record(f'{width}px desktop keeps File and Go without overlapping the status strip')
                    if width in (320, 432):
                        star = wait(lambda: t['system_button'] if (t := shell()['top_panel'])['width'] == width
                                    and t['system_button']['visible'] else None, 'compact system menu')
                        desk.send('mousemove', round(star['x'] + star['width']/2), 0, 'click', 1)
                        wait(lambda: ui()['catalog_popup_native_focused']
                             and ui()['catalog_actions']['result_desktop_id'] == 'system:desktop.show',
                             'system menu opens at the top edge')
                        def painted_system_menu():
                            bounds = desk.control.request('metrics').get('shell_popup_geometry')
                            if not bounds:
                                return False
                            snapshot(desk, base/f'system-{width}.png')
                            with Image.open(base/f'system-{width}.png') as frame:
                                x, y = bounds['x'], bounds['y']
                                row = frame.crop((x+8, y+6, x+180, y+32)).convert('L')
                                lo, hi = row.getextrema()
                                return hi - lo > 95
                        wait(painted_system_menu, 'first system action is painted')
                        desk.send('key', 'Escape')
                        wait(lambda: not shell()['catalog_popup_visible'], 'compact system menu closes')
                        record(f'system menu opens and dismisses at {width}px')
                        go = top['go_button']
                        desk.send('mousemove', round(go['x'] + go['width']/2), 0, 'click', 1)
                        wait(lambda: ui().get('catalog_popup_native_focused') and
                             ui()['catalog_actions']['focused'] == 'NewWindow' and
                             any(row['desktop_action'] == 'OpenFilesystem' for row in shell()['filtered_catalog']),
                             'top-edge click opens Go on the narrow desktop')
                        desk.send('key', 'Home' if installed else 'Down')
                        def compact_go_painted():
                            box = desk.control.request('metrics').get('shell_popup_geometry')
                            if not box or box['width'] != 240 or box['height'] != 99:
                                return False
                            snapshot(desk, base/f'go-{width}.png')
                            with Image.open(base/f'go-{width}.png') as frame:
                                r, g, b = frame.getpixel((box['x']+208, box['y']+19))[:3]
                                return b > 180 and b-r > 100
                        wait(compact_go_painted, 'Go paints the selected command on the narrow desktop')
                        desk.send('key', 'Escape')
                        wait(lambda: not shell()['catalog_popup_visible'], 'compact Go dismisses')
                        record(f'{width}px desktop opens Go at the top edge and dismisses with Escape')
                    def fitted():
                        state = desk.state()
                        if state['outputs'][0]['width'] != width:
                            return None
                        current = panel()
                        view = ui()
                        apps = view['dock_buttons']
                        controls = view['dock_controls']
                        if not current or current['width'] != bottom_dock_width(state, width) or len(apps) != len(PINS):
                            return None
                        icons = apps + [c for c in controls if c['key'] in
                                        ('launcher', 'apps', 'windows', 'desktops', 'top-menus', 'trash')]
                        boxes = [item['geometry'] for item in icons]
                        if (len(boxes) != len(PINS) + 6 or boxes[-1]['x'] + boxes[-1]['width'] < current['width']-10
                                or boxes[-1]['x'] + boxes[-1]['width'] > current['width']
                                or any(a['x']+a['width'] > b['x'] for a, b in zip(boxes, boxes[1:]))
                                or view['dock_scroll']['track']['visible']):
                            return None
                        return [app['icon_size'] for app in apps]
                    sizes = wait(fitted, f'all ten icons share one row at {width}px')
                    assert min(sizes) >= (22 if width < 360 else 25 if width < 432 else 32) and len(set(sizes)) == 1, sizes
                    expected_height = min(76, 56 + (width-320)//10)
                    assert desk.state()['dock_bottom_thickness'] == expected_height
                    area = settled_panel(len(PINS))
                    assert area['height'] == expected_height and area['y'] == height-expected_height-6, area
                    work = desk.state()['outputs'][0]['work_area']
                    assert work['y'] + work['height'] == area['y']-16, (work, area)
                    assert sizes[0] >= previous_size, (width, sizes, previous_size)
                    previous_size = sizes[0]
                    if width != output['width']:
                        snapshot(desk, base/f'desktop-{width}.png')
                    if sizes[1] < 40:
                        terminal = ui()['dock_buttons'][1]['geometry']
                        x = round(area['x'] + terminal['x'] + terminal['width']/2 + sizes[1]*0.12)
                        y = round(area['y'] + area['height']/2 + sizes[1]*0.125)
                        with Image.open(base/f'desktop-{width}.png') as frame:
                            cursor_rows = [frame.getpixel((x, j))[1] for j in range(y-4, y+5)]
                        assert sum(g > 200 for g in cursor_rows) == 2, (width, cursor_rows)
                        record(f'{width}px Terminal cursor occupies two bright rows')
                    if width <= 520:
                        # The hit boxes can line up while artwork still uses the
                        # old vertical padding. Compare bright Files and grid rims.
                        def centered_artwork():
                            image = base/f'desktop-{width}.png'
                            snapshot(desk, image)
                            with Image.open(image) as frame:
                                centers = []
                                for box in (ui()['dock_buttons'][0]['geometry'], ui()['buttons']['launcher']):
                                    cx = round(area['x'] + box['x'] + box['width']/2)
                                    ys = [y for y in range(area['y']+4, area['y']+area['height']-4)
                                          if max(frame.getpixel((cx, y))[:3]) > 200]
                                    if len(ys) < 12:
                                        return False
                                    centers.append((min(ys)+max(ys)+1)/2)
                                return all(abs(y-area['y']-area['height']/2) <= 2 for y in centers)
                        wait(centered_artwork, 'compact Files and Applications artwork is centered')
                    if width == 320:
                        for key in ('launcher', 'apps'):
                            box = next(c['geometry'] for c in ui()['dock_controls'] if c['key'] == key)
                            desk.send('mousemove', round(area['x'] + box['x'] + box['width']/2),
                                      round(area['y'] + box['y'] + box['height']/2))
                            wait(lambda: named(tool_names[key], 'pointer'), 'compact hover names '+key)
                        desk.click(area, ui()['buttons']['launcher'])
                        wait(lambda: ui().get('catalog_popup_native_focused'), 'compact grid opens Applications')
                        desk.send('key', 'Escape')
                        wait(lambda: not shell()['catalog_popup_visible'], 'compact grid closes')
                        desk.send('mousemove', 160, 150)
                        record('320px grid and app switcher have distinct targets and the grid opens Applications')
                    if width in (528, 600, 720):
                        top = wait(lambda: t if (t := shell()['top_panel'])['width'] == width
                                   and t['go_button']['visible'] else None, 'compact desktop menus')
                        targets = [top[key] for key in ('system_button', 'desktop_title', 'file_button', 'go_button',
                                   'desktop_button', 'window_button', 'search_button', 'notification_button',
                                   'control_button', 'clock_geometry')]
                        assert top['view_button']["visible"], top['view_button']
                        targets.insert(3, top['view_button'])
                        assert all(b.get('visible', True) and b['width'] > 0 for b in targets)
                        assert all(a['x'] + a['width'] <= b['x'] for a, b in zip(targets, targets[1:]))
                        search = top['search_button']
                        desk.send('mousemove', round(search['x'] + search['width']/2), 0, 'click', 1)
                        wait(lambda: ui()['catalog_popup_native_focused'] and ui()['catalog_actions']['search_focused'],
                             'compact desktop search receives input')
                        if width == 528:
                            def compact_categories():
                                actions = ui()['catalog_actions']
                                popup = desk.control.request('metrics').get('shell_popup_geometry')
                                buttons = actions.get('search_scopes', [])
                                if not popup or len(buttons) != 4:
                                    return None
                                assert actions['scope_labels'] == (['文件', '文本', '系统', '计划'] if chinese
                                                                   else ['Files', 'Text', 'System', 'Plans'])
                                snapshot(desk, base/'compact-categories.png')
                                with Image.open(base/'compact-categories.png') as image:
                                    for button in buttons:
                                        x, y = (round(popup[k]+button[k]) for k in ('x', 'y'))
                                        row = image.crop((x, y, x+round(button['width']), y+round(button['height'])))
                                        blue = ImageChops.subtract(row.getchannel('B'), row.getchannel('R'))
                                        if sum(blue.histogram()[91:]) < 10:
                                            return None
                                return [tuple(round(popup[k]+button[k]+button[size]/2)
                                              for k, size in (('x', 'width'), ('y', 'height'))) for button in buttons]

                            for index, prefix in enumerate(('?', '??', '>', '>>')):
                                points = wait(compact_categories, 'four compact Search categories are painted')
                                desk.send('mousemove', *points[index], 'click', 1)
                                wait(lambda: shell()['catalog_query'].strip() == prefix
                                     and ui()['catalog_actions']['scope_hint'] and ui()['catalog_actions']['search_focused'],
                                     'compact Search switches to '+prefix)
                                desk.send('key', 'ctrl+a', 'key', 'BackSpace')
                                wait(lambda: len(ui()['catalog_actions']['search_scopes']) == 4, 'search categories return')
                            record('all four compact Search categories focus their query and return after clearing')
                            def four_results():
                                data = ui()['catalog_actions']
                                row = data.get('result_popup_geometry')
                                return row and 48 <= row['height'] and 4*row['height']+12 <= data['result_viewport']['height']
                            wait(four_results, 'four complete application rows below the categories', 3)
                            record('compact categories leave room for four full application rows')
                            desk.send('key', 'f')
                            wait(lambda: shell().get('catalog_query') == 'f', 'narrow Search handles typing')
                            def painted_clear():
                                clear = ui()['catalog_actions'].get('clear_search')
                                popup = desk.control.request('metrics').get('shell_popup_geometry')
                                if not clear or not clear['visible'] or not popup:
                                    return None
                                x, y = (round(popup[k]+clear[k]+clear[size]/2)
                                        for k, size in (('x', 'width'), ('y', 'height')))
                                snapshot(desk, base/'compact-search.png')
                                with Image.open(base/'compact-search.png') as image:
                                    gray = image.convert('L')
                                    if gray.getpixel((x, y)) - gray.getpixel((x+6, y)) > 80:
                                        return x, y
                            clear = wait(painted_clear, 'Clear icon is painted beside the search query')
                            desk.send('mousemove', *clear, 'click', 1)
                            wait(lambda: shell()['catalog_query'] == '' and ui()['catalog_actions']['search_focused'],
                                 'Clear restores the empty focused search field')
                        desk.send('key', 'Escape')
                        wait(lambda: not shell()['catalog_popup_visible'], 'compact desktop search closes')
                        record(f'Desktop menus and Search fit alongside the clock at {width}px')
                        if width == 528:
                            if shell()['top_panel']['native_focused']:
                                desk.send('key', 'Escape')
                            desk.send('mousemove', 250, 200, 'key', 'Super_L+F2')
                            wait(lambda: shell()['top_panel']['desktop_focused'], 'keyboard returns to Spaces')
                            desk.send('key', 'Right', 'Right')
                            wait(lambda: shell()['top_panel']['selected_menu'] == 'search', 'keyboard reaches Search')
                            desk.send('key', 'Return')
                            wait(lambda: ui()['catalog_popup_native_focused'] and ui()['catalog_actions']['search_focused'],
                                 'keyboard opens Search')
                            desk.send('key', 'f')
                            wait(lambda: shell()['catalog_query'] == 'f', 'Search has a live query before resize')
                            desk.send('windowsize', '--sync', desk.session['host_window'], 432, height)
                            wait(lambda: (t := shell()['top_panel'])['width'] == 432 and not t['search_button']['visible']
                                 and not shell()['catalog_popup_visible'], 'hiding Search dismisses the query', 4)
                            wait(lambda: shell()['top_panel']['notification_button']['focused'],
                                 'keyboard moves from hidden Search to Notifications', 3)
                            desk.send('key', 'Left')
                            wait(lambda: shell()['top_panel']['window_focused'], 'Left skips hidden Search')
                            desk.send('key', 'Escape')
                            desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
                            wait(lambda: shell()['top_panel']['search_button']['visible'], 'Search returns after resize')
                            record('resizing with Search open restores keyboard navigation beside the hidden header')
                            desk.send('windowsize', '--sync', desk.session['host_window'], width, 430)
                            wait(lambda: desk.state()['outputs'][0]['height'] == 430, 'shorter desktop')
                            search = shell()['top_panel']['search_button']
                            desk.send('mousemove', round(search['x'] + search['width']/2), 0, 'click', 1)
                            wait(lambda: ui()['catalog_popup_native_focused'] and ui()['catalog_actions']['search_focused'],
                                 'short Search reopens with focus')
                            desk.send('key', 'ctrl+a', 'key', 'BackSpace')
                            legend = '> 系统   >> 计划   ? 文件   ?? 文本' if chinese else '> System   >> Plans   ? Files   ?? Text'
                            def painted_legend():
                                popup = desk.control.request('metrics').get('shell_popup_geometry')
                                if not popup or ui()['catalog_actions'].get('scope_legend') != legend:
                                    return False
                                snapshot(desk, base/'short-search.png')
                                with Image.open(base/'short-search.png') as frame:
                                    y = popup['y'] + popup['height']
                                    return sum(frame.crop((245, y-40, 425, y-15)).convert('L').histogram()[:130]) > 60
                            wait(painted_legend, 'localized compact scope legend', 4)
                            desk.send('key', 'Escape')
                            wait(lambda: not shell()['catalog_popup_visible'], 'short Search closes')
                            desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
                            wait(lambda: desk.state()['outputs'][0]['height'] == height, 'desktop height restored')
                            record('shorter Search paints localized prefix hints')
                    if width == 480:
                        box = ui()['dock_buttons'][0]['geometry']
                        area = panel()
                        desk.send('mousemove', round(area['x'] + box['x'] + box['width']/2),
                                  round(area['y'] + box['y'] + box['height']/2))
                        wait(lambda: ui()['dock_buttons'][0]['icon_scale'] > 1.12, 'fitted pin magnifies')
                        desk.send('mousemove', 200, 100)
                        wait(lambda: ui()['dock_buttons'][0]['icon_scale'] == 1, 'fitted pin settles')
                    record(f'{width}px desktop fits all ten icons without scrolling, pin sizes {sizes}')
                dock = settled_panel(len(PINS))
            bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')
            top = shell()['top_panel']
            title = top['desktop_title']
            desktop_origin = top['application_geometry']['x']
            if chinese:
                assert top['name'] == '桌面', top['name']
            assert title['visible'] and title['width'] > 0 and not top['truncated'], title
            desk.send('mousemove', round((title['x'] + title['width']/2)*scale), 0, 'click', 1)
            def title_row(action, menu='desktop'):
                state = shell()
                view = state['switcher_ui']
                selected = view['catalog_actions']
                return (view['catalog_popup_native_focused'] and state['top_panel']['selected_menu'] == menu
                        and selected['result_focused'] and selected['result_desktop_id'] == action)
            wait(lambda: title_row('system:desktop.show'), 'Desktop opens at the top edge')
            if chinese:
                assert ui()['catalog_actions']['result_display_name'] == '显示桌面'
            page = wait(lambda: b if (b := desk.control.request('metrics').get('shell_popup_geometry'))
                        and b['height'] == 125 and abs(b['x']-title['x']) <= 1 else None, 'Desktop popup position')
            desk.send('mousemove', round((page['x']+54)*scale), round((page['y']+106)*scale))
            wait(lambda: title_row('org.luma.Settings.desktop'), 'pointer selects Settings in Desktop')
            desk.send('key', 'Up', 'Up', 'Up')
            wait(lambda: title_row('system:desktop.show'), 'Up takes over from the stationary pointer')
            def desktop_painted():
                image = base/'desktop-title.png'
                snapshot(desk, image)
                with Image.open(image) as frame:
                    r,g,b = frame.getpixel((round((page['x']+155)*scale),round((page['y']+18)*scale)))[:3]
                    return b-r > 100
            wait(desktop_painted, 'the Desktop selection is painted on the glass desktop')
            desk.send('key', 'Escape')
            wait(lambda: not shell()['catalog_popup_visible']
                 and not desk.control.request('metrics').get('shell_popup_geometry'), 'Escape closes Desktop')
            record('Desktop opens from the top edge and shares selection between pointer and keyboard')
            sample = home/'Desktop'/'Sample folder'
            sample.mkdir(parents=True)
            menu = 'view' if chinese else 'desktop'
            trigger = top['view_button'] if chinese else title
            assert top['file_button']['x'] + top['file_button']['width'] <= top['view_button']['x']
            assert top['view_button']['x'] + top['view_button']['width'] <= top['go_button']['x']
            def presented(kind):
                state = shell()
                if kind == 'calendar':
                    return bool(state.get('desktop_calendar_ui', {}).get('shown'))
                return any(row['name'] == sample.name for row in state.get('desktop_items_ui', {}).get('rows', []))
            for verb, value in [('show', '1'), ('hide', '0')]:
                for kind, steps in [('items', 1), ('calendar', 2)]:
                    preference = Path(desk.session['session_profile'])/'config'/('show-desktop-'+kind)
                    if menu == 'view':
                        steps -= 1
                    desk.send('mousemove', round((trigger['x']+trigger['width']/2)*scale), 0, 'click', 1)
                    try:
                        # The native grab can precede the configure for the new header.
                        def mapped_menu():
                            bounds = desk.control.request('metrics').get('shell_popup_geometry')
                            if not bounds or abs(bounds['x'] - trigger['x']) > 1 or bounds['width'] != 240:
                                return None
                            first = 'system:desktop.show' if menu == 'desktop' else (
                                'system:desktop_items.hide' if presented('items') else 'system:desktop_items.show')
                            return bounds if title_row(first, menu) else None
                        page = wait(mapped_menu, 'Desktop popup is mapped for '+verb+' '+kind)
                    except AssertionError:
                        (base/'desktop-reopen.json').write_text(json.dumps(dict(
                            shell=shell(), metrics=desk.control.request('metrics')), indent=2))
                        snapshot(desk, base/'desktop-reopen.png')
                        raise
                    if verb == 'show':
                        desk.send('key', 'Home', *(['Down'] * steps))
                    else:
                        desk.send('mousemove', round((page['x']+60)*scale),
                                  round((page['y']+19+26*steps)*scale))
                    wait(lambda: title_row(f'system:desktop_{kind}.{verb}', menu), verb+' '+kind)
                    if menu == 'view' and kind == 'calendar' and verb == 'show':
                        snapshot(desk, base/'desktop-view.png')
                    if verb == 'show':
                        desk.send('key', 'Return')
                    else:
                        desk.send('click', 1)
                    wait(lambda: not shell()['catalog_popup_visible'] and preference.is_file()
                         and preference.read_text().strip() == value
                         and not desk.control.request('metrics').get('shell_popup_geometry'),
                         'saved and dismissed '+verb+' '+kind)
                    wait(lambda: presented(kind) == (verb == 'show'), 'live desktop follows '+verb+' '+kind)
                    if kind == 'items':
                        wait(lambda: any(w['shell_panel'] == 'desktop_items' and w['visible'] and w['buffer']
                                         for w in desk.state()['windows']) == (verb == 'show'),
                             'compositor presents desktop items visibility')
                    last = shell()['system_actions']['last']
                    assert last['consumed'] and not last['replayed'] and last['action'] == {
                        'type': 'desktop_'+kind, 'enabled': verb == 'show'}, last
                if verb == 'show':
                    assert presented('items') and presented('calendar')
                    snapshot(desk, base/'desktop-content.png')
                    files = ['A.txt', 'B.csv', 'C.md']
                    for name, size, stamp in zip(files, [2, 3, 1], [2, 1, 3]):
                        item = sample.parent/name
                        item.write_bytes(b'x' * size)
                        os.utime(item, (stamp, stamp))
                    def painted_order():
                        rows = shell()['desktop_items_ui']['rows']
                        return [r['name'] for r in sorted(rows, key=lambda r: (r['y'], -r['x']))]
                    wait(lambda: painted_order() == [sample.name, *files], 'initial name order')
                    view = top['view_button']
                    for key, offset, indices in [('modified', 3, [2, 0, 1]), ('size', 4, [1, 0, 2]),
                                                 ('extension', 5, [1, 2, 0]), ('name', 2, [0, 1, 2])]:
                        desk.send('mousemove', round((view['x']+view['width']/2)*scale), 0, 'click', 1)
                        wait(lambda: title_row('system:desktop_items.hide', 'view'), 'View opens with visible items')
                        opening = ui()['catalog_actions']['opening']
                        parent = wait(lambda: b if (b := desk.control.request('metrics').get('shell_popup_geometry'))
                                      and b['width'] == 240 and b['height'] == 134 else None, 'compact View menu')
                        def move_menu(x, y):
                            desk.send('mousemove', round((parent['x'] + x)*scale), round((parent['y'] + y)*scale))
                        if key == 'size':
                            move_menu(185, 80)
                        else:
                            desk.send('key', 'Home', 'Down', 'Down')
                            wait(lambda: title_row('submenu:order', 'view'), 'Sort By receives focus')
                            desk.send('key', 'Right')
                        wait(lambda: title_row('system:desktop_order.name', 'view'), 'enter Sort By')
                        wait(lambda: (desk.control.request('metrics').get('shell_popup_geometry') or {}).get('width') == 480,
                             'child appears beside the original View menu')
                        assert ui()['catalog_actions']['opening'] == opening
                        if key == 'modified':
                            desk.send('key', 'Left')
                            wait(lambda: title_row('submenu:order', 'view'), 'Left returns to View')
                            desk.send('key', 'Right')
                            wait(lambda: title_row('system:desktop_order.name', 'view'), 'Right reopens Sort By')
                        if key == 'size':
                            move_menu(300, 132)
                        elif key == 'name':
                            desk.send('key', 'Escape')
                            wait(lambda: not shell()['catalog_popup_visible']
                                 and not desk.control.request('metrics').get('shell_popup_geometry'),
                                 'Escape cancels the entire menu grab')
                            desk.send('mousemove', round((view['x']+view['width']/2)*scale), 0, 'click', 1)
                            wait(lambda: title_row('system:desktop_items.hide', 'view'), 'View reopens after Escape')
                            assert ui()['catalog_actions']['opening'] != opening
                            desk.send('key', 'Home', 'Down', 'Down', 'Right')
                        elif offset > 2:
                            desk.send('key', *(['Down'] * (offset - 2)))
                        wait(lambda: title_row('system:desktop_order.'+key, 'view'), 'select sort by '+key)
                        if key == 'extension':
                            def painted_child():
                                snapshot(desk, base/'view-sort.png')
                                with Image.open(base/'view-sort.png') as image:
                                    def selected(x, y):
                                        r, g, b = image.getpixel((round((parent['x']+x)*scale),
                                                                 round((parent['y']+y)*scale)))[:3]
                                        return b-r > 100
                                    return selected(185, 80) and selected(425, 158) and not selected(425, 132)
                            wait(painted_child, 'parent and extension highlights appear together')
                            if not installed:
                                # The white disclosure mark should straddle the selected
                                # row center, independent of the menu's language and font.
                                cx, cy = parent['x'] + 222, parent['y'] + 80
                                box = tuple(round(v*scale) for v in (cx-8, cy-8, cx+8, cy+8))
                                with Image.open(base/'view-sort.png') as frame:
                                    red = frame.crop(box).getchannel('R')
                                    mark = red.point(lambda v: 255 if v > 140 else 0).getbbox()
                                assert mark and mark[2]-mark[0] >= 5*scale and mark[3]-mark[1] >= 8*scale, mark
                                assert abs(mark[1]+mark[3]-red.height) <= 3*scale, mark
                        if key == 'size':
                            desk.send('click', 1)
                        else:
                            desk.send('key', 'Return')
                        expected = [sample.name] + [files[i] for i in indices]
                        wait(lambda: not shell()['catalog_popup_visible'] and painted_order() == expected,
                             'desktop grid reorders by '+key)
                        assert read_private_json(path.with_name('appearance.json'), 4096).get('desktop_item_order', 'name') == key
                        last = shell()['system_actions']['last']
                        assert last['consumed'] and not last['replayed'] and last['action'] == {
                            'type': 'desktop_order', 'order': key}, last
                    for name in files:
                        (sample.parent/name).unlink()
                    record('View saves all four sort orders and rearranges the live desktop grid')
                record(menu+' can '+verb+' items and calendar through the shared Settings preferences')
            sample.rmdir()
            sample.parent.rmdir()
            strip = [top[key] for key in ('search_button', 'notification_button', 'control_button', 'clock_geometry')]
            assert all(a['x'] + a['width'] == b['x'] for a,b in zip(strip, strip[1:])), strip
            assert all(box['width'] == 32 for box in strip[:-1]), strip
            # Hit the two pixels on opposite sides of the same top-edge seam.
            seam = round(strip[2]['x'] * scale)
            for x, popup in ((seam-1, 'notification_center'), (seam, 'control_center')):
                desk.send('mousemove', x, 0, 'click', 1)
                wait(lambda: shell()['top_panel'][popup]['native_focused'], popup+' opens at the seam')
                if not installed:
                    wait(lambda: shell()['popup_material_radius'] == 24, popup+' uses the card radius')
                if popup == 'control_center' and chinese:
                    labels = shell()['top_panel'][popup]['labels']
                    assert labels == ['控制中心', '声音输出', '显示器', '电源', '网络', '蓝牙', '剪贴板历史记录'], labels
                    def control_frame():
                        # The previous panel's geometry can outlive its focus.
                        geometry = desk.control.request('metrics').get('shell_popup_geometry')
                        if not geometry or not shell()['top_panel'][popup]['native_focused']:
                            return False
                        snapshot(desk, base/'control-center.png')
                        if geometry != desk.control.request('metrics').get('shell_popup_geometry'):
                            return False
                        with Image.open(base/'control-center.png') as frame:
                            # Sample inside the sound badge so its background alone cannot pass.
                            cx, cy = geometry['x'] + 35, geometry['y'] + 68
                            box = tuple(round(v*scale) for v in (cx-9, cy-9, cx+9, cy+9))
                            low, high = frame.crop(box).convert('L').getextrema()
                            return high-low >= 55
                    wait(control_frame, 'control center speaker is painted')
                desk.send('key', 'Escape')
                wait(lambda: not shell()['top_panel'][popup]['visible']
                     and not desk.control.request('metrics').get('shell_popup_geometry'), popup+' unmaps')
            if chinese:
                desk.send('mousemove', round((strip[-1]['x']+strip[-1]['width']/2)*scale), 0, 'click', 1)
                center = wait(lambda: c if (c := shell()['top_panel']['notification_center'])['native_focused']
                              else None, 'clock opens the Chinese notification center')
                assert center['labels'] == ['通知', '勿扰 1 小时', '勿扰模式', '没有通知'], center
                popup = wait(lambda: desk.control.request('metrics').get('shell_popup_geometry'),
                             'mapped clock popup')
                def clock_frame():
                    snapshot(desk, base/'clock-week.png')
                    with Image.open(base/'clock-week.png') as frame:
                        def contrast(x, y, w, h):
                            box = tuple(round(v*scale) for v in (x, y, x+w, y+h))
                            low, high = frame.crop(box).convert('L').getextrema()
                            return high-low
                        x, y = popup['x'], popup['y']
                        if contrast(x+10, y+12, 42, 24) < 55:
                            return False
                        marked = []
                        for day in range(7):
                            cx = x + 14 + (day + .5) * (popup['width']-28)/7
                            if contrast(cx-12, y+118, 24, 20) < 55:
                                return False
                            box = tuple(round(v*scale) for v in (cx-12, y+118, cx+12, y+138))
                            pixels = frame.crop(box).convert('RGB').get_flattened_data()
                            if sum(r > 180 and g < 80 and b < 90 for r, g, b in pixels) > len(pixels)/3:
                                # Stay inside the disc so its pale surroundings cannot pass for text.
                                inner = tuple(round(v*scale) for v in (cx-8, y+121, cx+8, y+135))
                                if frame.crop(inner).convert('L').getextrema()[1] <= 215:
                                    return False
                                marked.append(day)
                        if len(marked) != 1:
                            return False
                        return True
                wait(clock_frame, 'clock header and week appear together')
                if not installed:
                    def toggle_month():
                        desk.send('mousemove', round((popup['x'] + popup['width'] - 28)*scale),
                                  round((popup['y'] + 57)*scale), 'click', 1)
                    toggle_month()
                    def month_frame(current=True):
                        box = desk.control.request('metrics').get('shell_popup_geometry')
                        if not box or box['height'] - popup['height'] not in (122, 152, 182):
                            return False
                        path = base/('clock-month.png' if current else 'clock-next.png')
                        snapshot(desk, path)
                        with Image.open(path) as frame:
                            rows = 1 + (box['height'] - popup['height'] - 32) // 30
                            red = 0
                            for row in range(rows):
                                cy = box['y'] + 160 + row*30
                                area = (box['x'] + 14, cy-10, box['x']+box['width']-14, cy+10)
                                strip = frame.crop(tuple(round(v*scale) for v in area))
                                red += sum(r > 180 and g < 80 and b < 90
                                           for r, g, b in strip.convert('RGB').get_flattened_data())
                                lo, hi = strip.convert('L').getextrema()
                                if hi-lo < 55:
                                    return False
                        return red > 100 if current else red == 0
                    wait(month_frame, 'clock expands to a painted month')
                    if not installed:
                        assert shell()['popup_material_radius'] == 24
                    for inset, current in ((32, False), (75, True)):
                        desk.send('mousemove', round((popup['x']+popup['width']-inset)*scale),
                                  round((popup['y']+110)*scale), 'click', 1)
                        wait(lambda: month_frame(current), 'only the current month marks today')
                    toggle_month()
                    wait(lambda: desk.control.request('metrics').get('shell_popup_geometry') == popup,
                         'month collapses to original week geometry')
                    wait(clock_frame, 'week repaints after collapsing month')
                    record('clock expands the current month and returns to the same week')
                desk.send('key', 'Escape')
                wait(lambda: not shell()['top_panel']['notification_center']['visible']
                     and not desk.control.request('metrics').get('shell_popup_geometry'), 'clock panel unmaps')
                if not installed:
                    wait(lambda: shell()['popup_material_radius'] == 16, 'clock releases its rounded blur mask')
            record('status targets meet at the top edge and adjacent pixels open the correct center')
            desk.send('key', 'Super_L+F2')
            wait(lambda: shell()['top_panel']['desktop_focused'], 'keyboard enters the menu bar')
            desk.send('key', 'End')
            wait(lambda: shell()['top_panel']['clock_geometry']['focused'], 'End reaches the clock')
            for key, button in [('Left', 'control'), ('Left', 'notification'), ('Right', 'control')]:
                desk.send('key', key)
                wait(lambda: shell()['top_panel'][button+'_button']['focused'], key+' reaches '+button)
            desk.send('key', 'Right')
            wait(lambda: shell()['top_panel']['clock_geometry']['focused'], 'Right returns to clock')
            desk.send('key', 'Return')
            wait(lambda: shell()['top_panel']['notification_center']['native_focused'], 'keyboard opens clock')
            snapshot(desk, base/'clock-keyboard.png')
            desk.send('key', 'Escape')
            wait(lambda: not shell()['top_panel']['notification_center']['visible'], 'keyboard closes clock')
            record('End and arrows reach the clock and Return opens Notification Center')
            if shell()['top_panel']['native_focused']:
                desk.send('key', 'Escape')
            wait(lambda: not shell()['top_panel']['native_focused'], 'keyboard leaves the menu bar')
            go = shell()['top_panel']['go_button']
            assert go['visible']
            # The inset selection must not shrink the top-edge pointer target.
            center = round((go['x'] + go['width']/2) * scale)
            desk.send('mousemove', center, 0, 'click', 1)
            wait(lambda: ui().get('catalog_popup_native_focused') and
                 ui()['catalog_actions']['focused'] == 'NewWindow', 'the first desktop opens Go')
            bounds = wait(lambda: b if (b := desk.control.request('metrics').get('shell_popup_geometry'))
                          and b['height'] == 99 and b['width'] == 240 else None, 'Go popup settles')
            def symbols_ready(frame, x, y):
                for row in (19, 45, 80):
                    symbol = frame.crop((x+13, y+row-8, x+29, y+row+8)).convert('L')
                    low, high = symbol.getextrema()
                    if high - low < 100:
                        return False
                return True

            if not installed:
                def neutral_go():
                    image = base/'go-before-hover.png'
                    snapshot(desk, image)
                    with Image.open(image) as frame:
                        x, y = bounds['x'], bounds['y']
                        first, second = [frame.getpixel((x+208, y+dy))[:3] for dy in (19, 45)]
                        return (165 < first[0] < 200 and max(abs(a-b) for a, b in zip(first, second)) < 12
                                and symbols_ready(frame, x, y))
                wait(neutral_go, 'the pointer on Go leaves the first command unhighlighted')
                desk.send('mousemove', bounds['x']+60, bounds['y']+19)
            def painted_menu():
                snapshot(desk, base/'desktop-go.png')
                with Image.open(base/'desktop-go.png') as frame:
                    x, y = bounds['x'], bounds['y']
                    selected = frame.getpixel((x+208, y+19))[:3]
                    panel = frame.getpixel((x+208, y+45))[:3]
                    corner = frame.getpixel((x+1, y+1))[:3]
                    return (symbols_ready(frame, x, y) and selected[2]-selected[0] > 80 and max(corner) < 140
                            and 165 < panel[0] < 200 and panel[2] > panel[0]+7)
            wait(painted_menu, 'translucent Go with a clear corner and solid selection')
            with Image.open(base/'desktop.png') as idle, Image.open(base/'desktop-go.png') as opened:
                def lift(y):
                    return opened.getpixel((center, y))[0] - idle.getpixel((center, y))[0]
                levels = [lift(y) for y in (0, 1, 3, 24, 26, 27)]
                assert all(abs(levels[i]) <= 2 for i in (0, 1, 4, 5)), levels
                assert min(levels[2:4]) > 30, levels
                record(f'top-edge click opens Go with a two-pixel inset highlight: {levels}')
            preference = path.with_name('appearance.json')
            tokens = json.loads((ROOT/'ui/tokens.json').read_text())
            def menu_scheme(scheme, accent='default'):
                name = base/f'desktop-go-{scheme}-{accent}.png'
                palette = tokens['colors']['light'] | tokens['accents'][accent].get('colors', {}).get('light', {})
                snapshot(desk, name)
                with Image.open(name) as frame:
                    x, y = bounds['x'], bounds['y']
                    selected = frame.getpixel((x+208, y+19))[:3]
                    if selected != tuple(bytes.fromhex(palette['accent'][1:])):
                        return False
                    # At a six-pixel inset the 16px panel leaves a 10px
                    # selection arc. Check both corners away from the glyphs.
                    for edge, direction in ((x+6, 1), (x+bounds['width']-7, -1)):
                        if frame.getpixel((edge+3*direction, y+7))[:3] == selected:
                            return False
                        if frame.getpixel((edge+5*direction, y+11))[:3] != selected:
                            return False
                    for left, right in ((13, 29), (36, 75)):
                        selected_ink = frame.crop((x+left, y+11, x+right, y+27)).convert('L')
                        if sum(selected_ink.histogram()[200:]) < 12:
                            return False
                    dark = scheme == 'dark'
                    # Bottom insets of Files, Settings and the launcher are
                    # unpainted by the face, gear and nine application glyphs.
                    if not installed:
                        # The one-pixel divider sits between Filesystem and Trash.
                        # It should darken light glass and lighten dark glass.
                        def divider_delta(dx):
                            row = [frame.getpixel((x+dx, y+dy))[1] for dy in (61, 62, 63)]
                            return (row[1] - (row[0]+row[2])/2) * (1 if dark else -1)
                        if not 18 <= divider_delta(120) <= 42 or abs(divider_delta(10)) > 3:
                            return False
                        cy = dock['y'] + dock['height']/2
                        def green(i, dy):
                            cx = dock['x'] + centers[i]
                            return frame.getpixel((int(cx*scale), int((cy+dy)*scale)))[1]
                        if any((green(i, 20) < 100) != dark for i in (0, 3, 4)):
                            return False
                        # The smile switches polarity with its background.
                        if (green(0, 11) > 140) != dark:
                            return False
                    panel = frame.getpixel((x+208, y+45))[:3]
                    if (max(panel) < 100) != dark:
                        return False
                    # Inside the rim, outside the selected row, the glass catches
                    # light at the top and shades gently towards the lower edge.
                    lip = frame.getpixel((x+208, y+3))[0]
                    foot = frame.getpixel((x+208, y+bounds['height']-6))[0]
                    rim = frame.getpixel((x+208, y+1))[0]
                    if not panel[0]+6 <= lip < rim or foot >= panel[0]:
                        return False
                    for center in (45, 80):
                        for left, right in ((13, 29), (36, 75)):
                            ink = frame.crop((x+left, y+center-8, x+right, y+center+8)).convert('L')
                            bins = ink.histogram()
                            if sum(bins[160:] if dark else bins[:110]) < 12:
                                return False
                    return ui()['catalog_actions']['focused'] == 'NewWindow'
            try:
                write_private_json(preference, dict(appearance, scheme='dark'))
                wait(lambda: menu_scheme('dark'), 'open Go repaints the selected row, labels and symbols in dark mode')
                write_private_json(preference, dict(appearance, scheme='dark', accent='rose'))
                wait(lambda: menu_scheme('dark', 'rose'), 'Go uses the selected rose accent with light ink')
            finally:
                write_private_json(preference, appearance)
            wait(lambda: menu_scheme('light'), 'Go returns to light mode without losing keyboard focus')
            record('the open desktop menu follows dark and light appearances without reopening')
            opening = ui()['catalog_actions']['opening']
            assert opening
            def switched(name):
                state = shell()
                top = state['top_panel']
                actions = state['switcher_ui']['catalog_actions']
                items = [row.get('desktop_action') for row in state['filtered_catalog']]
                expected = ['NewWindow', 'OpenFilesystem', 'OpenTrash'] if name == 'go' else [
                    'NewWindow', 'OpenTrash', 'ReviewEmptyTrash']
                box = desk.control.request('metrics').get('shell_popup_geometry')
                return (box and abs(box['x'] - top[name+'_button']['x']) <= 1
                        and top['selected_menu'] == name and items == expected
                        and actions.get('opening') == opening and actions['focused'] == 'NewWindow'
                        and state['switcher_ui']['catalog_popup_native_focused'])
            def viewing():
                state = shell()
                actions = state['switcher_ui']['catalog_actions']
                return (state['top_panel']['selected_menu'] == 'view'
                        and actions.get('opening') == opening
                        and actions.get('result_desktop_id') == 'system:desktop_items.show'
                        and state['switcher_ui']['catalog_popup_native_focused'])
            assert top['view_button']['visible']
            for name in ('file', 'view', 'go'):
                button = top[name+'_button']
                desk.send('mousemove', round((button['x']+button['width']/2)*scale), 0)
                wait(viewing if name == "view" else lambda: switched(name), 'same popup follows pointer to '+name)
            desk.send('keydown', 'Return')
            try:
                desk.send('key', 'Left')
                wait(viewing, 'Left cancels held Home and selects View')
                desk.send('key', 'Left')
                wait(lambda: switched('file'), 'Left reaches File')
            finally:
                desk.send('keyup', 'Return')
            desk.send('key', 'Right')
            wait(viewing, 'Right reaches View')
            desk.send('key', 'Right')
            wait(lambda: switched('go'), 'Right returns to Go without launching the old command')
            record('File, View and Go switch under pointer and keyboard without carrying a held confirmation')
            def workspace_page(page):
                menu = shell()['top_panel']['menu']
                first = ('新建桌面', '未选中窗口') if chinese else ('New Desktop', 'No selected window')
                return (menu['visible'] and menu['native_focused'] and menu['opening'] == opening
                        and menu['page'] == page and menu['focused_action'] ==
                        (first[0] if page == 'desktops' else first[1]))
            desk.send('key', 'Right')
            wait(lambda: workspace_page('desktops'), 'Go moves into Spaces without reopening')
            if chinese:
                assert any(row['name'] == '切换到桌面 1' for row in shell()['top_panel']['menu']['actions'])
            revision = desk.state()['workspaces']['revision']
            desk.send('keydown', 'Return')
            try:
                desk.send('key', 'Left')
                wait(lambda: switched('go'), 'Left leaves Spaces and cancels held New Desktop')
            finally:
                desk.send('keyup', 'Return')
            for name, page in [('desktop', 'desktops'), ('window', 'window')]:
                button = top[name+'_button']
                desk.send('mousemove', round((button['x']+button['width']/2)*scale), 0)
                wait(lambda: workspace_page(page), 'the original popup follows the pointer to '+page)
                def presented_page():
                    box = desk.control.request('metrics').get('shell_popup_geometry')
                    expected_width = 360 if page == 'desktops' else 240
                    if not box or box['width'] != expected_width or abs(box['x']-button['x']) > 1:
                        return False
                    if (box['height'] > 100) != (page == 'desktops'):
                        return False
                    image = base/('from-go-'+name+'.png')
                    snapshot(desk, image)
                    with Image.open(image) as frame:
                        x, y = round((box['x']+expected_width-80)*scale), round((box['y']+26)*scale)
                        if page == 'desktops':
                            accent = tuple(bytes.fromhex(tokens['colors']['light']['accent'][1:]))
                            # Reject a previous Home row scaled to the new surface dimensions.
                            return (frame.getpixel((x, y))[:3] == accent
                                    and frame.getpixel((x, y+round(31*scale)))[:3] != accent)
                        # The empty Window menu shows a symbol and muted text, with no
                        # selected row. A compressed Spaces frame can match its size.
                        left = round((box['x'] + 42)*scale)
                        middle = round((box['y'] + box['height']/2)*scale)
                        icon_x = round((box['x'] + 26)*scale)
                        icon = frame.crop((icon_x-8, middle-8, icon_x+8, middle+8)).convert('L')
                        title = frame.crop((left, middle-8, left+124, middle+8)).convert('L')
                        ink_rows = sum(title.crop((0, i, title.width, i+1)).getextrema()[0] < 110
                                       for i in range(title.height))
                        return (icon.getextrema()[0] < 135 and ink_rows >= 8 and min(frame.getpixel((x, y))[:3]) > 130
                                and max(frame.getpixel((x, y+round(55*scale)))[:3]) < 140)
                wait(presented_page, 'the compositor presents the resized '+page+' page')
                if page == 'desktops' and not desk.remote:
                    box = desk.control.request('metrics')['shell_popup_geometry']
                    if not installed:
                        with Image.open(base/'from-go-desktop.png') as frame:
                            accent = tuple(bytes.fromhex(tokens['colors']['light']['accent'][1:]))
                            x = round((box['x'] + box['width'] - 80)*scale)
                            inset = next(i for i in range(16) if frame.getpixel((x, round((box['y']+i)*scale)))[:3] == accent)
                            assert 5 <= inset <= 7, inset
                    # The expanded move binding reaches left of the compact arrow pair.
                    # CJK line metrics push the second hint down by nine pixels.
                    move_y = 203 if chinese else 194
                    def binding_ink(image):
                        with Image.open(image) as frame:
                            area = tuple(round((box[axis] + offset)*scale) for axis, offset in
                                         [('x', 180), ('y', move_y-7), ('x', 269), ('y', move_y+8)])
                            return frame.crop(area).convert('L').getextrema()[0]
                    assert binding_ink(base/'from-go-desktop.png') > 150
                    desk.send('mousemove', round((box['x']+315)*scale), round((box['y']+move_y)*scale))
                    def expanded_binding():
                        image = base/'spaces-binding.png'
                        snapshot(desk, image)
                        return binding_ink(image) < 145
                    wait(expanded_binding, 'hover reveals the Linux move shortcut')
                    assert desk.control.request('metrics')['shell_popup_geometry'] == box
                    record('Spaces expands the directional shortcut without resizing the menu')
            desk.send('mousemove', center, 0)
            wait(lambda: switched('go'), 'Window returns to Go under the pointer')
            assert desk.state()['workspaces']['revision'] == revision
            record('Go, Spaces and Window share an opening without committing a held New Desktop')
            desk.send('key', 'Escape')
            wait(lambda: not shell().get('catalog_popup_visible'), 'Go closes before Dock input')
            record('Go paints over the first-login wallpaper and closes without opening a window')
            first, second = (row['geometry'] for row in buttons[:2])
            def check_moving_tip(key, label, cx):
                positions = []
                painted = []
                # Stay between the pin grip and the window chooser.
                for dx, shift in ((-18, 1.35), (18, -1.35)):
                    desk.send('mousemove', round((dock['x'] + cx + dx)*scale),
                              round((dock['y'] + dock['height']/2)*scale))
                    def aligned_tip():
                        hint = ui()['dock_name_hint']
                        if hint.get('text') != label or hint.get('tip_x') is None:
                            return None
                        return hint if abs(hint['tip_x'] - cx - shift) <= 0.5 else None
                    hint = wait(aligned_tip, key+' hint points at the displaced icon')
                    assert abs(hint['x'] + hint['width']/2 - cx) <= .5, hint
                    positions.append(hint['x'])
                    def painted_tip():
                        path = base/f'{key}-hint-{dx:+}.png'
                        snapshot(desk, path)
                        x = (dock['x'] + cx)*scale
                        y = round((dock['y'] - 11)*scale)
                        with Image.open(path) as image:
                            strip = image.crop((round(x)-10, y, round(x)+10, y+1)).convert('L')
                        pixels = [i for i in range(20) if strip.getpixel((i, 0)) > 140]
                        if not 2 <= len(pixels) <= 8:
                            return None
                        center = round(x)-10 + (pixels[0]+pixels[-1]+1)/2
                        if abs(center - (dock['x'] + hint['tip_x'])*scale) > 0.55:
                            return None
                        return center
                    painted.append(wait(painted_tip, key+' tip paints under its label'))
                assert painted[0] - painted[1] >= 1.5*scale, painted
                assert positions[0] == positions[1], positions
                record(key+' hint tip follows the artwork without moving its label')
            check_moving_tip('terminal', rows()[1]['name'], centers[1])
            boundary = (first['x'] + first['width'] + second['x']) / 2
            desk.send('mousemove', round((dock['x'] + boundary)*scale),
                      round((dock['y'] + dock['height']/2)*scale))

            def shared_peak():
                left, right, *rest = ui()['dock_buttons']
                return (min(left['icon_scale'], right['icon_scale']) > 1.18
                        and abs(left['icon_scale'] - right['icon_scale']) < 0.02
                        and left['icon_spread'] < -1.9 and right['icon_spread'] > 1.9
                        and all(b['icon_scale'] == 1 and b['icon_spread'] == 0 for b in rest))

            wait(shared_peak, 'Files and Terminal share magnification at the midpoint')
            assert [b['geometry'] for b in ui()['dock_buttons'][:2]] == [first, second]
            record('pin artwork spreads around the pointer without moving either activation target')
            snapshot(desk, base/'between-pins.png')
            with Image.open(base/'between-pins.png') as frame:
                # At the raised midline the facing rims bracket a dark gap.
                mid = round((dock['x'] + boundary)*scale)
                row = round((dock['y'] + dock['height']/2 - 6)*scale)
                gray = frame.convert('L')
                def rim_distance(direction):
                    return next(i for i in range(1, round(10*scale))
                                if gray.getpixel((mid + direction*i, row)) > 145)
                gap = rim_distance(-1) + rim_distance(1) - 1
                assert 10*scale <= gap <= 14*scale, gap
                record(f'Files and Terminal leave {gap} pixels between their facing rims')
            # Sample the porcelain base and blue profile away from facial
            # strokes. Magnification should carry blue into the former rim.
            for name, enlarged in (('desktop', False), ('between-pins', True)):
                with Image.open(base/(name+'.png')) as image:
                    y = round((dock['y'] + dock['height']/2)*scale)
                    def pixel(dx):
                        return image.getpixel((round((dock['x'] + centers[0] + dx - (2 if enlarged else 0))*scale), y))[:3]
                    # Terminal scales around the bottom center of the 48px artwork.
                    zoom = 1.2 if enlarged else 1
                    def screen(u, v):
                        px = dock['x'] + centers[1] + (2 if enlarged else 0) + (u-32)*0.75*zoom
                        py = dock['y'] + dock['height']/2 + 24 + (v-64)*0.75*zoom
                        return image.getpixel((round(px*scale), round(py*scale)))[:3]
                    prompt = [screen(19, 22), screen(19, 36), screen(40, 40)]
                    assert all(min(rgb) > 165 for rgb in prompt), (name, prompt)
                    assert max(screen(38, 33)) < 65, name
                    assert screen(40, 13)[0] - screen(40, 49)[0] > 42, name
                    if not installed:
                        lower = screen(43, 53)
                        assert lower[2] - lower[0] > 22 and max(lower) < 125, (name, lower)
                    porcelain, profile, edge = pixel(-13), pixel(10), pixel(21)
                    assert min(porcelain) > 205 and profile[2] - profile[0] > 155, (name, porcelain, profile)
                    assert (edge[2] - edge[0] > 155 if enlarged else min(edge) > 175), (name, edge)
            record('Terminal keeps both chevron strokes and cursor bright under the glass reflection')
            record('Files keeps its white base and the blue inset expands into the resting rim')
            record('the pointer crosses between Files and Terminal without shrinking both')
            tools = ['launcher', 'apps', 'windows', 'desktops', 'top-menus', 'trash']
            boxes = {c['key']: c['geometry'] for c in controls if c['key'] in tools}
            settings = buttons[-1]['geometry']
            grid = boxes['launcher']
            divider = (settings['x'] + settings['width'] + grid['x']) / 2
            crossings = (
                    (-16, 1.22, 1.26, 1.10, 1.17),
                    (0, 1.17, 1.22, 1.17, 1.22),
                    (16, 1.10, 1.17, 1.22, 1.26))
            # Reverse across the seam, then jump back from the first two pins.
            for step, (dx, app_min, app_max, grid_min, grid_max) in enumerate(
                    crossings + crossings[-2::-1] + crossings):
                if step == 5:
                    desk.send('mousemove', round((dock['x'] + boundary)*scale),
                              round((dock['y'] + dock['height']/2)*scale))
                    wait(shared_peak, 'reset magnification at Files and Terminal')
                desk.send('mousemove', round((dock['x'] + divider + dx)*scale),
                          round((dock['y'] + dock['height']/2)*scale))

                def crossover():
                    view = ui()
                    app = view['dock_buttons'][-1]
                    launcher = next(c for c in view['dock_controls'] if c['key'] == 'launcher')
                    assert app['geometry'] == settings and launcher['geometry'] == grid
                    return (app_min < app['icon_scale'] < app_max
                            and grid_min < launcher['tool_scale'] < grid_max
                            and (dx or abs(app['icon_scale'] - launcher['tool_scale']) < .01))

                try:
                    wait(crossover, f'continuous Settings and Applications magnification at offset {dx}', 4)
                except AssertionError:
                    (base/'divider.json').write_text(json.dumps(dict(step=step, dx=dx, ui=ui()), indent=2))
                    snapshot(desk, base/'divider.png')
                    raise
                if step == 1:
                    snapshot(desk, base/'between-sections.png')
            # Sample teeth and gaps at radius 20 in the 64-unit drawing.
            # The 48px icon scales about its bottom edge at the crossover.
            for name, zoom in (('desktop', 1), ('between-sections', 1.2)):
                with Image.open(base/(name+'.png')) as image:
                    gray = image.convert('L')
                cx = round((dock['x'] + settings['x'] + settings['width']/2 - (2 if zoom > 1 else 0))*scale)
                cy = round((dock['y'] + dock['height']/2 - 24*(zoom-1))*scale)
                radius = 15 * zoom * scale
                ring = [gray.getpixel((int(cx + radius*math.sin(i*math.pi/20)),
                                       int(cy - radius*math.cos(i*math.pi/20)))) for i in range(40)]
                separation = min(ring[i] - max(ring[i-1], ring[i+1]) for i in range(0, 40, 2))
                assert separation >= 55, (name, cx, cy, separation, ring)
                record(f'{name}: all Settings teeth separate from both gaps by at least {separation} gray levels')
            record('magnification crosses the Settings divider in both directions and after a jump from Files')
            for left, right in zip(tools, tools[1:]):
                x = (boxes[left]['x'] + boxes[left]['width'] + boxes[right]['x']) / 2
                desk.send('mousemove', round((dock['x'] + x)*scale),
                          round((dock['y'] + dock['height']/2)*scale))

                def shared_tools():
                    current = {c['key']: c for c in ui()['dock_controls'] if c['key'] in tools}
                    assert {k: c['geometry'] for k, c in current.items()} == boxes
                    a, b = (current[k]['tool_scale'] for k in (left, right))
                    if right == 'trash':
                        # The taller can has less vertical headroom.
                        return a > 1.17 and 1.12 < b < a and all(
                            c['tool_scale'] == 1 for k, c in current.items() if k not in (left, right))
                    return min(a, b) > 1.17 and abs(a-b) < 0.01 and all(
                        c['tool_scale'] == 1 for k, c in current.items() if k not in (left, right))

                wait(shared_tools, f'{left} and {right} share the peak without moving their buttons')
                if right == 'desktops':
                    snapshot(desk, base/'between-tools.png')
            record('all five tool gaps share magnification, including the Trash divider')
            check_moving_tip('windows', tool_names['windows'], boxes['windows']['x'] + boxes['windows']['width']/2)
            # The icons pivot around their base. The reflected light must reach
            # inside the lower edge, leaving a separate dark contact shadow.
            for stage, keys in [('desktop', tools[1:5]), ('between-tools', ['windows', 'desktops'])]:
                with Image.open(base/(stage+'.png')) as frame:
                    gray = frame.convert('L')
                for key in keys:
                    box = boxes[key]
                    cx = (dock['x'] + box['x'] + box['width']/2)*scale
                    cy = (dock['y'] + dock['height']/2)*scale
                    def band(dy):
                        return sum(gray.getpixel((round(cx+i*scale), round(cy+dy*scale)))
                                   for i in range(-2, 3))/5
                    face, rim, shadow = map(band, (20, 21, 23))
                    assert rim > face+25 and rim > shadow+35, (stage, key, face, rim, shadow)
                record(f'{stage} keeps the lower reflection separate from the tile and shadow')
        for key, label in tool_names.items():
            box = next(row['geometry'] for row in ui()['dock_controls'] if row['key'] == key)
            desk.send('mousemove', round((dock['x'] + box['x'] + box['width']/2)*scale),
                      round((dock['y'] + box['y'] + box['height']/2)*scale))
            wait(lambda: named(label, 'pointer'), 'untruncated tool name for '+key)
            hint = ui()['dock_name_hint']
            assert hint['y'] + hint['height'] <= dock['y'], hint
            if not installed:
                wait(lambda: next(c['tool_scale'] for c in ui()['dock_controls'] if c['key'] == key) >= 1.24,
                     'magnification settles independently of the name hint for '+key)
            if key == 'apps' and not installed:
                peak = next(c['tool_scale'] for c in ui()['dock_controls'] if c['key'] == key)
                # The Shell can publish the final scale before its last frame
                # reaches the display. Wait for the raised rim in the capture.
                def cards_raised():
                    snapshot(desk, base/'apps-tool.png')
                    with Image.open(base/'apps-tool.png') as frame:
                        x = dock['x'] + box['x'] + box['width']/2
                        y = dock['y'] + dock['height']/2 + 24 - 46*peak
                        return frame.getpixel((round(x*scale), round(y*scale)))[2] > 220
                wait(cards_raised, 'application card rim reaches the magnified position')
                for stage, zoom in [('desktop', 1), ('apps-tool', peak)]:
                    with Image.open(base/(stage+'.png')) as frame:
                        cx = dock['x'] + box['x'] + box['width']/2
                        cy = dock['y'] + dock['height']/2 - 24*(zoom-1)
                        def card_pixel(dx, dy):
                            return frame.getpixel((round((cx+dx*zoom)*scale),
                                                   round((cy+dy*zoom)*scale)))
                        rear, middle, shade = (card_pixel(dx, 0) for dx in (-13, -7, -3))
                        assert rear[1] > rear[0]+40 and middle[0] > middle[1]+70, (rear, middle)
                        assert middle[2] > shade[2]+10, (stage, middle, shade)
                        face, mark = card_pixel(13, 1), card_pixel(7, 1)
                        assert min(face) > 200 and mark[2] > mark[1]+110, (stage, face, mark)
                record('application cards keep distinct layers, shadow and mark at rest and magnified')
            if key == 'windows' and not installed:
                snapshot(desk, base/'window-tool.png')
                x = dock['x'] + box['x'] + box['width']/2
                y = dock['y'] + box['y'] + box['height']/2
                with Image.open(base/'window-tool.png') as frame:
                    # The foreground thumbnail has a red coastline below its sun.
                    coast = frame.crop(tuple(round(v*scale) for v in
                                             (x, y+5, x+21, y+17))).convert('RGB')
                    red = sum(n for n, (r, g, b) in coast.getcolors(coast.width*coast.height)
                              if r > 195 and g < 100 and b < 120)
                    assert red >= 20*scale*scale, red
            if key == 'top-menus' and not installed:
                def menu_tool_painted():
                    snapshot(desk, base/'menu-tool.png')
                    with Image.open(base/'menu-tool.png') as frame:
                        # The dark pointer sits inside the bright lower-right quadrant.
                        x = (dock['x'] + box['x'] + box['width']/2)*scale
                        y = (dock['y'] + box['y'] + box['height']/2)*scale
                        patch = frame.crop((round(x+4*scale), round(y), round(x+20*scale), round(y+19*scale)))
                        dark = sum(n for n, rgb in patch.convert('RGB').getcolors(patch.width*patch.height)
                                   if max(rgb) < 100)
                        if dark < 18*scale*scale:
                            return False
                        # The selected menu row extends above and below its white label.
                        stripe = frame.crop((round(x-12*scale), round(y-14*scale),
                                             round(x-8*scale), round(y-1*scale))).convert('RGB')
                        warm = sum(n for n, (r, g, b) in stripe.getcolors(stripe.width*stripe.height)
                                   if r > 220 and g < 160 and b < 110)
                        return warm >= stripe.width * stripe.height / 2
                wait(menu_tool_painted, 'menu tool pointer and selection reach their magnified positions')
        record('tool names appear above the Dock without obscuring their icons')
        desk.click(dock, ui()['buttons']['launcher'])
        wait(lambda: ui().get('catalog_popup_native_focused'), 'grid opens Applications')
        if not installed:
            actions = wait(lambda: a if (a := ui()['catalog_actions']).get('search_focused')
                           and a.get('scope_labels') else None, 'launcher search and scopes')
            leading = shell()['filtered_catalog'][:len(PINS)]
            assert [item['desktop_id'] for item in leading] == PINS, leading
            assert [item['name'] for item in leading] == [row['name'] for row in rows()[:len(PINS)]]
            record('empty application search starts with the localized Dock pins in order')
            assert actions['search_placeholder'] == ('搜索应用程序' if chinese else 'Search applications')
            assert actions['scope_labels'] == (['文件', '文本', '系统', '计划'] if chinese
                                               else ['Files', 'Text', 'System', 'Plans'])
            if chinese:
                assert actions['search_status'].endswith(' 个应用程序'), actions['search_status']
            def scopes_painted():
                popup = desk.control.request('metrics').get('shell_popup_geometry')
                buttons = ui()['catalog_actions']['search_scopes']
                if not popup or len(buttons) != 4:
                    return False
                snapshot(desk, base/'launcher-search.png')
                with Image.open(base/'launcher-search.png') as frame:
                    # A capture may precede presentation. Once all four labels
                    # are readable, missing symbols must fail on that same frame.
                    for button in buttons:
                        x, y = (popup[k] + button[k] for k in ('x', 'y'))
                        label = frame.crop(tuple(round(v*scale) for v in
                            (x+button['width']/2, y+7, x+button['width']-6, y+29))).convert('L')
                        histogram = label.histogram()
                        if sum(histogram[:130]) < 8 or sum(histogram[235:]) < label.width*label.height/2:
                            return False
                    # Require icons on the first sample with readable labels. Sample the
                    # interior so the selection background cannot pass by itself.
                    row = ui()['catalog_actions'].get('result_popup_geometry')
                    if not row:
                        return False
                    assert ui()['catalog_actions']['grid_columns'] == 4
                    for index in range(len(PINS)):
                        cx = popup['x'] + row['x'] + row['width']/2 + index*(row['width']+4)
                        cy = popup['y'] + row['y'] + 32
                        tile = frame.crop(tuple(round(v*scale) for v in
                            (cx-12, cy-12, cx+12, cy+12))).convert('L')
                        low, high = tile.getextrema()
                        assert high - low >= 60, (index, low, high)
                    for button in buttons:
                        x, y = (popup[k] + button[k] for k in ('x', 'y'))
                        patch = frame.crop(tuple(round(v*scale) for v in
                            (x+4, y+7, x+button['width']/2, y+29))).convert('RGB')
                        colors = patch.getcolors(patch.width * patch.height)
                        assert sum(n for n, (r, g, b) in colors if b-r > 90) >= 8, button
                return True
            wait(scopes_painted, 'four pinned icons and four launcher category symbols are painted')
        desk.send('key', 'Escape')
        wait(lambda: not shell().get('catalog_popup_visible')
             and not desk.control.request('metrics')['shell_popup_geometry'],
             'Applications closes and releases its native popup')
        desk.send('key', 'Super_L+F6')
        wait(lambda: ui().get('dock_focus') == 'launcher', 'Dock keyboard entry')
        selected = 'launcher'
        for _ in ui()['dock_controls']:
            desk.send('key', 'Tab')
            selected = wait(lambda: key if (key := ui().get('dock_focus')) and key != selected else None,
                            'Tab advances through the Dock')
            if selected == 'application:'+str(target(PINS[0])[0]):
                break
        wait(lambda: named('文件管理器' if chinese else 'Files', 'keyboard'), 'untruncated name over the focused Files icon')
        desk.send('key', 'Escape')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'keyboard navigation ends')
        record('grid opens Applications and keyboard navigation reads Files')
        for entry in PINS:
            identity, box = target(entry)
            name = next(row['name'] for row in rows() if row['pin_id'] == entry)
            if chinese:
                assert name == ['文件管理器', '终端', '备忘录', '系统设置'][PINS.index(entry)], (entry, name)
            desk.send('mousemove', round((dock['x'] + box['x'] + box['width']/2)*scale),
                      round((dock['y'] + box['y'] + box['height']/2)*scale))
            wait(lambda: named(name, 'pointer'), 'untruncated hover name for '+entry)
            desk.click(dock, box)
            app_id = 'org.luma.Probe' if entry == 'org.luma.Notes.desktop' else entry.removesuffix('.desktop')
            window = wait(lambda: w if (w := desk.window(app_id)) and w['active']
                          else None, 'active window for '+entry)
            wait(lambda: any(r['id'] == identity and r['pin_id'] == entry and r['pinned']
                             and r['launch_state'] == 'running' and window['id'] in r['window_ids']
                             for r in rows()), 'running pin owns its new window')
            assert [r['pin_id'] for r in rows()] == PINS
            wait(lambda: shell()['top_panel']['name'] == name, 'menu bar matches Dock for '+entry)
            record(entry+' shows its name and launches in place without a duplicate')
            if entry == PINS[0] and not installed:
                work = desk.state()['outputs'][0]['work_area']
                origin = (window['x'], window['y'])
                expected = (work['x'] + (work['width'] - window['width']) // 2,
                            work['y'] + (work['height'] - window['height']) // 2)
                assert origin == expected, (origin, expected, work)
                record(f'first Files window centers at {origin} between menu bar and Dock')

                header_samples = []

                def presented_header():
                    top = shell()['top_panel']
                    if top['window'] != str(window['id']):
                        return None
                    button = top['window_button']
                    live = dict(panelWidth=top['width'], window=top['window'], exported=top['application_menu']['visible'],
                                x=button['x'], width=button['width'])
                    sample = dict(live=live, swapped=top['swapped_header'], hovered=button['hovered'])
                    if not header_samples or header_samples[-1] != sample:
                        header_samples.append(sample)
                    return top if live == sample['swapped'] else None

                def open_window_menu(*, await_export=False):
                    button = wait(presented_header, 'panel presents the active Files window')['window_button']
                    desk.send('mousemove', round((button['x'] + button['width']/2)*scale), 0)
                    if await_export:
                        aimed = wait(lambda: t if (t := presented_header()) and
                                     (t['window_button']['hovered'] or t['application_menu']['visible'])
                                     else None, 'pointer reaches Window')
                        if not aimed['application_menu']['visible']:
                            wait(lambda: shell()['top_panel']['application_menu']['entries'], 'Files exports under pointer')
                            held = shell()['top_panel']
                            assert held['window_button']['x'] == button['x'] and not held['application_menu']['visible']
                            record('Window stays under the pointer before the first click during Files export')
                        elif aimed['window_button']['x'] != button['x']:
                            # The export was already presented before the pointer reached the header.
                            button = aimed['window_button']
                            desk.send('mousemove', round((button['x'] + button['width']/2)*scale), 0)
                    desk.send('click', 1)
                    wait(files_menu, 'window commands target Files')
                    top = shell()['top_panel']
                    if not installed:
                        press = top['window_button']['press']
                        header_samples.append(dict(press=press, opened=top['window_button']['x']))
                        write_private_json(base/'files-header-samples.json', header_samples)
                        assert press['window'] == str(window['id']) and press['x'] == button['x'], press
                        assert top['window_button']['x'] == press['x'], header_samples
                    return button['x'], top['menu']['opening']

                expected = {'激活窗口', '最小化', '关闭窗口'} if chinese else {'Activate Window', 'Minimize', 'Close Window'}

                def files_menu():
                    menu = shell()['top_panel']['menu']
                    return (menu.get('native_focused') and menu.get('window') == str(window['id'])
                            and expected <= {row['name'] for row in menu['actions']})
                if keyboard_export:
                    desk.send('key', 'Super_L+F2')
                    wait(lambda: shell()['top_panel']['desktop_focused'], 'keyboard reaches Spaces during startup')
                    desk.send('key', 'Right')
                    aimed = wait(lambda: t if (t := presented_header()) and t['window_focused'] else None,
                                 'keyboard reaches Window during startup')
                    start = aimed['window_button']['x']
                    wait(lambda: shell()['top_panel']['application_menu']['entries'], 'Files exports under keyboard focus')
                    held = shell()['top_panel']
                    assert held['window_focused'] and held['window_button']['x'] == start
                    assert not aimed['application_menu']['visible'], 'Files already exported before keyboard focus'
                    assert not held['application_menu']['visible']
                    desk.send('key', 'Return')
                    wait(files_menu, 'keyboard opens Window for Files')
                    opening = shell()['top_panel']['menu']['opening']
                    record(f'Keyboard focus holds Window at {start} through Files export')
                else:
                    start, opening = open_window_menu(await_export=not installed and not chinese)

                def painted_files_menu(width=output['width'], loading=False):
                    bounds = desk.control.request('metrics').get('shell_popup_geometry')
                    top = shell()['top_panel']
                    if (not bounds or top['width'] != width or top['menu']['opening'] != opening
                            or bool(top['application_menu']['headers']) != (width >= (600 if installed else 480) and not loading)):
                        return False
                    if top['menu']['window'] != str(window['id']) or not top['menu']['native_focused']:
                        return False
                    if width >= 600 and not installed and not 278 <= bounds["width"] <= 282:
                        return False
                    left = min(top['window_button']['x'], top['width'] - bounds['width'])
                    if abs(bounds['x'] - left) > 1:
                        return False
                    image = base/('files-window-loading.png' if loading else
                                  'files-window-menu.png' if width >= 600 else 'files-window-compact.png')
                    snapshot(desk, image)
                    with Image.open(image) as frame:
                        x, y = bounds['x'], bounds['y']
                        # The late-export and compact menus can cover the controls.
                        if width == output['width'] and not loading and x >= origin[0]+72:
                            discs = [frame.getpixel((round((origin[0]+dx)*scale),
                                                     round((origin[1]+26)*scale)))[:3]
                                     for dx in (22, 42, 62)]
                            if discs != [(255, 95, 87), (254, 188, 46), (40, 200, 64)]:
                                return False
                        area = frame.crop(tuple(round(v*scale) for v in (x+10, y+8, x+100, y+80)))
                        colors = area.convert('RGB').getcolors(area.width * area.height)
                        return sum(n for n, (r, g, b) in colors if b-r > 100) > 500
                wait(lambda: shell()['top_panel']['application_menu']['entries'], 'Files exports commands')
                delayed = not shell()['top_panel']['application_menu']['visible']
                if delayed:
                    wait(lambda: painted_files_menu(loading=True), 'late export preserves open Window popup')
                    assert shell()['top_panel']['window_button']['x'] == start
                    loading_x = shell()['top_panel']['application_geometry']['x']
                    record(f'Window stays at {start} while Files exports its menu')
                    desk.send('key', 'Escape')
                    wait(lambda: not (top := shell()['top_panel'])['menu']['visible']
                         and top['application_menu']['headers']
                         and not desk.control.request('metrics').get('shell_popup_geometry'),
                         'dismissal reveals exported headers')
                    if keyboard_export:
                        def keyboard_owner():
                            state = desk.state()
                            panel = shell()['top_panel']
                            files = next((w for w in state['windows'] if w['id'] == window['id']), {})
                            sample = (state['dock_keyboard'], panel['native_focused'], files.get('active'))
                            if not owners or owners[-1] != sample:
                                owners.append(sample)
                                write_private_json(base/'files-focus.json', owners)
                            if files.get('active'):
                                return 'files'
                            if state['dock_keyboard']['active'] and panel['native_focused']:
                                return 'panel'
                        owners = []
                        if wait(keyboard_owner, 'focus after keyboard popup dismissal') == 'panel':
                            desk.send('key', 'Escape')
                        wait(lambda: keyboard_owner() == 'files', 'return keyboard focus to Files')
                    start, opening = open_window_menu()
                wait(painted_files_menu, 'the Files window menu paints its selected row')
                files_origin = shell()['top_panel']['application_geometry']['x']
                assert files_origin == desktop_origin, (desktop_origin, files_origin)
                record(f'Desktop and Files share the same title origin at {files_origin}')
                if delayed:
                    top = shell()['top_panel']
                    title = top['application_geometry']
                    assert title['x'] == loading_x, (loading_x, title)
                    # Include both gutters so a shifted label cannot be clipped out.
                    system = top['system_button']
                    box = tuple(round(v*scale) for v in (system['x'] + system['width'], 0,
                                top['application_menu']['headers'][0]['x'], top['height']))
                    def title_ink(stage):
                        with Image.open(base/f'files-window-{stage}.png') as frame:
                            return frame.crop(box).convert('L').point(lambda v: 255 if v > 160 else 0)
                    before, after = title_ink('loading'), title_ink('menu')
                    assert before.getbbox() and before.tobytes() == after.tobytes(), (before.getbbox(), after.getbbox())
                    record(f"Files label stays at {loading_x} with identical text pixels across export")
                if chinese:
                    names = {row['name'] for row in shell()['top_panel']['menu']['actions']}
                    assert {'填充', '进入全屏幕'} <= names and not names & {'退出填充', '退出全屏幕', '退出平铺'}, names
                write_private_json(base/'files-header-samples.json', header_samples)
                def check_binding(menu, label, key):
                    row = next(row for row in menu['actions'] if row['name'] == label)
                    assert row.get('shortcut') == 'Ctrl+Super+' + key, row
                    assert row.get('shortcut_text') == '⌃⌘ ' + key, row
                    if not installed:
                        box = row['geometry']
                        right = box['x'] + box['width']
                        with Image.open(base/'files-window-menu.png') as frame:
                            patch = frame.crop(tuple(round(n*scale) for n in
                                (right-50, box['y']+3, right, box['y']+box['height']-3))).convert('RGB')
                        palette = json.loads((ROOT/'ui/tokens.json').read_text())
                        ink = ImageColor.getrgb(palette['material']['glassMenuInk']['light']['muted'])
                        assert sum(max(abs(a-b) for a, b in zip(color, ink)) <= 5
                                   for color in patch.get_flattened_data()) >= 3, (label, box, ink)

                active_menu = shell()['top_panel']['menu']
                check_binding(active_menu, '填充' if chinese else 'Fill', 'F')
                check_binding(active_menu, '居中' if chinese else 'Center Window', 'C')
                record('Window displays the compositor Fill and Center bindings')
                initial = shell()['top_panel']['window_button']['x']
                assert initial == start, (initial, start)
                record(f"Files menu follows the Window header at {start} → {initial}")
                if not desk.remote:
                    for width in (560, output['width']):
                        desk.send('windowsize', '--sync', desk.session['host_window'], width, output['height'])
                        # This host resize dismisses the open panel popup.
                        # A new click must bind the reflowed header and the same Files window.
                        wait(lambda: (top := shell()['top_panel'])['width'] == width and not top['menu']['visible']
                             and not desk.control.request('metrics').get('shell_popup_geometry'),
                             'output change dismisses the previous panel popup')
                        previous = opening
                        _, opening = open_window_menu()
                        assert opening and opening != previous
                        wait(lambda: painted_files_menu(width), 'Window popup fits the reflowed bar at '+str(width))
                        left = shell()['top_panel']['window_button']['x']
                        assert (left < initial) if width == 560 else (left == initial)
                        popup_x = desk.control.request('metrics')['shell_popup_geometry']['x']
                        record(f'{width}px: Window header at {left}, popup at {popup_x} within output bounds')
                desk.send('key', 'Escape')
                wait(lambda: not shell()['top_panel']['menu']['visible']
                     and not desk.control.request('metrics').get('shell_popup_geometry'), 'Window closes')
                if chinese:
                    for command, filled in (('填充', True), ('退出填充', False)):
                        open_window_menu()
                        menu = wait(lambda: m if (m := shell()['top_panel']['menu'])['focused_action'] == '激活窗口'
                                    and not m['pointer_gesture'] else None, 'Window menu receives keyboard focus')
                        names = {row['name'] for row in menu['actions']}
                        assert names & {'填充', '退出填充'} == {command}, names
                        check_binding(menu, command, 'F' if filled else 'R')
                        for label in ('最小化', command):
                            desk.send('key', 'Down')
                            wait(lambda: shell()['top_panel']['menu']['focused_action'] == label,
                                 'Window menu focuses '+label)
                        desk.send('key', 'space')
                        wait(lambda: not shell()['top_panel']['menu']['visible'] and
                             (w := desk.window('org.luma.Files')) and w['id'] == window['id']
                             and not w['layout_pending'] and w['maximized'] == filled, command)
                    restored = desk.window('org.luma.Files')
                    assert all(restored[k] == window[k] for k in ('x', 'y', 'width', 'height'))
                    record('Fill and Restore share a keyboard position and restore the original frame')
                    assert window['title'] == '个人 — 文件管理器', window['title']
                    def active_frame():
                        current = desk.window(app_id)
                        if not current or not current['active']:
                            return False
                        x, y = current['x'], current['y']
                        image = base/'files-active.png'
                        snapshot(desk, image)
                        with Image.open(image) as frame:
                            box = tuple(round(v*scale) for v in (x, y, x+78, y+40))
                            area = frame.crop(box).convert('RGB')
                            colors = area.getcolors(area.width * area.height)
                            red = sum(n for n, (r, g, b) in colors if r > 200 and r-g > 90)
                            green = sum(n for n, (r, g, b) in colors if g > 130 and g-r > 65)
                            # The compositor can restore the bounds before Qt
                            # replaces its square maximized frame.
                            for cx in (x+2, x+current['width']-3):
                                for cy in (y+2, y+current['height']-3):
                                    if max(frame.getpixel((round(cx*scale), round(cy*scale)))[:3]) > 160:
                                        return False
                            return red > 20 and green > 20
                    wait(active_frame, 'Files regains four rounded corners and colored controls after Restore')
                    for key, filled in [('f', True), ('r', False)]:
                        desk.send('keydown', 'Control_L', 'keydown', 'Super_L', 'key', key,
                                  'keyup', 'Super_L', 'keyup', 'Control_L')
                        restored = wait(lambda: w if (w := desk.window('org.luma.Files')) and w['active']
                                        and w['id'] == window['id'] and not w['layout_pending']
                                        and w['maximized'] == filled else None, 'advertised Ctrl+Super+' + key)
                    assert all(restored[k] == window[k] for k in ('x', 'y', 'width', 'height'))
                    record('Ctrl+Super+F and Ctrl+Super+R fill and restore the original Files frame')
                    _, cell = target(entry)
                    # The chooser owns the last 11px of the pin. Artwork spans both targets.
                    pin, neighbor = [b['geometry'] for b in ui()['dock_buttons'][:2]]
                    middle = pin['x'] + pin['width']/2
                    gap = (pin['x'] + pin['width'] + neighbor['x'])/2
                    desk.send('mousemove', round((dock['x'] + gap)*scale),
                              round((dock['y'] + dock['height']/2)*scale))
                    def aligned_dot():
                        app = next(b for b in ui()['dock_buttons'] if b['pin_id'] == entry)
                        mark = app['status_mark']['geometry']
                        spread = app['icon_spread']
                        if spread > -1.9 or not mark['visible']:
                            return False
                        cx = (dock['x'] + middle + spread)*scale
                        cy = (dock['y'] + mark['y'] + mark['height']/2)*scale
                        path = base/'files-running-dot.png'
                        snapshot(desk, path)
                        with Image.open(path) as frame:
                            dots = [x for x in range(round(cx-6*scale), round(cx+6*scale))
                                    if min(frame.getpixel((x, round(cy)))[:3]) > 210]
                        return len(dots) >= 2 and abs((dots[0]+dots[-1]+1)/2-cx) <= 0.8
                    wait(aligned_dot, 'running dot follows the magnified Files icon')
                    assert target(entry)[1] == cell
                    record('running dot tracks Files artwork while its activation target stays put')
                    desk.send('mousemove', round((dock['x'] + cell['x'] + cell['width']/2)*scale),
                              round((dock['y'] + cell['y'] + cell['height']/2)*scale), 'click', 3)

                    def active_commands():
                        return next((m for m in ui()['window_menus'] if m['dock_id'] == identity
                                     and m['visible'] and m.get('native_focused') and m['state_controls']), None)

                    active = wait(active_commands, 'running Files Dock menu')
                    if 'window_actions_page' in active:
                        opening = active['opening']
                        assert active['window_actions_page']['name'] == '窗口操作'
                        assert active['options_action']['name'] == '选项'
                        assert not active['thumbnail_enabled']
                        desk.send('key', 'Right')
                        active = wait(lambda: m if (m := active_commands()) and m['opening'] == opening
                                      and m['page'] == 'window' and m['action_heading']['visible'] else None,
                                      'window actions in the same popup')
                    assert active['action_heading_text'] == f"“{window['title']}”的操作", active['action_heading_text']
                    commands = {r['operation']: r['name'] for r in active['state_controls'] if r['visible']}
                    assert commands.get('minimize') == '最小化' and commands.get('close') == '关闭窗口', commands
                    def painted_commands():
                        popup = desk.control.request('metrics').get('shell_popup_geometry')
                        current = active_commands()
                        if not popup or not current:
                            return False
                        row = next((r for r in current['state_controls']
                                    if r['operation'] == 'minimize' and r['in_view']), None)
                        if not row:
                            return False
                        rect = row['popup_geometry']
                        x, y = popup['x'] + rect['x'], popup['y'] + rect['y']
                        path = base/'running-files.png'
                        snapshot(desk, path)
                        with Image.open(path) as frame:
                            area = frame.crop(tuple(round(v*scale) for v in (x+5, y+3, x+75, y+rect['height']-3)))
                            low, high = area.convert('L').getextrema()
                            return high - low > 100
                    wait(painted_commands, 'running Files menu paints the Minimize command')
                    if 'window_actions_page' in active:
                        desk.send('key', 'Escape')
                        def main_commands():
                            current = active_commands()
                            bounds = desk.control.request('metrics').get('shell_popup_geometry')
                            return (current and current['opening'] == opening and current['page'] == 'main'
                                    and not current['desktop_actions'] and bounds
                                    and bounds['height'] == round(current['desktop_action_toggle']['pageHeight']))
                        wait(main_commands, 'Esc returns to Window actions in the main menu')
                    if not installed:
                        popup = desk.control.request('metrics')['shell_popup_geometry']
                        current = active_commands()
                        quick = [row['popup_geometry'] for row in current['state_controls'] if row['in_view']
                                 and row['operation'] in ('new_files_window', 'open_files_trash')]
                        more = current['desktop_action_toggle']['popup_geometry']
                        assert len(quick) == 2 and more['width'] == 30, (quick, more)
                        assert all(button['width'] >= 108 for button in quick), quick
                        def painted_quick_actions():
                            # The Minimize image belongs to Window actions. Read
                            # the shorter menu's frame after returning to main.
                            snapshot(desk, base/'running-files-main.png')
                            with Image.open(base/'running-files-main.png') as frame:
                                for button in quick:
                                    x = popup['x'] + button['x'] + 6
                                    y = popup['y'] + button['y'] + button['height']/2
                                    icon = frame.crop(tuple(round(v*scale) for v in (x, y-9, x+16, y+9)))
                                    if sum(icon.convert('L').histogram()[:135]) < 12:
                                        return False
                            return True
                        wait(painted_quick_actions, 'both quick commands paint their original icons on the main page')
                        def click_footer(box):
                            desk.send('mousemove', *(round((popup[k]+box[k]+box[size]/2)*scale)
                                      for k, size in [('x', 'width'), ('y', 'height')]), 'click', 1)
                        click_footer(more)
                        def back_button():
                            menu = next((m for m in ui()['window_menus'] if m.get('opening') == current['opening']
                                         and m['visible'] and m['desktop_actions']), None)
                            if menu:
                                # The action list can be ready before the shorter
                                # popup has moved to its new anchor above the Dock.
                                toggle = menu['desktop_action_toggle']
                                button = toggle['popup_geometry']
                                bounds = desk.control.request('metrics').get('shell_popup_geometry')
                                if (bounds and bounds['height'] == round(toggle['pageHeight'])
                                        and button['width'] > 200 and button['y'] >= 0
                                        and button['y'] + button['height'] <= bounds['height']):
                                    return button, bounds
                        back, popup = wait(back_button, 'More opens application actions with a full-width Back button')
                        click_footer(back)
                        wait(main_commands if 'window_actions_page' in active else painted_commands, 'Back restores the original Files commands')
                        record('Files quick commands keep both symbols and More returns through Back')
                    desk.send('key', 'Escape')
                    wait(lambda: not active_commands() and not desk.control.request('metrics').get('shell_popup_geometry'),
                         'dismiss running Files commands')
                    record('running Files exports localized window actions to the Dock')
        if system_chrome:
            browser = SESSION_BROWSER_ID
            chrome = desk.open_app('Chrome', 'google-chrome', desktop_id=browser)
            assert chrome['backend'] == 'wayland' and Path('/proc', str(chrome['pid']), 'exe').samefile(CHROME)
            wait(lambda: any(r['desktop_id'] == browser and r['name'] == 'Google Chrome'
                             and chrome['id'] in r['window_ids'] and not r['pinned'] for r in rows()),
                 'the installed browser owns the fifth Dock button')
            assert [r['pin_id'] for r in rows()] == [*PINS, browser]
            if not installed:
                managed = next(r for r in rows() if r['desktop_id'] == browser)
                assert managed.get('pin_candidate_id') == 'google-chrome.desktop'
                assert managed.get('pin_candidate_fingerprint') and managed['can_pin']
                assert not next(b for b in ui()['dock_buttons'] if b['desktop_id'] == browser)['pin_grip']['visible']
                record('the session browser can only offer the installed Google Chrome launcher through Options')
            state = desk.state()
            adaptive = not installed or 'dock_items' in state
            if adaptive:
                assert desk.control.request('set_dock_items', count=1)['reason'] == 'shell_registration_required'
                original = dock
                width = state['outputs'][0]['width']
                expected = bottom_dock_width(dict(state, dock_items=len(PINS)+1), width)
                dock = wait(lambda: current if (current := panel()) and current['width'] == expected
                            and current['buffer']['width'] == round(expected * scale)
                            and not ui()['dock_scroll']['track']['visible'] else None,
                            'Dock grows for Chrome and presents all five entries without scrolling')
                assert dock['id'] == original['id'] and dock['height'] == original['height']
                assert abs(2 * dock['x'] + dock['width'] - width) <= 1 and desk.state()['dock_items'] == len(PINS)+1
                assert all(target(entry) for entry in [*PINS, browser])
                record(f"the same centered Dock grows from {original['width']} to {dock['width']} for five apps")
            desk.click(dock, target(PINS[1])[1])
            wait(lambda: desk.window('org.luma.Terminal')['active'], 'Terminal returns to the foreground')
            if not adaptive:
                drag_bottom_thumb(desk, dock, ui, to_end=True)
                assert desk.window('org.luma.Terminal')['active']
            desk.click(dock, target(browser)[1])
            wait(lambda: (w := desk.window('google-chrome')) and w['id'] == chrome['id'] and w['active'],
                 'the original Chrome window comes to the foreground')
            assert read_private_json(path, 4096)['entries'] == PINS
            # Activation dismisses the parked pointer hint. Exercise a fresh
            # hover, just as the other running applications do.
            desk.send('mousemove', 100, 100)
            wait(lambda: not any(b.get('hovered') for b in ui()['dock_buttons']), 'leave Chrome after activation')
            desk.send('mousemove', *desk.hit_point(dock, target(browser)[1]))
            wait(lambda: named('Google Chrome', 'pointer'), 'Chrome name on hover')
            snapshot(desk, base/'chrome.png')
            record('the fifth button returns to the original system Chrome window and keeps all four pins')
            if adaptive:
                desk.send('key', 'ctrl+w')
                wait(lambda: not desk.window('google-chrome') and [r['pin_id'] for r in rows()] == PINS
                     and (w := panel()) and w['id'] == original['id'] and w['width'] == original['width']
                     and w['x'] == original['x'] and w['buffer']['width'] == original['buffer']['width'],
                     'closing the last Chrome window restores the original Dock layout')
                record('closing Chrome restores the original four buttons and centered panel')
        return

    for index, entry in enumerate(PINS):
        identity, box = target(entry)
        desk.send('mousemove', round((dock['x'] + box['x'] + box['width']/2)*scale),
                  round((dock['y'] + box['y'] + box['height']/2)*scale), 'click', 3)

        def menu():
            return next((m for m in shell()['switcher_ui']['window_menus']
                         if m['dock_id'] == identity and m['visible']), {})

        original = wait(lambda: m if (m := menu()).get('native_focused') else None, 'original Dock menu')
        pin_key = 'options_action' if 'options_action' in original else 'pin_action'
        action = wait(lambda: m[pin_key] if (m := menu()).get('native_focused')
                      and m[pin_key]['in_view'] else None, 'visible pin action')
        label = '从程序坞中移除' if chinese else 'Remove from Dock'
        assert action['name'] == (('选项' if chinese else 'Options') if pin_key == 'options_action' else label)
        if not installed:
            def first_command_painted(selected):
                current = menu()
                popup = desk.control.request('metrics').get('shell_popup_geometry')
                if not popup or not current.get('native_focused'):
                    return False
                item = (current['desktop_actions'] or [current[pin_key]])[0]
                if not item['focused'] or not item['in_view']:
                    return False
                rect = item['popup_geometry']
                x = round((popup['x'] + rect['x'])*scale)
                y = round((popup['y'] + rect['y'] + rect['height']/2)*scale)
                path = base/(entry + ('-down.png' if selected else '-idle.png'))
                snapshot(desk, path)
                with Image.open(path) as image:
                    low, high = image.crop((x+6, y-9, x+24, y+9)).convert('L').getextrema()
                    r, g, b = image.getpixel((x+round((rect['width']-32)*scale), y))[:3]
                    return high-low > 80 and (b-r > 100 if selected else r > 150 and b-r < 45)

            wait(lambda: first_command_painted(False), 'pointer opening leaves Dock commands unhighlighted')
            desk.send('key', 'Down')
            wait(lambda: first_command_painted(True), 'Down highlights the first Dock command')
            record(entry + ' waits for navigation before highlighting its first command')
        if entry == 'org.luma.Files.desktop' and not installed:
            actions = wait(lambda: menu().get('desktop_actions'), 'Files pin actions')
            assert [row['action'] for row in actions] == ['NewWindow', 'OpenTrash', 'ReviewEmptyTrash'], actions
            if chinese:
                assert [row['name'] for row in actions] == ['新建窗口', '打开废纸篓', '清倒废纸篓…'], actions
            record('the Go location does not displace actions on the Files pin')
            def review_state(enabled, focused):
                items = menu().get('desktop_actions', [])
                return (len(items) == 3 and items[-1]['enabled'] == enabled
                        and any(row['focused'] and row['action'] == focused for row in items))
            wait(lambda: len(items := menu().get('desktop_actions', [])) == 3
                 and items[0]['focused'] and all(row['enabled'] for row in items[:2]),
                 'Files pin opens on the first enabled command before End')
            desk.send('key', 'End')
            try:
                wait(lambda: review_state(False, 'OpenTrash'), 'End skips empty Trash review on the Files pin')
            except AssertionError:
                (base/'end-focus.json').write_text(json.dumps(menu(), indent=2))
                snapshot(desk, base/'end-focus.png')
                raise
            popup = desk.control.request('metrics')['shell_popup_geometry']
            first = menu()['desktop_actions'][0]['popup_geometry']
            x = round((popup['x'] + first['x'] + first['width']/2)*scale)
            y = round((popup['y'] + first['y'] + first['height']/2)*scale)
            desk.send('mousemove', x, y)
            wait(lambda: review_state(False, 'NewWindow'), 'pointer selects New Window')
            desk.send('key', 'End')
            wait(lambda: review_state(False, 'OpenTrash'), 'stationary pointer yields to End')
            desk.send('mousemove', x+4, y)
            wait(lambda: review_state(False, 'NewWindow'), 'motion within the same row resumes pointer selection')
            desk.send('key', 'End')
            wait(lambda: review_state(False, 'OpenTrash'), 'End returns to Open Trash')
            record('Files pin follows actual pointer motion and keeps keyboard focus under a stationary pointer')
            trash = Path(desk.session['session_profile'])/'data/Trash/files'
            trash.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            trash.mkdir(mode=0o700, parents=True, exist_ok=True)
            sample = trash/'pin-menu-test'
            sample.write_bytes(b'isolated pin menu fixture')
            wait(lambda: review_state(True, 'OpenTrash'), 'a new item enables review without moving focus')
            # The menu state can reach the client before the next Dock frame.
            def painted_trash(filled):
                image = base/('trash-filled.png' if filled else 'trash-cleared.png')
                snapshot(desk, image)
                box = next(c['geometry'] for c in ui()['dock_controls'] if c['key'] == 'trash')
                x = dock['x'] + box['x'] + box['width']/2
                y = dock['y'] + box['y'] + box['height']/2
                # The top of the 53px basket has a recessed, shaded opening.
                with Image.open(image) as frame:
                    band = frame.crop(tuple(round(v*scale) for v in (x-8, y-22, x+8, y-18))).convert('L')
                    brightness = ImageStat.Stat(band).mean[0]
                    # Check the paper behind the wire independently of the rim.
                    body = frame.crop(tuple(round(v*scale) for v in (x-15, y-3, x+15, y+16))).convert('RGB')
                    warm = sum(n for n, (r, g, b) in body.getcolors(body.width*body.height)
                               if r-b > 40 and g-b > 15)
                if filled:
                    return brightness > 190 and warm >= 30*scale*scale
                return brightness < 160 and warm == 0

            wait(lambda: painted_trash(True), 'paper appears above the rim')
            desk.send('key', 'End')
            wait(lambda: review_state(True, 'ReviewEmptyTrash'), 'End reaches the enabled review')
            sample.rename(desk.run/'parked-pin-menu-test')
            wait(lambda: review_state(False, 'OpenTrash'), 'focus leaves the disabled review')
            wait(lambda: painted_trash(False), 'the recessed opening reappears after clearing Trash')
            record('Trash paints the paper and restores the empty opening')
            desk.send('key', 'Down')
            wait(lambda: menu()[pin_key]['focused'], 'Down skips disabled review to the pin action')
            desk.send('key', 'Up')
            wait(lambda: review_state(False, 'OpenTrash'), 'Up skips disabled review from the pin action')
            desk.send('key', 'Home')
            wait(lambda: review_state(False, 'NewWindow'), 'Home returns to New Window')
            record('the open Files pin tracks Trash contents and skips disabled review in both directions')
        if 'popup_geometry' in action:
            # The popup is a separate Wayland surface, not a child of the Dock.
            output = desk.state()['outputs'][0]

            def pin_center():
                # Focus can precede the compositor's final popup placement.
                popup = desk.control.request('metrics').get('shell_popup_geometry')
                current = menu()
                item = current.get(pin_key, {})
                if not popup or not current.get('native_focused') or not item.get('in_view'):
                    return None
                if current.get('page') == 'options' and popup['height'] != round(current['desktop_action_toggle']['pageHeight']):
                    return None
                button = item['popup_geometry']
                point = []
                for axis, extent in [('x', 'width'), ('y', 'height')]:
                    start = button[axis]
                    end = start + button[extent]
                    if not (0 <= start < end <= popup[extent]
                            and 0 <= popup[axis] + start < popup[axis] + end <= output[extent]):
                        return None
                    point.append(round((popup[axis] + (start + end)/2)*scale))
                return point

            point = wait(pin_center, 'pin action inside mapped popup and output')
            if not installed:
                # dock_controls excludes the pin drag handle. The artwork is
                # centered across the whole entry, including that handle.
                cell = next(b['geometry'] for b in ui()['dock_buttons'] if b['desktop_id'] == entry)
                def painted_pin_menu():
                    current = menu()
                    popup = desk.control.request('metrics').get('shell_popup_geometry')
                    if not popup or not current.get('native_focused'):
                        return False
                    if (abs(popup['x'] + popup['width']/2 - (dock['x'] + cell['x'] + cell['width']/2)) > 1
                            or dock['y'] - popup['y'] - popup['height'] != 8):
                        return False
                    if any(c['visible'] for c in current['state_controls']):
                        return False
                    items = [*current['desktop_actions'], current[pin_key], current['open_action']]
                    path = base/(entry+'.png')
                    snapshot(desk, path)
                    with Image.open(path) as image:
                        for item in items:
                            rect = item['popup_geometry']
                            if not item['in_view'] or not rect['visible']:
                                return False
                            x = round(popup['x'] + rect['x'] + 6)
                            y = round(popup['y'] + rect['y'] + rect['height']/2)
                            icon = image.crop((x, y-9, x+18, y+9)).convert('L')
                            low, high = icon.getextrema()
                            if high-low < 80:
                                return False
                    return True
                wait(painted_pin_menu, 'stopped app menu fits its commands above the Dock with visible icons')
                popup = desk.control.request('metrics')['shell_popup_geometry']
                rect = menu()['open_action']['popup_geometry']
                desk.send('mousemove', round((popup['x'] + rect['x'] + rect['width']/2)*scale),
                          round((popup['y'] + rect['y'] + rect['height']/2)*scale))
                wait(lambda: menu()['open_action']['focused'], 'pointer selects Open')
                desk.send('key', 'Up')
                wait(lambda: not menu()['open_action']['focused'], 'keyboard leaves stationary pointer')
                if entry == PINS[-1]:
                    # With one pin remaining the only rows are Options and Open.
                    def single_selection():
                        current = menu()
                        if not current[pin_key]['focused']:
                            return False
                        path = base/'keyboard-over-hover.png'
                        snapshot(desk, path)
                        with Image.open(path) as image:
                            def blue(action):
                                row = current[action]['popup_geometry']
                                x = round(popup['x'] + row['x'] + row['width'] - 32)
                                y = round(popup['y'] + row['y'] + row['height']/2)
                                red, _, b = image.getpixel((x, y))[:3]
                                return b - red > 70
                            return blue(pin_key) and not blue('open_action')
                    wait(single_selection, 'only the first row is highlighted with the pointer still on Open')
                    record('keyboard selection replaces the hovered Dock command without a second highlight')
                desk.send('key', 'Down')
                wait(lambda: menu()['open_action']['focused'], 'keyboard returns to Open')
                point = wait(pin_center, 'settled pin action inside mapped popup')
                desk.send('mousemove', *point)
                wait(lambda: menu()[pin_key]['focused'], 'pointer takes focus back on pin preferences')
            desk.send('mousemove', *point, 'click', 1)
            if pin_key == 'options_action':
                pin_key = 'pin_action'
                point = wait(pin_center, 'Remove from Dock is mapped inside Options')
                assert menu()['opening'] == original['opening'] and menu()[pin_key]['name'] == label
                desk.send('mousemove', *point, 'click', 1)
        else:
            desk.click(dock, action)
        wait(lambda: not menu(), 'closed pin menu')
        layout(PINS[index+1:])
        dock = settled_panel(len(PINS) - index - 1)
    record('reopened profile allows removing all four pins through their menus')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--empty-only', action='store_true', help='start with an explicitly unpinned profile')
    parser.add_argument('--remove-only', action='store_true', help='exercise the default pin menus in isolation')
    parser.add_argument('--menu-entry', action='store_true', help='exercise held Dock input and live contrast changes')
    parser.add_argument('--keyboard-export', action='store_true', help='focus Window before Files exports its menu')
    parser.add_argument('--headless', action='store_true', help='use remote input on a display-free session')
    parser.add_argument('--system-chrome', action='store_true', help='launch the installed Chrome as the fifth app')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--chinese', action='store_true', help='exercise Simplified Chinese menu labels')
    args = parser.parse_args()
    if args.keyboard_export and args.installed_bundle:
        parser.error("--keyboard-export requires the worktree Shell diagnostics")
    locale_options = {'extra_env': {'LC_ALL': 'zh_CN.UTF-8'}} if args.chinese else {}
    base = Path(tempfile.mkdtemp(prefix='dock-defaults-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, checks=[], headless=args.headless, keyboard_export=args.keyboard_export)
    launch = SESSION['launch']
    if args.installed_bundle:
        product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
        result['bundle'] = manifest

    def record(label):
        print(label, flush=True)
        result['checks'].append(label)

    try:
        with tempfile.TemporaryDirectory(dir=base) as private:
            home, profile = Path(private)/'home', Path(private)/'profile'
            home.mkdir(mode=0o700)
            path = profile/'config/luma/dock-pins.json'
            flags = ['--profile', 'release']
            if args.headless:
                flags.append('--headless')
            phases = ('menu-entry',) if args.menu_entry else ('create', 'remove', 'empty', 'legacy')
            if args.remove_only:
                phases = ('remove',)
            if args.empty_only:
                SessionProfile(profile).close()
                path.parent.mkdir(mode=0o700, exist_ok=True)
                write_private_json(path, dict(version=1, entries=[]))
                write_private_json(path.with_name("appearance.json"),
                                   dict(version=1, scheme="light", dock_magnification=True))
                phases = ('empty',)
            for phase in phases:
                if phase == 'remove' and not args.installed_bundle:
                    # Go gains three shortcuts on next login. They must not
                    # displace any of the three actions on the Files pin.
                    for folder in ('Desktop', 'Documents', 'Downloads'):
                        (home/folder).mkdir(mode=0o700)
                if phase == 'legacy':
                    path.unlink()  # Model an existing profile predating the initial layout.
                run = base/phase
                browser = ['--chromium-executable', str(CHROME)] if args.system_chrome and phase == 'create' else []
                with launch(run, home, profile, demo=False, remote=args.headless, extra_args=flags+browser, **locale_options) as (_, session):
                    if args.installed_bundle:
                        assert Path('/proc', str(session['shell_pid']), 'cwd').resolve() == product
                        assert Path('/proc', str(session['compositor_pid']), 'exe').resolve().is_relative_to(product)
                    result['compositor'] = session['compositor_build']
                    with ControlClient(session['runtime']) as control:
                        remote = RemoteInput(session, run, control) if args.headless else None
                        try:
                            exercise(SESSION['Desktop'](run, session, control, remote), phase, path, base, record,
                                     args.system_chrome, home=home, chinese=args.chinese, keyboard_export=args.keyboard_export, installed=bool(args.installed_bundle))
                        finally:
                            if remote:
                                remote.close(control)
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
