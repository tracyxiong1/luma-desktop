#!/usr/bin/env python3
"""Verify the Files action row and its menu with real desktop input."""

import argparse
from datetime import datetime, timedelta
import os
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import time
import traceback

from capture import capture
from profile_record import write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from control_client import ControlClient
from validation import wait
from validation_files import invoke_file_action
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APP['helpers'], APP['FILES']


def exercise(desk, home, record, screenshot, check_hints, scheme, contrast):
    dark = scheme == "dark"
    palette = 'highContrastColors' if contrast else 'colors'
    tokens = json.loads((ROOT/'ui/tokens.json').read_text())[palette][scheme]
    (home/'Archive').mkdir()
    (home/'Meeting Notes.txt').write_text('Files toolbar verification\n')
    (home/'Project Brief.txt').write_text('Desktop delivery\n')
    if check_hints:
        yesterday = (datetime.now() - timedelta(days=1)).replace(hour=12, minute=34).timestamp()
        os.utime(home/'Meeting Notes.txt', (yesterday, yesterday))
    desk.open_app('Files', FILES)
    APP['expect_tabs'](desk.run, [home], 0)

    def state():
        return APP['files_state'](desk.run)

    def view():
        return state()['ui']

    def click(box):
        desk.click(desk.window(FILES), box)

    def key(name):
        desk.send('key', name)

    def action(name):
        invoke_file_action(name, view, click, key)

    wide = wait(lambda: (ui := view()).get('fileActionsButton') and len(ui['visibleRows']) == 3 and ui, 'the new Actions button is visible')
    assert not wide['compactWidth']
    if check_hints:
        labels = {row['name']: row['modifiedLabel'] for row in wide['visibleRows']}
        assert labels['Meeting Notes.txt'].startswith('Yesterday, '), labels
        assert labels['Project Brief.txt'].startswith('Today, '), labels
        record('the Modified column distinguishes today from the previous calendar day')
    def displayed(ui, key):
        return key != 'undoTask' or ui.get('undoTaskVisible', True)

    if 'undoTaskVisible' in wide:
        assert not wide['undoTaskVisible'] and not wide['undoTask']['enabled']
        record('the initial toolbar omits Undo until an operation can be reversed')
    toolbar = [wide[name] for name in ('newFolderTask', 'fileActionsButton', 'undoTask', 'queueButton', 'taskHistory') if displayed(wide, name)]
    centers = [box['y'] + box['height']/2 for box in toolbar]
    assert max(centers) - min(centers) < 3
    assert all(left['x'] + left['width'] <= right['x'] for left, right in zip(toolbar, toolbar[1:]))
    assert wide['listing']['y'] >= max(box['y'] + box['height'] for box in toolbar)
    if wide.get('unifiedToolbar'):
        drag = wide['chrome']['drag']
        assert wide['tabs']['width'] >= 150 and wide['tabs']['x'] + wide['tabs']['width'] <= drag['x']
        assert drag['width'] >= 96 and drag['x'] + drag['width'] <= toolbar[0]['x']
        assert all(box['y'] + box['height'] <= wide['chrome']['close']['y'] + 32 for box in toolbar)
    record('New Folder, Actions, Queue and History share one row above the directory')

    if wide.get('unifiedToolbar') and 'addressLabel' in wide:
        assert wide['back']['x'] + wide['back']['width'] <= wide['forward']['x']
        if check_hints and wide['resizeFrame']['width'] >= 940:
            toggle = wide['sidebarButton']
            assert toggle['x'] + toggle['width'] < wide['listing']['x'] < wide['back']['x']
            assert wide['forward']['x'] + wide['forward']['width'] < wide['tabs']['x']
            favorite = wide['favoriteToggle']
            assert toggle['x'] + toggle['width']/2 == favorite['x'] + favorite['width']/2, (toggle, favorite)
            record('the sidebar toggle aligns with the favorite star above mounted locations')
            record('history controls sit above the listing between the sidebar and folder title')
        else:
            assert wide['forward']['x'] + wide['forward']['width'] <= wide['listing']['x']
        if wide.get('singleToolbar'):
            assert toolbar[-1]['x'] + toolbar[-1]['width'] <= wide['resizeFrame']['width'] - 6
            if check_hints:
                assert all(item['width'] >= 32 for item in toolbar), toolbar
                assert toolbar[2]['x'] - toolbar[1]['x'] - toolbar[1]['width'] >= 10, toolbar
                assert wide['locationButton']['width'] == wide['sort']['width'] == toolbar[0]['width']
                record('the initial list shares spare space across navigation, view and task buttons')
            assert not wide['addressVisible'] and wide['listing']['y'] <= 80
            assert abs(wide['back']['y'] - wide['locationButton']['y']) <= 2
        else:
            assert wide['back']['y'] + wide['back']['height'] <= wide['address']['y']
        wait(lambda: view()['addressLabel'] == 'Home', 'the resting address shows Home')
    if screenshot:
        desk.send('mousemove', 100, 100)
        if 'addressLabel' in wide:
            previous_strip = None
            def ready_for_capture():
                nonlocal previous_strip, wide
                # The first model update can precede layout of the header and sidebar.
                wide = view()
                if wide.get('folderTitleIcon') and (not wide.get('visiblePlaces') or not wide.get('tabTargets')):
                    return None
                shell = HELPERS.read(desk.run/'shell-state.json')
                menu = shell.get('top_panel', {}).get('application_menu', {})
                headers = menu.get('headers', [])
                if len(headers) != 4 or shell.get('switcher_ui', {}).get('dock_name_hint'):
                    return None
                # Shell state can precede presentation. Require visible text in
                # each header in this light-on-dark, scale-one test session.
                frame = capture(desk.session['display'], desk.session['xauthority'], None,
                                desk.session['host_window'])
                for header in headers:
                    x = round(header['x'])
                    label = frame.crop((x+6, 4, x+round(header['width'])-6, round(header['height'])-4))
                    if sum(label.convert('L').histogram()[160:]) < 6:
                        return None
                if 'vividSelection' in wide:
                    window = desk.window(FILES)
                    home_row = next(row['geometry'] for row in wide['visiblePlaces'] if row['index'] == 0)
                    x = round(window['x'] - window['geometry_offset']['x'] + home_row['x'])
                    y = round(window['y'] - window['geometry_offset']['y'] + home_row['y'])
                    icon = frame.crop((x, y, x+28, y+round(home_row['height'])))
                    def blue_pixels(image):
                        colors = image.convert('RGB').getcolors(image.width * image.height)
                        return sum(count for count, (r, _, b) in colors if b-r > (50 if contrast and dark else 75))
                    if blue_pixels(icon) < 8:
                        return None
                    if wide.get('folderTitleIcon'):
                        if not any(c['depth'] == len(home.parts)-1 for c in wide['crumbs']):
                            return None
                        title = wide['tabTargets'][0]['geometry']
                        trail = next(c['geometry'] for c in wide['crumbs']
                                     if c['depth'] == len(home.parts)-1)
                        for box, inset, size, minimum in ((title, 4, 20, 60), (trail, 20, 17, 8)):
                            left = round(window['x'] - window['geometry_offset']['x'] + box['x'] + inset)
                            top = round(window['y'] - window['geometry_offset']['y'] + box['y'])
                            glyph = frame.crop((left, top, left+size, top+round(box['height'])))
                            if blue_pixels(glyph) < minimum:
                                return None
                # A dismissed tooltip can still be visible in the last presented frame.
                strip = frame.crop((0, frame.height-140, frame.width, frame.height-95)).tobytes()
                previous, previous_strip = previous_strip, strip
                return frame if previous == strip else None
            frame = wait(ready_for_capture, 'Files headers are painted and the launcher hint is gone')
            frame.save(desk.run/'files-window.png')
            if check_hints:
                volumes = [row for row in wide['visiblePlaces'] if row.get('volumeHeading')]
                assert len(volumes) == 1 and volumes[0]['path'] == '/', volumes
                volume = volumes[0]['geometry']
                window = desk.window(FILES)
                vx, vy = (round(window[k] - window['geometry_offset'][k] + volume[k]) for k in ('x', 'y'))
                heading = frame.crop((vx+6, vy-23, vx+74, vy-3)).convert('L')
                low, high = heading.getextrema()
                assert high-low >= 55, (low, high)
                click(dict(volume, y=volume['y']-36, height=36))
                desk.send('mousemove', 100, 100)
                assert state()['path'] == str(home)
                record('one non-interactive Volumes heading separates folders from mounted locations')
            if 'vividSelection' in wide:
                window = desk.window(FILES)
                x = window['x'] - window['geometry_offset']['x'] + wide['listing']['x']
                y = window['y'] - window['geometry_offset']['y'] + wide['listing']['y']
                def rgb(key):
                    return tuple(bytes.fromhex(tokens[key][1:]))
                if check_hints and wide.get('singleToolbar'):
                    origin = round(window['x'] - window['geometry_offset']['x'])
                    top = round(window['y'] - window['geometry_offset']['y'])
                    for row in (top + 22, round(y + 220)):
                        for edge, inside in ((origin + 4, origin + 6), (round(x) - 5, round(x) - 7)):
                            line = frame.getpixel((edge, row))[:3]
                            fill = frame.getpixel((inside, row))[:3]
                            if contrast:
                                assert line == fill == rgb('sidebar'), (row, line, fill)
                            else:
                                assert line[0] - fill[0] >= 8, (row, line, fill)
                    mid = round((origin + x) / 2)
                    bottom = top + window['height']
                    lips = [frame.getpixel((mid, row))[0] for row in (top+4, top+5, bottom-6, bottom-5)]
                    if contrast:
                        assert lips == [rgb('sidebar')[0]] * 4, lips
                    else:
                        assert lips[0] > lips[1] and lips[0] - lips[3] >= 40, lips
                    record(f'sidebar lighting follows the toolbar and respects high contrast {lips}')
                    record('sidebar edges follow the header and respect high contrast')
                if contrast:
                    assert not wide['vividSelection'] and wide['rowHeight'] == 34 and not wide['emptyBands']
                    assert frame.getpixel((round(x+210), round(y+17)))[:3] == rgb('selection')
                    assert frame.getpixel((round(x+210), round(y)))[:3] == rgb('focus')
                    record('high contrast keeps a distinct outline around the selected file')
                else:
                    assert wide['vividSelection'] and wide['rowHeight'] == 26
                    if check_hints:
                        # Archive is the first row, with an 18px icon after 8px padding.
                        edge_y = round(y + 13)
                        accent = rgb('accent')
                        edges = [frame.getpixel((round(x + dx), edge_y))[1] for dx in (8, 25)]
                        gaps = [(accent[1] - value if dark else value - accent[1]) for value in edges]
                        assert min(gaps) >= 60, (accent, edges)
                        for dx in (7, 26):
                            assert frame.getpixel((round(x + dx), edge_y))[:3] == accent
                        record(f'selected folder edges stay inside the icon and separate from the row {gaps}')
                    base_color, alternate = rgb('surface'), rgb('window')
                    if dark and 'listBase' in wide:
                        base_color = rgb('window')
                        alternate = tuple(round(c + (255-c)*8/255) for c in base_color)
                    fills = [(13, rgb('accent')), (39, alternate), (65, base_color)]
                    if 'emptyBands' in wide:
                        assert wide['emptyBands'] >= 2
                        fills.extend([(91, alternate), (117, base_color), (143, alternate)])
                        kind = wide['sortColumns'][1]['geometry']
                        divider = round(window['x'] - window['geometry_offset']['x'] + kind['x'] - 5)
                        assert frame.getpixel((divider, round(y-14)))[:3] == rgb('border')
                    else:
                        fills.append((91, base_color))
                    for offset, expected in fills:
                        actual = frame.getpixel((round(x+210), round(y+offset)))[:3]
                        assert actual == expected, (offset, actual, expected)
                    record('the 26px active row uses the accent above alternating rows')
                    if check_hints:
                        left = round(window['x'] - window['geometry_offset']['x'])
                        edge = round(x)
                        row = round(y + 220)
                        rim = tuple(bytes.fromhex(tokens['window'][1:]))
                        for col in (left+2, edge-2):
                            assert frame.getpixel((col, row))[:3] == rim
                        for col in (left+6, edge-6):
                            assert frame.getpixel((col, row))[:3] != rim
                        record('the glass sidebar sits inside the window frame on both sides')
            if check_hints and wide.get('singleToolbar'):
                left = round(window['x'] - window['geometry_offset']['x'])
                center = round(window['y'] - window['geometry_offset']['y'] + wide['back']['y'] + wide['back']['height']/2)
                if not contrast:
                    # Sample the clear strip between the two arrow glyphs.
                    back, forward = wide['back'], wide['forward']
                    mid = round(left + (back['x'] + back['width'] + forward['x']) / 2)
                    samples = [frame.getpixel((mid, center + dy))[0] for dy in (-16, 0, 14, 15, 16)]
                    top, face, lower, shadow, header = samples
                    assert top > face and top - lower >= 12, samples
                    assert shadow < header < face, samples
                    if check_hints and wide.get('singleToolbar'):
                        search = wide['nameFilterButton']
                        cx = round(left + search['x'] + search['width']/2)
                        assert search['width'] >= 32 and search['height'] >= 28, search
                        # Both sides of the disc must return to the bare header
                        # just outside the 16px radius, even with a wider target.
                        for direction in (-1, 1):
                            outside, inside = [frame.getpixel((cx + direction*r, center))[0]
                                               for r in (18, 13)]
                            assert outside < inside and abs(outside - header) <= 4, (outside, inside, header)
                        record('Search has a 32px disc within the full button target')
                    if dark:
                        # Keep the specular highlight on the rim, outside the glyph area.
                        shoulder = frame.getpixel((mid, center - 12))[0]
                        assert abs(shoulder - face) <= 10, (shoulder, samples)
                        record(f"dark toolbar shoulder and center stay close ({shoulder}, {face})")
                    record(f'history group has a brighter top rim and a contact shadow {samples}')
                # Move Notes below the Files toolbar to compare the same control.
                notes = 'org.luma.Probe'
                other = desk.open_app('Notes', notes, desktop_id='org.luma.Notes.desktop')
                ox = other['x'] - other['geometry_offset']['x']
                oy = other['y'] - other['geometry_offset']['y']
                desk.send('mousemove', ox+96, oy+16)
                wait(lambda: desk.control.request('metrics')['pointer_window'] == other['id'],
                     'Notes receives the pointer')
                desk.send('mousedown', 1, 'mousemove', ox+118, oy+21)
                try:
                    wait(lambda: desk.control.request('metrics')['pointer_move_window'] == other['id'],
                         'Notes title obtains a move grab', 4)
                    desk.send('mousemove', ox+96, oy+190)
                    wait(lambda: desk.window(notes)['y'] > center + 48, 'Files title is uncovered', 4)
                finally:
                    desk.send('mouseup', 1)
                history = wide['taskHistory']
                hx = round(left + history['x'] + history['width']/2)
                hy = round(window['y'] - window['geometry_offset']['y'] + history['y'] + history['height']/2)
                def pixels(image):
                    return image.crop((hx-10, hy-10, hx+10, hy+10)).getextrema()[0][int(dark)]
                title_box = wide['tabTargets'][0]['geometry']
                tx = round(left + title_box['x'] + 4)
                ty = round(window['y'] - window['geometry_offset']['y'] + title_box['y'])
                def folder_blue(image):
                    icon = image.crop((tx, ty, tx+20, ty+round(title_box['height'])))
                    return max(b-r for count, (r, g, b) in icon.convert('RGB').getcolors(icon.width*icon.height))
                # A Home folder has a shaded roof and a bright doorway between
                # two posts. A plain folder only has horizontal gradients.
                glyph = frame.crop((tx, ty, tx+20, ty+round(title_box['height']))).getchannel('G')
                def house_contrast(x, y):
                    roof = glyph.getpixel((x, y))
                    door = glyph.getpixel((x, y+4))
                    return min(glyph.getpixel((x+dx, y)) - roof for dx in (-5, 5)) if (
                        door - max(glyph.getpixel((x+dx, y+4)) for dx in (-2, 2)) >= 45
                    ) else 0
                relief = max(house_contrast(x, y) for x in range(8, 13)
                             for y in range(glyph.height//2-2, glyph.height//2+3))
                assert relief >= 45, relief
                record(f'Home folder roof and doorway are distinct (roof contrast {relief})')
                active_blue = folder_blue(frame)
                assert active_blue > 120
                def toolbar_frame(active):
                    if desk.window(FILES)['active'] != active:
                        return None
                    image = capture(desk.session['display'], desk.session['xauthority'], None,
                                    desk.session['host_window'])
                    blue = folder_blue(image)
                    if (active or contrast) and abs(blue-active_blue) > 3:
                        return None
                    if not (active or contrast) and not 0.4 < blue/active_blue < 0.7:
                        return None
                    expected = pixels(frame) if active or contrast else int(tokens['muted'][1:3], 16)
                    return image if abs(pixels(image)-expected) <= 3 else None
                background = wait(lambda: toolbar_frame(False), 'History and folder icons soften behind Notes')
                background.save(desk.run/'files-background.png')
                row_sample = (round(x+210), round(y+wide['rowHeight']/2))
                passive = background.getpixel(row_sample)[:3]
                if not contrast:
                    gray = background.convert('L')
                    gaps = []
                    for control in ('close', 'minimize', 'fullscreen'):
                        box = wide['chrome'][control]
                        cx = round(left + box['x'] + box['width']/2)
                        disc = gray.getpixel((cx, center))
                        sidebar = gray.getpixel((cx, center-10))
                        gaps.append(disc-sidebar if dark else sidebar-disc)
                    assert min(gaps) >= 24, gaps
                    record(f'inactive title buttons remain distinct from the sidebar (grayscale gaps {gaps})')
                    assert max(passive) - min(passive) <= 6 and passive != rgb('window'), passive
                    places = wide['places']
                    home_sample = (round(left + places['x'] + places['width'] * 0.7),
                                   round(window['y'] - window['geometry_offset']['y'] + places['y'] + 14))
                    assert frame.getpixel(home_sample)[:3] == rgb('selection'), (home_sample, frame.getpixel(home_sample))
                    assert background.getpixel(home_sample)[:3] != rgb('selection')
                    # Exclude the house glyph and sample only the Home label.
                    start = round(left + places['x'] + 24)
                    mid = home_sample[1]
                    def location_blue(image):
                        label = image.crop((start, mid-9, start+42, mid+9)).convert('RGB')
                        return max(b-r for _, (r, g, b) in label.getcolors(label.width*label.height))
                    active_ink, resting_ink = location_blue(frame), location_blue(background)
                    assert active_ink >= (90 if dark else 130) and resting_ink < 60, (active_ink, resting_ink)
                    record(f'Home label loses its accent behind Notes ({active_ink} to {resting_ink})')
                    record('inactive Files keeps the selected row neutral and dims the active location')
                if contrast:
                    assert passive == rgb('selection'), passive
                    for image in (frame, background):
                        for control in ('close', 'minimize', 'fullscreen'):
                            box = wide['chrome'][control]
                            cx = round(left + box['x'] + box['width']/2)
                            disc = image.crop((cx-4, center-4, cx+4, center+4)).convert('L')
                            assert sum(disc.histogram()[:90]) >= 4, control
                    record('all three title symbols remain visible without hover in both focus states')
                record(f'folder title blue changes from {active_blue} to {folder_blue(background)}')
                desk.click(desk.window(notes), dict(x=11, y=8, width=21, height=28))
                def restored_frame():
                    if desk.window(notes):
                        return None
                    image = toolbar_frame(True)
                    # The title ink can be within tolerance one frame before
                    # the sidebar selection finishes compositing.
                    if image and (contrast or image.getpixel(home_sample) == frame.getpixel(home_sample)):
                        return image
                restored = wait(restored_frame, 'History, folder icon and sidebar regain their original colors')
                assert restored.getpixel(row_sample) == frame.getpixel(row_sample)
                if not contrast:
                    assert restored.getpixel(home_sample) == frame.getpixel(home_sample)
                record('History and folder title follow the theme on focus changes')
        else:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-window.png',
                    desk.session['host_window'])
    if wide.get('sidebarButton'):
        selected = state()['selected_rows']
        toggle = wide['sidebarButton']
        assert toggle['x'] >= wide['chrome']['fullscreen']['x'] + wide['chrome']['fullscreen']['width']
        assert toggle['x'] + toggle['width'] <= wide['back']['x']
        if screenshot and check_hints:
            window = desk.window(FILES)
            panel = tuple(bytes.fromhex(tokens['panel'][1:]))
            hints = [('close', wide['chrome']['close']), ('minimize', wide['chrome']['minimize']),
                     ('sidebar', toggle)]
            home_row = next(row for row in wide['visiblePlaces'] if row['path'] == str(home))
            hints.append(('home-path', home_row['geometry']))
            if wide.get('listingStatusBox'):
                hints.append(('selection', wide['listingStatusBox']))
            hints.append(('favorite-path', None))

            def home_selection(expanded):
                image = ready_for_capture()
                if not image or wide['favoritesCollapsed'] == expanded:
                    return None

                def selected(box):
                    px = round(window['x'] - window['geometry_offset']['x'] + box['x'] + box['width'] * 0.7)
                    py = round(window['y'] - window['geometry_offset']['y'] + box['y'] + box['height']/2)
                    return image.getpixel((px, py))[:3] == rgb('selection')

                place = next(row for row in wide['visiblePlaces'] if row['path'] == str(home))
                assert not any(row['emphasized'] for row in wide['visiblePlaces'] if row != place)
                if place['emphasized'] == expanded or selected(place['geometry']) == expanded:
                    return None
                if expanded:
                    if not wide['favoriteRows']:
                        return None
                    favorite = wide['favoriteRows'][0]
                    assert favorite['label'] == favorite['symbol'] == 'Home', favorite
                    if not favorite['emphasized'] or not selected(favorite['open']):
                        return None
                    # Home occupied this same row before pinning. Only the new
                    # favorite has a remove symbol at its trailing edge.
                    remove = favorite['remove']
                    cx, cy = (round(window[k] - window['geometry_offset'][k] + remove[k] + remove[size]/2)
                              for k, size in [('x', 'width'), ('y', 'height')])
                    lo, hi = image.crop((cx-9, cy-9, cx+9, cy+9)).convert('L').getextrema()
                    if hi - lo < 40:
                        return None
                return image

            for name, target in hints:
                if name == 'favorite-path':
                    click(wide['favoriteToggle'])
                    target = wait(lambda: next((row['open'] for row in view()['favoriteRows']
                                                if row['path'] == str(home)), None), 'Home pinned in sidebar')
                    desk.send('mousemove', 100, 100)
                    # The favorites model can update before Home paints at its new position.
                    frame = wait(lambda: home_selection(True), 'only the pinned Home row is selected')
                    frame.save(desk.run/'favorite-before.png')
                x, y = (round(window[k] - window['geometry_offset'][k] + target[k] + target[size]/2)
                        for k, size in [('x', 'width'), ('y', 'height')])

                # The hint sample overlaps the column header, which
                # already uses the tooltip panel color. Compare to the idle frame.
                area = (x-55, y-40, x+55, y-17) if name == 'selection' else (x-25, y+20, x+85, y+43)
                baseline = frame.crop(area).convert('RGB').tobytes()

                def hint_frame(visible):
                    frame = capture(desk.session['display'], desk.session['xauthority'], None,
                                    desk.session['host_window'])
                    strip = frame.crop(area).convert('RGB')
                    count = sum(n for n, rgb in strip.getcolors(strip.width * strip.height) if rgb == panel)
                    if not visible:
                        return strip.tobytes() == baseline
                    histogram = strip.convert('L').histogram()
                    ink = sum(histogram[160:] if dark else histogram[:120])
                    if strip.tobytes() != baseline and count > 700 and ink > 30:
                        return frame

                if name == 'sidebar' and not contrast:
                    # Compare hover with the same focused window, after Notes
                    # has gone and the previous title-button hint has closed.
                    point = (x, y-11)
                    def sidebar_pixel():
                        return capture(desk.session['display'], desk.session['xauthority'], None,
                                       desk.session['host_window']).getpixel(point)
                    idle_pixel = sidebar_pixel()
                desk.send('mousemove', x, y)
                shown = wait(lambda: hint_frame(True), name + ' hint appears')
                shown.save(desk.run/(name+'-hint.png'))
                if name != 'selection':
                    # The title controls are at the window edge. Their labels
                    # shift to fit, but the pointer stays over the actual target.
                    top = round(window['y'] - window['geometry_offset']['y'] + target['y'] + target['height'])
                    changed = [dx for dx in range(-10, 11)
                               if shown.getpixel((x+dx, top+1)) != frame.getpixel((x+dx, top+1))]
                    assert 2 <= len(changed) <= 6 and abs(sum(changed)/len(changed)) <= 2, (name, changed)
                    record(f'{name} hint points at the control after client-edge adjustment')
                if name == 'sidebar' and not contrast:
                    # Inside the button, above its glyph and below the surface rim.
                    idle = idle_pixel[0]
                    hovered = shown.getpixel(point)[0]
                    delta = hovered - idle if dark else idle - hovered
                    assert 12 <= delta <= 40, (idle, hovered)
                    record(f'sidebar hover changes the red channel from {idle} to {hovered}')
                desk.send('mousemove', 100, 100)
                try:
                    wait(lambda: hint_frame(False), name + ' hint disappears on leave')
                except AssertionError:
                    capture(desk.session['display'], desk.session['xauthority'], desk.run/(name+'-after.png'),
                            desk.session['host_window'])
                    raise
                if name == 'sidebar' and not contrast:
                    wait(lambda: sidebar_pixel() == idle_pixel,
                         'sidebar button returns to its idle fill')
            click(view()['favoriteDisclosure'])
            wait(lambda: home_selection(False), 'Home selection returns to Locations').save(
                desk.run/'favorite-collapsed.png')
            click(view()['favoriteDisclosure'])
            wait(lambda: home_selection(True), 'reopening Favorites restores one selection')
            record('Home has a single selection across Favorites and Locations')
            click(view()['favoriteToggle'])
            wait(lambda: not view()['favoriteRows'], 'restore original sidebar')
            record('window hints appear and leave without residue')
        click(toggle)
        collapsed = wait(lambda: ui if (ui := view())['sidebarCollapsed'] and ui['listing']['x'] == 0 else None,
                         'Hide Sidebar expands the listing')
        assert collapsed['listing']['width'] == wide['listing']['width'] + wide['listing']['x']
        assert collapsed['back']['x'] == wide['back']['x'] and not collapsed['visiblePlaces']
        if wide.get('singleToolbar'):
            assert collapsed['nameFilterButton']['x'] == wide['nameFilterButton']['x']
        assert collapsed['listingFocused'] and state()['selected_rows'] == selected
        if screenshot:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'sidebar-hidden.png',
                    desk.session['host_window'])
        key('ctrl+alt+s')
        wait(lambda: not (ui := view())['sidebarCollapsed'] and ui['listing']['x'] == wide['listing']['x'],
             'Ctrl+Alt+S restores the sidebar')
        record('sidebar toggle and shortcut reclaim and restore the full column without moving navigation')
    def same_targets(before, after):
        return all(before[name][k] == after[name].get(k)
                   for name in ('fileActionsButton', 'nameFilterButton')
                   for k in ('x', 'y', 'width', 'height'))

    if wide.get('singleToolbar'):
        for attempt in range(4 if check_hints else 1):
            click(wide['locationButton'])
            editing = wait(lambda: ui if (ui := view())['addressVisible'] and ui['address']['focused'] else None,
                           'path button opens editor')
            if check_hints:
                assert same_targets(wide, editing), (wide['fileActionsButton'], editing['fileActionsButton'])
            if screenshot and attempt == 0:
                capture(desk.session['display'], desk.session['xauthority'], desk.run/'address-open.png',
                        desk.session['host_window'])
            key('Escape')
            if attempt == 0:
                wait(lambda: (ui := view())['singleToolbar'] and ui['listingFocused'] and (not check_hints or same_targets(wide, ui)),
                     'Escape restores the one-row toolbar and list focus')
                continue
            # Use the original target without waiting for a new layout snapshot.
            click(wide['fileActionsButton'])
            wait(lambda: view()['compactActionsOpen'], 'immediate Actions click after Escape')
            key('Escape')
            wait(lambda: not (ui := view())['compactActionsOpen'] and ui['listingFocused'],
                 'dismiss pointer-opened Actions back to the list after leaving the editor')
        if check_hints:
            record('Search and Actions stay fixed and three immediate Actions clicks after Escape open the menu')
    simplified = wide.get('singleToolbar') and not wide['newTab']
    if simplified:
        if not wide['hidden']:
            initial_hidden = state()['hidden']
            action('hidden')
            wait(lambda: state()['hidden'] != initial_hidden and not state()['busy'], 'Actions toggles hidden files')
            key('ctrl+h')
            wait(lambda: state()['hidden'] == initial_hidden and not state()['busy'], 'Ctrl+H restores hidden files')
            record('hidden files are available through Actions and Ctrl+H in the single toolbar')
        previous = state()['generation']
        action('refresh')
        wait(lambda: state()['generation'] > previous and not state()['busy'], 'Refresh reloads the directory')
        record('Refresh in Actions reloads the single-tab folder')
    if check_hints and not desk.remote:
        click(wide['newFolderTask'])
        wait(lambda: view()['operationVisible'], 'New Folder opens from the toolbar')
        key('Escape')
        wait(lambda: not (ui := view())['operationVisible'] and ui['newFolderTask']['focused'],
             'New Folder returns to its button')
        key('Tab')
        wait(lambda: view()['fileActionsButton']['focused'], 'Tab reaches Actions')
        for trigger in ('Down', 'Return', 'KP_Enter', 'space'):
            key(trigger)
            wait(lambda: (ui := view())['compactActionsOpen'] and ui['compactActionsIndex'] >= 0,
                 f'{trigger} opens Actions with a selected command')
            key('Escape')
            wait(lambda: not (ui := view())['compactActionsOpen'] and ui['fileActionsButton']['focused'],
                 f'Escape restores Actions after {trigger}')
        key('shift+Tab')
        wait(lambda: view()['newFolderTask']['focused'], 'Shift+Tab returns to New Folder')
        record('Down, Return, keypad Enter and Space open Actions and Escape restores keyboard focus')

    click(wide['listing'])
    wait(lambda: view()['listingFocused'], 'the listing receives keyboard input')
    key('Escape')
    wait(lambda: not state()['selected_rows'], 'the original file selection is cleared')
    if 'listingStatus' in wide:
        wait(lambda: view()['listingStatus'] == '3 items', 'footer counts all visible items')
        key('ctrl+a')
        wait(lambda: view()['listingStatus'] == '3 of 3 selected', 'footer tracks Select All')
        key('Escape')
        wait(lambda: view()['listingStatus'] == '3 items', 'footer tracks deselection')
    if check_hints and wide.get('singleToolbar'):
        search = wide['nameFilterButton']
        history = wide['taskHistory']
        gap = search['x'] - history['x'] - history['width']
        assert gap >= 10, (history, search)
        record(f'Search has a separate toolbar group with a {gap}px gap after History')
        assert toolbar[-1]['x'] + toolbar[-1]['width'] <= search['x']
        assert search['x'] + search['width'] <= wide['resizeFrame']['width'] - 6
        click(search)
        wait(lambda: view()['nameFilterInput'].get('focused'), 'trailing search focuses the folder filter')
        key('Escape')
        wait(lambda: not view()['nameFilterOpen'], 'Escape closes the folder filter')
        record('the rightmost toolbar control opens the folder filter')
        # The visual inset must leave the outermost part of the button clickable.
        click(dict(search, width=2))
        wait(lambda: view()['nameFilterInput'].get('focused'), 'search edge opens the filter')
        key('Escape')
        wait(lambda: not view()['nameFilterOpen'], 'Escape closes the filter after edge click')
        record('Search accepts a click one logical pixel inside its left edge')
    click(wide['fileActionsButton'])
    empty = wait(lambda: (ui := view())['compactActionsOpen'] and ui['compactActions'], 'the Actions menu opens')
    commands = {item['name']: item['geometry']['enabled'] for item in empty}
    assert all(not commands[name] for name in (
        'openWithFiles', 'copyFiles', 'cutFiles', 'pasteFiles', 'copyTask', 'moveTask', 'renameTask', 'trashTask',
    )), commands
    assert not {'newFolderTask', 'undoTask', 'taskHistory'}.intersection(commands)

    if simplified:
        assert not wide['refresh'] and commands['refresh'] and commands['newTab']
    key('Escape')
    wait(lambda: not view()['compactActionsOpen'], 'Escape dismisses the disabled commands')
    record('selection and clipboard commands are disabled before use and direct controls are not duplicated')

    click(wide['listing'])
    key('Home')
    wait(lambda: state()['selected_rows'] == [0], 'the Archive directory is selected')
    if 'listingStatus' in wide:
        wait(lambda: view()['listingStatus'] == '1 of 3 selected', 'footer counts the selected folder')
    click(view()['fileActionsButton'])

    def focused(name):
        ui = view()
        return next((row for row in ui['compactActions'] if row['name'] == name
                     and row['index'] == ui['compactActionsIndex'] and row['inView']), None)

    wait(lambda: focused('openWithFiles'), 'keyboard focus starts on Open With')
    if screenshot:
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-toolbar.png',
                desk.session['host_window'])
    if not desk.remote and check_hints:
        copy = next(item['geometry'] for item in view()['compactActions'] if item['name'] == 'copyFiles')
        window = desk.window(FILES)
        desk.send('mousemove', round(window['x'] + copy['x'] + copy['width']/2),
                  round(window['y'] + copy['y'] + copy['height']/2))
        wait(lambda: focused('copyFiles'), 'hover moves the selection to Copy Files')
    key('End')
    last_command = 'openFolderInTerminal' if 'openFolderInTerminal' in commands else 'trashTask'
    wait(lambda: focused(last_command), 'End reveals the final command')
    key('Home')
    wait(lambda: focused('openWithFiles'), 'Home returns to the first command')
    key('Return')
    wait(lambda: view()['openFeedbackText'] == 'Choose files to open with an application.',
         'Open With reports invalid directory selection in the visible footer')
    click(view()['fileActionsButton'])
    wait(lambda: focused('openWithFiles'), 'Actions returns focus to the first command')
    key('Down')
    click(wait(lambda: focused('copyFiles'), 'Copy Files is visible below Open With')['geometry'])
    wait(lambda: view()['pasteFiles']['enabled'] and view()['taskFeedbackVisible'],
         'Copy Files populates the clipboard and publishes its task result')
    assert view()['openFeedbackText'] == state()['open_message']
    record('keyboard navigation reaches the menu endpoints and pointer Copy Files shows feedback')

    for name, visible, close in (
        ('queueButton', 'queueVisible', 'queueClose'), ('taskHistory', 'historyVisible', 'historyClose'),
    ):
        click(view()[name])
        box = wait(lambda: (ui := view())[visible] and ui[close], f'the toolbar opens {name}')
        click(box)
        wait(lambda: not view()[visible], f'{name} closes normally')
    record('Queue and History still open directly from the wide toolbar')

    if wide.get('unifiedToolbar') and 'addressLabel' in wide:
        APP['navigate'](desk, home/'Archive')
        APP['expect_tabs'](desk.run, [home/'Archive'], 0)
        wait(lambda: view()['addressLabel'] == '~/Archive', 'the resting address uses the home prefix')
        if check_hints:
            wait(lambda: not view()['openFeedbackText'] and not state()['open_message']
                 and view()['taskFeedbackVisible'], 'navigation dismisses only the stale selection notice')
            record('switching folders clears Open With advice and preserves copy feedback')
        key('ctrl+l')
        wait(lambda: view()['address']['focused'] and view()['addressLabel'] == str(home/'Archive'),
             'editing exposes the entire path')
        key('Escape')
        def crumb(depth):
            return next(c['geometry'] for c in view()['crumbs'] if c['depth'] == depth)
        depth = len(home.parts)-1
        left = wide['listing']['x']
        wait(lambda: abs(crumb(depth)['x']-left) < 1, 'the trail starts at Home')
        window = desk.window(FILES)
        scale = desk.state()['outputs'][0]['scale']
        point = crumb(depth)
        desk.send('mousemove', *(round((window[k]-window['geometry_offset'][k]+point[k]+12)*scale)
                                 for k in ('x', 'y')), 'click', 4)
        wait(lambda: crumb(depth-1)['x']+crumb(depth-1)['width'] > left+5,
             'scrolling reveals ancestors above Home')
        desk.send('click', 5)
        wait(lambda: abs(crumb(depth)['x']-left) < 1, 'scrolling back restores Home')
        click(crumb(depth))
        APP['expect_tabs'](desk.run, [home], 0)
        record('the abbreviated address edits the full path and the Home trail retains its scrollable ancestors')
        if wide.get('singleToolbar'):
            if check_hints:
                toggle_view = view()['changeView']
                click(toggle_view)
                def stable_picker():
                    ui = view()
                    picker = ui.get('iconSizeControl')
                    switch = ui['changeView']
                    center = toggle_view['x'] + toggle_view['width']/2
                    return (ui['iconView'] and picker and picker['x'] + picker['width'] <= switch['x']
                            and switch['width'] == picker['width'] == 28
                            and abs(switch['x'] + switch['width']/2 - center) <= 2
                            and ui['fileActionsButton']['x'] == wide['fileActionsButton']['x'])
                wait(stable_picker, 'size picker leaves the view switch under the pointer')
                click(toggle_view)
                wait(lambda: not view()['iconView'] and view()['changeView']['x'] == toggle_view['x'],
                     'same pointer position restores list view')
                record('the view switch works twice in place without shifting Actions')
            key('ctrl+1')
            wait(lambda: view()['iconView'], 'switch to icon view')
            action('newTab')
            def two_tabs():
                snapshot = state()
                ui = snapshot['ui']
                if (len(snapshot['tabs']) == 2 and not snapshot['busy'] and not ui['singleToolbar']
                        and not ui.get('folderTitleIcon')
                        and len(ui['tabTargets']) == 2 and ui['tabPicker'].get('width', 0) > 0
                        and ui['taskHistory']['x'] + ui['taskHistory']['width'] <= ui['resizeFrame']['width'] - 6
                        and ui['newTab']['x'] + ui['newTab']['width'] <= ui['closeTab']['x']):
                    return ui
            expanded = wait(two_tabs, 'two tabs and their commands fit after layout')
            assert expanded['chrome']['drag']['width'] >= 96
            if 'trailBox' in expanded:
                def inline_path():
                    ui = view()
                    trail, search, sort = ui['trailBox'], ui['nameFilterButton'], ui['sort']
                    return (not ui['addressVisible'] and search['x'] + search['width'] <= trail['x']
                            and trail['x'] + trail['width'] <= sort['x'] and trail['width'] >= 180
                            and abs(search['y'] - trail['y']) <= 2
                            and trail['y'] + trail['height'] <= ui['listing']['y'])
                wait(inline_path, 'tabbed path fits between search and view tools')
                desk.send('mousemove', 100, 100)
                APP['navigate'](desk, home/'Archive')
                APP['expect_tabs'](desk.run, [home, home/'Archive'], 1)
                wait(inline_path, 'submitted path restores the inline trail')
                wait(lambda: abs(crumb(depth)['x'] - view()['trailBox']['x']) < 1,
                     'Home remains accessible in the inline path')
                if screenshot:
                    capture(desk.session['display'], desk.session['xauthority'], desk.run/'inline-path.png',
                            desk.session['host_window'])
                click(crumb(depth))
                APP['expect_tabs'](desk.run, [home, home], 1)
                expanded = wait(two_tabs, 'clicking Home navigates only the selected tab')
                record('the inline tab path opens a child and returns to Home')
            def capture_symbol(ui, name):
                if not screenshot:
                    return
                window = desk.window(FILES)
                box = ui[name]
                x, y = (round(window[k] - window['geometry_offset'][k] + box[k] + box[size]/2)
                        for k, size in (('x', 'width'), ('y', 'height')))

                def painted():
                    frame = capture(desk.session['display'], desk.session['xauthority'], None,
                                    desk.session['host_window'])
                    icon = frame.crop((x-10, y-10, x+10, y+10))
                    histogram = icon.convert('L').histogram()
                    if sum(histogram[145:] if dark else histogram[:145]) >= 20:
                        return frame

                wait(painted, name + ' icon painted').save(desk.run/(name + '.png'))

            assert expanded['closeTab']['width'] == expanded['tabPicker']['width']
            capture_symbol(expanded, 'tabPicker')
            click(expanded['closeTab'])
            # A reparented picker reports the old navigation band's coordinates
            # until Qt has laid out the single row again.
            def restored_row():
                ui = view()
                if (ui['singleToolbar'] and ui.get('reopenTab') and ui.get('iconSizeControl')
                        and ui['changeView']['x'] + ui['changeView']['width'] <= ui['reopenTab']['x']):
                    return ui
            restored = wait(restored_row, 'one tab restores all view tools before Reopen')
            controls = [restored[name] for name in (
                'up', 'locationButton', 'refresh', 'sort', 'descending', 'hidden',
                'iconSizeControl', 'changeView', 'reopenTab', 'newTab', 'newFolderTask', 'fileActionsButton',
                'undoTask', 'queueButton', 'taskHistory', 'nameFilterButton') if displayed(restored, name) and (name not in ('refresh', 'newTab', 'hidden') or restored[name])]
            assert all(a['x'] + a['width'] <= b['x'] for a, b in zip(controls, controls[1:])), controls
            assert controls[-1]['x'] + controls[-1]['width'] <= restored['resizeFrame']['width'] - 6, controls
            assert restored['chrome']['drag']['width'] >= 96
            if check_hints:
                assert min(control['width'] for control in controls) >= 28
                assert restored['taskHistory']['width'] < wide['taskHistory']['width']
            capture_symbol(restored, 'reopenTab')
            click(restored['reopenTab'])
            reopened = wait(two_tabs, 'pointer restores the closed tab')
            click(reopened['closeTab'])
            wait(restored_row, 'return to one tab after pointer restore')
            key('ctrl+2')
            wait(lambda: not view()['iconView'], 'return to list')
            record('icon size and reopen fit simultaneously after opening and closing a second tab')

    if desk.remote:
        if screenshot and check_hints and not dark and not contrast:
            desk.remote.configure_output(840, 520, 1.5)

            def fractional_trail():
                ui = view()
                current = desk.window(FILES)
                if ui.get('scale') != 1.5 or current['layout_pending'] or ui['resizeFrame']['width'] != 840:
                    return None
                trail = ui['trailBox']
                left = round((current['x'] - current['geometry_offset']['x'] + trail['x']) * 1.5)
                cy = round((current['y'] - current['geometry_offset']['y'] + trail['y'] + trail['height']/2) * 1.5)
                image = capture(desk.session['display'], desk.session['xauthority'], None,
                                desk.session['host_window'])
                if image.size != (1260, 780):
                    return None
                # The Home icon must extend above and below the trail center.
                # A cropped layer can still expose the full accessible button.
                for top in (cy-13, cy+3):
                    band = image.crop((left, top, left+62, top+10)).convert('RGB')
                    if sum(b-r > 80 for r, g, b in band.get_flattened_data()) < 12:
                        return None
                gap = image.crop((left-12, cy-6, left, cy+6)).convert('L')
                return image if gap.getextrema()[0] > 190 else None

            image = wait(fractional_trail, 'complete inline Home icon separated from Search at 1.5x')
            image.save(desk.run/'trail-fractional.png')
            record('scaled inline path draws both halves of Home without overlapping Search')
        desk.remote.configure_output(640, 480, 1.5)
        frame = wait(lambda: (ui := view()).get('scale') == 1.5 and ui['resizeFrame']['width'] <= 640
                     and not desk.window(FILES)['layout_pending'] and ui['resizeFrame'],
                     'the window fits the fractional output')
        window = desk.window(FILES)
        if check_hints:
            click(view()['listing'])
            key('Home')
            wait(lambda: state()['selected_rows'] == [0], 'the folder is selected on the fractional output')
            key('ctrl+alt+o')
            def placed_notice():
                ui = view()
                message = ui['openFeedbackGeometry']
                return (message and message['height'] > 0
                        and message['x'] + message['width'] <= frame['width']
                        and message['y'] + message['height'] <= frame['height'] - 4)
            wait(placed_notice, 'Open With feedback fits inside the 1.5x client')
        if screenshot and check_hints:
            def fractional_actions():
                ui = view()
                box = ui['fileActionsButton']
                current = desk.window(FILES)
                x, y = (round((current[k] - current['geometry_offset'][k] + box[k] + box[size]/2)*1.5)
                        for k, size in (('x', 'width'), ('y', 'height')))
                image = capture(desk.session['display'], desk.session['xauthority'], None,
                                desk.session['host_window'])
                if image.size != (960, 720):
                    return None
                icon = image.crop((x-15, y-15, x+15, y+15)).convert('L')
                histogram = icon.histogram()
                if sum(histogram[145:] if dark else histogram[:145]) < 45:
                    return None
                # The layout snapshot can precede the frame with both footer lines.
                message = ui['openFeedbackGeometry']
                if not message or message['x'] < ui['listing']['x'] + 8:
                    return None
                mx = round((current['x'] - current['geometry_offset']['x'] + message['x']) * 1.5)
                my = round((current['y'] - current['geometry_offset']['y'] + message['y']) * 1.5)
                footer = image.crop((mx, my, mx+180, my+22)).convert('L').histogram()
                if sum(footer[145:] if dark else footer[:145]) >= 90:
                    return image

            image = wait(fractional_actions, 'Actions glyph at 1.5x')
            image.save(desk.run/'toolbar-fractional.png')
            ui = view()
            x, y = (window[k] - window['geometry_offset'][k] + ui['listing'][k] for k in ('x', 'y'))
            # The second row has both a document icon and a right-aligned size.
            # Ignore the rounded background's rim and allow one antialiasing pixel.
            left, right = round(x * 1.5), round((x + ui['listing']['width']) * 1.5)
            center = round((y + 1.5 * ui['rowHeight']) * 1.5)
            paper = image.getpixel(((left + right)//2, center))
            ink = [px for px in range(left + 6, right - 6)
                   if any(image.getpixel((px, py)) != paper for py in range(center - 14, center + 15))]
            margins = (ink[0] - left, right - 1 - ink[-1])
            assert all(11 <= gap <= 24 for gap in margins), margins
            record(f'compact file icon and size leave {margins} physical pixels at 1.5x')
            if contrast:
                assert not ui['emptyBands']
            else:
                # Avoid the hovered third row. Compare the second file and
                # the first empty stripe against the wide list palette.
                assert ui['emptyBands'] and ui['rowHeight'] == 48
                for row in (1, 3):
                    py = round((y + (row + .5) * ui['rowHeight']) * 1.5)
                    for dx, expected in ((1, base_color), (260, alternate)):
                        actual = image.getpixel((round((x + dx)*1.5), py))[:3]
                        assert actual == expected, (row, dx, actual, expected)
                record('compact list stripes match the wide palette beyond the final file at 1.5x')
            record('Actions remains visible at the button center after fractional resizing')
        if check_hints:
            ui = view()
            message = ui['openFeedbackGeometry']
            filesystem = next(row for row in ui['visiblePlaces'] if row['path'] == '/')
            assert not filesystem['labelTruncated'], filesystem
            record('the filesystem label fits beside the volume icon and lock at 1.5x')
            record(f"1.5x footer starts at {message['x']} beside a {ui['listing']['x']}px sidebar")
            assert message['x'] >= ui['listing']['x'] + 8, message
            assert message['y'] + message['height'] <= frame['height'] - 4, message
        handle = next(row for row in frame['handles'] if row['name'] == 'bottomRight')
        offset = window['geometry_offset']
        x = round((window['x'] - offset['x'] + frame['origin']['x'] + handle['x'] + handle['w']/2)*1.5)
        y = round((window['y'] - offset['y'] + frame['origin']['y'] + handle['y'] + handle['h']/2)*1.5)
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            wait(lambda: view()['resizeFrame']['lastRequest'] == {'edges': handle['edges'], 'sent': True},
                 'the fractional window starts an interactive resize')
            wait(lambda: desk.control.request('metrics').get('pointer_resize_window') == window['id'],
                 'the compositor accepts the toolbar resize before pointer motion')
            desk.send('mousemove', x-round((frame['width']-520)*1.5), y)
            wait(lambda: view()['compactWidth'], 'dragging the resize handle narrows the original window')
        finally:
            desk.send('mouseup', 1)
    else:
        if check_hints:
            for width in (939, 920, 880):
                subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), '760'],
                               env=desk.env, check=True, timeout=5)
                def compact_header():
                    ui = view()
                    if (ui['resizeFrame']['width'] != width or not ui['singleToolbar'] or ui['addressVisible']
                            or ui['listing']['y'] > 80 or ui['chrome']['drag']['width'] < 96):
                        return None
                    commands = [ui[key] for key in ('sidebarButton', 'back', 'forward', 'tabs', 'up',
                                'locationButton', 'sort', 'descending', 'hidden',
                                'iconSizeControl', 'changeView', 'reopenTab', 'newFolderTask',
                                'fileActionsButton', 'undoTask', 'queueButton', 'taskHistory', 'nameFilterButton') if ui.get(key) and displayed(ui, key)]
                    green = ui['chrome']['fullscreen']
                    if (ui['sidebarButton']['x'] >= green['x'] + green['width']
                            and ui['forward']['x'] + ui['forward']['width'] <= ui['listing']['x'] - 11
                            and all(a['x']+a['width'] <= b['x'] for a, b in zip(commands, commands[1:]))
                            and commands[-1]['x'] + commands[-1]['width'] <= width-6):
                        return ui
                wait(compact_header, f'{width}px single toolbar fits beside grouped history')
            key('ctrl+1')
            wait(lambda: (u := compact_header()) and u.get('iconSizeControl') and u.get('reopenTab'),
                 '880px header fits icon size and reopen together')
            key('ctrl+2')
            narrow = wait(lambda: u if (u := compact_header()) and not u['iconView'] else None,
                          '880px list returns to a single row')
            click(narrow['locationButton'])
            wait(lambda: view()['addressVisible'] and view()['address']['focused'], '880px address editor opens')
            assert same_targets(narrow, view()), '880px address editing moves the trailing buttons'
            key('Escape')
            wait(lambda: compact_header() and view()['listingFocused'], '880px address editor closes')
            assert not view()['openFeedbackText']
            if screenshot:
                def painted_header():
                    window = desk.window(FILES)
                    ui = compact_header()
                    if not ui:
                        return None
                    x = round(window['x'] - window['geometry_offset']['x'] + ui['listing']['x'] + 210)
                    y = round(window['y'] - window['geometry_offset']['y'] + ui['listing']['y'] + ui['rowHeight']/2)
                    image = capture(desk.session['display'], desk.session['xauthority'], None,
                                    desk.session['host_window'])
                    return image if image.getpixel((x, y))[:3] == rgb('selection' if contrast else 'accent') else None
                wait(painted_header, 'selection returns under the one-row header').save(desk.run/'compact-header.png')
            record('the compact navigation group retains the sidebar toggle before Back')
            click(view()['fileActionsButton'])
            wait(lambda: focused('openWithFiles'), '880px Actions focuses Open With')
            key('Return')

            def placed_feedback():
                ui = view()
                feedback = ui['openFeedbackGeometry']
                return (ui['openFeedbackText'] == 'Choose files to open with an application.'
                        and feedback and feedback['height'] > 0 and feedback['x'] >= ui['listing']['x'] + 12
                        and feedback['y'] + feedback['height'] <= ui['resizeFrame']['height'] - 8)
            wait(placed_feedback, 'fresh Open With advice fits the 880px window')
            def list_restored():
                ui = view()
                return (not ui['compactActionsOpen'] and ui['listingFocused']
                        and (contrast or ui['vividSelection']))
            wait(list_restored, 'Open With returns focus to the selected folder')
            if screenshot:
                wait(painted_header, 'selection color returns after Open With').save(desk.run/'actions-return.png')
            click(view()['fileActionsButton'])
            wait(lambda: focused('openWithFiles'), 'Actions reopens above the selection')
            key('Escape')
            wait(list_restored, 'Escape returns focus to the selected folder')
            key('Down')
            wait(lambda: state()['selected_rows'] == [1], 'Down moves directly to the next file')
            key('Home')
            wait(lambda: state()['selected_rows'] == [0], 'Home restores the selected folder')
            record('pointer Actions preserves list focus after Open With and Escape')
            record('open feedback clears the sidebar and bottom window edge')
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '520', '420'],
                       env=desk.env, check=True, timeout=5)
    wait(lambda: (ui := view())['compactWidth'] and not ui['shortBrowser'] and not desk.window(FILES)['layout_pending'],
         'the window reaches the compact layout')
    if check_hints and not desk.remote:
        # Open under different points so a stale hover from the previous
        # invocation cannot accidentally suppress the popup's initial hover.
        for offset in (9, -9, 0):
            button = view()['fileActionsButton']
            click(dict(button, y=button['y'] + offset))
            wait(lambda: view()['compactActionsOpen'], 'compact Actions opens above the button')
            deadline = time.monotonic() + 0.25
            while time.monotonic() < deadline:
                assert focused('newFolderTask'), (offset, view()['compactActionsIndex'])
                time.sleep(0.02)
            if offset:
                key('Escape')
                wait(lambda: not view()['compactActionsOpen'], 'compact Actions closes')
        record('a stationary pointer over compact Actions preserves New Folder across three openings')
        key('Return')
    else:
        action('newFolderTask')
    wait(lambda: (ui := view())['operationVisible'] and ui['operationKind'] == 'mkdir', 'New Folder opens from Actions')
    click(view()['operationCancel'])
    wait(lambda: not view()['operationVisible'], 'cancel leaves the compact listing available')
    record('the same Actions button exposes New Folder in the compact layout')

    if not desk.remote:
        def output_size(width, height):
            subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                            str(width), str(height)], env=desk.env, check=True, timeout=5)

        output_size(520, 310)
        wait(lambda: view()['shortBrowser'], 'a short output moves Actions beside the address')
        output_size(1120, 760)
        wait(lambda: desk.state()['outputs'][0]['width'] == 1120, 'the wider output is presented')
        def restored_button():
            ui = view()
            window = desk.window(FILES)
            if (window and not window['layout_pending'] and not ui['shortBrowser']
                    and ui['resizeFrame']['width'] == window['width'] == wide['resizeFrame']['width']
                    and ui['resizeFrame']['height'] == window['height']):
                return ui['chrome']['fullscreen']

        click(wait(restored_button, 'the original floating size and title controls are restored'))

        def fullscreen_toolbar():
            # The client and compositor publish the intermediate windowed
            # width separately before committing the fullscreen surface.
            ui = view()
            window = desk.window(FILES)
            if (window and window['fullscreen'] and not window['layout_pending'] and not ui['compactWidth']
                    and ui['resizeFrame']['width'] == window['width'] == 1120):
                return ui

        wide = wait(fullscreen_toolbar, 'the restored toolbar matches the fullscreen surface')
        # All boxes use window coordinates. The listing starts after the sidebar.
        buttons = [wide[name] for name in ('newFolderTask', 'fileActionsButton', 'undoTask', 'queueButton', 'taskHistory') if displayed(wide, name)]
        assert all(left['x'] + left['width'] <= right['x'] for left, right in zip(buttons, buttons[1:])), buttons
        assert all(0 <= box['x'] and box['width'] > 0 and box['x'] + box['width'] <= wide['resizeFrame']['width']
                   and 0 <= box['y'] and box['height'] > 0 and box['y'] + box['height'] <= wide['listing']['y']
                   for box in buttons), buttons
        click(wide['fileActionsButton'])
        wait(lambda: view()['compactActionsOpen'], 'restored Actions responds at its reported position')
        key('Escape')
        record('leaving the short address layout preserves the order of the wide toolbar')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--scheme', choices=('light', 'dark'), default='light')
    parser.add_argument('--high-contrast', action='store_true')
    parser.add_argument('--screenshot', action='store_true')
    parser.add_argument('--check-current-toolbar', action='store_true',
                        help='check the current toolbar layout and hints in an installed release')
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    source.add_argument('--worktree', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-toolbar-run-', dir=ROOT/'.local/verification'))
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    home.mkdir()
    if args.scheme == 'dark' or args.high_contrast:
        SessionProfile(profile).close()
        config = profile/'config/luma'
        config.mkdir(mode=0o700, exist_ok=True)
        write_private_json(config/"qt-appmenu.json", dict(version=1, enabled=True))
        write_private_json(config/'appearance.json', dict(version=1, scheme=args.scheme, high_contrast=args.high_contrast,
                           application_blur=True, translucent_menu_bar=True,
                           translucent_popups=True, translucent_dock=True))
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    sources = (product/'files/Files.qml', product/'files/main.py', product/'ui/Luma/WindowTitleBar.qml', ROOT/'scripts/verify-files-toolbar.py', ROOT/'scripts/validation_files.py')
    check_hints = not bundle or args.check_current_toolbar
    if check_hints:
        sources += (product/'files/open_content.py', product/'files/PlaceSymbol.qml', product/'files/ToolbarGlyph.qml', product/'files/FileDate.qml', product/'files/menu_translations.py', product/'ui/tokens.json', product/'ui/Luma/ToolbarSurface.qml', product/'ui/Luma/ToolbarFeedback.qml', product/'ui/Luma/WindowHint.qml', product/'ui/Luma/ChromeButton.qml')
    result = dict(passed=False, scheme=args.scheme, high_contrast=args.high_contrast, remote_input=args.remote_input, checks=[],
                  bundle={**{key: bundle[key] for key in ('name', 'commit', 'profile')},
                          'payload_sha256': bundle['payload']['sha256']} if bundle else None,
                  sources={path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        with launch(run, home, profile, remote=args.remote_input, demo=False,
                    extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                product/'target'/(bundle['profile'] if bundle else 'release')/'luma-compositor')
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(HELPERS.Desktop(run, session, control, remote), home, record, args.screenshot,
                         check_hints, args.scheme, args.high_contrast)
            finally:
                if remote:
                    remote.close(control)
        if bundle:
            store, name = args.installed_bundle
            assert Releases(Path(store)).validate(name) == (product, bundle)
            result['sealed_after_run'] = True
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(base, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
