#!/usr/bin/env python3
"""Exercise GAction selection state and AT-SPI output in the real GTK 4 menu bridge."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time

from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
Accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
APP = 'org.luma.Gtk4MenuProbe'
COMPAT = ROOT/'.local/compat/usr/lib'


def exercise_live_commands(desk, a11y, record, result, panel, open_commands, gtk_window):
    def resize(width, height):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                        str(width), str(height)], env=desk.env, check=True, timeout=5)

        def presented():
            outputs = desk.state()['outputs']
            return (len(outputs) == 1 and (outputs[0]['width'], outputs[0]['height']) == (width, height)
                    and outputs[0]['configuration_id'] == outputs[0]['presented_configuration_id']
                    and panel().get('width') == width)

        wait(presented, f'the single output and top bar are presented at {width}x{height}')

    def contains(outer, inner):
        x, y, width, height = inner
        left, top, area_width, area_height = outer
        return left <= x and top <= y and x + width <= left + area_width and y + height <= top + area_height

    colors = json.loads((ROOT/'ui/tokens.json').read_bytes())['colors']['light']
    panel_rgb = tuple(bytes.fromhex(colors['panel'].removeprefix('#')))
    samples = result['live_samples'] = []
    for command, sizes in (('16', [(320, 240), (900, 660), (1040, 660)]),
                           ('15', [(900, 660), (320, 240)])):
        resize(*sizes[0])
        open_commands()
        desk.send('key', 'End')
        if command == '15':
            desk.send('key', 'Up')
        label = 'Command ' + command
        a11y.node(label, 'menu item', focused=True)
        original = panel()['application_menu']
        opening, selection, window = (original[key] for key in ('opening', 'selection', 'window'))
        assert opening and original['depth'] == 1 and original['title'] == 'Commands'

        def focused_command(width, height, sample):
            view = panel()['application_menu']
            popup = desk.control.request('metrics').get('shell_popup_geometry')
            dock = next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock'
                         and w['visible'] and w['buffer']), None)
            if not popup or not dock:
                return None
            button = view['button']
            expected_x = round(min(button['x'], width - popup['width']))
            bottom = dock['y'] if (popup['x'] < dock['x'] + dock['width']
                                   and dock['x'] < popup['x'] + popup['width']) else height
            sample.update(popup=popup, expected_x=expected_x, dock_top=dock['y'], opening=view['opening'],
                          window=view['window'], depth=view['depth'], selection=view['selection'])
            if (not view['opened'] or not view['focused'] or view['preparing'] or view['title'] != 'Commands'
                    or (view['opening'], view['selection'], view['window'], view['depth']) != (opening, selection, window, 1)):
                return None
            if (popup['x'] != expected_x or popup['width'] != min(350, width - 24) or popup['y'] != 28
                    or popup['height'] != min(330, bottom - 28 - 6)):
                return None
            tree = a11y.snapshot()
            row = next((item['rect'] for item in tree if item.get('name') == label and item.get('role') == 'menu item'
                        and {'focused', 'visible', 'showing'} <= set(item.get('states', ()))), None)
            area = next((item['rect'] for item in tree if item.get('name') == 'Commands' and item.get('role') == 'list'
                         and 'showing' in item.get('states', ())), None)
            sample.update(action=row, viewport=area)
            extent = tuple(popup[key] for key in ('x', 'y', 'width', 'height'))
            if not row or not area or not contains(area, row) or not contains(extent, area):
                return None
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            if frame.size != (width, height):
                return None
            painted = sum(frame.getpixel((popup['x'] + col, popup['y'] + popup['height'] - 20)) == panel_rgb
                          for col in range(2, 6))
            sample['painted_backdrop_pixels'] = painted
            return row if painted >= 3 else None

        for index, (width, height) in enumerate(sizes):
            held_key = ('Return' if command == '16' else 'KP_Enter') if index == len(sizes) - 1 else None
            sample = dict(output=[width, height], command=label)
            samples.append(sample)
            original_title = gtk_window()['title']
            if held_key:
                desk.send('keydown', held_key)
            try:
                if held_key:
                    wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 1,
                         f'{held_key} is held on {label} before resizing')
                resize(width, height)
                rect = wait(lambda: focused_command(width, height, sample),
                            f'the original Commands popup and {label} fit at {width}x{height}')
            finally:
                if held_key:
                    desk.send('keyup', held_key)
            if held_key:
                desk.send('key', 'Up')
                neighbor = f'Command {int(command) - 1:02}'
                a11y.node(neighbor, 'menu item', focused=True)
                desk.send('key', 'Down')
                rect = wait(lambda: focused_command(width, height, sample),
                            f'{label} is still usable after releasing the old {held_key}')
                assert gtk_window()['title'] == original_title
                sample['revoked_key'] = held_key
        if command == '16':
            grown, wider = (sample['popup'] for sample in samples[-2:])
            assert (wider['x'] - grown['x'], wider['width'], wider['height']) == (0, grown['width'], grown['height'])
            if not desk.remote:
                shot = desk.run/'gtk4-live-commands.png'
                capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
                result['live_screenshot'] = str(shot.relative_to(ROOT))
            x, y, width, height = rect
            desk.send('mousemove', round(x + width / 2), round(y + height / 2), 'click', 1)
        else:
            desk.send('key', 'KP_Enter')
        wait(lambda: not panel()['application_menu']['opened'] and str(gtk_window()['id']) == window
             and gtk_window()['title'] == f'GTK 4 command {command}', 'the original GTK window receives the typed action')
        record('a width-only output resize with a stationary popup revokes held Return and the focused row accepts a fresh click' if command == '16'
               else 'shrinking revokes held keypad Enter and the original command accepts fresh keypad input')


def exercise_root_pointer(desk, a11y, record, window, open_root, menu, gtk_window, panel):
    state = desk.state()
    scale = state['outputs'][0]['scale']
    dock = next(w for w in state['windows'] if w.get('shell_panel') == 'dock')
    buttons = SESSION['read'](desk.run/'shell-state.json')['switcher_ui']['dock_buttons']
    button = next(b['geometry'] for b in buttons if b['application'] == window['application'])
    parked = desk.hit_point(dock, button)
    desk.send('mousemove', *parked)
    wait(lambda: desk.state()['pointer_over_dock']
         and desk.control.request('metrics')['pointer_window'] == dock['id'], 'the pointer is on the real Dock')
    open_root(keyboard=True)
    first = menu()
    opening = first['opening']
    assert opening and first['window'] == str(window['id']) and first['depth'] == 0
    assert first['selection'] in (-1, 0), first['selection']
    labels = ('Tools, submenu', 'Commands, submenu')
    nodes = [a11y.node(name, 'menu item') for name in labels]
    rects = [node['rect'] for node in nodes]
    paths = {(node['service'], node['path']): i for i, node in enumerate(nodes)}
    assert len(paths) == 2
    popup = desk.control.request('metrics')['shell_popup_geometry']
    left, top, width, height = (popup[k] for k in ('x', 'y', 'width', 'height'))
    assert parked[1] >= (top + height) * scale
    for x, y, w, h in rects:
        assert w > 44 and h > 0 and left <= x and x+w <= left+width and top <= y and y+h <= top+height
    colors = json.loads((ROOT/'ui/tokens.json').read_bytes())['colors']['light']
    accent = tuple(bytes.fromhex(colors['accent'].removeprefix('#')))

    def check(index, description, expected=None):
        def presented():
            view = menu()
            assert view['opened'] and view['opening'] == opening and view['window'] == first['window']
            if view['depth'] or view['preparing'] or not view['focused'] or view['selection'] != index:
                return False
            row = a11y.find(labels[index], 'menu item', focused=True)
            if not row or row['rect'] != rects[index]:
                return False
            if desk.control.request('metrics')['shell_popup_geometry'] != popup:
                return False
            trace = None
            if expected is not None:
                # Include transient changes missed by polling. Ignore header buttons with similar names.
                trace = [paths[obj] for e in a11y.request('events')
                         if e['member'] == 'StateChanged' and e['args'][:2] == ['focused', 1]
                         and (obj := (e['sender'], e['path'])) in paths]
                assert trace == expected[:len(trace)], trace
                if trace != expected:
                    return False
            image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            # Read a text-free part of each row, excluding its submenu arrow.
            fills = [image.getpixel((round((x+w-36)*scale), round((y+h/2)*scale)))[:3] == accent
                     for x, y, w, h in rects]
            if fills == [index == 0, index == 1]:
                return dict(selection=view['selection'], rect=row['rect'], focus_trace=trace, highlighted=fills)
        record(description, **wait(presented, description))

    check(0, 'keyboard opening paints and focuses Tools while the pointer stays on the Dock', [0])
    x, y, w, h = rects[1]
    center = round((x + w/2)*scale), round((y + h/2)*scale)
    desk.send('mousemove', *center)
    check(1, 'a single crossing selects Commands before any submenu or click', [0, 1])
    desk.send('key', 'Home')
    check(0, 'Home restores Tools with the pointer stationary on Commands', [0, 1, 0])
    desk.send('mousemove', center[0] + 1, center[1])
    check(1, 'one more pixel in the same row selects Commands again', [0, 1, 0, 1])
    original_title = gtk_window()['title']
    desk.send('click', 1)
    child = wait(lambda: view if (view := menu())['opening'] == opening and view['depth'] == 1
                 and view['title'] == 'Commands' else None, 'a click without moving opens Commands in the same popup')
    rows = child['entries'][1]['children']
    assert rows[0]['label'] == 'Unavailable first' and rows[0]['enabled'] is False
    assert rows[1]['kind'] == 'heading' and rows[2]['label'] == 'Command 01' and rows[2]['enabled'] is True
    point = center[0] + 1, center[1]

    def child_state(selected):
        view = menu()
        assert (view['opened'], view['opening'], view['window'], view['depth'], view['title']) == (
            True, opening, first['window'], 1, 'Commands')
        if not view['focused'] or view['preparing'] or view['selection'] != selected:
            return None
        area = a11y.find('Commands', 'list', focused=selected == -1)
        disabled = a11y.find('Unavailable first', 'menu item')
        command = a11y.find('Command 01', 'menu item', focused=selected == 2)
        if not area or not disabled or not command:
            return None
        assert not {'enabled', 'sensitive', 'focused'}.intersection(disabled['states'])
        if ('focused' in command['states']) != (selected == 2):
            return None
        # The popup replaced its rows under the unmoved pointer. Confirm
        # the actual target in both the list and the disabled row.
        for rect in (area['rect'], disabled['rect']):
            x, y, w, h = rect
            if not (x*scale <= point[0] < (x+w)*scale and y*scale <= point[1] < (y+h)*scale):
                return None
        frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        fills = [frame.getpixel((round((x+w-36)*scale), round((y+h/2)*scale)))[:3] == accent
                 for x, y, w, h in (disabled['rect'], command['rect'])]
        current = gtk_window()
        assert current['id'] == window['id'] and current['title'] == original_title
        if fills == [False, selected == 2]:
            return dict(selection=selected, highlighted=fills, disabled_row=disabled['rect'],
                        viewport=area['rect'], command=command['rect'], click=point)

    record('the click opens Commands with focus on its list and no action armed under the disabled row',
           **wait(lambda: child_state(-1), 'the parked pointer clears the child selection'))
    issued = desk.control.request('metrics')['shell_input']['issued']
    desk.send('key', 'Return')

    def released():
        metrics = desk.control.request('metrics')
        receipt = metrics['shell_input']['last'] or {}
        return (metrics['shell_input']['issued'] > issued and metrics['keyboard_pressed_count'] == 0
                and (receipt.get('kind'), receipt.get('code'), receipt.get('state')) == ('key', 28, 0))

    wait(released, 'the popup receives the fresh Return release')
    record('Return over the disabled row leaves the same list and original application untouched',
           **wait(lambda: child_state(-1), 'Return does not invoke the previously focused action'))
    desk.send('key', 'Down')
    record('one Down from the disabled item skips the heading and focuses Command 01',
           **wait(lambda: child_state(2), 'the first enabled child has keyboard focus'))
    desk.send('key', 'Left')
    check(1, 'Left restores the clicked command in the same root menu')
    desk.send('key', 'Escape')
    wait(lambda: not menu()['opened'], 'Escape closes the application menu')
    if desk.state()['dock_keyboard']['active']:
        wait(lambda: panel().get('native_focused') and panel().get('selected_menu') == 'application',
             'keyboard focus returns to the opening Application Menu header')
        desk.send('key', 'Escape')
    wait(lambda: (current := gtk_window()) and current['active'] and current['id'] == window['id']
         and not desk.state()['dock_keyboard']['active'], 'the original GTK application regains focus')
    record('keyboard exit restores the original GTK application', parked=parked, crossing=center)


def exercise(desk, a11y, orca, record, xwayland, compact_result=None, live_result=None, typeahead=False, installed=False,
             root_pointer=False):
    def panel():
        return SESSION['read'](desk.run/'shell-state.json').get('top_panel', {})

    def menu():
        return panel().get('application_menu', {})

    def checked(name, value):
        role = 'check box' if name == 'Show grid' else 'radio button'
        node = a11y.find(name, role)
        if node and ('checked' in node['states']) == value:
            return node

    def open_root(*, keyboard=False):
        previous = menu()
        if keyboard:
            if panel().get('native_focused'):
                desk.send('key', 'Escape')
                wait(lambda: not panel().get('native_focused'), 'previous panel focus is released')
            desk.send('key', 'Super_L+F2')
            wait(lambda: panel().get('native_focused') and panel().get('desktop_focused'),
                 'fresh panel focus has reached the Desktops header')
            for _ in range(7):
                selected = panel().get('selected_menu')
                if selected == 'application':
                    break
                desk.send('key', 'Left')
                wait(lambda: panel().get('selected_menu') != selected, 'the previous menu receives focus')
            assert panel().get('selected_menu') == 'application'
            desk.send('key', 'Down')
        else:
            bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')
            desk.click(bar, menu()['button'])
        wait(lambda: menu().get('opened') and menu().get('focused'), 'the application menu receives native focus')
        if previous['instantiated'] is False:
            view = menu()
            assert view['instantiated'] is True and view['opening'] and view['window'] == previous['window']
            record('the first header action creates a native popup for the original GTK 4 window',
                   input='keyboard' if keyboard else 'pointer', opening=view['opening'], window=view['window'])

    def turn_page(key, depth, title):
        desk.send('key', key)
        wait(lambda: menu().get('depth') == depth and menu().get('title') == title, f'{title or "root"} page is open')

    def open_view():
        open_root()
        turn_page('Right', 1, 'Tools')
        turn_page('Right', 2, 'View')

    def open_commands():
        open_root()
        desk.send('key', 'Down')
        wait(lambda: menu().get('selection') == 1, 'the long Commands submenu is selected')
        turn_page('Right', 1, 'Commands')

    def speak_page(key, depth, title, phrase):
        checkpoint = orca.checkpoint()
        turn_page(key, depth, title)
        return orca.hear(checkpoint, phrase)

    def speak_row(key, name, state):
        checkpoint = orca.checkpoint()
        desk.send('key', key)
        spoken_name = orca.hear(checkpoint, name)
        spoken_state = orca.hear(checkpoint, state)
        assert spoken_state['text'].rstrip('.') in (state, f'{name} {state}'), spoken_state
        return [spoken_name, spoken_state]

    def title():
        return gtk_window()['title']

    def gtk_window():
        if not xwayland:
            return desk.window(APP)
        return next((w for w in desk.state()['windows'] if w['mapped'] and w['visible'] and w['buffer']
                     and (w.get('x11_owner') or {}).get('pid') == desk.session['gtk4_pid']), None)

    window = wait(gtk_window, 'mapped GTK 4 application')
    assert window['backend'] == ('x11' if xwayland else 'wayland') and window['pid'] == desk.session['gtk4_pid']
    if not window['active']:
        activate_window(desk.control, desk.run, window['id'], desk.send)
    endpoint = wait(lambda: gtk_window().get('gtk_menu'), 'the original window provides menu and action paths')
    assert endpoint['application_actions'] and endpoint['window_actions']
    wait(lambda: menu().get('window') == str(window['id']) and menu().get('visible'), 'GTK 4 App Menu is visible')
    assert menu()['instantiated'] is False and not menu()['opened']
    record('the exported GTK 4 menu header is visible before its popup is created')
    if not installed and panel()['width'] >= 1200:
        def wide_headers():
            snapshot = panel()
            headers = snapshot['application_menu']['headers']
            if not {'Application tools', 'Restricted tools'} <= {row['label'] for row in headers}:
                return None
            edge = snapshot['application_menu']['button']
            for row in [*headers, snapshot['desktop_button']]:
                if row['x'] < edge['x'] + edge['width']:
                    return None
                edge = row
            return headers
        headers = wait(wide_headers, 'the exported headers finish layout before Spaces')
        assert all(row['label_fits'] for row in headers), headers
        record('wide panels show complete exported titles before Spaces', headers=headers)
    if root_pointer:
        return exercise_root_pointer(desk, a11y, record, window, open_root, menu, gtk_window, panel)
    if typeahead:
        open_root(keyboard=True)
        desk.send('key', 'Down')
        wait(lambda: menu().get('selection') == 1, 'the Commands submenu is focused')
        turn_page('Right', 1, 'Commands')
        opening = menu()['opening']
        original_title = title()
        for edge, command, confirm, letter in (
                ('End', 'Command 16', 'Return', 'z'),
                ('Home', 'Command 01', 'KP_Enter', 'u')):
            desk.send('key', edge)
            a11y.node(command, 'menu item', focused=True)
            desk.send('keydown', confirm)
            try:
                wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 1,
                     f'{confirm} is held before searching for {letter}')
                desk.send('key', letter)
                a11y.node(command, 'menu item', focused=True)
            finally:
                desk.send('keyup', confirm)
            wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0,
                 f'{confirm} releases after searching for {letter}')
            current = gtk_window()
            view = menu()
            assert (current['title'], current['id'], view['opening'], view['opened']) == (
                original_title, window['id'], opening, True
            ), dict(title=current['title'], window=current['id'], opening=view['opening'], opened=view['opened'])
            a11y.node(command, 'menu item', focused=True)
            record('searching by label cancels held confirmation without changing focus',
                   letter=letter, command=command, key=confirm, opening=opening, window=current['id'])
        desk.send('key', 'KP_Enter')
        wait(lambda: title() == 'GTK 4 command 01' and gtk_window()['id'] == window['id']
             and not menu().get('opened'), 'fresh confirmation executes the selected command')
        if desk.state()['dock_keyboard']['active']:
            wait(lambda: panel().get('native_focused') and panel().get('selected_menu') == 'application',
                 'keyboard focus returns to the opening Application Menu header')
            desk.send('key', 'Escape')
        wait(lambda: gtk_window()['active'] and not desk.state()['dock_keyboard']['active'],
             'leaving the menu bar restores focus to the original GTK window')
        record('a fresh confirmation executes the selected command and keyboard exit restores the original application')
        return
    if live_result is not None:
        exercise_live_commands(desk, a11y, record, live_result, panel, open_commands, gtk_window)
        return
    if compact_result is not None:
        def resize(height):
            subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                            '640', str(height)], env=desk.env, check=True, timeout=5)
            def presented():
                state = desk.state()
                out = state['outputs'][0]
                return (len(state['outputs']) == 2 and (out['width'], out['height']) == (320, height)
                        and out['presented_configuration_id'] == out['configuration_id']
                        and panel().get('width') == 320)
            wait(presented, 'the compact primary output and top bar are presented')

        def dock():
            return next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock'
                         and w['visible'] and w['buffer']), None)

        def bounds(height):
            def shown():
                panel_dock = dock()
                box = desk.control.request('metrics').get('shell_popup_geometry')
                if panel_dock and panel_dock['y']+panel_dock['height']+6 == height and box:
                    top = panel_dock['y']
                    if box['height'] >= min(330, top-28-6):
                        return box, top
            box, dock_top = wait(shown, 'the actual Dock and application popup are committed')
            sample = dict(output=[320, height], dock_top=dock_top, popup=box)
            compact_result.setdefault('compact_bounds', []).append(sample)
            assert box['x'] >= 0 and box['x']+box['width'] <= 320, sample
            assert box['y'] >= 28 and box['y']+box['height'] < dock_top, sample
            return box

        def last_command():
            def fully_visible():
                row = a11y.find('Command 16', 'menu item', focused=True)
                area = a11y.find('Commands', 'list')
                if row and area:
                    x, y, width, height = row['rect']
                    left, top, area_width, area_height = area['rect']
                    if left <= x and top <= y and x+width <= left+area_width and y+height <= top+area_height:
                        return row['rect']
            return wait(fully_visible, 'the last enabled action fits fully inside the visible list')

        opening = ''
        for height in (360, 300, 480):
            resize(height)
            wait(lambda: not menu().get('opened') and gtk_window()['active']
                 and menu().get('window') == str(window['id']),
                 'the original GTK window is focused after output changes')
            open_commands()
            current = menu()['opening']
            assert current and current != opening
            opening = current
            box = bounds(height)
            if height == 300:
                desk.send('mousemove', box['x'] + 20, box['y'] + 21, 'click', 1)
                wait(lambda: menu()['depth'] == 0 and menu()['selection'] == 1,
                     'the compact back button restores the Commands row')
                turn_page('Right', 1, 'Commands')
                bounds(height)
                record('the compact back button and Right preserve the original submenu')
            if height == 360:
                x, y = box['x'] + box['width']//2, box['y'] + 189
                desk.send('mousemove', x, y)
                before = wait(lambda: menu().get('selection', -1) >= 4 and menu()['selection'],
                              'the pointer selects a command below the first row')
                for offset, label in [(32, 'disabled command'), (96, 'section heading')]:
                    desk.send('mousemove', x, y - offset)
                    time.sleep(.2)
                    hovered = menu()['selection']
                    desk.send('key', 'Return')
                    time.sleep(.2)
                    assert hovered == -1 and menu()['opened'] and menu()['opening'] == opening, (
                        label, hovered, title())
                    desk.send('key', 'Down')
                    expected = 4 if offset == 32 else 2
                    wait(lambda: menu()['selection'] == expected, 'Down skips the ' + label)
                    if offset == 32:
                        desk.send('mousemove', x + 1, y - offset)
                        wait(lambda: menu()['selection'] == -1, 'the disabled row clears keyboard selection')
                        desk.send('key', 'Up')
                        wait(lambda: menu()['selection'] == 2, 'Up skips the disabled row')
                    desk.send('mousemove', x, y)
                    wait(lambda: menu()['selection'] == before, 'the pointer reselects Command 02')
                record('disabled rows and headings clear hover without activating the previous command')
                # Probe a text-free column through the 32 px rows. A correct
                # final selection alone can hide a stale highlight during motion.
                colors = json.loads((ROOT/'ui/tokens.json').read_bytes())['colors']['light']
                accent = tuple(bytes.fromhex(colors['accent'].removeprefix('#')))

                def highlight_center():
                    frame = capture(desk.session['display'], desk.session['xauthority'], None,
                                    desk.session['host_window'])
                    column = box['x'] + box['width'] - 42
                    rows = [i for i in range(box['y'] + 50, box['y'] + box['height'] - 7)
                            if frame.getpixel((column, i)) == accent]
                    return round((rows[0] + rows[-1]) / 2) - y if rows else None

                wait(lambda: highlight_center() is not None, 'Command 02 highlight is painted')
                motion = compact_result['wheel_highlight'] = [[0, highlight_center()]]
                desk.send('click', 5)
                start = time.monotonic()
                while time.monotonic() - start < .55:
                    center = highlight_center()
                    motion.append([round((time.monotonic()-start)*1000), center])
                    time.sleep(.005)
                wait(lambda: menu()['selection'] > before,
                     'scrolling moves the highlight under the stationary pointer')
                centers = [offset for _, offset in motion]
                assert all(offset is not None and abs(offset) <= 17 for offset in centers), motion
                assert len(set(centers)) >= 3, motion
                selected = menu()['selection']
                command = menu()['entries'][1]['children'][selected]['label']
                assert (before, selected, command) == (4, 6, 'Command 04'), (before, selected, command)
                desk.send('click', 1)
                wait(lambda: not menu().get('opened') and title().startswith('GTK 4 command '),
                     'a click without moving activates a command')
                assert title() == 'GTK 4 ' + command.lower(), (before, selected, command, title())
                record('scrolling a long menu keeps the highlighted command under the pointer',
                       before=before, selected=selected, command=command)
                open_commands()
                bounds(height)
                if desk.remote:
                    desk.send('mousemove', x, y)
                    wait(lambda: menu()['selection'] == 4, 'Command 02 is under the parked pointer')
                    def command_y():
                        return a11y.node('Command 02', 'menu item')['rect'][1]
                    origin = command_y()
                    offsets = []
                    for delta, expected, index in [(8, 8, 4), (16, 24, 5), (-16, 8, 4), (24, 32, 5)]:
                        desk.remote.scroll_pixels(delta)
                        time.sleep(.35)
                        offsets.append(origin - command_y())
                        assert abs(offsets[-1] - expected) <= 1, (offsets, menu()['selection'])
                        assert menu()['selection'] == index, (offsets, menu()['selection'])
                    # Reverse within a single gesture before the finger timeout.
                    for delta in [8] * 12 + [-8] * 4:
                        desk.remote.scroll_pixels(delta)
                        time.sleep(.016)
                    time.sleep(.35)
                    offsets.append(origin - command_y())
                    assert abs(offsets[-1] - 96) <= 1 and menu()['selection'] == 7, offsets
                    desk.send('click', 1)
                    wait(lambda: not menu().get('opened') and title() == 'GTK 4 command 05',
                         'the parked pointer activates Command 05 after reversing pixel scroll')
                    record('pixel scrolling moves the menu and reverses without losing the hover target',
                           offsets=offsets)
                    open_commands()
                    bounds(height)
            if height == 480:
                desk.send('mousemove', box['x'] + box['width']//2, box['y'] + 189)
                wait(lambda: menu()['selection'] == 4, 'the pointer highlights Command 02 before End')
            desk.send('key', 'End')
            rect = last_command()
            record('the long submenu fits above the Dock and End reveals the last enabled command',
                   output_height=height, rect=rect, opening=opening)
            if height == 300 and not desk.remote:
                image = desk.run/'compact-gtk4-commands.png'
                capture(desk.session['display'], desk.session['xauthority'], image, desk.session['host_window'])
                compact_result['compact_screenshot'] = str(image.relative_to(ROOT))
        desk.send('key', 'Return')
        wait(lambda: title() == 'GTK 4 command 16' and gtk_window()['id'] == window['id']
             and not menu().get('opened'), 'Enter dispatches the last action to the original GTK window')
        record('the focused command still executes after the submenu resizes')
        return
    if orca:
        checkpoint = orca.checkpoint()
        open_root(keyboard=True)
        root = orca.hear(checkpoint, 'Tools, submenu')
        child = speak_page('Right', 1, 'Tools', 'View, submenu')
        back = speak_page('Left', 0, '', 'Tools, submenu')
        record('Orca announces both same-length menu pages when entering and returning', speech=[root, child, back])
        turn_page('Right', 1, 'Tools')
        checkpoint = orca.checkpoint()
        grid = speak_page('Right', 2, 'View', 'Show grid check box not checked')
        shortcut = orca.hear(checkpoint, 'Shortcut: Shift+Ctrl+M')
        record('Orca reads the exported GTK shortcut after focusing its command', speech=shortcut)
        wide = speak_row('Down', 'Wide layout', 'selected radio button')
        compact = speak_row('Down', 'Compact layout', 'not selected radio button')
        record('Orca speaks the unchecked window action and both original radio states', speech=[grid, *wide, *compact])
    else:
        open_view()
    initial = {name: wait(lambda: checked(name, state), name+' reports its original AT-SPI check state')
               for name, state in (('Show grid', False), ('Wide layout', True), ('Compact layout', False))}
    record('GTK 4 window check and application radio rows expose their initial state', atspi=initial)
    description = initial['Show grid']['description']
    assert description == 'Shortcut: Shift+Ctrl+M', description
    assert not initial['Wide layout']['description']
    assert 'shortcut' not in menu()['entries'][1]['children'][0]
    record('the GTK accelerator is exposed as an accessible description and invalid metadata is ignored',
           description=description)

    if not orca:
        desk.send('key', 'Down', 'Down')
    wait(lambda: menu().get('selection') == 2, 'Compact layout is selected')
    env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=desk.session['dbus_address'],
               PYTHONPATH=str(COMPAT/'python3/dist-packages'),
               GI_TYPELIB_PATH=str(COMPAT/'x86_64-linux-gnu/girepository-1.0'),
               LD_LIBRARY_PATH=str(COMPAT/'x86_64-linux-gnu'))
    def fixture_call(method, parameters):
        subprocess.run(['/usr/bin/python3', '-c', """
import sys
from gi.repository import Gio, GLib
bus = Gio.bus_get_sync(Gio.BusType.SESSION)
bus.call_sync(sys.argv[1], sys.argv[2], 'org.gtk.Actions', sys.argv[3],
              GLib.Variant.parse(None, sys.argv[4], None, None),
              GLib.VariantType.new('()'), Gio.DBusCallFlags.NONE, 1000, None)
""", endpoint['bus'], endpoint['window_actions'], method, parameters], env=env, check=True, timeout=5)

    desk.send('keydown', 'Return')
    try:
        fixture_call('SetState', "('grid', <true>, @a{sv} {})")
        updated = wait(lambda: checked('Show grid', True), 'the open submenu exposes the external app state change')
    finally:
        desk.send('keyup', 'Return')
    wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0, 'held Enter has released')
    assert menu()['opened'] and menu()['depth'] == 2 and menu()['selection'] == 2
    assert title() == 'GTK 4 menu · grid on · wide'
    def radio_frame(checked_index):
        box = desk.control.request('metrics').get('shell_popup_geometry')
        if not box or box['height'] not in (108, 146):
            return None
        cascade = box['height'] == 108
        column = box['width']//2 if cascade else 0
        first = 22 if cascade else 58
        frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        scale = desk.state()['outputs'][0]['scale']
        def ink(y, selected=False, x=column + 20):
            x, y = box['x'] + x, box['y'] + y
            patch = frame.crop(tuple(round(v*scale) for v in (x-7, y-7, x+7, y+7))).convert('L')
            bins = patch.histogram()
            return sum(bins[180:] if selected else bins[:120]) / scale**2
        arrow = ink(22, True, column - 17) if cascade else ink(21)
        if arrow < 7 or ink(first, menu()['selection'] == 0) < 12:
            return None
        for index in (1, 2):
            count = ink(first + 32*index, menu()['selection'] == index)
            if not (22 <= count <= 48 if index == checked_index else count <= 2):
                return None
        return frame
    wait(lambda: radio_frame(1), 'only Wide layout has a dot').save(desk.run/'gtk4-menu.png')
    record('a live state update retains the selected row and cancels the held activation', atspi=updated)

    desk.send('key', 'Return')
    wait(lambda: not menu().get('opened') and title() == 'GTK 4 menu · grid on · compact',
         'the exact typed app action changes GTK 4 layout')
    open_view()
    compact = wait(lambda: checked('Compact layout', True), 'Compact layout is now checked')
    wide = wait(lambda: checked('Wide layout', False), 'Wide layout is now unchecked')
    wait(lambda: radio_frame(2), 'only Compact layout has a dot').save(desk.run/'gtk4-compact.png')
    record('Enter calls the typed radio action and the updated selection comes from GTK', atspi=[compact, wide])
    if orca:
        wide = speak_row('Down', 'Wide layout', 'not selected radio button')
        compact = speak_row('Down', 'Compact layout', 'selected radio button')
        record('Orca reads the two changed radio states after the application responds', speech=[*wide, *compact])

    grid = wait(lambda: checked('Show grid', True), 'the original window action is checked')
    x, y, width, height = grid['rect']
    scale = desk.state()['outputs'][0]['scale']
    desk.send('mousemove', round((x+width/2)*scale), round((y+height/2)*scale), 'click', 1)
    wait(lambda: not menu().get('opened') and title() == 'GTK 4 menu · grid off · compact',
         'click calls the real GTK 4 window toggle')
    open_view()
    grid = wait(lambda: checked('Show grid', False), 'Show grid returns unchecked after GTK toggles it')
    record('a pointer click toggles the original window action and reports the resulting unchecked state', atspi=grid)

    if not orca:
        box = desk.control.request('metrics')['shell_popup_geometry']
        if box['height'] == 108:
            desk.send('key', 'Left')
        else:
            desk.send('mousemove', round((box['x']+20)*scale), round((box['y']+21)*scale), 'click', 1)
        wait(lambda: menu()['depth'] == 1 and menu()['title'] == 'Tools' and menu()['selection'] == 0,
             'return to Tools with View selected')
        turn_page('Right', 2, 'View')
        record('returning restores the parent command and Right reopens its submenu')

    def view_rows():
        return menu()['entries'][0]['children'][0]['children']

    def set_visibility(visible):
        state = 'true' if visible else 'false'
        fixture_call('Activate', f"('visibility', [<{state}>], @a{{sv}} {{}})")

    assert len(view_rows()) == 3
    set_visibility(True)
    wait(lambda: not menu().get('opened') and len(view_rows()) == 5, 'adding visible rows retires the popup')
    assert [(row['label'], row['enabled']) for row in view_rows()[3:]] == [
        ('Enable-only action', True), ('Registered-only action', False),
    ]
    record('hidden-when distinguishes an unavailable action from a registered but disabled action')

    open_view()
    desk.send('key', 'Down', 'Down', 'Down')
    wait(lambda: menu().get('selection') == 3, 'the newly enabled action is selected')
    desk.send('keydown', 'Return')
    try:
        set_visibility(False)
        wait(lambda: not menu().get('opened') and len(view_rows()) == 3, 'hiding rows retires their activation')
    finally:
        desk.send('keyup', 'Return')
    assert title() == 'GTK 4 menu · grid off · compact'
    set_visibility(True)
    wait(lambda: len(view_rows()) == 5, 'the original optional actions return')
    open_view()
    desk.send('key', 'Down', 'Down', 'Down', 'Return')
    wait(lambda: title() == 'GTK 4 optional action · 1', 'only the fresh activation reaches the restored action')
    record('hiding the selected action cancels held Enter and showing it allows one fresh activation')

    commands = menu()['entries'][1]['children']
    assert commands[0]['enabled'] is False and commands[-1]['enabled'] is False
    assert any(row['kind'] == 'heading' for row in commands)
    rows = {row['label']: index for index, row in enumerate(commands)}
    if not orca:
        # Reproduce a real Dock activation's parked pointer even when GTK
        # mapped last and did not require an activation click at startup.
        dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
        controls = SESSION['read'](desk.run/'shell-state.json')['switcher_ui']['dock_buttons']
        button = next(b['geometry'] for b in controls if b['application'] == window['application'])
        parked = desk.hit_point(dock, button)
        desk.send('mousemove', *parked)
        wait(lambda: desk.state()['pointer_over_dock'], 'the pointer is parked over the Dock')
    open_root(keyboard=True)
    if not orca:
        for _ in range(2):
            turn_page('Right', 1, 'Tools')
            a11y.node('View, submenu', 'menu item', focused=True)
            turn_page('Left', 0, '')
            a11y.node('Tools, submenu', 'menu item', focused=True)
            assert menu()['selection'] == 0
        record('Left restores Tools and Right reopens it without moving the pointer off the Dock')
        x, y, width, height = a11y.node('Commands, submenu', 'menu item')['rect']
        desk.send('mousemove', round((x + width/2) * scale), round((y + height/2) * scale))
        wait(lambda: menu()['selection'] == 1, 'first real pointer motion takes over after Left')
        desk.send('click', 1)
        wait(lambda: menu()['depth'] == 1 and menu()['title'] == 'Commands',
             'click opens the highlighted Commands submenu after Left')
        desk.send('mousemove', *parked)
        wait(lambda: desk.state()['pointer_over_dock'], 'the pointer returns to the Dock')
        turn_page('Left', 0, '')
        a11y.node('Commands, submenu', 'menu item', focused=True)
        desk.send('key', 'Up')
        a11y.node('Tools, submenu', 'menu item', focused=True)
        record('fresh pointer motion and click take over from Left and preserve the second parent row')
    desk.send('key', 'Down')
    wait(lambda: menu().get('selection') == 1, 'the Commands submenu is focused')
    turn_page('Right', 1, 'Commands')

    def focused_command(name):
        def current():
            if menu().get('selection') == rows[name]:
                return a11y.find(name, 'menu item', focused=True)
        return wait(current, f'{name} has visible keyboard focus, last index {menu().get("selection")}', 5)

    def set_command_enabled(index, enabled):
        state = 'true' if enabled else 'false'
        fixture_call('Activate', f"('command-enabled', [<('{index}', {state})>], @a{{sv}} {{}})")

    first = focused_command('Command 01')
    application_root = '/org/a11y/atspi/accessible/root'

    def popup_ancestor(path):
        tree = {node['path']: node for node in a11y.snapshot() if not node.get('error')}
        seen = set()
        while path in tree and path not in seen:
            seen.add(path)
            parent = tree[path]['parent'][1]
            if parent not in tree or path not in {child for _, child in tree[parent]['children']}:
                return None
            if parent == application_root:
                return tree[path]
            path = parent
        return None

    popup_root = wait(lambda: popup_ancestor(first['path']),
                      'focused command is reachable from the AT-SPI application root', 5)
    assert popup_root['role'] in ('frame', 'window'), popup_root
    record('the separate popup is a reachable window ancestor of the focused command',
           role=popup_root['role'])
    desk.send('key', 'c', 'c')
    focused_command('Command 03')
    desk.send('key', 'Home', 'u', 'n')
    focused_command('Command 01')
    original_title = title()
    desk.send('keydown', 'Return')
    try:
        wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 1,
             'Return is held before searching the menu')
        desk.send('key', 'Shift_L+c', 'o', 'm', 'm', 'a', 'n', 'd', 'space', '1', '6')
        found = focused_command('Command 16')
    finally:
        desk.send('keyup', 'Return')
    wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0,
         'Return releases after searching the menu')
    assert title() == original_title and menu()['opened']
    area = a11y.node('Commands', 'list')['rect']
    assert area[1] <= found['rect'][1] and found['rect'][1] + found['rect'][3] <= area[1] + area[3], (found, area)
    record('typing menu labels cycles enabled commands and selects a full name without submitting',
           matched='Command 16', bounds=found['rect'])

    desk.send('key', 'Home')
    first = focused_command('Command 01')

    viewport = a11y.node('Commands', 'list')['rect']
    page_rows = viewport[3] // first['rect'][3]
    page_target = rows['Command 01'] + page_rows
    blocked = commands[page_target]['label']
    next_command = commands[page_target + 1]['label']
    assert page_rows > 1 and blocked.startswith('Command ') and commands[page_target + 1]['enabled']
    blocked_argument = blocked.split()[-1]
    set_command_enabled(blocked_argument, False)
    wait(lambda: not menu()['entries'][1]['children'][page_target]['enabled'],
         'GTK publishes an unavailable action at the Page Down destination')
    desk.send('key', 'Page_Down')
    paged = focused_command(next_command)
    x, y, width, height = paged['rect']
    assert viewport[0] <= x and viewport[1] <= y
    assert x+width <= viewport[0]+viewport[2] and y+height <= viewport[1]+viewport[3], (paged, viewport)
    desk.send('key', 'Page_Up')
    focused_command('Command 01')
    record('paging advances one viewport and skips unavailable destinations in both directions',
           rows_per_page=page_rows, unavailable=blocked, focused=next_command, bounds=paged['rect'])

    original_title = title()
    desk.send('keydown', 'Return')
    try:
        wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 1,
             'Return is held before paging')
        desk.send('key', 'Page_Down')
        focused_command(next_command)
    finally:
        desk.send('keyup', 'Return')
    wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0,
         'Return releases after paging')
    assert title() == original_title and menu()['opened']
    record('paging with held Return leaves the original application and popup intact')
    set_command_enabled(blocked_argument, True)
    wait(lambda: menu()['entries'][1]['children'][page_target]['enabled'],
         'the paging fixture restores the original action state')

    desk.send('key', 'End')
    last = focused_command('Command 16')
    x, y, width, height = last['rect']
    area = a11y.node('Commands', 'list')['rect']
    assert area[0] <= x and area[1] <= y
    assert x+width <= area[0]+area[2] and y+height <= area[1]+area[3], (last, area)
    desk.send('key', 'Down')
    focused_command('Command 16')
    record('End scrolls to the last enabled command and Down stops before the unavailable tail', bounds=last['rect'])

    original = menu()
    original_title = title()
    for edge, boundary, keys, step, neighbor in (
            ('End', 'Command 16', ('Page_Down', 'End', 'Down'), 'Up', 'Command 15'),
            ('Home', 'Command 01', ('Page_Up', 'Home', 'Up'), 'Down', 'Command 02')):
        for key in keys:
            desk.send('key', edge)
            focused_command(boundary)
            desk.send('keydown', 'Return')
            try:
                wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 1,
                     f'Return is held before {key} at the menu boundary')
                desk.send('key', key)
                focused_command(boundary)
            finally:
                desk.send('keyup', 'Return')
            desk.send('key', step)
            focused_command(neighbor)
            view = menu()
            assert view['opening'] == original['opening'] and view['window'] == original['window']
            assert title() == original_title
    record('paging, endpoints and arrows revoke held Return even when the boundary selection stays put')

    desk.send('key', 'Home')
    focused_command('Command 01')
    desk.send('key', 'Down')
    focused_command('Command 02')
    desk.send('key', 'Up')
    focused_command('Command 01')
    record('Home, Down, and Up skip headings and disabled commands')

    desk.send('key', 'End')
    focused_command('Command 16')
    original_title = title()

    desk.send('keydown', 'Return')
    try:
        wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 1,
             'the real Return key is held on Command 16')
        set_command_enabled('16', False)
        wait(lambda: not menu()['entries'][1]['children'][rows['Command 16']]['enabled'],
             'GTK publishes the change without removing Command 16')
        focused_command('Command 15')
    finally:
        desk.send('keyup', 'Return')
    wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0,
         'Return releases while the original submenu stays open')
    assert title() == original_title and menu()['opened'] and menu()['depth'] == 1
    record('disabling the focused last command moves focus back without dispatching held Return')

    desk.send('key', 'Home')
    focused_command('Command 01')
    set_command_enabled('01', False)
    focused_command('Command 02')
    record('disabling the focused first command advances to the next enabled command')

    set_command_enabled('all', False)
    wait(lambda: menu().get('opened') and menu().get('selection') == -1,
         'an all-disabled page remains open without a selected command')
    set_command_enabled('16', True)
    focused_command('Command 16')
    record('a command becoming available regains focus in the same open menu')

    desk.send('key', 'Return')
    wait(lambda: title() == 'GTK 4 command 16' and not menu().get('opened'),
         'Enter dispatches precisely the focused command to the original GTK window')
    def popup_removed():
        root = next(node for node in a11y.snapshot() if node['path'] == application_root)
        return popup_root['path'] not in {path for _, path in root['children']}
    wait(popup_removed, 'closing the menu removes its popup from the application tree')
    record('Enter invokes the last enabled command in the original GTK application')

    def shared_rows():
        return {row['label']: row for row in menu()['entries']
                if row['label'] in ('Application tools', 'Window tools', 'Restricted tools')}

    def open_shared(label, command):
        open_root()
        desk.send('key', label[0].lower())
        turn_page('Right', 1, label)
        return a11y.node(command, 'menu item', focused=True)

    set_visibility(False)
    wait(lambda: set(shared_rows()) == {'Application tools', 'Restricted tools'},
         'an unavailable action-disabled submenu is hidden')
    locked = shared_rows()['Restricted tools']
    assert locked['enabled'] is False and locked['children'][0]['enabled'] is False, locked
    open_root()
    desk.send('key', 'End', 'r')
    wait(lambda: a11y.find('Application tools, submenu', 'menu item', focused=True),
         'keyboard navigation skips the disabled submenu')
    unavailable = a11y.node('Restricted tools, submenu', 'menu item')
    assert 'sensitive' not in unavailable['states'], unavailable
    desk.send('key', 'Escape')
    wait(lambda: not menu().get('opened'), 'close the root before restoring access')
    record('GTK hides action-disabled submenus and exposes registered action-missing submenus as unavailable',
           atspi=unavailable)

    set_visibility(True)
    wait(lambda: len(shared_rows()) == 3 and shared_rows()['Restricted tools']['enabled'],
         'the three aliases are available again')
    aliases = shared_rows()
    assert all(len(row['children']) == 1 and row['children'][0]['enabled'] for row in aliases.values()), aliases
    assert aliases['Application tools']['children'][0]['action'] != aliases['Window tools']['children'][0]['action'], aliases
    for scope in ('Application', 'Window'):
        open_shared(scope+' tools', 'Original shared command')
        desk.send('key', 'Return')
        wait(lambda: title() == f'GTK 4 {scope.lower()} shared' and not menu().get('opened'),
             'the shared model invokes the action in the selected namespace')
    record('both aliases of the same menu model invoke their respective action namespaces', aliases=aliases)

    open_shared('Window tools', 'Original shared command')
    desk.send('keydown', 'Return')
    try:
        set_visibility(False)
        wait(lambda: 'Window tools' not in shared_rows() and not menu().get('opened'),
             'hiding a parent retires its open submenu')
    finally:
        desk.send('keyup', 'Return')
    assert title() == 'GTK 4 window shared'
    set_visibility(True)
    wait(lambda: len(shared_rows()) == 3, 'both conditional links return when access is enabled')
    record('hiding an open GTK submenu cancels the pending activation of its child')

    open_shared('Application tools', 'Original shared command')
    desk.send('keydown', 'Return')
    try:
        fixture_call('Activate', "('replace-shared-menu', @av [], @a{sv} {})")

        def replaced():
            aliases = shared_rows()
            return len(aliases) == 3 and all([child['label'] for child in row['children']] == ['New shared command']
                                             for row in aliases.values())

        wait(lambda: not menu().get('opened') and replaced(), 'changing the shared model refreshes both links')
    finally:
        desk.send('keyup', 'Return')
    assert title() == 'GTK 4 window shared'
    for scope in ('Window', 'Application'):
        open_shared(scope+' tools', 'New shared command')
        desk.send('key', 'Return')
        wait(lambda: title() == f'GTK 4 {scope.lower()} shared-replacement',
             'both aliases dispatch the replacement command only after a fresh confirmation')
    record('editing a shared model refreshes both links and retires the original held command')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--xwayland', action='store_true')
    parser.add_argument('--orca-runtime', type=Path)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--compact-commands', action='store_true',
                       help='check a scrolling GTK submenu above the Dock on a short virtual primary')
    modes.add_argument('--live-resize', action='store_true', help='keep the original GTK submenu open during resize')
    modes.add_argument('--root-pointer', action='store_true',
                       help='check direct pointer takeover on the first keyboard-opened GTK root menu')
    modes.add_argument('--typeahead-confirmation', action='store_true',
                       help='check that typing labels cancels held confirmation without changing selection')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if (args.compact_commands or args.live_resize or args.typeahead_confirmation or args.root_pointer) and args.orca_runtime:
        parser.error('focused modes check AT-SPI without the Orca speech suite')
    base = Path(tempfile.mkdtemp(prefix='gtk4-application-menu-', dir=ROOT/'.local/verification'))
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in references]
    sources = ('scripts/verify-gtk4-application-menu.py', 'scripts/gtk_menu_worker.py', 'scripts/run-session.py',
               'scripts/verify-shell-accessibility.py', 'scripts/validation_orca.py',
               'tests/clients/atspi_probe.py', 'tests/clients/gtk4_menu_probe.py',
               'shell/gtk_menu.py', 'shell/TopPanel.qml', 'shell/GtkApplicationMenu.qml', 'shell/PanelSymbol.qml', 'shell/popup_authority.py',
               'ui/tokens.json', 'scripts/capture.py',
               'dependencies/compat-packages.txt', 'dependencies/compat-packages.sha256',
               'crates/luma-compositor/src/control.rs', 'crates/luma-compositor/src/gtk_shell.rs',
               'dependencies/smithay/0024-x11-gtk-menu-properties.patch', 'scripts/x11_client_identity.py')
    result = dict(passed=False, remote=args.remote_input, orca=bool(args.orca_runtime), xwayland=args.xwayland,
                  compact_commands=args.compact_commands, live_resize=args.live_resize,
                  typeahead_confirmation=args.typeahead_confirmation, root_pointer=args.root_pointer,
                  checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        environment = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1', 'GSETTINGS_BACKEND': 'memory'}
        backend = '--with-gtk4-x11' if args.xwayland else '--with-gtk4'
        product, bundle, launch = ROOT, None, SESSION['launch']
        if args.installed_bundle:
            product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
            result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
            result['installed_sources'] = {
                path: hashlib.sha256((product/path).read_bytes()).hexdigest()
                for path in ('shell/TopPanel.qml', 'shell/GtkApplicationMenu.qml', 'shell/popup_authority.py')
            }
        flags = (backend, '--profile', bundle['profile'] if bundle else args.profile)
        if args.compact_commands:
            flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
        with launch(run, home, None, remote=args.remote_input, extra_args=flags,
                    extra_env=environment) as (proc, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            if bundle:
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve() == (
                    product/'target'/bundle['profile']/'luma-compositor')
                assert Path('/proc', str(session['shell_pid']), 'cwd').resolve() == product
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                a11y = Accessibility(session, run)
                orca = OrcaSpeech(args.orca_runtime, session, run) if args.orca_runtime else None
                try:
                    wait(lambda: a11y.request('locate'), 'real AT-SPI server')
                    if orca:
                        record('the private Orca and eSpeak NG runtime synthesize audio', speech=orca.start())
                    exercise(SESSION['Desktop'](run, session, control, remote), a11y, orca, record, args.xwayland,
                             compact_result=result if args.compact_commands else None,
                             live_result=result if args.live_resize else None, typeahead=args.typeahead_confirmation,
                             installed=bool(bundle), root_pointer=args.root_pointer)
                finally:
                    try:
                        a11y.close()
                    finally:
                        try:
                            if orca:
                                result['orca_cleaned'] = orca.close()
                        finally:
                            if remote:
                                remote.close(control)
        assert a11y.process.returncode == 0 and result.get('orca_cleaned', True)
        assert proc.returncode == 0 and [path_identity(path) for path in references] == original
        record('the private session shuts down with the reference display untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
