#!/usr/bin/env python3
"""Exercise Dock size or position through Settings and check live geometry and pointer input."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

from capture import capture
from control_client import ControlClient
from profile_record import read_private_json, write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import wait
from validation_dock import bottom_dock_width, side_dock_height, activate_window_menu, open_dock_options
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
SIZES = {'small': (448, 76), 'medium': (520, 88), 'large': (616, 104)}
POSITIONS = ('left', 'bottom', 'right')
NOTES = 'org.luma.Probe'
SETTINGS = 'org.luma.Settings'
RECT = ('x', 'y', 'width', 'height')
PINS = [entry+'.desktop' for entry in ('org.luma.Notes', SETTINGS, 'org.luma.Files', 'org.luma.Terminal')]


def exercise(desk, profile, phase, record, result, *, position=False):
    def output():
        return desk.state()['outputs'][0]

    def dock():
        return next((w for w in desk.state()['windows'] if w['shell_panel'] == 'dock' and w['buffer']), {})

    def settings():
        return SESSION['read'](desk.run/'display-settings.json').get('ui', {})

    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def move(x, y):
        scale = output()['scale']
        desk.send('mousemove', round(x * scale), round(y * scale))

    def edge(side='bottom'):
        out = output()
        if side == 'bottom':
            move(out['width']/2, out['height']-2)
        else:
            move(2 if side == 'left' else out['width']-2, (out['height']+28)/2)

    def hidden():
        return wait(lambda: d if (d := dock()).get('visible') is False else None, 'the Dock is hidden')

    def layout(size, *, side='bottom', auto_hide=False, shown=True, note=None):
        def check():
            state = desk.state()
            out = state['outputs'][0]
            panel = dock()
            out_width, out_height = out['width'], out['height']
            length, thickness = SIZES[size]
            if side == 'bottom' and 'dock_bottom_thickness' in state:
                thickness = {'small': 66, 'medium': 76, 'large': 90}[size]
            inset = state.get('dock_bottom_edge_inset', 16) if side == 'bottom' else 16
            reserved = 0 if auto_hide else thickness+16+inset
            if side == 'bottom':
                length = bottom_dock_width(state, out_width, size)
                dock_rect = ((out_width-length)//2, out_height-thickness-inset, length, thickness)
                work = dict(x=0, y=28, width=out_width, height=out_height-28-reserved)
            else:
                length = side_dock_height(state, out_height, size)
                x = 16 if side == 'left' else out_width-thickness-16
                dock_rect = (x, 28+(out_height-28-length)//2, thickness, length)
                work = dict(x=reserved if side == 'left' else 0, y=28,
                            width=out_width-reserved, height=out_height-28)
            if not panel or panel['visible'] is not shown:
                return None
            if (state['dock_size'] != size or state['dock_auto_hide'] is not auto_hide
                    or tuple(panel[key] for key in RECT) != dock_rect
                    or state['dock_position'] != side or out['work_area'] != work):
                return None
            if shown:
                buffer = panel['buffer']
                if (buffer['width'], buffer['height']) != tuple(round(d*out['scale']) for d in dock_rect[2:]):
                    return None
                if panel['id'] not in desk.control.request('metrics')['presented_windows']:
                    return None
            if note:
                client = desk.window(NOTES) or {}
                if (client.get('id') != note or client['layout_pending'] or not client['maximized']
                        or {key: client[key] for key in RECT} != out['work_area']):
                    return None
            return panel
        return wait(check, f'{size} {side} Dock and its actual work area settle')

    def native_popup(panel, side):
        def committed():
            frame = desk.control.request('metrics')['shell_popup_geometry']
            return frame if frame and frame['width'] > 0 and frame['height'] > 0 else None

        frame = wait(committed, 'the actual focused popup has presented geometry')
        out = output()
        assert frame['x'] >= 0 and frame['x']+frame['width'] <= out['width'], frame
        assert frame['y'] >= 0 and frame['y']+frame['height'] <= out['height'], frame
        if side == 'left':
            assert frame['x'] >= panel['x']+panel['width'], frame
        if side == 'right':
            assert frame['x']+frame['width'] <= panel['x'], frame

    def real_launcher(panel, size, side='bottom'):
        expected = round(54*SIZES[size][1]/88)
        height = 38 if side != 'bottom' and panel['height'] < 280 else expected
        def ready():
            snapshot = shell()
            state = snapshot.get('state', {})
            ui = snapshot.get('switcher_ui', {})
            button = ui.get('buttons', {}).get('launcher', {})
            # The same square button can be reported at its old position for
            # a frame while the Dock moves between horizontal and vertical.
            current = next((w for w in state.get('windows', []) if w['id'] == panel['id']), {})
            if (state.get('dock_position') != side
                    or ui.get('dock_scroll', {}).get('vertical') != (side != 'bottom')
                    or any(current.get(key) != panel[key] for key in RECT)):
                result['waiting_for_dock_layout'] = dict(side=side, previous=state.get('dock_position'),
                                                         vertical=ui.get('dock_scroll', {}).get('vertical'),
                                                         button=button)
                return None
            width = expected
            if side == 'bottom' and panel['width'] >= round(400*SIZES[size][1]/88) and not result.get('bundle') and not result['contrast']:
                # Full-width bottom tools share a cell size, independently of button height.
                tools = [row['geometry'] for row in ui.get('dock_controls', []) if row['key'] in ('apps', 'windows')]
                if len(tools) != 2 or tools[0]['x'] + tools[0]['width'] > tools[1]['x']:
                    return None
                width = tools[0]['width']
                minimum = 48 if panel["width"] >= round(496*SIZES[size][1]/88) else 35
                if width < round(minimum*SIZES[size][1]/88) or abs(width-tools[1]['width']) > 1:
                    return None
            if button.get('visible') and abs(button['width']-width) <= 1 and button['height'] == height:
                return button
        box = wait(ready, 'Launcher button size follows the new committed Dock height')
        if side != 'bottom' and panel['height'] == 220:
            def whole_row():
                ui = shell()['switcher_ui']
                if ui['dock_height'] != panel['height']:
                    return None
                controls = {row['key']: row for row in ui['dock_controls']}
                for item in ui['dock_buttons']:
                    key = item['key']
                    pair = [controls.get(k) for k in (key, key.replace('application:', 'chooser:'))]
                    if all(row and row['in_view'] and row['geometry']['visible'] for row in pair):
                        return item['pin_id']
            visible_pin = wait(whole_row, 'a whole application and its chooser fit after shrinking the sidebar')
            area = shell()['switcher_ui']['dock_area']
            assert area['height'] == 54, area
            record('short sidebar shows both controls of '+visible_pin)
            capture(desk.session['display'], desk.session['xauthority'], desk.run/f'{side}-paired.png',
                    desk.session['host_window'])
            offset = panel['geometry_offset']
            move(panel['x']-offset['x']+area['x']+area['width']/2,
                 panel['y']-offset['y']+area['y']+area['height']/2)
            pins = [item['pin_id'] for item in shell()['switcher_ui']['dock_buttons']]
            index = pins.index(visible_pin)
            direction = -1 if index else 1
            desk.send('click', 4 if direction < 0 else 5)
            wait(lambda: whole_row() == pins[index+direction], 'one wheel notch reveals the adjacent complete row')
            desk.send('click', 5 if direction < 0 else 4)
            wait(lambda: whole_row() == visible_pin, 'reverse wheel notch restores the same complete row')
            record('one wheel notch switches the short sidebar by one application')
        if result['contrast']:
            windows = 'Win.' if side != 'bottom' and panel['height'] < 376 else 'Windows'
            captions = ('应用', '窗口', '桌面1', '菜单') if result['chinese'] else ('Apps', windows, 'D1', 'Menus')
            def captions_fit():
                controls = {row['key']: row for row in shell()['switcher_ui']['dock_controls']}
                return all(controls[key].get('caption') == text and controls[key]['caption_fits']
                           for key, text in zip(('apps', 'windows', 'desktops', 'top-menus'), captions))
            wait(captions_fit, 'all four contrast captions fit on '+side)
            if side == 'bottom':
                capture(desk.session['display'], desk.session['xauthority'], desk.run/'bottom-captions.png',
                        desk.session['host_window'])
        if not result.get('bundle') and (side != 'bottom' and panel['height'] >= 376 or size == 'small') and phase == 'create':
            if side != 'bottom':
                state = desk.state()
                rows = min(3, state['dock_items']) if state.get('dock_fits_side_items') else 3
                spacious = panel['height'] >= (342, 396, 458, 518)[rows]
                def tools_ready():
                    ui = shell()['switcher_ui']
                    controls = {row['key']: row['geometry'] for row in ui['dock_controls']}
                    tools = [controls[k] for k in ('apps', 'windows', 'desktops', 'top-menus')]
                    stack = [ui['dock_area'], box, *tools, controls['trash']]
                    row_height = 25 if result['contrast'] else 44 if spacious else 30
                    return ((row_height != 44 or ui['dock_scroll']['viewport_height'] >= rows*54 + max(0, rows-1)*8)
                            and all(t['height'] == row_height for t in tools)
                            and all(a['y'] + a['height'] <= b['y'] for a, b in zip(stack, stack[1:])))
                wait(tools_ready, 'side applications precede Launcher, tools and Trash without overlap')
                if not result['contrast']:
                    apps = next(row['geometry'] for row in shell()['switcher_ui']['dock_controls']
                                if row['key'] == 'apps')
                    cy = apps['y'] + apps['height']/2
                    move(panel['x'] + apps['x'] + apps['width']/2, panel['y'] + cy)
                    def apps_hint():
                        hint = shell()['switcher_ui'].get('dock_name_hint', {})
                        return (hint.get('text') == 'Switch applications'
                                and abs(hint['y'] + hint['height']/2 - cy) <= 2
                                and (hint['x'] >= panel['width'] if side == 'left'
                                     else hint['x'] + hint['width'] <= 0))
                    wait(apps_hint, 'switcher hint faces the desktop on '+side)
            move(panel['x'] + box['x'] + box['width']/2, panel['y'] + box['y'] + box['height']/2)
            def positioned_hint():
                hint = shell()['switcher_ui'].get('dock_name_hint', {})
                if hint.get('text') != 'Applications':
                    return None
                if side != 'bottom':
                    if abs(hint['y'] + hint['height']/2 - box['y'] - box['height']/2) > 2:
                        return None
                return hint
            if not result['contrast']:
                wait(positioned_hint, 'Applications hint follows the launcher on '+side)
            suffix = '-compact' if side != 'bottom' and not spacious else ''
            frame = capture(desk.session['display'], desk.session['xauthority'], desk.run/f'{side}-{size}{suffix}.png',
                    desk.session['host_window'])
            if side != 'bottom' and not suffix and not result['contrast']:
                ui = shell()['switcher_ui']
                trash = next(row['geometry'] for row in ui['dock_controls'] if row['key'] == 'trash')
                cx = round(panel['x'] + panel['width']/2)
                for item in (box, trash):
                    # A horizontal separator crosses the six-pixel gap, clear of both hit targets.
                    y = round(panel['y'] + item['y'])
                    levels = [sum(sum(frame.getpixel((x, j))[:3]) for x in range(cx-18, cx+18))/108
                              for j in range(y-6, y)]
                    assert max(levels)-min(levels) > 18, (side, item, levels)
                record(side + ' Dock separates applications, tools and Trash')
        desk.click(panel, box)
        wait(lambda: shell().get('switcher_ui', {}).get('catalog_popup_native_focused'),
             'the actual new Launcher hitbox opens a focused popup')
        if side != 'bottom':
            native_popup(panel, side)
        desk.send('key', 'Escape')
        wait(lambda: not shell().get('catalog_popup_visible'), 'the new Launcher closes normally')

    def keyboard_panel(expanded, sidebar):
        def positioned():
            state = desk.state()
            model, out = state['screen_keyboard'], state['outputs'][0]
            panel = next((w for w in state['windows'] if w['shell_panel'] == 'screen_keyboard'
                          and w['visible'] and w['buffer']), None)
            if sidebar and panel and not expanded:
                if (not model['expanded'] and panel['width'] == panel['height'] == 40
                        and panel['x'] == sidebar['x'] + (sidebar['width'] - 40)//2
                        and panel['y'] == out['height'] - 56
                        and panel['y'] >= sidebar['y'] + sidebar['height'] + 16):
                    return panel, model
                return None
            clearance = 0 if sidebar else state.get('dock_bottom_thickness', 104) + 16 + state.get('dock_bottom_edge_inset', 16)
            if (panel and model['expanded'] is expanded and [panel['width'],panel['height']] == model['size']
                    and panel['y']+panel['height'] == out['height']-clearance):
                return panel, model
        return wait(positioned, 'screen keyboard fits the current Dock layout')

    def keyboard_roundtrip(sidebar=None):
        pill, _ = keyboard_panel(False, sidebar)
        desk.click(pill, dict(x=0, y=0, width=pill['width'], height=pill['height']))
        keyboard, model = keyboard_panel(True, sidebar)
        hide = next(key for key in model['keys'] if key['label'] == 'Hide')
        cell = dict(x=hide['x']*keyboard['width']/model['columns'],
                    y=hide['row']*keyboard['height']/model['rows'],
                    width=hide['span']*keyboard['width']/model['columns'],
                    height=keyboard['height']/model['rows'])
        desk.click(keyboard, cell)
        keyboard_panel(False, sidebar)

    def settings_hit(name):
        for _ in range(18):
            wait(lambda: not settings()['scrolling'], 'Settings scrolling settles before hit testing')
            view = settings()
            box, viewport = view[name], view['viewport']
            window = desk.window(SETTINGS)
            # Remote sessions can place the floating keyboard over the last visible row.
            offset = window['geometry_offset']
            bottom = view['window_height']
            for panel in desk.state()['windows']:
                if panel['shell_panel'] == 'screen_keyboard' and panel['visible'] and panel['buffer']:
                    if window['x'] - offset['x'] + box['x'] + box['width'] / 2 > panel['x']:
                        bottom = min(bottom, panel['y'] - window['y'] + offset['y'])
            if box['y'] >= viewport['y'] and box['y']+box['height'] <= bottom:
                desk.click(window, box)
                return
            move(window['x']-offset['x']+viewport['x']+viewport['width']/2,
                 window['y']-offset['y']+viewport['y']+viewport['height']/2)
            previous = view['content_y']
            desk.send('click', 5 if box['y']+box['height'] > bottom else 4)
            wait(lambda: settings()['content_y'] != previous, 'scroll to the actual Settings control')
        raise AssertionError(f'Settings control is outside the viewport: {name}')

    def choose(preference, values, value):
        # The QML close signal precedes retirement of the compositor's popup grab.
        wait(lambda: not desk.control.request('metrics')['shell_popup_geometry'],
             'the previous Shell popup has left the scene before the Settings click')
        settings_hit(preference+'_control')
        wait(lambda: (view := settings())[preference+'_popup'] and view[preference+'_highlighted'] >= 0,
             f'the real {preference} list opens with an initial selection')
        target = values.index(value)
        for _ in values:
            highlighted = settings()[preference+'_highlighted']
            if highlighted == target:
                break
            desk.send('key', 'Down' if highlighted < target else 'Up')
            wait(lambda: settings()[preference+'_highlighted'] != highlighted,
                 f'the {preference} list highlights the next option')
        assert settings()[preference+'_highlighted'] == target
        desk.send('key', 'Return')
        wait(lambda: settings()[preference] == value, f'Settings saves {value}')

    def ui():
        return shell()['switcher_ui']

    def focus(target):
        def ready():
            view = ui()
            return view['dock_focus'] == target and any(
                row['key'] == target and row['focused'] and row['in_view'] for row in view['dock_controls'])
        wait(ready, f'{target} has actual focus and is visible')

    def step(key, target):
        desk.send('key', key)
        focus(target)
        assert not any(menu['visible'] for menu in ui()['window_menus'])

    def pin_keys():
        keys = {item['pin_id']: item['key'] for item in ui()['dock_buttons']}
        return [keys[pin] for pin in PINS]

    def saved_pins(expected, description):
        wait(lambda: [item['pin_id'] for item in shell()['dock_applications'] if item['pinned']] == expected,
             description)
        assert read_private_json(profile/'config/luma/dock-pins.json', 4096) == dict(version=1, entries=expected)

    def dock_boundaries(side):
        desk.send('key', 'Super_L+F6')
        focus('launcher')
        last = pin_keys()[-1]
        step('End', last)
        if side != 'bottom':
            step('Down', 'launcher')
            step('Up', last)
        step('Home', 'launcher')
        assert ui()['dock_scroll']['position'] == 0
        desk.send('key', 'space')
        wait(lambda: ui()['catalog_popup_native_focused'], 'Space opens the Launcher reached with Home')
        desk.send('key', 'Escape')
        focus('launcher')
        desk.send('key', 'Escape')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'leave the real Dock navigation')
        record(f'{side} Dock Home jumps to Launcher, End to the last app and Space opens Launcher')

    def side_navigation(panel, note):
        desk.send('key', 'Super_L+F6')
        focus('launcher')
        first, second, third, last = pin_keys()
        assert ui()['dock_scroll']['position'] == 0
        assert not next(row['in_view'] for row in ui()['dock_controls'] if row['key'] == last)
        step('End', last)
        assert ui()['dock_scroll']['position'] > 0
        step('Home', 'launcher')
        assert ui()['dock_scroll']['position'] == 0
        record('compact sidebar Home and End reveal the first and last rows without opening a menu')
        rows = ('apps', 'windows', 'desktops', 'top-menus', 'trash', first)
        for target in rows:
            step('Down', target)
        step('Up', 'trash')
        step('Down', first)
        step('Tab', first.replace('application:', 'chooser:'))
        step('Down', second)
        step('Down', third)
        step('Down', last)
        assert ui()['dock_scroll']['position'] > 0
        for target in (third, second, first):
            step('Up', target)
        assert ui()['dock_scroll']['position'] == 0
        record('vertical arrows visit clipped rows while Tab can enter the inline chooser')

        def active_menu():
            return next((menu for menu in ui()['window_menus'] if menu['visible'] and menu['native_focused']
                         and any(item['window'] == str(note) for item in menu['items'])), None)

        before = desk.control.request('metrics')['shell_input']['popup_authority']['accepted']
        for key in ('F10', 'ctrl+shift+F10'):
            desk.send('key', key)
        step('Down', second)
        step('Up', first)
        assert desk.control.request('metrics')['shell_input']['popup_authority']['accepted'] == before
        openings = []
        for key in ('shift+F10', 'Menu'):
            desk.send('key', key)
            menu = wait(active_menu, f'{key} opens a native menu for the original window')
            assert menu['opening'] and menu['opening'] not in openings
            openings.append(menu['opening'])
            native_popup(panel, 'right')
            desk.send('key', 'Escape')
            focus(first)
            assert not any(menu['visible'] for menu in ui()['window_menus'])
        record('only the menu shortcuts open native window menus and Escape returns to the selected row')

        def move_pin(action, label, key, expected):
            def focus_flags(menu):
                footer = ['desktop_action_toggle', 'pin_action', 'pin_move_left', 'pin_move_right']
                return tuple(row['focused'] for row in menu['items'] + menu['state_controls'] +
                             [menu[control] for control in footer])

            desk.send('key', 'shift+F10')
            # The native focus signal can precede sizing the thumbnail and
            # the final footer row. Observe the painted menu at rest before
            # sending the first navigation key, including on compact outputs.
            previous = None
            def ready():
                nonlocal previous
                menu = active_menu()
                if not menu or 'options_action' not in menu:
                    return menu
                box = menu['options_action']['popup_geometry']
                frame = desk.control.request('metrics')['shell_popup_geometry']
                if not frame or not box['visible'] or box['y'] + box['height'] > frame['height']:
                    previous = None
                    return None
                sample = menu['opening'], box, frame
                stable, previous = previous == sample, sample
                return menu if stable and any(item['focused'] for item in menu['items']) else None
            menu = wait(ready, f'the same sidebar row opens {label} with a stable focused window')
            menu = open_dock_options(desk, active_menu, menu)
            assert menu[action]['visible'] and menu[action]['name'] == label
            original = menu['opening']
            for _ in range(len(focus_flags(menu))):
                if menu[action]['focused']:
                    break
                before = focus_flags(menu)
                desk.send('key', 'Tab')
                menu = wait(lambda: current if (current := active_menu()) and focus_flags(current) != before else None,
                            f'Tab progresses toward {label}')
            assert menu[action]['focused'] and menu[action]['in_view'] and menu['opening'] == original
            desk.send('key', key)
            saved_pins(expected, f'{label} saves the expected order')
            focus(first)
            assert not any(menu['visible'] for menu in ui()['window_menus'])

        move_pin('pin_move_right', '下移' if result['chinese'] else 'Move Down', 'space', [PINS[1], PINS[0], *PINS[2:]])
        move_pin('pin_move_left', '上移' if result['chinese'] else 'Move Up', 'KP_Enter', PINS)
        desk.send('key', 'space')
        wait(lambda: (window := desk.window(NOTES)) and window['id'] == note and window['active'],
             'the same Notes window is activated from the moved pin')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'activation leaves Dock navigation')
        record('Space and keypad Enter reorder the compact sidebar and the original Notes remains activatable')
        settings_window = desk.window(SETTINGS)
        activate_window_menu(desk.control, desk.run, settings_window['id'], desk.send)
        wait(lambda: desk.window(SETTINGS)['active'], 'the original Settings window regains focus for later checks')

    def vertical_reorder(panel):
        def ui():
            return shell()['switcher_ui']

        def pointer(x, y):
            offset = panel['geometry_offset']
            move(panel['x']-offset['x']+x, panel['y']-offset['y']+y)

        view = ui()
        area, scroll = view['dock_area'], view['dock_scroll']
        assert scroll['vertical'] and scroll['content_height'] > scroll['viewport_height'], scroll
        x = area['x']+area['width']/2
        pointer(x, area['y']+area['height']/2)
        desk.send('click', 5)
        wait(lambda: ui()['dock_scroll']['position'] > 0, 'the wheel scrolls vertically')
        desk.send('click', 4)
        wait(lambda: ui()['dock_scroll']['position'] == 0, 'the wheel returns to the first pin')
        record('the actual wheel scrolls the clipped sidebar on its vertical axis')

        grip = next(item['pin_grip'] for item in ui()['dock_buttons'] if item['pin_id'] == PINS[0])
        assert grip['visible'] and area['y'] <= grip['y'] < area['y']+area['height'], grip
        pointer(grip['x']+grip['width']/2, grip['y']+grip['height']/2)
        desk.send('mousedown', 1)
        try:
            pointer(x, area['y']+area['height']-8)
            wait(lambda: (drag := ui()['dock_pin_drag'])['active'] and drag['source'] == PINS[0]
                 and drag['anchor'] == PINS[-1] and drag['after'], 'dragging down scrolls to the last insertion point')
            assert ui()['dock_scroll']['position'] > 0
        finally:
            desk.send('mouseup', 1)
        expected = PINS[1:]+PINS[:1]
        saved_pins(expected, 'the actual drag moves the first pin to the end')
        record('dragging to the bottom of the sidebar auto-scrolls and saves the new pin order')

    if phase == 'reopen':
        size, side = ('medium', 'right') if position else ('large', 'bottom')
        layout(size, side=side, auto_hide=True, shown=False)
        hidden()
        edge(side)
        real_launcher(layout(size, side=side, auto_hide=True), size, side)
        if position:
            saved_pins(PINS[1:]+PINS[:1], 'the reopened sidebar reloads the saved pin order')
        record(f'reopening the profile keeps the {size} {side} Dock and auto-hide')
        return

    original = layout('medium')
    assert desk.control.request('set_dock_layout', auto_hide=False, size='small')['reason'] == 'shell_registration_required'
    note = desk.open_app('Luma Notes', NOTES, desktop_id='org.luma.Notes.desktop')['id']
    activate_window_menu(desk.control, desk.run, note, desk.send, operation='maximize')
    layout('medium', note=note)
    desk.open_app('System Settings', SETTINGS)
    wait(lambda: settings().get('appearance'), 'the actual Appearance navigation is ready')
    # Appearance lives in the sidebar, above the scrollable page viewport.
    desk.control_click('display-settings.json', SETTINGS, 'appearance')
    wait(lambda: settings()['section'] == 'appearance', 'Settings opens the Appearance page')

    if position:
        for side in ('left', 'right', 'bottom', 'right'):
            choose('dock_position', POSITIONS, side)
            panel = layout('medium', side=side, note=note)
            assert (panel['id'], panel['pid']) == (original['id'], original['pid'])
            if side != 'bottom' and desk.remote and not result.get('bundle'):
                keyboard_roundtrip(panel)
                record(f'keyboard opens and closes below the {side} Dock outside the work area')
            real_launcher(panel, 'medium', side)
            if side != 'bottom':
                desk.click(panel, shell()['switcher_ui']['buttons']['desktops'])
                wait(lambda: shell()['switcher_ui']['workspace_menu']['native_focused'],
                     'the side Dock opens the real Workspaces menu')
                native_popup(panel, side)
                desk.send('key', 'Escape')
                wait(lambda: not shell()['switcher_ui']['workspace_menu']['visible'],
                     'the Workspaces menu closes normally')
            record(f'{side} updates the reserved space, same Dock and real popup hitboxes')
            if side != 'right':
                dock_boundaries(side)

        if desk.remote:
            desk.remote.configure_output(640, 480, 1.5)
        else:
            desk.send('windowsize', '--sync', desk.session['host_window'], 640, 480)
        wait(lambda: (output()['width'], output()['height']) == (640, 480), 'compact desktop applies')
        panel = layout('medium', side='right', note=note)
        assert panel['height'] == 420
        real_launcher(panel, 'medium', 'right')
        side_navigation(panel, note)
        vertical_reorder(panel)

        if not desk.remote:
            desk.send('windowsize', '--sync', desk.session['host_window'], 320, 280)
            wait(lambda: (output()['width'], output()['height']) == (320, 280), 'the short desktop applies')
            short = layout('medium', side='right')
            assert short['height'] == 220
            real_launcher(short, 'medium', 'right')
            wait(lambda: shell()['switcher_ui']['dock_scroll']['viewport_height'] >= 54,
                 'the compact sidebar still fits at least one application button')
            desk.send('windowsize', '--sync', desk.session['host_window'], 640, 480)
            wait(lambda: (output()['width'], output()['height']) == (640, 480), 'compact desktop restored')
            layout('medium', side='right', note=note)
            record('the 320×280 desktop keeps one whole application button and a usable Launcher')

        settings_hit('dock_auto_hide_control')
        layout('medium', side='right', auto_hide=True, shown=False, note=note)
        edge('bottom')
        edge('left')
        hidden()
        edge('right')
        real_launcher(layout('medium', side='right', auto_hide=True, note=note), 'medium', 'right')
        move(320, 190)
        layout('medium', side='right', auto_hide=True, shown=False, note=note)
        choose('dock_position', POSITIONS, 'left')
        layout('medium', side='left', auto_hide=True, shown=False, note=note)
        edge('right')
        hidden()
        edge('left')
        real_launcher(layout('medium', side='left', auto_hide=True, note=note), 'medium', 'left')
        move(320, 190)
        layout('medium', side='left', auto_hide=True, shown=False, note=note)
        choose('dock_position', POSITIONS, 'right')
        layout('medium', side='right', auto_hide=True, shown=False, note=note)
        configuration = SESSION['read'](profile/'config/luma/appearance.json')
        assert configuration['dock_position'] == 'right' and configuration['dock_auto_hide'] is True
        record('only the configured edge reveals the sidebar while maximized apps retain the full width')
        return

    for size in ('small', 'large', 'medium', 'large'):
        choose('dock_size', tuple(SIZES), size)
        panel = layout(size, note=note)
        assert (panel['id'], panel['pid']) == (original['id'], original['pid'])
        real_launcher(panel, size)
        record(f'live {size} size preserves the Dock identity, app geometry and Launcher click')

    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
    else:
        desk.send('windowsize', '--sync', desk.session['host_window'], 640, 480)
    wait(lambda: (output()['width'], output()['height']) == (640, 480), 'narrow desktop is actually applied')
    clipped = layout('large', note=note)
    assert clipped['width'] == 608
    real_launcher(clipped, 'large')
    record('the narrow output limits width while preserving the chosen height and real pointer target')

    keyboard_roundtrip()
    record('the screen keyboard opens and closes at its new hitboxes above the Large Dock')

    settings_hit('dock_auto_hide_control')
    layout('large', auto_hide=True, shown=False, note=note)
    edge()
    real_launcher(layout('large', auto_hide=True, note=note), 'large')
    move(600, 190)
    layout('large', auto_hide=True, shown=False, note=note)
    configuration = SESSION['read'](profile/'config/luma/appearance.json')
    assert configuration['dock_size'] == 'large' and configuration['dock_auto_hide'] is True
    record('auto-hide keeps the full work area and reveals the chosen size from the bottom edge')

    if desk.remote:
        reply = desk.remote.configure_output(640, 480, 2)
        wait(lambda: output()['presented_configuration_id'] == reply['configuration_id']
             and output()['scale'] == 2, 'the 2x output is actually presented')
    else:
        desk.send('windowsize', '--sync', desk.session['host_window'], 320, 480)
        wait(lambda: output()['width'] == 320, 'the narrow native output really reaches 320 px')
    hidden()
    edge()
    real_launcher(layout('large', auto_hide=True), 'large')
    record('Large auto-hide stays reachable at 2x RFB scale or on a 320 px native output')


def exercise_compact_bottom(desk, record, result):
    def ui():
        return SESSION['read'](desk.run/'shell-state.json').get('switcher_ui', {})

    def dock():
        return next((w for w in desk.state()['windows'] if w['shell_panel'] == 'dock' and w['buffer']), None)

    def resize(width, height=480):
        thickness = 48 if height == 240 else desk.state().get('dock_bottom_thickness', SIZES['large'][1])
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                        str(width*2), str(height)], env=desk.env, check=True, timeout=5)
        def applied():
            outputs = desk.state()['outputs']
            panel = dock()
            if (len(outputs) == 2 and (outputs[0]['width'], outputs[0]['height']) == (width, height)
                    and panel and panel['width'] == min(SIZES['large'][0], width-32)
                    and panel['height'] == thickness
                    and panel['buffer']['width'] == panel['width'] and panel['buffer']['height'] == panel['height']):
                return panel
        try:
            return wait(applied, f'the actual Large Dock presents {width} by {height}')
        except AssertionError:
            result['resize_failure'] = dict(requested=[width,height], dock=dock(), output=desk.state()['outputs'][0])
            raise

    def pin(identity, view):
        return next((item for item in view.get('dock_buttons', []) if item['pin_id'] == identity), None)

    def control(key, view):
        return next((item for item in view.get('dock_controls', []) if item['key'] == key), None)

    def focus(key):
        return wait(lambda: row if (row := control(key, ui())) and row['focused'] and row['in_view']
                    else None, 'keyboard focus reaches the visible '+key)

    def targets(identity):
        snapshot = SESSION['read'](desk.run/'shell-state.json')
        published = next((w for w in snapshot['state']['windows'] if w['id'] == panel['id']), None)
        if not published or any(published[k] != panel[k] for k in RECT):
            return None
        view = snapshot['switcher_ui']
        # The new surface buffer can arrive before the matching Shell layout.
        area = view['dock_area']
        if area['x'] + area['width'] > panel['width']:
            return None
        row = pin(identity, view)
        if not row:
            return None
        key = row['key']
        activation = control(key, view)
        chooser = control(key.replace('application:', 'chooser:'), view)
        if activation and chooser and activation['in_view'] and chooser['in_view']:
            return dict(row=row, activation=activation, chooser=chooser, viewport=view['dock_area'])

    def assert_targets(layout):
        grip = layout['row']['pin_grip']
        activation = layout['activation']['geometry']
        chooser = layout['chooser']['geometry']
        assert grip['visible'] and grip['x']+grip['width'] <= activation['x'], layout
        assert activation['width'] >= 24 and activation['x']+activation['width'] <= chooser['x'], layout
        assert chooser['width'] >= 24, layout

    wait(lambda: len(ui().get('dock_buttons', [])) == len(PINS), 'four original pinned apps')
    panel = resize(320)
    first = wait(lambda: targets(PINS[0]), 'the first entire pinned app is visible')
    result['compact_bottom_first'] = first
    assert_targets(first)
    button = first['activation']['geometry']
    desk.send('mousemove', round(panel['x'] + button['x'] + button['width']/2),
              round(panel['y'] + button['y'] + button['height']/2))
    name = first['activation']['name'].removeprefix('Open ')
    result['compact_bottom_hint'] = wait(lambda: hint if (hint := ui().get('dock_name_hint', {})).get('text') == name
                                         and not hint['truncated'] else None, 'the icon shows its full app name on hover')
    if not desk.remote:
        image = desk.run/'compact-bottom-dock.png'
        capture(desk.session['display'], desk.session['xauthority'], image, desk.session['host_window'])
        result['compact_bottom_screenshot'] = str(image.relative_to(ROOT))
    wait(lambda: desk.control.request('metrics')['pointer_window'] == panel['id'],
         'the visible hint leaves pointer input on the Dock')
    desk.send('click', 1)
    notes = wait(lambda: w if (w := desk.window(NOTES)) and w['active'] else None, 'one click launches the original pinned Notes')
    record('at 320 pixels, the Large Dock keeps the grip, activation and chooser independently usable')

    # Leave the hover tooltip behind and establish the app as the keyboard
    # origin before entering the Dock.
    desk.click(notes, dict(x=48, y=80, width=24, height=24))
    wait(lambda: desk.window(NOTES)['active'] and not ui()['dock_name_hint']
         and notes['id'] in desk.control.request('metrics')['presented_windows'],
         'the original Notes has focus and its presented buffer')
    desk.send('key', 'Super_L+F6')
    wait(lambda: (keyboard := desk.state()['dock_keyboard'])['active']
         and keyboard['return_window'] == notes['id'] and ui().get('root_focused'),
         'keyboard navigation enters the actual Dock')
    desk.send('key', 'Home')
    focus('launcher')
    desk.send('key', 'End')
    last_key = pin(PINS[-1], ui())['key']
    focus(last_key)
    last = wait(lambda: targets(PINS[-1]), 'the last entire pinned app is visible')
    result['compact_bottom_last'] = last
    assert_targets(last)
    assert ui()['dock_scroll']['position'] > 0
    desk.send('key', 'Tab')
    focus(last['chooser']['key'])
    desk.click(panel, last['chooser']['geometry'])
    wait(lambda: any(menu['native_focused'] and str(menu['dock_id']) == last_key.removeprefix('application:')
                     for menu in ui()['window_menus']), 'the inline chooser opens the same clipped app menu')
    desk.send('key', 'Escape')
    focus(last['chooser']['key'])
    record('End and Tab reveal the last pin and the original inline chooser opens by pointer')

    for width in (640, 320):
        resized = resize(width)
        assert (resized['id'], resized['pid']) == (panel['id'], panel['pid'])
        focus(last['chooser']['key'])
    desk.send('key', 'Home')
    focus('launcher')
    wait(lambda: targets(PINS[0]) and ui()['dock_scroll']['position'] == 0,
         'Home brings the original first pin into view')
    desk.click(panel, targets(PINS[0])['activation']['geometry'])
    wait(lambda: (w := desk.window(NOTES)) and w['id'] == notes['id'] and w['active'],
         'the same Notes window remains reachable after resizing')
    assert [row['pin_id'] for row in ui()['dock_buttons'] if row['pin_id']] == PINS
    record('the same Dock and pinned app retain pointer and keyboard access through a width roundtrip')

    activate_window_menu(desk.control, desk.run, notes['id'], desk.send, operation='maximize')
    wait(lambda: desk.window(NOTES)['maximized'], 'the same Notes window fills the original work area')
    short = resize(320, 240)
    assert (short['id'], short['pid'], short['y']) == (panel['id'], panel['pid'], 186)
    area = {'x': 0, 'y': 28, 'width': 320, 'height': 152}
    assert desk.state()['dock_size'] == 'large'
    assert desk.state()['outputs'][0]['work_area'] == area
    secondary = desk.state()['outputs'][1]
    assert secondary['work_area'] == {key: secondary[key] for key in RECT}
    wait(lambda: (w := desk.window(NOTES)) and w['id'] == notes['id'] and w['maximized']
         and not w['layout_pending'] and {key:w[key] for key in RECT} == area,
         'the same maximized Notes fills the larger short-screen work area')
    if 'bundle' not in result:
        image = desk.run/'short-bottom-dock.png'

        def stacked_icons():
            view = ui()
            frame = capture(desk.session['display'], desk.session['xauthority'], image, desk.session['host_window'])
            counts = {}
            for key in ('apps', 'windows', 'desktops', 'top-menus'):
                target = control(key, view)
                if not target:
                    return None
                box = target['geometry']
                if box['height'] < 20 or box['y'] < 0 or box['y'] + box['height'] > short['height']:
                    return None
                x = round(short['x'] + box['x'] + box['width']/2)
                y = round(short['y'] + box['y'] + box['height']/2)
                patch = frame.crop((x-10, y-10, x+10, y+10))
                # Distinguish colored artwork from monochrome labels on the solid Dock.
                counts[key] = sum(n for n, rgb in patch.getcolors(400) if max(rgb)-min(rgb) > 60)
            if min(counts.values()) < 60:
                return None
            notes_pin = pin(PINS[0], view)
            if not notes_pin or notes_pin['icon_size'] < 24:
                return None
            mark = notes_pin['status_mark']['geometry']
            if not mark['visible'] or mark['y'] + mark['height'] > short['height']:
                return None
            x = round(short['x'] + mark['x'] + mark['width']/2)
            y = round(short['y'] + mark['y'] + mark['height']/2)
            # The yellow Notes strip spans most of the icon above the running dot.
            strip = frame.crop((x-13, y-32, x+13, y-10))
            yellow = sum(n for n, (r, g, b) in strip.getcolors(26*22) if r > 210 and g > 145 and r-b > 90)
            if yellow < 60 or max(frame.getpixel((x, y))) > 115:
                return None
            result['short_notes'] = dict(size=notes_pin['icon_size'], yellow=yellow, mark=mark)
            return counts

        result['stacked_icons'] = wait(stacked_icons, 'four tools, Notes artwork and its running dot fit the short Dock')
        result['short_bottom_screenshot'] = str(image.relative_to(ROOT))
    elif not desk.remote:
        image = desk.run/'short-bottom-dock.png'
        capture(desk.session['display'], desk.session['xauthority'], image, desk.session['host_window'])
        result['short_bottom_screenshot'] = str(image.relative_to(ROOT))

    buttons = wait(lambda: view.get('buttons') if (view := ui()).get('buttons', {}).get('launcher', {}).get('visible') else None,
                   'the compact Dock presents an actual Launcher button')
    desk.click(short, buttons['launcher'])
    wait(lambda: ui()['catalog_popup_native_focused'], 'the compact Dock opens Launcher by pointer')
    popup = wait(lambda: desk.control.request('metrics')['shell_popup_geometry'], 'Launcher has compositor geometry')
    assert popup['y'] >= 28 and popup['y']+popup['height'] <= short['y'], popup
    desk.send('key', 'Escape')
    wait(lambda: SESSION['read'](desk.run/'shell-state.json').get('catalog_popup_visible') is False,
         'Escape closes the compact Launcher')
    record('a short bottom Dock reclaims window space and its actual button opens Launcher above the Dock')

    restored=resize(320)
    assert (restored['id'], restored['pid'], restored['y']) == (panel['id'], panel['pid'], 480-desk.state().get('dock_bottom_edge_inset', 16)-panel['height'])
    full_area = desk.state()['outputs'][0]['work_area']
    assert full_area == dict(x=0,y=28,width=320,height=480-44-desk.state().get('dock_bottom_edge_inset', 16)-panel['height'])
    wait(lambda: (w := desk.window(NOTES)) and w['id'] == notes['id'] and w['maximized']
         and not w['layout_pending'] and {key:w[key] for key in RECT} == full_area,
         'the same maximized Notes expands after the preferred Dock size returns')
    result['short_bottom'] = dict(output=[320,240],dock={key:short[key] for key in RECT},
                                  work_area=area,popup=popup,restored_dock={key:restored[key] for key in RECT})
    record('restoring output height restores the preferred Large Dock and preserves the maximized window')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--chinese', action='store_true', help='verify Simplified Chinese contrast captions')
    parser.add_argument('--contrast', action='store_true', help='check the labelled high-contrast sidebar')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--position', action='store_true')
    mode.add_argument('--compact-bottom', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--glass', action='store_true', help='exercise translucent side Docks')
    args = parser.parse_args()
    if args.glass and (not args.position or args.installed_bundle or args.contrast):
        parser.error('--glass requires a worktree --position run without --contrast')
    if args.chinese and not args.contrast:
        parser.error('--chinese requires --contrast')
    if args.contrast and (not args.position or args.installed_bundle):
        parser.error('--contrast requires a worktree --position run')
    prefix = 'dock-compact-bottom-' if args.compact_bottom else 'dock-position-' if args.position else 'dock-size-'
    root = Path(tempfile.mkdtemp(prefix=prefix, dir=ROOT/'.local/verification'))
    print(root, flush=True)
    result = dict(passed=False, glass=args.glass, contrast=args.contrast, chinese=args.chinese, remote_input=args.remote_input, checks=[], compositor={})
    launcher, product = None, ROOT
    if args.installed_bundle:
        store, name = args.installed_bundle
        release = Releases(Path(store))
        product, manifest = release.validate(name)
        launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(release.store),
                    'launch', '--bundle', name, '--']
        result['bundle'] = manifest
    result['shell_sha256'] = hashlib.sha256((product/'shell/Shell.qml').read_bytes()).hexdigest()

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    try:
        with tempfile.TemporaryDirectory(prefix='profile-', dir=root) as directory:
            home, profile = Path(directory)/'home', Path(directory)/'profile'
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            if args.position or args.compact_bottom:
                config = profile/'config/luma'
                config.mkdir(mode=0o700)
                write_private_json(config/'dock-pins.json', dict(version=1, entries=PINS))
            if args.contrast:
                write_private_json(config/'appearance.json', dict(version=1, scheme='dark', high_contrast=True))
            if args.glass:
                write_private_json(config/'appearance.json', dict(version=1, scheme='light', translucent_dock=True))
            flags = ('--profile', 'release')
            if args.compact_bottom:
                write_private_json(config/'appearance.json', dict(version=1, scheme='light', dock_size='large'))
                flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
            else:
                flags += ('--with-screen-keyboard',)
            for phase in ('create',) if args.compact_bottom else ('create', 'reopen'):
                run = root/phase
                with SESSION['launch'](run, home, profile, remote=args.remote_input, demo=False,
                                       launcher=launcher, session_root=product,
                                       extra_env={'LC_ALL': 'zh_CN.UTF-8'} if args.chinese else {},
                                       extra_args=flags) as (_, session):
                    result['compositor'][phase] = session['compositor_build']
                    if args.installed_bundle:
                        core = Path('/proc', str(session['compositor_pid']), 'exe').resolve()
                        assert core.is_relative_to(product), core
                        assert Path('/proc', str(session['shell_pid']), 'cwd').resolve() == product
                    with ControlClient(session['runtime']) as control:
                        remote = RemoteInput(session, run, control) if args.remote_input else None
                        try:
                            desk = SESSION['Desktop'](run, session, control, remote)
                            if args.compact_bottom:
                                exercise_compact_bottom(desk, record, result)
                            else:
                                exercise(desk, profile, phase, record, result, position=args.position)
                        finally:
                            if remote:
                                remote.close(control)
        if args.installed_bundle:
            assert release.validate(name) == (product, manifest)
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (root/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
