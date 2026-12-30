#!/usr/bin/env python3
"""Exercise the Files global menu through the native panel and real keyboard."""
import argparse
from datetime import datetime, timedelta
import os
import json
from pathlib import Path
from PIL import Image, ImageChops
import runpy
import tempfile

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
SESSION, FILES = APP['helpers'], APP['FILES']


def assert_header_edge(frame, owner, mode):
    # Sample the empty drag region where the 44px title meets navigation.
    # At 640px this band stays clear of both tool groups and their shadows.
    contrast = mode.endswith('contrast')
    palette = SESSION.read(ROOT/'ui/tokens.json')['highContrastColors' if contrast else 'colors'][mode.split('-')[0]]
    left = owner['x'] - owner['geometry_offset']['x']
    edge = owner['y'] - owner['geometry_offset']['y'] + 44
    for y in range(edge - 1, edge + 3):
        token = ('text' if y < edge else 'header') if contrast else 'window'
        fill = tuple(bytes.fromhex(palette[token][1:]))
        for x in range(left + 290, left + 330):
            color = frame.getpixel((x, y))[:3]
            assert max(abs(a-b) for a, b in zip(color, fill)) <= 2, (x, y, color, fill)


def menu_row_height(mode):
    return 32 if mode.endswith('contrast') else 28


def exercise(desk, home, startup=False, restart=False, chinese=False, appearance=None):
    mode = appearance or 'light'
    pitch = menu_row_height(mode)
    first_center = 6 + pitch // 2
    dark = mode.startswith('dark')
    colors = SESSION.read(ROOT/'ui/tokens.json')['highContrastColors' if mode.endswith('contrast') else 'colors']
    accent = bytes.fromhex(colors[mode.split('-')[0]]['accent'][1:])

    def highlighted(rgb):
        return all(abs(a-b) <= 12 for a, b in zip(rgb, accent))

    def idle_ink(image):
        bins = image.histogram()
        return sum(bins[150:] if dark else bins[:130])

    if chinese:
        stamp = (datetime.now() - timedelta(days=1)).replace(hour=12, minute=34).timestamp()
        os.utime(home/'Documents', (stamp, stamp))
    window = desk.open_app('Files', FILES)
    bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')

    def menu():
        return SESSION.read(desk.run/'shell-state.json')['top_panel']['application_menu']

    def row(group, label):
        return next((r for g in menu()['entries'] if g['label'] == group
                     for r in g['children'] if r['label'] == label), {})

    def ui():
        return APP['files_state'](desk.run).get('ui', {})

    def expect(*paths, active=0):
        APP['expect_tabs'](desk.run, paths, active)

    option_columns = {}

    def choose(group, label, *, pointer=False):
        wait(lambda: row(group, label).get('enabled'), label+' is enabled')
        # The startup label and the exported menus are laid out on separate frames.
        samples = []
        def stable_header():
            m = menu()
            samples.append((m['headers'], m['entries']))
            if len(samples) >= 4 and samples[-4:] == [samples[-1]] * 4:
                return next((h for h in m['headers'] if h['label'] == group), None)
        desk.click(bar, wait(stable_header, group+' header settles'))
        def opened():
            m = menu()
            return (m['opened'] and m['title'] == group and m['focused']
                    and m['depth'] == 1 and not m['preparing'] and m['selection'] >= 0)
        try:
            wait(opened, group+' opens')
        except AssertionError:
            (desk.run/'menu-failure.json').write_text(json.dumps(menu(), indent=2))
            raise
        rows = next(g['children'] for g in menu()['entries'] if g['label'] == group)
        index = next(i for i, item in enumerate(rows) if item['label'] == label)
        def mapped():
            box = desk.control.request('metrics').get('shell_popup_geometry')
            if box and box['width'] >= 200 and box['height'] >= pitch * len(rows) and box['y'] > 0:
                return box
        box = wait(mapped, 'menu surface covers all commands below the panel')
        if pointer:
            desk.send('mousemove', box['x']+80, box['y']+first_center+pitch*index)
        else:
            desk.send('key', 'Home', *(['Down'] * sum(r['enabled'] for r in rows[:index])))
        wait(lambda: menu()['selection'] == index, label+' is selected')
        session = desk.session
        def painted(target=index, snapshot=None):
            box = desk.control.request('metrics').get('shell_popup_geometry')
            if not box:
                return None
            frame = capture(session['display'], session['xauthority'], None, session['host_window'])
            x, y = box['x']+40, box['y']+first_center+pitch*target
            # Sample under the glyphs so long labels do not mask the selection.
            pixels = frame.crop((x, y+10, x+150, y+11)).convert('RGB').load()
            if sum(highlighted(pixels[i, 0]) for i in range(150)) > 90:
                if group in groups:
                    # The selected symbol contrasts with the accent, with a clear gap before its label.
                    def ink(left, right):
                        region = frame.crop((box['x']+left, y-9, box['x']+right, y+9))
                        return sum(n for n, rgb in region.convert('RGB').getcolors(region.width * region.height) if (max(rgb) <= 105 if dark else min(rgb) >= 195))
                    offset = 21 if group == groups[2] else 0
                    if (ink(10+offset, 28+offset) < 7 or ink(28+offset, 35+offset)
                            or ink(36+offset, 74+offset) < 12):
                        return None
                    if group == '前往':
                        trash = frame.crop((box['x']+10, box['y']+first_center+pitch*(len(rows)-1)-9,
                                            box['x']+28, box['y']+first_center+pitch*(len(rows)-1)+9)).convert('L')
                        if idle_ink(trash) < 8:
                            return None
                    if group == groups[2]:
                        # A checkmark belongs to the leading column only.
                        if (ink(10, 28) >= 4) != bool(rows[target].get('checked')):
                            return None
                        # Refresh stays unselected in this sequence.
                        bottom = box['y'] + first_center + pitch*(len(rows)-1)
                        refresh = frame.crop((x-9, bottom-9, x+9, bottom+9)).convert('L')
                        if idle_ink(refresh) < 8:
                            return None
                if snapshot:
                    frame.save(desk.run/snapshot)
                    return True
                if pointer:
                    frame.save(desk.run/'go-folder-menu.png')
                if label == 'New Tab':
                    frame.save(desk.run/'shortcut-compact.png')
                frame.save(desk.run/(group+'.png'))
                return True
        wait(painted, 'painted selection for '+label)

        def modifier(name, cy):
            with Image.open(desk.run/name) as frame:
                return [dx for dx in range(25, 40)
                        if any(min(frame.getpixel((right-dx, cy+dy))[:3]) >= 195
                               for dy in range(-7, 7))]

        if group == groups[2] and rows[index].get('shortcut') == 'Ctrl+/':
            # Check both boundaries of the bar controls when the last one is selected.
            box = desk.control.request('metrics')['shell_popup_geometry']
            with Image.open(desk.run/(group+'.png')) as frame:
                for boundary in (index - 2, index + 1):
                    assert rows[boundary].get('divider_before'), rows[boundary]
                    y = box['y'] + 6 + pitch*boundary
                    x = box['x'] + 90
                    above, line, below = [frame.getpixel((x, y+dy))[0] for dy in (-1, 0, 1)]
                    contrast = line - max(above, below) if dark else min(above, below) - line
                    assert contrast > 15, (above, line, below)
        if label in ('New Tab', 'Back', 'Forward'):
            box = desk.control.request('metrics')['shell_popup_geometry']
            right, y = box['x'] + box['width'], box['y'] + first_center + pitch*index
            # Highlight each shortcut before comparing the white modifier glyphs.
            other = 'Properties' if label == 'New Tab' else 'Parent Folder'
            target = next(i for i, item in enumerate(rows) if item['label'] == other)
            assert rows[target]['enabled']
            cy = y + pitch*(target-index)
            desk.send('mousemove', box['x']+80, cy)
            wait(lambda: menu()['selection'] == target, 'pointer selects '+other)
            name = 'shortcut-'+other.replace(' ', '-')+'.png'
            wait(lambda: painted(target, name), 'painted '+other)
            option_columns[other] = modifier(name, cy)
            if other == 'Properties':
                # Hovering the last command in a group must not hide its divider.
                with Image.open(desk.run/name) as image:
                    x = box['x'] + 86
                    above, divider, below = [image.getpixel((x, cy+pitch//2+dy))[0] for dy in (-1, 0, 1)]
                    assert min(above, below) - divider > 15, (above, divider, below)
            if group == 'Go':
                option_columns[label] = modifier('Go.png', y)
            desk.send('mousemove', box['x']+80, y)
            wait(lambda: menu()['selection'] == index, 'pointer returns to '+label)
            wait(painted, 'highlight returns to '+label)
        if label == 'New Tab':

            # Crossing rows follows the pointer. Keyboard navigation must then
            # work even while the pointer remains parked on the previous row.
            desk.send('mousemove', box['x']+80, y-pitch//2-1)
            wait(lambda: menu()['selection'] == index-1, 'bottom inset selects New Window')
            wait(lambda: painted(index-1, 'pointer-new-window.png'), 'New Window highlight follows pointer')
            column = modifier('shortcut-compact.png', y)
            assert len(column) >= 4 and column == modifier('pointer-new-window.png', y-pitch), column
            # Compare the vertical ink centers of Control and its key.
            # The font places the bare Control mark three pixels too high.
            for sample, cy in [('shortcut-compact.png', y), ('pointer-new-window.png', y-pitch)]:
                with Image.open(desk.run/sample) as frame:
                    def center(columns):
                        ink = [dy for dy in range(-7, 8)
                               if any(min(frame.getpixel((right-dx, cy+dy))[:3]) >= 195
                                      for dx in columns)]
                        assert ink, sample
                        return (ink[0] + ink[-1]) / 2
                    ctrl, key = center(column), center(range(13, 25))
                    assert abs(ctrl - key) <= 1, (sample, ctrl, key)
            desk.send('key', 'Down')
            wait(lambda: menu()['selection'] == index, 'keyboard retakes selection')
            desk.send('mousemove', box['x']+110, y-pitch)
            wait(lambda: menu()['selection'] == index-1, 'motion inside New Window retakes selection')
            desk.send('mousemove', box['x']+110, y-pitch//2+1)
            wait(lambda: menu()['selection'] == index, 'top inset selects New Tab')

            def shortcut_painted(expanded):
                frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                # Ctrl+T extends farther left than the compact control symbol.
                strip = frame.crop((right-52, y-8, right-34, y+8)).convert('RGB')
                white = sum(n for n, rgb in strip.getcolors(288) if (max(rgb) <= 105 if dark else min(rgb) >= 195))
                if (expanded and white < 6) or (not expanded and white > 0):
                    return False
                assert menu()['selection'] == index
                assert desk.control.request('metrics')['shell_popup_geometry'] == box
                if expanded:
                    frame.save(desk.run/'shortcut-hover.png')
                return True

            for offset, expanded in [(16, True), (98, False)]:
                desk.send('mousemove', right-offset, y)
                wait(lambda: shortcut_painted(expanded), 'New Tab shortcut hover ' + str(expanded))
        if pointer:
            desk.send('click', 1)
        else:
            desk.send('key', 'Return')
        wait(lambda: not menu()['opened'] and desk.window(FILES)['active'], 'Files regains focus')
        print(label, flush=True)

    groups = ['文件', '编辑', '显示', '前往'] if chinese else ['File', 'Edit', 'View', 'Go']

    def ready_menu(owner):
        def laid_out():
            panel = SESSION.read(desk.run/'shell-state.json')['top_panel']
            app = panel['application_menu']
            if app['window'] != str(owner['id']) or [h['label'] for h in app['headers']] != groups:
                return None
            # The new exporter can publish labels before RowLayout places
            # the buttons. Never click a delegate still at the row origin.
            buttons = [app['button'], *app['headers'], panel['desktop_button']]
            if all(a['width'] > 0 and a['x'] + a['width'] <= b['x'] for a, b in zip(buttons, buttons[1:])):
                return app
        return wait(laid_out, 'four Files menus laid out after the app name')

    expect(home)
    initial_menu = ready_menu(window)
    def check_folder_menu():
        folder_label = '前往文件夹…' if chinese else 'Go to Folder…'
        assert row(groups[3], folder_label).get('shortcut') == 'Ctrl+Shift+G'
        for cancel in (True, False):
            choose(groups[3], folder_label, pointer=True)
            wait(lambda: ui().get('goFocused') and ui()['addressText'] == str(home), 'Go to Folder receives focus')
            desk.send('type', '--clearmodifiers', '--', 'Documents/')
            names = ['Documents/'+name+'/' for name in ('Archive', 'Invoices', 'Projects')]
            def choices():
                state = ui()
                if state.get('goChoices') == names and state['goRows'][1].get('height'):
                    return state['goRows'][1]
            target = wait(choices, 'relative path lists clickable folders')
            if cancel:
                desk.send('key', 'Escape')
            else:
                desk.click(desk.window(FILES), target)
                expect(home/'Documents'/'Invoices')
            wait(lambda: not ui()['goVisible'] and ui()['listingFocused'], 'return to file list')
            if not cancel:
                desk.send('key', 'alt+Left')
            expect(home)
        wait(lambda: ui()['addressText'] == str(home) and ui()['listingFocused']
             and ui()['listingStatus'] == ('已选择 1 项，共 1 项' if chinese else '1 of 1 selected'),
             'Home selection and status have been presented after Back')
        print('Go to Folder pointer activation, cancellation and result click', flush=True)

    if chinese:
        check_folder_menu()
    view_group = groups[2]
    hide_status, show_status = ('隐藏状态栏', '显示状态栏') if chinese else ('Hide Status Bar', 'Show Status Bar')
    before = wait(lambda: state if (state := ui()).get('listingStatus') else None, 'visible status bar')
    hide_path, show_path = ('隐藏路径栏', '显示路径栏') if chinese else ('Hide Path Bar', 'Show Path Bar')
    def toggle_path(hidden, inline, via_menu=False):
        original = ui()
        if via_menu:
            choose(view_group, hide_path if hidden else show_path)
        else:
            desk.send('key', 'ctrl+alt+p')
        def changed():
            state = ui()
            delta = state['listing']['height'] - original['listing']['height']
            return (state['pathBarVisible'] is not hidden
                    and delta == (0 if inline else 30 if hidden else -30)
                    and state['listingStatus'] == original['listingStatus']
                    and row(view_group, show_path if hidden else hide_path).get('enabled'))
        wait(changed, 'path bar visibility and list height agree without changing the status bar')
    for hidden in (True, False):
        toggle_path(hidden, False, via_menu=True)

    def status_changed(hidden):
        state = ui()
        height = state['listing']['height']
        return (bool(state['listingStatus']) != hidden
                and (height > before['listing']['height'] if hidden else height == before['listing']['height'])
                and row(view_group, show_status if hidden else hide_status).get('enabled'))
    for hidden, label in ((True, hide_status), (False, show_status)):
        choose(view_group, label)
        wait(lambda: status_changed(hidden), 'status bar toggles and listing resizes')
    for hidden in (True, False):
        desk.send('key', 'ctrl+slash')
        wait(lambda: status_changed(hidden), 'status bar shortcut updates the menu')
    expect(home)
    if chinese:
        wait(lambda: ui().get('listingStatus') == '已选择 1 项，共 1 项', 'localized selection count')
        wait(lambda: any(row['name'] == 'Documents' and row['typeLabel'] == '文件夹'
                         for row in ui().get('visibleRows', [])), 'localized folder kind preserves the file name')

        def hover_control(box):
            owner = desk.window(FILES)
            desk.send('mousemove', *desk.hit_point(owner, box))

        def hover_after_layout():
            # Core can commit the tile before Qt has repositioned its controls.
            # Sample both sides of the boundary before sending the one hover.
            previous = None

            def settled():
                nonlocal previous
                owner = desk.window(FILES)
                button = ui()['chrome']['fullscreen']
                if owner['layout_pending'] or not button['enabled']:
                    previous = None
                    return None
                point = desk.hit_point(owner, button)
                current = (owner['id'], point, owner['width'], owner['height'])
                stable, previous = current == previous, current
                return point if stable else None

            desk.send('mousemove', *wait(settled, 'the green control settles in the presented window'))

        current = ui()
        assert current['closeTabHint'] == '关闭窗口 (Ctrl+W)'
        assert current['toolbarNames'] == ['上层文件夹', '编辑文件夹地址 (Ctrl+L)', '排序方式', '以图标显示',
                                           '文件操作', '任务队列', '任务历史记录'], current['toolbarNames']
        folder = next(row for row in current['visibleRows'] if row['name'] == 'Documents')
        assert folder['modifiedLabel'] == '昨天 12:34' and not folder['modifiedTruncated'], folder
        def snapshot():
            return capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])

        desk.send('mousemove', 100, 100)
        wait(lambda: not SESSION.read(desk.run/'shell-state.json')['switcher_ui'].get('dock_name_hint'),
             'the launcher hint disappears')
        # Shell state precedes presentation. Check the last exported header
        # and both sidebar glyphs, then let the Dock finish its animation.
        go = initial_menu['headers'][-1]
        icons = []
        for index in (0, 1):
            place = next(row['geometry'] for row in current['visiblePlaces'] if row['index'] == index)
            x, y = (round(window[k] - window['geometry_offset'][k] + place[k]) for k in ('x', 'y'))
            icons.append((x+6, y+5, x+24, y+round(place['height'])-5))
        previous = None
        def presented():
            nonlocal previous
            frame = snapshot()
            gray = frame.convert('L')
            for box in [(go['x'], 5, go['x']+go['width'], 23), *icons]:
                low, high = gray.crop(box).getextrema()
                if high - low < 35:
                    return None
            dock = gray.crop((0, gray.height-130, gray.width, gray.height))
            stable = previous is not None and not ImageChops.difference(previous, dock).getbbox()
            previous = dock
            return frame if stable else None
        baseline = wait(presented, 'Go menu, Home and Documents symbols and settled Dock')
        baseline.save(desk.run/'files-chinese.png')
        if not appearance:
            gray = baseline.convert('L')
            left, top = (round(window[k] - window['geometry_offset'][k]) for k in ('x', 'y'))
            for dy in (30, 51, 53, window['height'] - 100):
                rim = [gray.getpixel((left + dx, top + dy)) for dx in range(4, 9)]
                assert all(a > b for a, b in zip(rim, rim[1:])), (dy, rim)
                assert rim[0] - rim[-1] >= 15, (dy, rim)
        queue = current['queueButton']
        hover_control(queue)
        cx, cy = (round(window[k] - window['geometry_offset'][k] + queue[k] + queue[size]/2)
                  for k, size in [('x', 'width'), ('y', 'height')])
        area = (cx-28, cy+21, cx+28, cy+44)
        def queue_hint():
            frame = snapshot()
            delta = ImageChops.difference(baseline.crop(area).convert('L'), frame.crop(area).convert('L'))
            return frame if sum(delta.histogram()[50:]) >= 80 else None
        wait(queue_hint, 'the localized Queue hint paints below the button').save(desk.run/'queue-hint.png')
        controls = ui()['chrome']
        for key, verb in [('close', '关闭'), ('minimize', '最小化')]:
            assert controls[key]['name'] == verb + '“' + controls['caption'] + '”'
        hover_control(controls['fullscreen'])
        layout = wait(lambda: c if (c := ui()['chrome'])['layoutHeading'] == '移动与调整大小' else None,
                      'green button opens the Chinese layout menu')
        assert [r['name'] for r in layout['layoutActions']] == ['填充', '居中', '进入全屏幕']
        session = desk.session
        original = desk.window(FILES)
        def painted_layout():
            frame = capture(session['display'], session['xauthority'], None, session['host_window'])
            tiles = layout['tileActions']
            assert len(tiles) == 8
            for index, box in enumerate(tiles):
                assert box['visible'] and box['enabled'], box
                cx, cy = (round(original[k] - original['geometry_offset'][k] + box[k] + box[size]/2)
                          for k, size in [('x', 'width'), ('y', 'height')])
                # Read the four quadrants in row-major order, clear of the outline.
                mask = ''.join('1' if highlighted(frame.getpixel((cx+dx, cy+dy))[:3]) else '0'
                               for dy in (-4, 4) for dx in (-7, 7))
                if mask != ('1010', '0101', '1100', '0011', '1000', '0100', '0010', '0001')[index]:
                    return None
            return frame
        wait(painted_layout, 'all eight green-button previews mark the intended panes').save(
            desk.run/'green-layout.png')
        area = desk.state()['outputs'][0]['work_area']
        width, height = area['width'], area['height']
        directions = ('left', 'right', 'top', 'bottom', 'top_left', 'top_right', 'bottom_left', 'bottom_right')
        headings = ('靠左平铺', '靠右平铺', '靠上平铺', '靠下平铺', '左上角平铺', '右上角平铺', '左下角平铺', '右下角平铺')
        placements = {}
        for index, (direction, heading) in enumerate(zip(directions, headings)):
            if index:
                hover_after_layout()
                layout = wait(lambda: c if (c := ui()['chrome'])['layoutHeading'] == '移动与调整大小'
                              else None, 'layout menu returns before '+direction)
            tile = layout['tileActions'][index]
            assert tile['enabled'], direction
            hover_control(tile)
            wait(lambda: ui()['chrome']['layoutHeading'] == heading, heading)
            expected_key = '⌃⌘ ' + '←→↑↓'[index] if index < 4 else ''
            assert ui()['chrome']['layoutShortcut'] == expected_key, direction
            def painted_tile():
                frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                x, y = (round(original[k] - original['geometry_offset'][k] + tile[k]) for k in ('x', 'y'))
                stripe = frame.crop((x+3, y+7, x+7, y+24)).convert('RGB')
                if sum(n for n, rgb in stripe.getcolors(68) if highlighted(rgb)) > 48:
                    return frame
            frame = wait(painted_tile, 'hover highlights '+direction)
            if index in (0, 7):
                frame.save(desk.run/('green-menu.png' if not index else 'green-bottom-right.png'))
            desk.send('click', 1)
            tiled = wait(lambda: w if (w := desk.window(FILES))['tile'] == direction and not w['layout_pending']
                         else None, direction+' applied')
            dx = width // 2 if 'right' in direction else 0
            dy = height // 2 if 'bottom' in direction else 0
            expected = (area['x'] + dx, area['y'] + dy, width // 2 if 'left' in direction else width - dx,
                        height // 2 if 'top' in direction else height - dy)
            actual = tuple(tiled[k] for k in ('x', 'y', 'width', 'height'))
            assert tiled['id'] == original['id'] and actual == expected, (direction, actual, expected)
            hover_after_layout()
            restore = wait(lambda: rows[0] if (rows := ui()['chrome']['layoutActions'])
                           and rows[0]['name'] == '恢复原大小' else None, 'restore replaces fill')
            assert not ui()['chrome']['tileActions'][index]['enabled'], direction
            hover_control(restore)
            desk.send('click', 1)
            wait(lambda: (w := desk.window(FILES))['tile'] is None and not w['layout_pending']
                 and all(w[k] == original[k] for k in ('id', 'x', 'y', 'width', 'height')),
                 'restore the original Files rectangle after '+direction)
            placements[direction] = actual
            print(heading, actual, flush=True)
        (desk.run/'green-layout-frames.json').write_text(json.dumps({
            'work_area': area, 'window': original['id'],
            'restored_after_each': [original[k] for k in ('x', 'y', 'width', 'height')],
            'tiles': placements}, indent=2)+'\n')
        hover_control(ui()['chrome']['fullscreen'])
        wait(lambda: ui()['chrome']['layoutHeading'] == '移动与调整大小', 'layout menu returns')
        desk.send('key', 'Escape')
        wait(lambda: not ui()['chrome']['layoutActions'], 'Escape dismisses the layout menu')
        # Center a tiled window through the localized green-button menu.
        hover_control(ui()["chrome"]["drag"])
        wait(lambda: not ui()["chrome"]["fullscreen"]["hovered"], "pointer leaves green after Escape")
        hover_control(ui()['chrome']['fullscreen'])
        first = wait(lambda: tiles[0] if (tiles := ui()['chrome']['tileActions']) else None, 'left tile returns')
        hover_control(first)
        desk.send('click', 1)
        wait(lambda: (w := desk.window(FILES))['tile'] == 'left' and not w['layout_pending'], 'tile before centering')
        hover_control(ui()['chrome']['fullscreen'])
        center = wait(lambda: next((r for r in ui()['chrome']['layoutActions'] if r['name'] == '居中'), None),
                      'tiled Files offers Center')
        hover_control(center)
        desk.send('click', 1)
        expected = (area['x'] + (width - original['width'])//2, area['y'] + (height - original['height'])//2,
                    original['width'], original['height'])
        wait(lambda: (w := desk.window(FILES))['id'] == original['id'] and not w['layout_pending']
             and w['tile'] is None and tuple(w[k] for k in ('x', 'y', 'width', 'height')) == expected,
             'Center restores the floating size and centers Files')
        snapshot().save(desk.run/'green-center.png')
        (home/'记录.txt').write_text('Files')
        (home/'快捷方式.txt').symlink_to('记录.txt')
        (home/'失效.txt').symlink_to('不存在.txt')
        def visible_kinds():
            return {r['name']: r['typeLabel'] for r in ui()['visibleRows']}
        wait(lambda: all(visible_kinds().get(name) for name in ('记录.txt', '快捷方式.txt', '失效.txt')),
             'the Chinese list shows all three file kinds')
        kinds = visible_kinds()
        assert kinds['记录.txt'] == '纯文本文档', kinds
        assert kinds['快捷方式.txt'] == '纯文本文档链接', kinds
        assert kinds['失效.txt'] == '失效的链接', kinds
        snapshot().save(desk.run/'localized-kinds.png')
        choose('文件', '新建标签页')
        expect(home, home, active=1)
        choose('显示', '为图标')
        wait(lambda: row('显示', '为图标').get('checked'), 'icon mode checked')
        choose('编辑', '按名称查找')
        wait(lambda: ui()['nameFilterOpen'], 'name filter is visible')
        desk.send('key', 'Escape')
        choose('前往', '文稿')
        expect(home, home/'Documents', active=1)
        choose('前往', '个人')
        expect(home, home, active=1)
        choose('前往', '上层文件夹')
        expect(home, home.parent, active=1)
        choose('文件', '关闭标签页')
        expect(home)
        return
    if restart:
        previous = SESSION.read(desk.run/'session.json')['shell_pid']
        assert SESSION.command(desk.run, 'restart-shell').returncode == 0
        def replacement():
            session = SESSION.read(desk.run/'session.json')
            if session.get('shell_status') == 'running' and session['shell_pid'] != previous:
                return next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar'
                             and w['pid'] == session['shell_pid'] and w['buffer']), None)
        bar = wait(replacement, 'replacement panel maps')
        assert desk.window(FILES)['id'] == window['id']
        desk.click(bar, ready_menu(window)['headers'][0])
        wait(lambda: menu()['opened'] and menu()['focused'] and menu()['title'] == 'File',
             'replacement panel opens the original window menu')
        desk.send('key', 'Escape')
        wait(lambda: not menu()['opened'] and desk.window(FILES)['active'], 'original window regains focus')
        desk.click(window, ui()['chrome']['close'])
        wait(lambda: not desk.window(FILES), 'original Files closes')
        reopened = desk.open_app('Files', FILES)
        assert reopened['id'] != window['id']
        window = reopened
        ready_menu(window)
        expect(home)
        print('Replacement Shell opens menus for both the original and reopened Files', flush=True)

    def resize_panel(width, height, expected):
        if desk.remote:
            desk.remote.configure_output(width, height, 1.0)
        else:
            desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
        def ready():
            panel = SESSION.read(desk.run/'shell-state.json')['top_panel']
            app = panel['application_menu']
            if panel['width'] != width or [h['label'] for h in app['headers']] != expected:
                return None
            boxes = [app['button'], *app['headers'], panel['desktop_button'], panel['window_button']]
            boxes.extend(panel[key] for key in ('battery', 'network', 'search_button') if panel[key]['visible'])
            boxes.extend(panel[key] for key in ('notification_button', 'control_button', 'clock_geometry'))
            if all(a['width'] > 0 and a['x'] + a['width'] <= b['x'] for a, b in zip(boxes, boxes[1:])) and (
                    boxes[-1]['x'] + boxes[-1]['width'] <= width):
                return app
        return wait(ready, f'non-overlapping menus and status controls at {width}px')

    original = desk.state()['outputs'][0]
    if startup:
        fixture = runpy.run_path(str(ROOT/'tests/clients/x11_startup_probe.py'))
        x11 = fixture['StartupWindows'](desk.session['xwayland_display'], desk.session['xwayland_authority'])
        try:
            resting = menu()['headers']
            wallpaper = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))['wallpaper']
            target = Path(desk.session['session_profile'])/'config/wallpaper.png'
            wallpaper(target, 'white', 'white')
            def panel_frame():
                return capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            def neutral():
                pixel = panel_frame().getpixel((640, 14))[:3]
                return pixel[0] if 80 < min(pixel) and max(pixel) < 125 and max(pixel)-min(pixel) < 16 else None
            level = wait(neutral, 'white wallpaper behind glass menu bar')
            x11.broadcast(b'new: ID=headers_TIME8 NAME="Opening helper" SCREEN=0\0')
            def fits():
                view = SESSION.read(desk.run/'shell-state.json')['top_panel']
                status = view['startup_feedback']
                return (status['visible'] and status['width'] > 0 and not status['truncated']
                        and view['window_button']['x'] + view['window_button']['width'] <= status['x']
                        and status['x'] + status['width'] <= view['search_button']['x'])
            wait(fits, 'startup label fits between Window and Search')
            status = SESSION.read(desk.run/'shell-state.json')['top_panel']['startup_feedback']
            left, right = round(status['x']), round(status['x'] + status['width'])
            def startup_frame():
                frame = panel_frame()
                return frame if sum(frame.crop((left, 0, right, 28)).convert('L').histogram()[185:]) > 100 else None
            frame = wait(startup_frame, 'startup feedback painted')
            frame.save(desk.run/'startup-white.png')
            shaded = sum(frame.getpixel((x, y-1))[0] > 185 and frame.getpixel((x, y))[0] < level-15
                         for x in range(left, right) for y in range(3, 25))
            assert shaded >= 12, (level, shaded)
            print(f'Startup label has {shaded} shaded pixels beneath white strokes', flush=True)
            assert menu()['headers'] == resting
            x11.broadcast(b'remove: ID=headers_TIME8\0')
            wait(lambda: not SESSION.read(desk.run/'shell-state.json')['top_panel']['startup_feedback']['visible'],
                 'startup label retires')
            print('All four Files menus retain their positions during startup', flush=True)
        finally:
            x11.close()

    def header_tabs(width, count):
        view = ui()
        if view['resizeFrame']['width'] != width or len(view['tabTargets']) != count:
            return None
        drag = view['chrome']['drag']
        tabs = view['tabs']
        first = view['tabTargets'][0]['geometry']
        lights = view['chrome']['fullscreen']
        if bool(view['tabPicker']) != (count > 1):
            return None
        commands = [view[k] for k in ('reopenTab', 'tabPicker', 'newTab', 'closeTab', 'newWindowButton') if view[k]]
        if width >= 640:
            actions = [view[k] for k in ('newFolderTask', 'fileActionsButton', 'undoTask', 'queueButton', 'taskHistory')
                       if k != 'undoTask' or view.get('undoTaskVisible', True)]
            commands += actions
            if all(actions):
                gaps = [b['x'] - a['x'] - a['width'] for a, b in zip(actions, actions[1:])]
                if gaps != ([0, 10, 0, 0] if view.get('undoTaskVisible', True) else [0, 10 + view.get('undoReservedWidth', 0), 0]):
                    return None
        if (not commands or any(b['width'] < 26 or b['y'] + b['height']/2 != lights['y'] + lights['height']/2 for b in commands)
                or any(a['x'] + a['width'] > b['x'] for a, b in zip(commands, commands[1:]))
                or commands[-1]['x'] + commands[-1]['width'] > width - 6):
            return None
        if (view['folderTitleIcon'] == (count == 1) and drag['width'] >= 96
                and lights['x'] + lights['width'] <= tabs['x']
                and tabs['x'] + tabs['width'] <= drag['x']
                and drag['x'] + drag['width'] <= commands[0]['x']
                and first['y'] + first['height']/2 == lights['y'] + lights['height']/2):
            return view

    if not desk.remote:
        resize_panel(528, 480, groups[:3])
        wait(lambda: ui()['resizeFrame']['width'] == 528 and ui()['tabs']['y'] >= 44,
             'narrow layout retains its separate tab strip')
        resize_panel(560, 480, groups)
        compact = wait(lambda: header_tabs(560, 1), 'folder title and controls share the title bar')
        desk.click(desk.window(FILES), compact['newTab'])
        expect(home, home, active=1)
        pair = wait(lambda: header_tabs(560, 2), 'two header tabs leave a drag target')
        desk.click(desk.window(FILES), pair['closeTab'])
        expect(home)
        wait(lambda: header_tabs(560, 1), 'closing a tab restores the title beside Reopen')
        resize_panel(640, 480, groups)
        compact = wait(lambda: header_tabs(640, 1), 'tab commands and file actions share the header')
        desk.click(desk.window(FILES), compact['newTab'])
        expect(home, home, active=1)
        for width in (640, 720, 879, 640):
            resize_panel(width, 480, groups)
            pair = wait(lambda: header_tabs(width, 2), f'title commands fit at {width}px')
            assert pair['reopenTab'] and pair['newWindowButton'] and pair['tabs']['width'] >= 144
            assert pair['listing']['y'] <= 110, pair['listing']
        desk.click(desk.window(FILES), pair['closeTab'])
        expect(home)
        restored = wait(lambda: header_tabs(640, 1), 'the action group stays inside the title bar')
        wait(lambda: ui()['listingStatus'] == '1 of 1 selected', 'short window counts the selected Documents folder')
        def painted_count():
            owner = desk.window(FILES)
            box = ui()['listingStatusBox']
            x, y = (round(owner[k] - owner['geometry_offset'][k] + box[k] + box[size]/2)
                    for k, size in [('x', 'width'), ('y', 'height')])
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            # The centered count is wider than the preceding Loading… message.
            if all(sum(frame.crop((x+i, y-7, x+i+10, y+7)).convert('L').histogram()[:165]) >= 3
                   for i in (-39, 29)):
                return frame
        frame = wait(painted_count, 'selection count is painted')
        frame.save(desk.run/'header-actions.png')
        assert_header_edge(frame, desk.window(FILES), 'light')
        desk.click(desk.window(FILES), restored['queueButton'])
        close = wait(lambda: ui()['queueClose'] if ui()['queueVisible'] else None, 'title bar opens the queue')
        desk.click(desk.window(FILES), close)
        wait(lambda: not ui()['queueVisible'], 'queue closes')
        # The close command retains keyboard focus. Select the row before
        # testing how its active highlight behaves under the global menu.
        desk.click(desk.window(FILES), dict(restored['listing'], height=restored['rowHeight']))
    palette = SESSION.read(ROOT/'ui/tokens.json')['colors']['light']

    def lights(image, active):
        owner = desk.window(FILES)
        chrome = ui()['chrome']
        for name in ('close', 'minimize', 'fullscreen'):
            box = chrome[name]
            x, y = [round(owner[k] - owner['geometry_offset'][k] + box[k] + box[length]/2)
                    for k, length in [('x', 'width'), ('y', 'height')]]
            token = 'chrome' + name.capitalize() if active else 'chromeInactive'
            if image.getpixel((x, y))[:3] != tuple(bytes.fromhex(palette[token][1:])):
                return False
        return True

    def selected_fill(image, active):
        owner = desk.window(FILES)
        view = ui()
        area = view['listing']
        # Sample a clear band between the Go shadow and the date column,
        # or left of Control Center. Both layouts here are at scale one.
        x = 516 if active else 350
        y = round(owner['y'] - owner['geometry_offset']['y'] + area['y'] + view['rowHeight']/2)
        # Control Center keeps the owner decoration but releases list focus.
        expected = tuple(bytes.fromhex(palette['accent' if active else 'selection'][1:]))
        return all(image.getpixel((col, y))[:3] == expected for col in range(x, x+12))

    for width, height in ((640, 480), (800, 600)):
        narrow = resize_panel(width, height, groups)
        wait(lambda: header_tabs(width, 1), 'title and control alignment after resizing')
        def navigation_row():
            view = ui()
            tools = [view[k] for k in ('back', 'forward', 'up', 'locationButton', 'refresh',
                                       'nameFilterButton', 'sort', 'descending', 'hidden', 'changeView')]
            if view['addressVisible'] or not all(tools):
                return None
            if width >= 760:
                # History shares the title bar with the sidebar toggle.
                if not view['unifiedToolbar'] or any(b['y'] != view['sidebarButton']['y'] for b in tools[:2]):
                    return None
                if tools[0]['x'] + tools[0]['width'] > tools[1]['x'] or tools[1]['y'] >= tools[2]['y']:
                    return None
                tools = tools[2:]
            if (all(abs(b['y'] - tools[0]['y']) <= 2 for b in tools)
                    and all(a['x'] + a['width'] <= b['x'] for a, b in zip(tools, tools[1:]))
                    and tools[-1]['x'] + tools[-1]['width'] <= width - 6):
                return view
        resting = wait(navigation_row, 'navigation and view controls share one row')
        for hidden in (True, False):
            toggle_path(hidden, width == 800)
            assert ui()['changeView']['x'] == resting['changeView']['x']
        if width == 640:
            assert resting['listing']['y'] <= 110
            desk.send('key', 'ctrl+1')
            icons = wait(lambda: v if (v := navigation_row()) and v.get('iconSizeControl')
                         and v['hidden']['x'] + v['hidden']['width'] <= v['iconSizeControl']['x']
                         and v['iconSizeControl']['x'] + v['iconSizeControl']['width'] <= v['changeView']['x']
                         else None, 'icon size picker fits between hidden files and list view')
            desk.click(desk.window(FILES), icons['changeView'])
            resting = wait(lambda: v if (v := navigation_row()) and not v['iconView'] else None,
                           'pointer returns to the list')
            desk.click(desk.window(FILES), resting['locationButton'])
        else:
            desk.send('key', 'ctrl+l')
        wait(lambda: (v := ui())['addressVisible'] and v['address']['focused']
             and v['addressLabel'] == str(home), 'full path opens for editing')
        desk.send('key', 'Escape')
        wait(lambda: navigation_row() and ui()['listingFocused'], 'Escape restores navigation and focus')
        wait(lambda: ui()['listingStatus'] == '1 of 1 selected', 'selection count survives resizing')
        assert narrow['label'] == 'Files' and SESSION.read(desk.run/'shell-state.json')['top_panel']['search_button']['visible']
        wait(lambda: ui()['listingFocused'] and ui()['vividSelection'], 'focused file list uses accent')
        desk.click(bar, narrow['headers'][-1])
        wait(lambda: menu()['opened'] and menu()['title'] == 'Go' and menu()['focused'], f'{width}px Go menu')
        session = desk.session
        desk.send('key', 'Home')
        def go_painted():
            popup = desk.control.request('metrics').get('shell_popup_geometry')
            index = menu()['selection']
            if not popup or popup['width'] < 200 or index < 0:
                return False
            image = capture(session['display'], session['xauthority'], None, session['host_window'])
            x, y = popup['x'] + 40, popup['y'] + first_center + pitch*index
            if sum(image.getpixel((i, y))[2] - image.getpixel((i, y))[0] > 80 for i in range(x, x+150)) < 90:
                return False
            # The blue selection is inset above and below its hit area.
            half = pitch // 2
            for offset, selected in ((1-half, False), (3-half, True), (half-4, True), (half-2, False)):
                r, _, b = image.getpixel((x+110, y+offset))
                if (b-r > 80) != selected:
                    return False
            if not lights(image, True) or not selected_fill(image, True) or not menu()['focused']:
                return False
            # Home stays identifiable in the 130px sidebar, including when selected.
            owner = desk.window(FILES)
            home_row = next((row['geometry'] for row in ui()['visiblePlaces'] if row['index'] == 0), None)
            if not home_row:
                return False
            left = round(owner['x'] - owner['geometry_offset']['x'] + home_row['x'])
            top = round(owner['y'] - owner['geometry_offset']['y'] + home_row['y'])
            icon = image.crop((left+4, top+4, left+25, top+round(home_row['height'])-4)).convert('RGB')
            if sum(n for n, (r, _, b) in icon.getcolors(icon.width * icon.height) if b-r > 90) < 9:
                return False
            trail = next((c['geometry'] for c in ui()['crumbs'] if c['depth'] == len(home.parts)-1), None)
            if not trail:
                return False
            x = round(owner['x'] - owner['geometry_offset']['x'] + trail['x'] + 20)
            y = round(owner['y'] - owner['geometry_offset']['y'] + trail['y'])
            symbol = image.crop((x, y, x+17, y+round(trail['height']))).convert('RGB')
            if sum(n for n, (r, _, b) in symbol.getcolors(symbol.width * symbol.height) if b-r > 90) < 9:
                return False
            image.save(desk.run/('narrow-go.png' if width == 800 else 'compact-go.png'))
            return True
        try:
            wait(go_painted, 'Go menu selection is painted below the narrow menu bar')
        except AssertionError:
            capture(session['display'], session['xauthority'], desk.run/'narrow-failure.png', session['host_window'])
            raise
        desk.send('key', 'Escape')
        wait(lambda: not menu()['opened'] and desk.window(FILES)['active'], 'Files regains focus after resize')
    panel = SESSION.read(desk.run/'shell-state.json')['top_panel']
    desk.click(bar, panel['control_button'])
    def inactive():
        if not SESSION.read(desk.run/'shell-state.json')['top_panel']['control_center']['native_focused']:
            return False
        image = capture(session['display'], session['xauthority'], None, session['host_window'])
        chrome = ui()['chrome']
        if chrome['active'] or not chrome['menuBarOwner'] or not chrome['decoratedActive']:
            return False
        if not lights(image, True) or not selected_fill(image, False):
            return False
        image.save(desk.run/'control-center-inactive.png')
        return True
    wait(inactive, 'Control Center preserves Files decoration while the list loses focus')
    desk.send('key', 'Escape')
    wait(lambda: desk.window(FILES)['active'], 'Files regains focus after Control Center')
    resize_panel(original['width'], original['height'], groups)
    print('Files menus fit at 800px and 640px and restore after resize', flush=True)
    assert not row('Go', 'Back')['enabled']
    # Opening a suggestion creates Forward history. Keep the narrow-window
    # checks above on their original fresh Home tab.
    check_folder_menu()
    selected = bool(APP['files_state'](desk.run)['selected_rows'])
    wait(lambda: row('Edit', 'Copy Files').get('enabled') is selected, 'Copy reflects selection')
    choose('File', 'New Tab')
    expect(home, home, active=1)
    # The tab model can finish loading before the toolbar and count are presented.
    wait(lambda: not (v := ui())['singleToolbar'] and v['pathBarVisible']
         and v['trailBox']['y'] < v['listing']['y'] and v['listingStatus'] == '1 of 1 selected',
         'second tab has an inline path and a settled Home count')
    toggle_path(True, True)
    folder = home/'Documents'
    assert not row('Go', 'Downloads')['enabled'] and not row('Go', 'Desktop')['enabled']
    assert row('Go', 'Downloads')['shortcut'] == 'Ctrl+Alt+L'
    choose('Go', 'Documents')
    expect(home, folder, active=1)
    desk.send('key', 'ctrl+shift+h')
    expect(home, home, active=1)
    desk.send('key', 'ctrl+shift+o')
    expect(home, folder, active=1)
    wait(lambda: ui()['listingStatus'] == '1 of 3 selected', 'Documents count is presented')
    toggle_path(False, True)
    assert ui()['crumbs'][-1]['label'] == 'Documents'
    choose('Go', 'Back')
    expect(home, home, active=1)
    choose('Go', 'Forward')
    assert len(option_columns) == 4 and all(len(col) >= 8 and col == option_columns['Properties']
                                            for col in option_columns.values()), option_columns
    print('Alt columns', option_columns, flush=True)
    expect(home, folder, active=1)
    selected_rows = APP['files_state'](desk.run)['selected_rows']
    assert selected_rows and row('File', 'Move to Trash…')['shortcut'] == 'Super+Backspace'
    choose('File', 'Move to Trash…')
    wait(lambda: ui()['operationVisible'] and ui()['operationKind'] == 'trash'
         and ui()['operationAccept']['focused'], 'the File menu offers a reversible move to Trash')
    desk.send('key', 'Escape')
    wait(lambda: not ui()['operationVisible'] and ui()['listingFocused'], 'Escape returns to the list')
    assert APP['files_state'](desk.run)['selected_rows'] == selected_rows
    for hidden, label in [(True, 'Hide Sidebar'), (False, 'Show Sidebar')]:
        choose('View', label)
        wait(lambda: ui()['sidebarCollapsed'] == hidden and (ui()['listing']['x'] == 0) == hidden,
             'the exported View action changes the sidebar')
        expect(home, folder, active=1)
        assert APP['files_state'](desk.run)['selected_rows'] == selected_rows
    for icons, name in [(True, 'As Icons'), (True, 'As Icons'), (False, 'As List')]:
        choose('View', name)
        wait(lambda: ui().get('iconView') is icons and row('View', 'As Icons').get('checked') is icons
             and row('View', 'As List').get('checked') is not icons, 'view and menu agree')
    for mode in ('columns', 'gallery', 'list'):
        choose('View', 'As ' + mode.title())
        wait(lambda: ui()['viewMode'] == mode and all(
            row('View', 'As ' + choice.title()).get('checked') is (choice == mode)
            for choice in ('icons', 'list', 'columns', 'gallery')), 'only the chosen mode is checked')
        assert APP['files_state'](desk.run)['selected_rows'] == selected_rows
    for hidden in (True, False):
        choose('View', 'Show Hidden Files')
        wait(lambda: APP['files_state'](desk.run)['hidden'] is hidden
             and row('View', 'Show Hidden Files').get('checked') is hidden, 'hidden files state')
    choose('Edit', 'Find by Name')
    wait(lambda: ui().get('nameFilterInput', {}).get('focused'), 'filter gets focus')
    desk.send('key', 'Escape')
    wait(lambda: not ui()['nameFilterOpen'], 'Escape hides the filter')
    choose('File', 'Close Tab')
    expect(home)
    wait(lambda: row('File', 'Close Window').get('enabled'), 'single-tab menu update')
    choose('File', 'Reopen Closed Tab')
    expect(home, folder, active=1)
    check_tabs(desk, home, ui, expect)
    assert desk.window(FILES)['id'] == window['id']


def check_view_menu(desk, mode, glass):
    def menu():
        return SESSION.read(desk.run/'shell-state.json')['top_panel']['application_menu']

    bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')
    header = wait(lambda: next((h for h in menu()['headers'] if h['label'] == 'View'), None), 'View header')
    desk.click(bar, header)
    wait(lambda: (m := menu())['focused'] and m['title'] == 'View' and not m['preparing'], 'View menu focus')
    desk.send('key', 'Home', 'Down')
    scale = desk.state()['outputs'][0]['scale']
    session = desk.session

    center = 6 + 3 * menu_row_height(mode) // 2

    def painted():
        box = desk.control.request('metrics').get('shell_popup_geometry')
        if not box or menu()['selection'] != 1:
            return None
        image = capture(session['display'], session['xauthority'], None, session['host_window'])
        def ink(left, right):
            rect = tuple(round((box[axis]+delta)*scale) for axis, delta in
                         [('x', left), ('y', center-9), ('x', right), ('y', center+9)])
            bins = image.crop(rect).convert('L').histogram()
            return sum(bins[:108] if mode.startswith('dark') else bins[170:]) / scale**2
        if ink(11, 28) >= 12 and ink(31, 49) >= 18 and ink(57, 100) >= 30 and ink(28, 31) < 2 and ink(49, 56) < 2:
            return image
    frame = wait(painted, 'checked list, list symbol and label occupy separate columns')
    frame.save(desk.run/'view-list.png')
    if glass:
        box = desk.control.request('metrics')['shell_popup_geometry']
        gray = frame.convert('L')
        # Sample inside the border, clear of icons, text and shortcuts.
        def level(dy):
            y = box['y'] + dy + (box['height'] if dy < 0 else 0)
            return gray.getpixel((round((box['x'] + 135) * scale), round(y * scale)))
        top, body, shade, lip = map(level, (2, 12, -6, -3))
        print('View menu reflection', top, body, shade, lip, flush=True)
        assert top - body >= 6 and lip - shade >= 5, (top, body, shade, lip)
        # The first unselected title should remain distinct on the glass.
        title = gray.crop(tuple(round((box[axis] + delta) * scale) for axis, delta in
                                [('x', 57), ('y', 13), ('x', 114), ('y', 31)]))
        low, high = title.getextrema()
        assert high - low >= 130, (low, high)
    desk.send('key', 'Escape')
    wait(lambda: not menu()['opened'] and desk.window(FILES)['active'], 'Files focus returns')


def check_tabs(desk, home, ui, expect, mode='light'):
    folder = home/'Documents'
    dark = mode.startswith('dark')
    contrast = mode.endswith('contrast')

    def pair():
        targets = ui()['tabTargets']
        if len(targets) != 2:
            return None
        # The new delegate can report the right width before Row positions it.
        left, right = [t['geometry'] for t in targets]
        if (0 < left['width'] == right['width'] and left['y'] == right['y']
                and left['x'] + left['width'] <= right['x']):
            return targets

    first, second = wait(pair, 'two equal-width folder tabs')
    assert ui()["closeTabHint"] == "Close Tab (Ctrl+W)"
    viewport = ui()["tabs"]
    for target in (first, second):
        box = target["geometry"]
        assert abs(2 * (box["y"] - viewport["y"]) + box["height"] - viewport["height"]) <= 1, (box, viewport)
    current = desk.window(FILES)
    scale = desk.state()['outputs'][0]['scale']
    def center(rect):
        return tuple(round((current[k] - current['geometry_offset'][k] + rect[k] + rect[size]/2)*scale)
                     for k, size in [('x', 'width'), ('y', 'height')])

    def hover(index, target):
        desk.send('mousemove', *center(target['geometry']))
        close = wait(lambda: ui()['tabTargets'][index]['close'], 'hover reveals the tab close button')
        assert pair()[index]['geometry'] == target['geometry'] and not pair()[1-index]['close']
        return close

    def painted_close(rect, light_ink):
        frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        x, y = center(rect)
        radius = round(6*scale)
        tile = frame.crop((x-radius, y-radius, x+radius, y+radius)).convert('L')
        bins = tile.histogram()
        if sum(bins[160:] if light_ink else bins[:120]) < 12*scale*scale:
            return None
        return frame

    active = hover(1, second)
    wait(lambda: painted_close(active, dark != contrast), 'selected tab close glyph').save(desk.run/'tab-active.png')
    close = hover(0, first)
    frame = wait(lambda: painted_close(close, dark), 'background tab close glyph')
    _, y = center(close)
    # Sample clear space beside each title, away from the close glyph and border.
    def fill(tab):
        rect = tab['geometry']
        right = current['x'] - current['geometry_offset']['x'] + rect['x'] + rect['width']
        cx = round((right-16)*scale)
        return frame.crop((cx-2, y-2, cx+2, y+2)).convert('L').getextrema()[0]
    background, selected = fill(first), fill(second)
    frame.save(desk.run/'tab-hover.png')
    print('tab fills', background, selected, flush=True)
    difference = background - selected if contrast and not dark else selected - background
    assert difference >= (120 if contrast else 14), (background, selected)
    desk.click(current, close)
    expect(folder)
    wait(lambda: len(ui()['tabTargets']) == 1 and not ui()['tabTargets'][0]['close'], 'single title has no close button')
    assert ui()["closeTabHint"] == "Close Window (Ctrl+W)"
    desk.send('key', 'ctrl+shift+t')
    expect(home, folder, active=0)
    print('Close and reopen the background folder tab', flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--glass', action='store_true', help='check translucent View menu edges with --tab-appearance')
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument('--chinese', action='store_true')
    mode_group.add_argument('--restart-shell', action='store_true')
    mode_group.add_argument('--startup', action='store_true', help='check X11 startup feedback beside Files menus')
    mode_group.add_argument('--tab-appearance', choices=('light', 'dark', 'light-contrast', 'dark-contrast'))
    parser.add_argument('--window-appearance', choices=('light', 'dark', 'light-contrast', 'dark-contrast'))
    args = parser.parse_args()
    if args.window_appearance and not args.chinese:
        parser.error('--window-appearance requires --chinese for the window layout checks')
    target = ROOT/'.local/verification'
    target.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='files-menu-', dir=target))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    (home/'Documents').mkdir(parents=True)
    for name in ('Archive', 'Invoices', 'Projects'):
        (home/'Documents'/name).mkdir()
    profile = base/'profile'
    mode = args.tab_appearance
    if args.glass and mode not in ("light", "dark"):
        parser.error("--glass requires --tab-appearance light or dark")
    appearance = args.window_appearance or mode
    if appearance:
        SessionProfile(profile).close()
        preference = profile/'config/luma/appearance.json'
        preference.parent.mkdir(mode=0o700)
        write_private_json(preference.parent/"qt-appmenu.json", dict(version=1, enabled=True))
        write_private_json(preference, dict(version=1, scheme=appearance.split('-')[0],
                                            translucent_popups=args.glass, high_contrast=appearance.endswith('contrast')))
    with SESSION.launch(run, home, profile, demo=False, remote=args.remote_input,
                        extra_env={"LC_ALL": "zh_CN.UTF-8"} if args.chinese else {},
                        extra_args=('--profile', 'release') + (('--with-xwayland',) if args.startup else ())) as (_, session), ControlClient(session['runtime']) as control:
        remote = RemoteInput(session, run, control) if args.remote_input else None
        try:
            desk = SESSION.Desktop(run, session, control, remote)
            if mode:
                if remote:
                    remote.configure_output(1120, 760, 1.5)
                    wait(lambda: desk.state()['outputs'][0]['scale'] == 1.5, 'scaled output')
                desk.open_app('Files', FILES)
                def ui():
                    return APP['files_state'](run).get('ui', {})
                def expect(*paths, active=0):
                    APP['expect_tabs'](run, paths, active)
                expect(home)
                check_view_menu(desk, mode, args.glass)
                desk.send('key', 'ctrl+t')
                expect(home, home, active=1)
                APP['navigate'](desk, home/'Documents')
                expect(home, home/'Documents', active=1)
                check_tabs(desk, home, ui, expect, mode)
                if not remote:
                    desk.send('windowsize', '--sync', session['host_window'], 640, 480)
                    wait(lambda: ui()['resizeFrame']['width'] == 640, 'compact title layout')
                    def compact_header():
                        frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                        if frame.width != 640:
                            return False
                        try:
                            assert_header_edge(frame, desk.window(FILES), mode)
                        except AssertionError:
                            return False
                        return frame
                    wait(compact_header, 'compact toolbar edge in '+mode).save(run/'compact-header.png')
            else:
                if not remote and args.chinese:
                    # Odd dimensions exercise the extra pixel in right and bottom panes.
                    desk.send('windowsize', '--sync', session['host_window'], 1279, 799)
                    wait(lambda: (o := desk.state()['outputs'][0])['width'] == 1279
                         and o['height'] == 799 and o['scale'] == 1, 'odd desktop dimensions')
                exercise(desk, home, args.startup, args.restart_shell, args.chinese, appearance)
        finally:
            if remote:
                remote.close(control)
    (base/'result.json').write_text(json.dumps(dict(passed=True, chinese=args.chinese, remote=args.remote_input, appearance=appearance, glass=args.glass, startup=args.startup, restart_shell=args.restart_shell))+'\n')


if __name__ == '__main__':
    main()
