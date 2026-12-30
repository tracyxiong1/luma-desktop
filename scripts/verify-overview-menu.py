#!/usr/bin/env python3
"""Open both overviews through the real Desktops menu."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import time

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import path_identity, record_bundle_seal, wait
from validation_dock import activate_window_menu, window_control_point
from validation_remote import RemoteInput
from validation_shell_supervision import note_input, replace_shell


ROOT = Path(__file__).resolve().parents[1]
common = runpy.run_path(str(ROOT/'scripts/verify-overview-accessibility.py'))
helpers = common['helpers']
launch_probe = common['overview_helpers'].launch_probe
Accessibility = common['accessibility_helpers'].Accessibility
WINDOWS = 'Window Overview'
APPLICATION = 'Application Overview'
LONG_DESKTOPS = (9000000000000000001, 9000000000000000002)


def exercise(desk, a11y, record):
    run, state, send = desk.run, desk.state, desk.send
    def active():
        return next((row['id'] for row in state()['windows'] if row['active']), None)

    def ui():
        return helpers.read(run/'shell-state.json').get('top_panel', {})

    def menu():
        return ui().get('menu', {})

    def opened():
        view = menu()
        return view.get('visible') and view.get('native_focused') and view.get('opening')

    def point(rect):
        panel = next(row for row in state()['windows'] if row.get('shell_panel') == 'menu_bar')
        scale = state()['outputs'][0]['scale']
        return (round((panel['x']+rect['x']+rect['width']/2)*scale),
                round((panel['y']+rect['y']+rect['height']/2)*scale))

    def header():
        return point(wait(lambda: ui().get('desktop_button'), 'real Desktops button'))

    def item(name):
        return next((row for row in menu().get('actions', []) if row['name'] == name and row['visible']), None)

    def click_latched(name):
        send('mousemove', *header(), 'click', 1)
        wait(opened, 'actual native menu latches')
        row = wait(lambda: value if (value := item(name)) and value['enabled'] else None, name)
        send('mousemove', *point(row['geometry']), 'click', 1)

    def overview():
        return state().get('overview')

    send('mousemove', *header(), 'click', 1)
    wait(opened, 'actual menu opens on the empty desktop')
    wait(lambda: (row := item(APPLICATION)) and not row['enabled'],
         'application overview is disabled when there is no application')
    row = wait(lambda: value if (value := item(WINDOWS)) and value['enabled'] else None, WINDOWS)
    send('mousemove', *point(row['geometry']), 'click', 1)
    view = wait(overview, 'empty single-workspace overview opens')
    assert view['scope'] == 'workspace' and view['windows'] == 0 and view['selection'] is None
    wait(lambda: not menu().get('visible'), 'empty overview closes the original menu')
    send('key', 'Escape')
    wait(lambda: overview() is None, 'Escape dismisses the empty overview')
    record('an empty desktop offers window overview and disables the application option')

    first, second = launch_probe(desk, 'wayland')
    app = first['id']

    def action(scope, actor):
        view = wait(lambda: view if (view := overview()) and view['scope'] == scope
                    and not menu().get('visible') and active() == app else None,
                    'exact overview scope with the original app focused')
        name = 'show_window_overview' if scope == 'workspace' else 'show_application_overview'
        reply = wait(lambda: value if (value := helpers.read(run/'shell-state.json')
                     .get('workspace_actions', {}).get('last') or {}).get('event') == 'reply'
                     and value.get('action', {}).get('operation') == name else None,
                     'core replies to the actual menu action')
        assert reply['actor'] == actor and reply['status'] == 'accepted' and reply['consumed']
        assert reply['action_state'] == 'applied' and view['selection']['name'] == 'Thumbnail probe 0'
        if scope == 'application':
            assert view['windows'] == 2 and reply['action']['window'] == str(app)
        assert not state()['dock_keyboard']['active']
        send('key', 'Escape')
        wait(lambda: overview() is None and active() == app, 'overview closes and original focus remains')
        return dict(reply=reply, overview=view)

    activate_window_menu(desk.control, run, app, send)
    wait(lambda: active() == app, 'first fixture is the original focus for this menu')
    click_latched(WINDOWS)
    record('a real latched menu click opens workspace overview and Escape retains the original application',
           **action('workspace', 'input'))

    send('mousemove', *header(), 'mousedown', 1)
    wait(lambda: opened() and menu()['pointer_gesture'], 'original header press opens native drag-through menu')
    target = wait(lambda: value if (value := item(APPLICATION)) and value['enabled'] else None, APPLICATION)
    send('mousemove', *point(target['geometry']))
    wait(lambda: menu().get('focused_action') == APPLICATION, 'physical pointer highlights the original menu item')
    send('mouseup', 1)
    record('header press and drag-through release opens only the original application overview',
           **action('application', 'pointer_menu_release'))

    send('key', 'Super_L+F2')
    wait(lambda: state()['dock_keyboard']['panel'] == 'menu_bar' and ui().get('desktop_focused'),
         'real keyboard shortcut lends focus to the menu bar')
    send('key', 'Down')
    wait(opened, 'Down opens the actual Desktops popup')
    for name in ('Rename Current Desktop…', 'Show Desktop', WINDOWS):
        send('key', 'Tab')
        wait(lambda: menu().get('focused_action') == name, f'keyboard focuses {name}')
    send('key', 'space')
    record('keyboard menu entry restores borrowed focus before showing the overview', **action('workspace', 'input'))

    if a11y:
        a11y.press('Desktops menu', 'push button')
        wait(opened, 'native accessibility opens the actual menu')
        a11y.press(APPLICATION, 'push button')
        record('native AT-SPI opens the original application overview',
               **action('application', 'native_accessibility'))

    def window_desktop(identity):
        return next(row['workspace'] for row in state()['windows'] if row['id'] == identity)

    click_latched(WINDOWS)
    wait(overview, 'workspace overview opens before creating a second desktop')
    send('key', 'Insert')
    wait(lambda: '2' in overview()['workspaces'], 'the second desktop exists')
    send('key', 'Escape')
    wait(lambda: overview() is None, 'workspace overview closes before the move')
    activate_window_menu(desk.control, run, second['id'], send)
    send('key', 'Super_L+Shift_L+Right')
    wait(lambda: window_desktop(second['id']) == '2', 'the other window belongs to Desktop 2')
    activate_window_menu(desk.control, run, app, send)
    click_latched(APPLICATION)
    details = action('application', 'input')
    assert details['overview']['selection']['workspace'] == '1'
    assert state()['workspaces']['active'] == '1' and active() == app
    record('the menu shows the same application across desktops and Escape preserves the source', **details)

    activate_window_menu(desk.control, run, second['id'], send)
    send('key', 'Super_L+Shift_L+Left')
    wait(lambda: window_desktop(second['id']) == '1', 'the other window returns to Desktop 1')
    activate_window_menu(desk.control, run, app, send)

    launch = wait(lambda: next((row for row in helpers.read(run/'application-service-state.json').get('launches', [])
                              if row['pid'] == first['pid']), None), 'managed original fixture')
    command = run/'applications'/launch['instance']/'command.json'
    send('key', 'Super_L+F2')
    wait(lambda: state()['dock_keyboard']['panel'] == 'menu_bar' and ui().get('desktop_focused'),
         'the Desktops header receives keyboard focus again')
    send('key', 'Down')
    opening = wait(opened, 'the menu opens before visiting the Window page')
    send('key', 'Right')
    wait(lambda: opened() == opening and menu()['page'] == 'window' and menu()['window'] == str(app),
         'the Window page has the original window and opening')
    revision = state()['workspaces']['revision']
    command.write_text(json.dumps(dict(sequence=1, operation='close', window=1)))
    wait(lambda: state()['workspaces']['revision'] != revision
         and not any(row['id'] == second['id'] and row['mapped'] for row in state()['windows']),
         'withdrawing a different window changes the workspace revision')
    assert opened() == opening and menu()['page'] == 'window' and menu()['window'] == str(app)
    send('key', 'Left')
    wait(lambda: not menu().get('visible'), 'returning from Window closes the stale Desktops page')
    if state()['dock_keyboard']['active']:
        send('key', 'Escape')
    wait(lambda: active() == app and not state()['dock_keyboard']['active'], 'the original app regains focus')
    record('a workspace revision change preserves a live Window page until returning to Desktops')

    command.write_text(json.dumps(dict(sequence=2, operation='show', window=1)))
    second = wait(lambda: next((row for row in state()['windows'] if row['title'] == second['title']
                               and row['pid'] == second['pid'] and row['mapped']), None), 'the other fixture remaps')
    activate_window_menu(desk.control, run, app, send)
    wait(lambda: active() == app, 'the original fixture is active before the held press')

    send('mousemove', *header(), 'click', 1)
    wait(opened, 'open original menu before withdrawing its target')
    entry = wait(lambda: value if (value := item(APPLICATION)) and value['enabled'] else None, APPLICATION)
    send('mousemove', *point(entry['geometry']), 'mousedown', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1, 'original item is held')
    command.write_text(json.dumps(dict(sequence=3, operation='close', window=0)))
    wait(lambda: not any(row['id'] == app and row['mapped'] for row in state()['windows']),
         'the original menu subject has withdrawn')
    wait(lambda: not menu().get('visible'), 'a workspace change closes the stale Desktops menu')
    send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
         'paired release drains')
    assert overview() is None
    activate_window_menu(desk.control, run, second['id'], send)
    wait(lambda: active() == second['id'], 'fresh original focus')
    click_latched(APPLICATION)
    view = wait(overview, 'fresh menu request opens')
    assert view['windows'] == 1 and view['selection']['name'] == 'Thumbnail probe 1'
    record('a stale Desktops menu closes before the held release, and a fresh selection works',
           surviving_overview=view)


def exercise_compact_menus(desk, record, result, profile, *, recovery=False, long_labels=False, a11y=None):
    def shell():
        return helpers.read(desk.run/'shell-state.json')

    def surface(role, state=None):
        return next((row for row in (state or desk.state())['windows'] if row.get('shell_panel') == role
                     and row['visible'] and row['buffer']), None)

    def popup():
        geometry = desk.control.request('metrics').get('shell_popup_geometry')
        return geometry if geometry and geometry['width'] > 0 and geometry['height'] > 0 else None

    def bar_menu():
        return shell()['top_panel']['menu']

    def open_bar():
        desk.send('key', 'Super_L+F2')
        wait(lambda: shell().get('top_panel', {}).get('desktop_focused'), 'the real bar receives keyboard focus')
        desk.send('key', 'Down')
        wait(lambda: bar_menu()['native_focused'] and bar_menu()['visible'], 'Desktops opens from the top bar')

    dock_entries = (('desktops', 'workspace_menu'), ('top-menus', 'top_menu'))

    def dock_ui():
        return shell().get('switcher_ui', {})

    def focus_dock(button):
        # A popup can disappear from the layout before its grab is released.
        # Send the entry chord just once, after the previous gesture has ended.
        def ready():
            metrics = desk.control.request('metrics')
            dock = surface('dock')
            return (dock and not dock['layout_pending'] and not metrics['pointer_grabbed']
                    and not metrics['keyboard_pressed_count'] and not metrics.get('shell_popup_geometry'))

        wait(ready, 'the previous popup and its input grab have both retired')
        desk.send('key', 'Super_L+F6')
        wait(lambda: dock_ui().get('root_focused') and dock_ui().get('dock_focus') == 'launcher',
             'keyboard navigation starts at the actual Dock')
        for _ in dock_ui()['dock_controls']:
            focused = dock_ui().get('dock_focus')
            if focused == button:
                break
            desk.send('key', 'Tab')
            wait(lambda: (action := dock_ui().get('dock_focus')) and action != focused,
                 'Tab reaches another Dock control')
        assert dock_ui().get('dock_focus') == button

    def open_dock(button, view, *, shortcut=None):
        def current_dock():
            state = desk.state()
            dock = surface('dock', state)
            if not dock or dock['layout_pending']:
                return None
            # Core can retire the popup before Shell has closed the old menu
            # and published the new desktop. Do not reuse its focus snapshot.
            ui = shell()
            previous = ui.get('switcher_ui', {}).get(view)
            if (not previous or previous['visible'] or previous['native_focused']
                    or ui['state']['workspaces']['revision'] != state['workspaces']['revision']):
                return None
            if not recovery:
                return dock
            snapshot = next((row for row in ui['state']['windows'] if row['id'] == dock['id']), {})
            if dock['x'] > 160 and all(snapshot.get(key) == dock[key] for key in ('x', 'y', 'width', 'height')):
                return dock

        dock = wait(current_dock, 'the real Dock is visible at its current position')
        if shortcut:
            focus_dock(button)
            desk.send('key', shortcut)
        else:
            rect = wait(lambda: next((row['geometry'] for row in dock_ui().get('dock_controls', [])
                                     if row['key'] == button), None), 'the actual Dock opener is present')
            if recovery:
                offset = dock['geometry_offset']
                point = (round(dock['x']-offset['x']+rect['x']+rect['width']/2),
                         round(dock['y']-offset['y']+rect['y']+rect['height']/2))
                desk.send('mousemove', *point)
                wait(lambda: desk.control.request('metrics')['pointer_window'] == dock['id'],
                     'the pointer reaches the replacement Dock at the opener')
                desk.send('click', 1)
            else:
                desk.click(dock, rect)
        try:
            wait(lambda: shell()['switcher_ui'][view]['native_focused'], 'the selected Dock popup receives focus')
        except AssertionError:
            if recovery and not shortcut:
                metrics = desk.control.request('metrics')
                result['dock_open_failure'] = dict(button=button, dock=dock['id'],
                    opener=rect, point=point, pointer=metrics['pointer_window'], input=metrics['shell_input'],
                    authority=shell()['popup_authority'])
            raise
        return dock

    def close_menu():
        desk.send('key', 'Escape')
        wait(lambda: not popup(), 'the actual popup withdraws')
        borrowed = desk.state()['dock_keyboard']
        if borrowed['active']:
            def returned_to_root():
                ui = shell()
                focused = (ui['top_panel']['native_focused'] if borrowed['panel'] == 'menu_bar'
                           else ui['switcher_ui']['root_focused'])
                return focused and desk.control.request('metrics')['keyboard_pressed_count'] == 0

            wait(returned_to_root, 'the first Escape releases the key and returns focus to its borrowed root')
            desk.send('key', 'Escape')
            wait(lambda: not desk.state()['dock_keyboard']['active'], 'the borrowed keyboard focus returns')

    def focus_action(name):
        def visible_action():
            state = bar_menu()
            if state['focused_action'] != name:
                return None
            action = next((row for row in state['actions'] if row['name'] == name
                           and row['visible'] and row['enabled']), None)
            extent = popup()
            if action and extent:
                rect = action['geometry']
                if extent['y'] <= rect['y'] <= extent['y']+extent['height']-rect['height']:
                    return rect

        for _ in range(30):
            if bar_menu()['focused_action'] == name:
                return wait(visible_action, f'{name} is inside the actual popup after layout')
            desk.send('key', 'Tab')
            time.sleep(.08)
        raise AssertionError(f'Could not reveal {name} in the compact menu')

    def resize(width, height):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                       env=desk.env, check=True, timeout=5)
        def presented():
            outputs = desk.state()['outputs']
            return (len(outputs) == 2 and (outputs[0]['width'], outputs[0]['height']) == (width//2, height)
                    and outputs[0]['configuration_id'] == outputs[0]['presented_configuration_id']
                    and shell().get('top_panel', {}).get('width') == width//2)
        wait(presented, 'the private dual-output host presents the requested primary size')

    resize(640, 480)
    dock = wait(lambda: surface('dock'), 'the real Dock is visible')

    if long_labels:
        button, view = dock_entries[0]
        open_dock(button, view, shortcut='shift+F10')
        opening = dock_ui()[view]['opening']
        extent = result['long_label_popup'] = wait(popup, 'the actual right Dock popup is presented')
        assert extent['width'] == 180, extent
        rows = result['long_labels'] = {}

        def visible_row(name):
            menu = dock_ui()[view]
            if menu['focused_action'] == name and menu['focused_visible']:
                return next((row for row in menu['actions'] if row['name'] == name and row['visible']), None)

        def focus_row(name):
            for _ in range(15):
                focused = dock_ui()[view]['focused_action']
                if focused == name:
                    break
                desk.send('key', 'Down')
                wait(lambda: dock_ui()[view]['focused_action'] != focused, 'Down moves to another desktop action')
            return wait(lambda: visible_row(name), 'the full target action is in view')

        for desktop in LONG_DESKTOPS:
            rows[str(desktop)] = focus_row(f'Switch to Desktop {desktop}')
            capture(desk.session['display'], desk.session['xauthority'],
                    desk.run/f'desktop-{desktop}.png', desk.session['host_window'])
            assert dock_ui()[view]['opening'] == opening
        assert all(row.get('label_lines', 0) > 1 and row.get('label_truncated') is False
                   for row in rows.values()), rows
        record('both long desktop labels fit inside their focused buttons', labels=rows)
        target = f'Switch to Desktop {LONG_DESKTOPS[-1]}'
        resize(1280, 800)
        wide = wait(lambda: row if (row := visible_row(target)) and row['label_lines'] == 1
                    else None, 'the focused label fits on one line when widened')
        assert dock_ui()[view]['opening'] == opening and not wide['label_truncated']
        resize(640, 480)
        narrow = wait(lambda: row if (row := visible_row(target)) and row['label_lines'] > 1
                      else None, 'the same focused label is fully visible when narrowed again')
        assert dock_ui()[view]['opening'] == opening and not narrow['label_truncated']
        record('the same focused desktop label remains visible when the menu reflows', wide=wide, narrow=narrow)
        desk.send('key', 'Return')
        wait(lambda: desk.state()['workspaces']['active'] == str(LONG_DESKTOPS[-1]) and not popup(),
             'Return enters the second desktop with the same label prefix')
        record('the actual keyboard action enters the focused desktop', desktop=LONG_DESKTOPS[-1])

        def indicator(index):
            label = wait(lambda: data if (data := dock_ui().get('desktop_indicator'))
                         and data['text'] == f'D{index}' else None,
                         'the Dock exposes the current desktop position')
            assert label['fits'], label
            if a11y:
                node = a11y.node('Desktops', 'push button')
                assert f'Desktop {LONG_DESKTOPS[-1]}' in node['description'], node
                label['accessible_description'] = node['description']
            return label

        try:
            before = indicator(3)
        finally:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'active-desktop-indicator.png',
                    desk.session['host_window'])
        record('the Dock indicator uses a complete position and exposes the original desktop name', indicator=before)
        open_dock(button, view)
        focus_row(f'Switch to Desktop {LONG_DESKTOPS[0]}')
        desk.send('key', 'Return')
        wait(lambda: desk.state()['workspaces']['active'] == str(LONG_DESKTOPS[0]) and not popup(),
             'the middle desktop becomes current')
        open_dock(button, view)
        desk.send('key', 'End')
        wait(lambda: visible_row('Close current Desktop'), 'the actual close action gains focus')
        desk.send('key', 'Return')
        wait(lambda: len(desk.state()['workspaces']['entries']) == 2 and not popup(), 'the middle desktop closes')
        assert str(LONG_DESKTOPS[0]) not in {entry['id'] for entry in desk.state()['workspaces']['entries']}
        if desk.state()['workspaces']['active'] != str(LONG_DESKTOPS[-1]):
            open_dock(button, view)
            focus_row(target)
            desk.send('key', 'Return')
            wait(lambda: desk.state()['workspaces']['active'] == str(LONG_DESKTOPS[-1]) and not popup(),
                 'the original numbered desktop becomes current again')
        after = indicator(2)
        record('removing a preceding desktop updates the displayed position without changing the selected identity',
               indicator=after, desktop=LONG_DESKTOPS[-1])
        return

    def move_dock_right():
        preference = profile/'config/luma/appearance.json'
        preference.parent.mkdir(parents=True, exist_ok=True)
        write_private_json(preference, dict(version=1, scheme='light', dock_position='right'))

        def presented():
            # The new origin can arrive with the old horizontal buffer. Don't
            # record the editor's recovery bounds while its work area moves.
            state = desk.state()
            dock = surface('dock', state)
            width = state['outputs'][0]['width']
            return (state['dock_position'] == 'right' and dock and not dock['layout_pending']
                    and width // 2 < dock['x'] < dock['x'] + dock['width'] <= width
                    and (not recovery or any(row['pid'] == desk.session['demo_pid'] and row['mapped']
                                             and row['buffer'] and not row['layout_pending']
                                             for row in state['windows'])))

        wait(presented, 'the right Dock and original editor finish layout on the compact primary')

    if recovery:
        move_dock_right()
        exercise_dock_menu_recovery(desk, record, result, dock_entries, open_dock, dock_ui, popup)
        return

    boxes = result['compact_popup_bounds'] = {}
    open_bar()
    boxes['bar'] = wait(popup, 'the actual top bar popup geometry')
    for name in ('Rename Current Desktop…', 'Show Desktop'):
        desk.send('key', 'Down')
        wait(lambda: bar_menu()['focused_action'] == name, f'Down moves to {name} in the desktop menu')
    desk.send('key', 'End')
    wait(lambda: bar_menu()['focused_action'] == 'Switch to Desktop 1',
         'End skips disabled actions to reach the last enabled action')
    desk.send('key', 'Up')
    wait(lambda: bar_menu()['focused_action'] == WINDOWS,
         'Up skips the unavailable application overview')
    desk.send('key', 'Home')
    wait(lambda: bar_menu()['focused_action'] == 'New Desktop',
         'Home returns to the first enabled action')
    record('the top bar Desktops popup navigates enabled actions with arrows, Home and End')
    close_menu()
    for (button, view), shortcut in zip(dock_entries, ('Down', 'shift+F10')):
        open_dock(button, view, shortcut=shortcut)
        boxes[button] = wait(popup, 'the actual Dock popup geometry')
        for name in ('Rename Current Desktop…', 'Show Desktop'):
            desk.send('key', 'Down')
            wait(lambda: dock_ui()[view]['focused_action'] == name, f'Down moves to {name} in {view}')
        close_menu()
    assert all(0 <= box['x'] < box['x']+box['width'] <= 320
               and 28 <= box['y'] < box['y']+box['height'] <= dock['y'] for box in boxes.values()), (boxes, dock['y'])
    record('all three keyboard menu entrances keep their popups on the primary above the Dock', bounds=boxes, dock=dock['y'])

    first, _ = launch_probe(desk, 'wayland')
    activate_window_menu(desk.control, desk.run, first['id'], desk.send)
    open_bar()
    opening = bar_menu()['opening']
    desk.send('key', 'Right')
    wait(lambda: bar_menu()['page'] == 'window' and bar_menu()['focused_action'] == 'Activate Window',
         'Window page receives its original first action')
    assert bar_menu()['window'] == str(first['id']) and bar_menu()['opening'] == opening
    desk.send('keydown', 'Return')
    try:
        desk.send('key', 'Down')
        wait(lambda: bar_menu()['focused_action'] == 'Minimize',
             'Down selects the next enabled Window action while Return is held')
    finally:
        desk.send('keyup', 'Return')
    desk.send('key', 'Home')
    wait(lambda: bar_menu()['focused_action'] == 'Activate Window',
         'Home returns to the first Window action without executing the held action')
    desk.send('key', 'End')
    wait(lambda: bar_menu()['focused_action'] == 'Close Window',
         'End reaches the last enabled Window action')
    for _ in bar_menu()['actions']:
        focused = bar_menu()['focused_action']
        if focused == 'Tile Bottom Right':
            break
        desk.send('key', 'Up')
        wait(lambda: (selected := bar_menu()['focused_action']) and selected != focused,
             'Up moves to the previous enabled Window action')
    assert bar_menu()['focused_action'] == 'Tile Bottom Right'
    assert bar_menu()['opening'] == opening and bar_menu()['window'] == str(first['id'])
    focus_action('Tile Bottom Right')
    desk.send('key', 'KP_Enter')
    tiled = wait(lambda: next((row for row in desk.state()['windows'] if row['id'] == first['id']
                              and row['tile'] == 'bottom_right' and not row['layout_pending']), None),
                 'the lower action tiles the original window')
    wait(lambda: not bar_menu()['visible'], 'successful tile closes its original menu')
    record('arrows, Home and End reach the original Window actions and keypad Enter tiles the original window',
           window=tiled['id'], tile=tiled['tile'])

    def count():
        return len(desk.state()['workspaces']['entries'])

    previous = count()
    open_bar()
    focus_action('New Desktop')
    desk.send('key', 'space')
    wait(lambda: count() == previous+1 and not bar_menu()['visible'], 'the bar creates the requested desktop')
    for button, view in dock_entries:
        previous = count()
        dock = open_dock(button, view)
        opening = dock_ui()[view]['opening']
        scale = desk.state()['outputs'][0]['scale']

        aimed_at = None

        def creation_hovered():
            nonlocal aimed_at
            state = dock_ui()[view]
            if not state['native_focused'] or state['opening'] != opening:
                return None
            row = next((row for row in state['actions']
                        if row['name'] == 'New Desktop' and row['visible'] and row['enabled']), None)
            point = window_control_point(row, dock, popup(), scale) if row else None
            if not point:
                return None
            # Popup placement can finish after the button has appeared. Only
            # move toward this opening's creation row and click exactly once.
            if point != aimed_at:
                desk.send('mousemove', *point)
                aimed_at = point
                return None
            return row['hovered']

        wait(creation_hovered, 'the same creation button fits in the popup and is under the pointer')
        desk.send('click', 1)
        wait(lambda: count() == previous+1 and not shell()['switcher_ui'][view]['visible'],
             'the actual Dock popup creates its workspace and closes')
    record('the bar and both Dock menu entrances each execute the real New Desktop action')
    open_bar()
    desk.send('key', 'End')
    wait(lambda: bar_menu()['focused_action'] == 'Close current Desktop',
         'End reaches the final desktop action without stepping through the list')
    bottom = focus_action('Close current Desktop')
    if not desk.remote:
        shot = desk.run/'compact-workspace-menu.png'
        capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
        result['compact_screenshot'] = str(shot.relative_to(ROOT))
    previous = count()
    desk.click(surface('menu_bar'), bottom)
    wait(lambda: count() == previous-1 and not bar_menu()['visible'], 'the visible bottom action closes the current desktop')
    record('the final desktop command scrolls clear of the Dock and accepts a real click')

    resize(1280, 800)
    wide = {}
    for button, view in dock_entries:
        dock = open_dock(button, view)
        box = wait(popup, 'the restored wide Dock popup is presented')
        assert box['width'] == 360 and 0 <= box['x'] <= 640-box['width'], box
        assert 28 <= box['y'] < box['y']+box['height'] <= dock['y'], box
        wide[button] = box
        close_menu()
    record('both Dock popups regain the standard width after the output grows', bounds=wide)

    for (button, view), shortcut in zip(dock_entries, ('Down', 'shift+F10')):
        resize(1280, 800)
        open_dock(button, view, shortcut=shortcut)
        wait(lambda: dock_ui()[view]['focused_action'] == 'New Desktop', 'the actual Dock creation entry has focus')
        previous = count()
        desk.send('keydown', 'Return')
        try:
            wait(lambda: desk.control.request('metrics')['keyboard_pressed_count'] == 1,
                 'the confirmation press reaches the Dock popup')
            resize(640, 480)
        finally:
            desk.send('keyup', 'Return')
        wait(lambda: desk.control.request('metrics')['keyboard_pressed_count'] == 0, 'the old key releases')
        time.sleep(.30)
        assert count() == previous
        close_menu()
    record('neither Dock desktop entry creates a workspace when a held confirmation crosses a resize')

    move_dock_right()
    focus_dock('desktops')
    desk.send('key', 'Down')
    wait(lambda: dock_ui().get('dock_focus') == 'top-menus', 'Down still moves between side Dock rows')
    assert not dock_ui()['workspace_menu']['visible']
    desk.send('key', 'shift+F10')
    wait(lambda: dock_ui()['top_menu']['native_focused'], 'Shift+F10 opens Menus on the right side')
    close_menu()
    open_dock('desktops', 'workspace_menu', shortcut='shift+F10')
    close_menu()
    record('the right Dock keeps arrow navigation and both menus open with Shift+F10')

    right = result['right_dock_live_resize'] = {}
    focus_color = json.loads((ROOT/'ui/tokens.json').read_bytes())['colors']['light']['accent']
    focus_rgb = tuple(bytes.fromhex(focus_color.removeprefix('#')))
    for (button, view), (key, code) in zip(dock_entries, (('Return', 28), ('space', 57))):
        resize(1280, 800)
        previous_context = shell().get('dock_popup_layout_context')
        open_dock(button, view, shortcut='shift+F10')
        original = dock_ui()[view]['opening']
        wait(lambda: dock_ui()[view]['focused_action'] == 'New Desktop', 'New Desktop receives focus')
        if 'dock_popup_layout_context' in shell():
            wait(lambda: (context := shell()['dock_popup_layout_context']) and context != previous_context,
                 'Core acknowledges the layout of the ready Dock popup')
        # The popup size and its reposition can land in separate frames.
        # Never use a frame extending past the output as the return anchor.
        def wide_at_dock():
            box, dock = popup(), surface('dock')
            if (box and dock and box['width'] == 360 and box['x'] + box['width'] + 8 == dock['x']
                    and 28 <= box['y'] < box['y'] + box['height'] <= 800
                    and dock_ui()[view]['opening'] == original):
                return box

        wide = wait(wide_at_dock, 'the open right Dock menu fits the output at full width')
        previous = count()

        def compact_at_dock():
            box, dock = popup(), surface('dock')
            state = dock_ui()[view]
            if not box or not dock:
                right[button] = dict(popup=box, wide=wide, opening=state['opening'], original_opening=original)
                return None
            gap = dock['x'] - box['x'] - box['width']
            row = next((row for row in state['actions']
                        if row['name'] == 'New Desktop' and row['visible'] and row['enabled']), None)
            # A moved popup has its own origin. The Dock-relative snapshot
            # can still refer to the previous placement during the resize.
            point = window_control_point(row, dock, box, 1) if row else None
            right[button] = dict(popup=box, dock_gap=gap, wide=wide, opening=state['opening'],
                                 focused=state['focused_action'], action=point)
            if (box['width'] >= wide['width'] or box['x'] < 0 or gap != 8
                    or not 28 <= box['y'] < box['y'] + box['height'] <= 480
                    or state['opening'] != original or not state['native_focused']
                    or state['focused_action'] != 'New Desktop' or not point):
                return None
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            rect = row.get('popup_geometry') or row['geometry']
            x, y = point
            dx, dy = int(rect['width']/2), int(rect['height']/2)
            cols = range(x - dx + 8, x + dx - 8)
            if frame.size == (640, 480) and cols and all(
                    sum(frame.getpixel((col, line)) == focus_rgb for col in cols) > len(cols) * .75
                    for line in (y - dy + 2, y + dy - 3)):
                if not desk.remote and button == 'desktops':
                    frame.save(desk.run/'right-dock-desktops.png')
                return point

        def metrics():
            return desk.control.request('metrics')

        desk.send('keydown', key)
        try:
            armed = wait(lambda: snapshot if (snapshot := metrics())['keyboard_pressed_count'] == 1 else None,
                         f'the real {key} press reaches the right Dock menu')
            press = armed['shell_input']['last']
            assert (press['kind'], press['code'], press['state']) == ('key', code, 1), press
            resize(640, 480)
            action = wait(compact_at_dock, f'{button} keeps the original focused popup eight pixels from the Dock')
            resized = metrics()['shell_input']
            assert resized['revoked'] > armed['shell_input']['revoked']
        finally:
            desk.send('keyup', key)
        released = wait(lambda: snapshot if not (snapshot := metrics())['keyboard_pressed_count'] else None,
                        f'the old {key} is released')
        assert released['shell_input']['issued'] == resized['issued']
        assert count() == previous and dock_ui()[view]['opening'] == original

        resize(1280, 800)
        wait(lambda: popup() == wide and dock_ui()[view]['opening'] == original,
             'the same menu returns to its wide anchor')
        resize(640, 480)
        action = wait(compact_at_dock, 'the same menu repaints the focused action without a held key')
        right[button].update(held=key, revoked_before=armed['shell_input']['revoked'], revoked_after=resized['revoked'],
                             issued_before_release=resized['issued'], issued_after_release=released['shell_input']['issued'],
                             wide_anchor_restored=True)
        if desk.remote:
            desk.send('key', 'KP_Enter')
        else:
            desk.send('mousemove', *action, 'click', 1)
        wait(lambda: count() == previous+1 and not popup(), 'only fresh input creates the next desktop')
        record(f'{button} stays beside the right Dock through resize and accepts fresh input', evidence=right[button])
        if desk.state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
            wait(lambda: not desk.state()['dock_keyboard']['active'], 'the Dock returns keyboard focus to the desktop')


def exercise_dock_menu_recovery(desk, record, result, dock_entries, open_dock, dock_ui, popup):
    control, run = desk.control, desk.run
    note_id, type_note = note_input(run, desk.session, control, desk.send)
    activate_window_menu(control, run, note_id, desk.send)
    type_note('before-shell-replacement')
    result['dock_replacements'] = []

    def workspaces():
        state = desk.state()['workspaces']
        return state['active'], state['revision'], tuple(row['id'] for row in state['entries'])

    def original_editor_focused():
        return any(row['id'] == note_id and row['active'] and row['visible'] for row in desk.state()['windows'])

    def metrics():
        return control.request('metrics')

    def original_lease_active():
        if desk.remote is None:
            return None
        lease = control.request('remote_input_status')['remote_input']
        return lease['phase'] == 'active' and lease['browser_lease'] == desk.remote.lease

    for (button, view), (key, code) in zip(dock_entries, (('Return', 28), ('space', 57)), strict=True):
        before = workspaces()
        open_dock(button, view)
        wait(lambda: dock_ui()[view]['focused_action'] == 'New Desktop', 'the original create action has focus')
        opening = dock_ui()[view]['opening']
        desk.send('keydown', key)
        try:
            pressed = wait(lambda: sample if (sample := metrics())['keyboard_pressed_count'] == 1 else None,
                           f'the old popup receives {key}')
            press = pressed['shell_input']['last']
            assert (press['kind'], press['code'], press['state']) == ('key', code, 1), press

            def during_replacement():
                wait(lambda: original_editor_focused() and not popup(), 'the old menu closes and the original editor regains focus')
                assert workspaces() == before
                retained = metrics()
                assert retained['system_keys']['physical_keys'] == 1 and retained['keyboard_pressed_count'] == 0

            replacement = replace_shell(control, run, while_starting=during_replacement)
            assert original_editor_focused() and workspaces() == before
            open_dock(button, view)
            fresh_opening = wait(lambda: menu['opening'] if (menu := dock_ui()[view])['focused_action'] == 'New Desktop' else None,
                                 'the replacement menu focuses the same action')
            assert fresh_opening != opening
            issued_before_release = metrics()['shell_input']['issued']
        finally:
            desk.send('keyup', key)
        released = wait(lambda: sample if (sample := metrics())['system_keys']['physical_keys'] == 0 else None,
                        'the actual old key is released after replacement')
        assert released['shell_input']['issued'] == issued_before_release
        assert workspaces() == before and dock_ui()[view]['opening'] == fresh_opening
        desk.send('key', 'KP_Enter')
        created = wait(lambda: value if len((value := workspaces())[2]) == len(before[2])+1 and not popup() else None,
                       'fresh confirmation creates exactly one desktop')
        assert created[0] not in before[2] and int(created[1]) == int(before[1])+1

        open_dock(button, view)
        desk.send('key', 'End')
        wait(lambda: dock_ui()[view]['focused_action'] == 'Close current Desktop', 'the new desktop can close through its menu')
        desk.send('key', 'Return')
        wait(lambda: original_editor_focused() and not popup() and workspaces()[2] == before[2],
             'closing the new desktop returns to the original Notes')
        text = type_note('-'+button)
        same_lease = original_lease_active()
        assert same_lease is not False
        result['dock_replacements'].append(dict(button=button, old_opening=opening, new_opening=fresh_opening,
            key=key, issued_before_release=issued_before_release, issued_after_release=released['shell_input']['issued'],
            original_entry=before, created_entry=created, original_window=note_id, input=text,
            original_remote_lease_active=same_lease, **replacement))
        record(f'crashing Shell in {button} preserves the workspace and retires the old confirmation before reopening')


def menu_height_bounds(height, box, dock, actions, gap, *, vertical_padding=0):
    """An old, scrolled frame can still paint the last action just after the output grows."""
    overlap = box['x'] < dock['x'] + dock['width'] and dock['x'] < box['x'] + box['width']
    bottom = min(height, dock['y']) if overlap else height
    limit = min(480, height - 48, bottom - box['y'] - gap)
    # All rows, including scrolled-out actions, report coordinates in the same space.
    rows = [action['geometry'] for action in actions]
    span = max(row['y'] + row['height'] for row in rows) - min(row['y'] for row in rows)
    # A clipped viewport can fit the rows while still cutting off padding.
    return min(span + vertical_padding, limit), limit


def exercise_live_resize(desk, record, result, *, held_confirmation=False):
    def shell():
        return helpers.read(desk.run/'shell-state.json')

    def panel():
        return shell().get('top_panel', {})

    def menu():
        return panel().get('menu', {})

    def request_resize(width, height):
        if desk.remote and held_confirmation:
            desk.remote.configure_output(width, height, 1)
        else:
            subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                            str(width), str(height)], env=desk.env, check=True, timeout=5)

    def wait_for_resize(width, height):
        def presented():
            outputs = desk.state()['outputs']
            return (len(outputs) == 1 and (outputs[0]['width'], outputs[0]['height']) == (width, height)
                    and outputs[0]['configuration_id'] == outputs[0]['presented_configuration_id']
                    and panel().get('width') == width)

        wait(presented, f'the private output presents at {width}x{height}')

    def resize(width, height):
        request_resize(width, height)
        wait_for_resize(width, height)

    def release_before_shell(key, code, size):
        def metrics():
            return desk.control.request('metrics')

        shell_pid = desk.session['shell_pid']
        shell_stat = Path('/proc', str(shell_pid), 'stat')
        desk.send('keydown', key)
        released = False
        try:
            wait(lambda: shell().get('window_actions', {}).get('pending') == 1,
                 f'{key} arms the actual Window action')
            before = metrics()
            press = before['shell_input']['last']
            assert before['shell_registration']['pid'] == shell_pid
            assert (press['kind'], press['code'], press['state']) == ('key', code, 1), press
            descriptor = os.pidfd_open(shell_pid)
            try:
                signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
                wait(lambda: shell_stat.read_text().rsplit(') ', 1)[1].startswith('T '), 'the private Shell stops', 2)
                request_resize(*size)
                wait(lambda: (desk.state()['outputs'][0]['width'], desk.state()['outputs'][0]['height']) == size,
                     'Core applies the new size while Shell is paused', 2)
                moved = metrics()
                assert moved['keyboard_pressed_count'] == 1 and moved['shell_popup_geometry']
                assert moved['shell_input']['revoked'] > before['shell_input']['revoked']
                assert moved['shell_input']['last'] != press
                desk.send('keyup', key)
                released = True
                after = wait(lambda: m if not (m := metrics())['keyboard_pressed_count']
                             and not m['shell_input']['held_gestures'] else None,
                             'Core receives the old release while Shell is paused', 2)
                assert after['shell_registration'] == before['shell_registration']
                assert after['shell_input']['issued'] == moved['shell_input']['issued']
                assert shell_stat.read_text().rsplit(') ', 1)[1].startswith('T ')
                assert shell()['window_actions']['pending'] == 1
                evidence = dict(key=key, code=code, output=list(size), press=press, shell_pid=shell_pid,
                                registration=before['shell_registration']['generation'],
                                revoked_before=before['shell_input']['revoked'],
                                revoked_after=moved['shell_input']['revoked'],
                                issued_before_release=moved['shell_input']['issued'],
                                issued_after_release=after['shell_input']['issued'])
            finally:
                try:
                    signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                finally:
                    os.close(descriptor)
        finally:
            if not released:
                desk.send('keyup', key)
        wait_for_resize(*size)
        wait(lambda: shell().get('window_actions', {}).get('pending') == 0,
             'the resumed Shell drops the local window confirmation')
        return evidence

    def open_menu(page):
        desk.send('key', 'Super_L+F2')
        wait(lambda: panel().get('desktop_focused'), 'the real bar receives keyboard focus')
        desk.send('key', 'Down')
        opening = wait(lambda: view['opening'] if (view := menu()).get('native_focused') else None,
                       'the real Desktops popup opens')
        if page == 'window':
            desk.send('key', 'Right')
            wait(lambda: menu().get('page') == page, 'the original popup switches to Window')
        return opening

    def workspace_count():
        return len(desk.state()['workspaces']['entries'])

    narrow = (640, 480) if held_confirmation and desk.remote else (320, 240)
    resize(*narrow)
    open_menu('desktops')
    wait(lambda: menu().get('focused_action') == 'New Desktop', 'the real creation action receives focus')
    desk.send('key', 'Return')
    wait(lambda: workspace_count() == 2 and not menu().get('visible'), 'the fixture creates a second desktop')
    if held_confirmation and 'bundle' not in result:
        # Qt dismisses native popups on a screen orientation change. A release
        # after dismissal must never apply the old action.
        open_menu('desktops')
        wait(lambda: menu()['focused_action'] == 'New Desktop', 'New Desktop before orientation change')
        desk.send('keydown', 'Return')
        try:
            wait(lambda: desk.control.request('metrics')['keyboard_pressed_count'] == 1, 'held before rotation')
            resize(640 if desk.remote else 400, 660)
            wait(lambda: not menu()['visible'], 'portrait rotation dismisses the native popup')
        finally:
            desk.send('keyup', 'Return')
        wait(lambda: desk.control.request('metrics')['keyboard_pressed_count'] == 0, 'release after rotation')
        if desk.state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
        resize(*narrow)
        assert workspace_count() == 2
        record('rotation dismisses Spaces without applying the old held Return')

    tokens = json.loads((ROOT/'ui/tokens.json').read_bytes())
    colors = tokens['colors']['light']
    panel_rgb = tuple(bytes.fromhex(colors['panel'][1:]))
    samples = result['live_resize_samples'] = {}
    for page, label in (('desktops', 'Close current Desktop'), ('window', 'Close Window')):
        page_width = result['window_page_width'] if page == 'window' else 360
        if page == 'window':
            resize(*narrow)
            first, second = launch_probe(desk, 'wayland')
            activate_window_menu(desk.control, desk.run, first['id'], desk.send)
        opening = open_menu(page)
        original_window = menu()['window']
        if page == 'window':
            assert original_window == str(first['id']), (original_window, first['id'])
        desk.send('key', 'End')
        wait(lambda: menu().get('focused_action') == label, f'End focuses {label}')

        focus_rgb = tuple(bytes.fromhex(colors['focus' if page == 'window' and result['legacy_window_outline'] else 'accent'][1:]))

        def inspect(width, height, sample):
            view = panel()
            state = view['menu']
            box = desk.control.request('metrics').get('shell_popup_geometry')
            dock = next((row for row in desk.state()['windows'] if row.get('shell_panel') == 'dock'
                         and row['visible'] and row['buffer']), None)
            if not box or not dock:
                return None
            header = view['desktop_button' if page == 'desktops' else 'window_button']
            expected_x = round(max(0, min(width - box['width'], header['x'])))
            target = next((action for action in state['actions'] if action['name'] == label), None)
            rect = target['geometry'] if target and target['visible'] and target['enabled'] else None
            sample.update(popup=box, expected_x=expected_x, dock_top=dock['y'],
                          opening=state['opening'], focused=state['focused_action'], action=rect,
                          target=target, native_focused=state['native_focused'])
            if ((state['opening'], state['page'], state['window'], state['focused_action'])
                    != (opening, page, original_window, label) or not state['native_focused']):
                return None
            if box['width'] != min(page_width, width - 24) or box['x'] != expected_x or box['y'] != view['height']:
                return None
            if not rect or not (box['x'] <= rect['x'] <= box['x'] + box['width'] - rect['width']
                    and box['y'] <= rect['y'] <= box['y'] + box['height'] - rect['height']):
                return None
            minimum, limit = menu_height_bounds(height, box, dock, state['actions'], tokens['space']['sm'],
                                                vertical_padding=state.get('vertical_padding', 0))
            sample.update(minimum_height=minimum, height_limit=limit)
            if not minimum <= box['height'] <= limit:
                return None
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            if frame.size != (width, height):
                return None
            # At 320 px the focused row begins six pixels from the left.
            # Sample both gutters, outside the outline and the rounded corners.
            left, right = box['x'], box['x'] + box['width'] - 1
            line = box['y'] + box['height'] - 20
            gutters = [sum(frame.getpixel((edge + step * dx, line)) == panel_rgb for dx in range(3, 6))
                       for edge, step in ((left, 1), (right, -1))]
            sample['painted_backdrop_edges'] = gutters
            sample['painted_backdrop_pixels'] = sum(gutters)
            x, y, w, h = (round(rect[key]) for key in ('x', 'y', 'width', 'height'))
            cols = range(x + 6, x + w - 6)
            edges = [max(sum(frame.getpixel((col, row)) == focus_rgb for col in cols)
                         for row in range(edge - 1, edge + 2)) for edge in (y, y + h - 1)]
            sample['painted_focus_edges'] = edges
            if min(gutters) < 2 or min(edges) <= len(cols) * .75:
                return None
            if page == 'window' and width == 1040:
                frame.save(desk.run/'wide-window-menu.png')
            return rect

        # At 400px the right edge constrains the left-aligned popup. Widening
        # releases that constraint without changing the requested page width.
        pair = [(640, 560), (900, 560)] if desk.remote else [(400, 380), (900, 380)]
        cases = [narrow, *pair, (900, 660), (1040, 660)]
        if page == 'window':
            cases.append(narrow)
        samples[page] = []
        for width, height in cases:
            resize(width, height)
            sample = dict(output=[width, height])
            samples[page].append(sample)
            try:
                rect = wait(lambda: inspect(width, height, sample),
                            f'{page} stays anchored with {label} painted at {width}x{height}')
            except AssertionError:
                # Cleanup can unmap the target and replace the last menu diagnostics.
                capture(desk.session['display'], desk.session['xauthority'], desk.run/'resize-failed.png',
                        desk.session['host_window'])
                raise
            if held_confirmation and len(samples[page]) == 1:
                held_key = 'Return' if page == 'desktops' else 'KP_Enter'
                desk.send('keydown', held_key)
                wait(lambda: desk.control.request('metrics')['keyboard_pressed_count'] == 1,
                     f'the actual {held_key} press reaches {label}')
        first_wide, wider = [sample['popup'] for sample in samples[page][1:3]]
        # The bottom Dock grows taller when it leaves the narrow layout.
        # Equal-width popups must have the same height up to actual available space.
        wide_samples = samples[page][1:5]
        full_height = max(row['popup']['height'] for row in wide_samples)
        for row in wide_samples:
            assert row['popup']['width'] == page_width
            assert row['popup']['height'] == min(full_height, row['height_limit']), row
        # The app name can fit both 640 and 900. Wider menu headers shift
        # again at 1040. Require actual motion on a width-only resize.
        if desk.remote and page == 'window':
            assert first_wide['x'] == wider['x'], (first_wide, wider)
        else:
            assert any(a['popup']['x'] != b['popup']['x']
                       for a, b in (wide_samples[:2], wide_samples[2:])), wide_samples
        if held_confirmation:
            previous_count = workspace_count()
            before = {row['id'] for row in desk.state()['windows'] if row['mapped'] and not row.get('shell_panel')}
            desk.send('keyup', held_key)
            wait(lambda: desk.control.request('metrics')['keyboard_pressed_count'] == 0,
                 'the original key is released without leaking a press')
            time.sleep(.35)
            after = {row['id'] for row in desk.state()['windows'] if row['mapped'] and not row.get('shell_panel')}
            release = dict(page=page, desktops_before=previous_count, desktops=workspace_count(),
                           before=sorted(before), after=sorted(after),
                           opening=menu().get('opening'), visible=menu().get('visible'),
                           focused_action=menu().get('focused_action'), target=menu().get('window'))
            result.setdefault('held_confirmation_releases', []).append(release)
            assert (release['desktops'], release['visible'], release['opening'], release['focused_action'],
                    release['target'], after) == (previous_count, True, opening, label, original_window, before), release
            wait(lambda: inspect(*cases[-1], samples[page][-1]), 'the original focus outline is still painted')
            record(f'{page} keeps the original menu and target when releasing the held confirmation after resizing',
                   release=release)
        if page == 'desktops':
            bar = next(row for row in desk.state()['windows'] if row.get('shell_panel') == 'menu_bar')
            desk.click(bar, rect)
            wait(lambda: workspace_count() == 1 and not menu().get('visible'),
                 'the moved action closes the original current desktop')
            record('the open Desktops menu follows width and height changes and its moved action accepts a click')
        else:
            if held_confirmation:
                for key, code, size in (('KP_Enter', 96, (952, 620)), ('space', 57, narrow)):
                    evidence = release_before_shell(key, code, size)
                    focus = {}
                    wait(lambda: inspect(*size, focus), 'the same Window popup repaints after Shell resumes')
                    assert all(any(row['id'] == identity and row['mapped'] for row in desk.state()['windows'])
                               for identity in (first['id'], second['id']))
                    record('Core revokes the old Window confirmation before Shell can process the new size',
                           paused_release=evidence, focus=focus)
            if not desk.remote:
                shot = desk.run/'live-resize-window-menu.png'
                capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
                result['live_resize_screenshot'] = str(shot.relative_to(ROOT))
            desk.send('key', 'KP_Enter')
            wait(lambda: not any(row['id'] == first['id'] and row['mapped'] for row in desk.state()['windows'])
                 and not menu().get('visible'), 'keypad Enter closes the original window after narrowing')
            assert any(row['id'] == second['id'] and row['mapped'] for row in desk.state()['windows'])
            record('the Window menu keeps its focused action and original target through resizing in both directions')


def exercise_keyboard_pages(desk, record, result):
    light = json.loads((ROOT/'ui/tokens.json').read_bytes())['colors']['light']

    def panel():
        return helpers.read(desk.run/'shell-state.json').get('top_panel', {})

    def menu():
        return panel().get('menu', {})

    def workspaces():
        return desk.state()['workspaces']

    def resize(width, height):
        if desk.remote:
            desk.remote.configure_output(width, height, 1)
        else:
            subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                            str(width), str(height)], env=desk.env, check=True, timeout=5)

        def presented():
            output = desk.state()['outputs'][0]
            return ((output['width'], output['height']) == (width, height)
                    and output['configuration_id'] == output['presented_configuration_id']
                    and panel().get('width') == width)

        wait(presented, f'the actual desktop presents at {width}x{height}')

    def open_menu(page):
        desk.send('key', 'Super_L+F2')
        wait(lambda: panel().get('desktop_focused'), 'the real menu bar takes focus')
        desk.send('key', 'Down')
        opening = wait(lambda: view['opening'] if (view := menu()).get('native_focused')
                       and view.get('visible') else None, 'open the original native popup')
        if page == 'window':
            desk.send('key', 'Right')
            wait(lambda: menu().get('page') == page, 'switch to the actual Window page')
        return opening

    def focused(opening, name=None, different=None):
        def locate():
            view = menu()
            if view.get('opening') != opening or not view.get('native_focused'):
                return None
            # The archived Window menu used an outline before the shared selection fill.
            focus_rgb = tuple(bytes.fromhex(light['focus' if view['page'] == 'window' and result['legacy_window_outline'] else 'accent'][1:]))
            label = view.get('focused_action')
            if (name is not None and label != name) or label == different:
                return None
            actions = [row for row in view.get('actions', []) if row['enabled']]
            index = next((i for i, action in enumerate(actions)
                          if action['name'] == label and action['visible']), None)
            popup = desk.control.request('metrics').get('shell_popup_geometry')
            if index is None or not popup:
                return None
            rect = actions[index]['geometry']
            if not (popup['y'] <= rect['y'] <= popup['y'] + popup['height'] - rect['height']):
                return None
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            x, y, width, height = (round(rect[key]) for key in ('x', 'y', 'width', 'height'))
            if x < 0 or y < 1 or x + width > frame.width or y + height >= frame.height:
                return None
            cols = range(x + 6, x + width - 6)
            edges = [max(sum(frame.getpixel((col, row)) == focus_rgb for col in cols)
                         for row in range(edge - 1, edge + 2)) for edge in (y, y + height - 1)]
            if min(edges) > len(cols) * .75:
                if view['page'] == 'window' and label == 'Close Window' and not result['legacy_window_outline']:
                    # Check both the close symbol and label against the selected background.
                    for left, right in ((7, 25), (32, 110)):
                        ink = frame.crop((x+left, y+4, x+right, y+height-4)).convert('L')
                        if sum(ink.histogram()[190:]) < 14:
                            return None
                return dict(name=label, index=index, geometry=rect, popup=popup, painted_focus_edges=edges)

        return wait(locate, f'focus {name or "a new menu item"} stays entirely visible')

    def still_open_after_release(opening, label, key, navigation='End', windows=()):
        before = workspaces()
        desk.send('keydown', key)
        wait(lambda: desk.control.request('metrics')['keyboard_pressed_count'] >= 1,
             'the actual confirmation press reaches the seat')
        desk.send('key', navigation)
        # Record focus before release as navigation may leave the same row focused.
        before_release = focused(opening, label)
        desk.send('keyup', key)
        wait(lambda: desk.control.request('metrics')['keyboard_pressed_count'] == 0,
             'the original confirmation is released')
        time.sleep(.30)
        result['last_release'] = dict(label=label, key=key, navigation=navigation, focus=before_release,
                                      menu=menu(), desktops=len(workspaces()['entries']))
        assert menu().get('opening') == opening and menu().get('visible'), result['last_release']
        assert workspaces()['entries'] == before['entries'], result['last_release']
        if windows:
            live = {row['id'] for row in desk.state()['windows'] if row['mapped']}
            assert set(windows) <= live, result['last_release']
        return before_release

    def end(opening, label):
        desk.send('key', 'End')
        return focused(opening, label)

    desk.send('key', 'Super_L+F2')
    wait(lambda: panel().get('desktop_focused'), 'keyboard focus starts on Spaces')
    desk.send('key', 'f')
    wait(lambda: panel()['native_focused'] and panel()['selected_menu'] == 'file' and not menu()['visible'],
         'typing selects the desktop File header without opening it')
    desk.send('key', 'Home', 'w')
    wait(lambda: panel().get('window_focused'), 'Home clears the prefix before typing Window')
    for key in ('w', 'x'):
        desk.send('keydown', 'space')
        try:
            wait(lambda: desk.control.request('metrics')['keyboard_pressed_count'] == 1, 'Space reaches the panel')
            desk.send('key', key)
        finally:
            desk.send('keyup', 'space')
        wait(lambda: desk.control.request('metrics')['keyboard_pressed_count'] == 0, 'the original Space is released')
        desk.send('key', 'Left')
        wait(lambda: panel().get('desktop_focused') and not menu()['visible'], 'typing revoked the held header press')
        desk.send('key', 'Right')
        wait(lambda: panel().get('window_focused'), 'Window is ready for a new press')
    desk.send('key', 'space')
    wait(lambda: menu().get('native_focused') and menu()['page'] == 'window', 'fresh Space opens Window')
    desk.send('key', 'Escape')
    wait(lambda: panel().get('window_focused') and not menu()['visible'], 'Escape closes the popup only')
    desk.send('key', 'Escape')
    wait(lambda: not panel()['native_focused'], 'Escape releases the menu bar after typing')
    record('header name navigation follows the visible titles and leaves activation to the user')

    compact = (640, 480) if desk.remote else (320, 240)
    resize(*compact)
    for count in range(2, 9):
        opening = open_menu('desktops')
        focused(opening, 'New Desktop')
        desk.send('key', 'Return')
        wait(lambda: len(workspaces()['entries']) == count and not menu().get('visible'),
             f'create workspace {count} via the real menu')

    label = 'Close current Desktop'
    opening = open_menu('desktops')
    end(opening, label)
    safe = still_open_after_release(opening, label, 'Return')
    record('End at the last Desktops action cancels the held Return without closing the desktop', focus=safe)
    still_open_after_release(opening, label, 'Return', 'c')
    desk.send('key', 'Home', 'r')
    focused(opening, 'Rename Current Desktop…')
    record('typing cancels a held desktop action even on the same row, and reveals an earlier match')

    pages = []
    for width, height in (compact, (900, 660)):
        resize(width, height)
        desk.send('key', 'Home')
        first = focused(opening, 'New Desktop')
        desk.send('key', 'Page_Down')
        down = focused(opening, different=first['name'])
        desk.send('key', 'Page_Up')
        back = focused(opening, 'New Desktop')
        assert 0 < down['index'] < safe['index'] and back['index'] == first['index']
        pages.append(dict(output=[width, height], first=first, next=down, back=back))
    assert pages[0]['next']['index'] < pages[1]['next']['index'], pages
    end(opening, label)
    still_open_after_release(opening, label, 'space', 'Page_Down')
    desk.send('key', 'space')
    wait(lambda: len(workspaces()['entries']) == 7 and not menu().get('visible'),
         'a fresh confirmation closes the original desktop')
    record('Desktops pages by popup height, cancels held Space at the page boundary, and accepts a new Space',
           pages=pages)

    resize(*compact)
    first, second = launch_probe(desk, 'wayland')
    activate_window_menu(desk.control, desk.run, first['id'], desk.send)
    opening = open_menu('window')
    original = menu()['window']
    assert original == str(first['id'])
    desk.send('key', 'f')
    focused(opening, 'Fill')
    desk.send('key', 'f')
    focused(opening, 'Full Screen')
    desk.send('key', 'Home', 'c', 'l')
    focused(opening, 'Close Window')
    safe = still_open_after_release(opening, 'Minimize', 'Return', 'm', windows=(first['id'], second['id']))
    record('repeated initials cycle, longer prefixes disambiguate and typing revokes held Close', focus=safe)
    label = 'Close Window'
    last = end(opening, label)
    safe = still_open_after_release(opening, label, 'KP_Enter', windows=(first['id'], second['id']))
    record('End at the last Window action cancels the held keypad Enter and preserves both original windows',
           focus=safe, window=original)
    desk.send('key', 'Page_Up')
    upper = focused(opening, different=label)
    assert upper['index'] < last['index'] and menu()['window'] == original
    desk.send('key', 'Page_Down')
    focused(opening, label)
    desk.send('key', 'KP_Enter')
    wait(lambda: not any(row['id'] == first['id'] and row['mapped'] for row in desk.state()['windows']),
         'a new keypad Enter closes only the original selected window')
    assert any(row['id'] == second['id'] and row['mapped'] for row in desk.state()['windows'])
    record('the Window page reveals the moved focus and a fresh confirmation reaches only the original window',
           upper=upper, last=last, window=original, survivor=second['id'])


def exercise_header_hints(desk, record, result):
    def notes():
        return desk.window('org.luma.Probe')

    def panel():
        return helpers.read(desk.run/'shell-state.json').get('top_panel', {})

    def hint():
        return panel().get('header_hint', {})

    def resize(width, height):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                        str(width), str(height)], env=desk.env, check=True, timeout=5)
        wait(lambda: panel().get('width') == width and (output := desk.state()['outputs'][0])['height'] == height
             and output['scale'] == 1, 'the private output and top panel resize at unit scale')

    def point(box):
        return round(box['x'] + box['width']/2), round(box['y'] + box['height']/2)

    def screenshot(filename):
        return capture(desk.session['display'], desk.session['xauthority'], desk.run/filename,
                       desk.session['host_window'])

    def shown(text):
        value = wait(lambda: found if (found := hint()).get('text') == text else None,
                     f'the top bar identifies {text}')
        assert 0 <= value['x'] < value['x'] + value['width'] <= 320
        assert panel()['height'] <= value['y'] < value['y'] + value['height'] <= 100
        return value

    if desk.remote:
        desk.remote.configure_output(640, 480, 1)
        wait(lambda: (area := desk.state()['outputs'][0])['scale'] == 1 and not area['pending_configuration_id'],
             'authenticated input has a settled unit-scale output')
    note = wait(notes, 'the private Notes editing window')
    desk.click(note, {'x': 80, 'y': 75, 'width': 40, 'height': 40})
    wait(lambda: notes()['active'], 'the original Notes owns focus before maximizing')
    activate_window_menu(desk.control, desk.run, note['id'], desk.send, operation='maximize')
    if desk.state()['dock_keyboard']['active']:
        desk.send('key', 'Escape')
    if 'bundle' not in result and not desk.remote:
        assert panel()['system_button']['visible'] and not panel()['application_menu']['visible']
        desk.send('key', 'Super_L+F2')
        wait(lambda: panel()['native_focused'], 'the wide menu bar owns keyboard focus')
        desk.send('key', 'End')
        wait(lambda: panel()['clock_geometry']['focused'], 'End focuses the clock')
        desk.send('key', 'Home')
        wait(lambda: panel()['selected_menu'] == 'system', 'Home reaches the leftmost Luma menu')
        desk.send('key', 'Left')
        wait(lambda: panel()['clock_geometry']['focused'], 'Left wraps from Luma to the clock')
        desk.send('key', 'Escape')
        wait(lambda: notes()['active'], 'Escape returns to the original note')
        record('Home and End match the visible endpoints of wide menu bar navigation')

        def system_ready():
            ui = helpers.read(desk.run/'shell-state.json')['switcher_ui']
            actions = ui['catalog_actions']
            return (ui['catalog_popup_native_focused'] and actions['result_focused']
                    and actions['result_desktop_id'] == 'system:desktop.show')

        desk.send('key', 'Super_L+F2')
        wait(lambda: panel()['native_focused'], 'the wide menu bar regains keyboard focus')
        desk.send('key', 'Home', 'key', 'Down')
        wait(system_ready, 'the Luma menu opens at Show Desktop')
        desk.send('key', 'Left')
        wait(lambda: panel()['menu']['focused_action'] == 'Activate Window',
             'Left wraps the open Luma menu to Window')
        desk.send('key', 'Right')
        wait(system_ready, 'Right returns the open Window menu to Luma')
        desk.send('key', 'Escape')
        wait(lambda: panel()['native_focused'] and panel()['selected_menu'] == 'system',
             'Escape closes the popup and restores the Luma header')
        desk.send('key', 'Escape')
        wait(lambda: notes()['active'], 'Escape after switching open menus restores Notes')
        record('Left and Right traverse the Luma and Window menus in both directions')
    resize(320, 240)
    wait(lambda: (window := notes()) and window['maximized'] and not window['layout_pending'],
         'the same Notes fills the short work area')
    desk.send('mousemove', 110, 105, 'click', 1)
    wait(lambda: notes()['active'], 'the original note accepts focus on the short output')
    desk.send('mousemove', 4, 105)
    before = screenshot('header-without-hint.png')
    # Empty strip between the Notes title and the first compact icon.
    # Five aligned blur rows previously caused a 58-level jump here.
    reds = [before.getpixel((140, y))[0] for y in range(panel()['height'])]
    jump = max(abs(a-b) for a, b in zip(reds, reds[1:]))
    assert jump <= 24, reds
    # Neither screen padding nor a bright title bar should wash out the edges.
    assert max(reds[0], reds[-1]) - reds[len(reds)//2] <= 60, reds
    record(f'maximized Notes backdrop has no sharp horizontal bands (largest red step {jump})')
    boxes = result['header_hints'] = {}
    for button, label in [('desktop_button','Desktops menu'), ('window_button','Window menu'),
                          ('control_button','Control Center'), ('notification_button','Notifications')]:
        desk.send('mousemove', *point(panel()[button]))
        tooltip = shown(label)
        boxes[button] = tooltip
        assert notes()['active'] and not panel()['native_focused']
        region = (round(tooltip['x'] + 3), round(tooltip['y'] + 3),
                  round(tooltip['x']+tooltip['width']-3), round(tooltip['y']+tooltip['height']-3))
        previous_pixels = before.crop(region).tobytes()
        center = point(panel()[button])[0]
        def pointed_hint():
            frame = screenshot(f'{button}-hint.png')
            y = round(tooltip['y']) + 2
            changed = [x for x in range(frame.width)
                       if frame.getpixel((x, y)) != before.getpixel((x, y))]
            return (3 <= len(changed) <= 10 and abs(sum(changed)/len(changed) - center) <= 1
                    and frame.crop(region).tobytes() != previous_pixels)
        wait(pointed_hint, f'the {label} hint points at the current header')
        if 'bundle' not in result:
            frame = screenshot(f'{button}-hint.png')
            x, y = round(tooltip['x'] + tooltip['width']/2), round(tooltip['y'] + tooltip['height'])
            def shade(dy):
                return before.getpixel((x, y+dy))[0] - frame.getpixel((x, y+dy))[0]
            if result['solid_hints']:
                # Opaque hints paint their own shadow inside the last five rows.
                levels = [shade(dy) for dy in (-5, -3, -1, 0)]
                assert 18 < levels[0] < 85 and levels[0] > levels[1] > levels[2] > 0 and abs(levels[3]) <= 2, levels
                record(f'{label} shadow fades inside the opaque hint', levels=levels)
                continue
            levels = [shade(dy) for dy in (0, 6, 14)]
            assert 18 < levels[0] < 65 and levels[0] > levels[1] > levels[2] and abs(levels[2]) <= 2, levels
            record(f'{label} shadow fades within 14 pixels', levels=levels)
    desk.send('mousemove', *point(boxes['notification_button']))
    wait(lambda: desk.control.request('metrics')['pointer_window'] == note['id'] and not hint(),
         'the hover hint is transparent to the pointer and retires on leave')
    record('320 pixel header icons show real labels while the pointer and keyboard can still reach Notes')

    if 'bundle' not in result and not desk.remote:
        desk.send('mousemove', *point(panel()['desktop_button']))
        shown('Desktops menu')
        desk.send('click', 1)
        wait(lambda: panel()['menu']['native_focused'] and panel()['menu']['page'] == 'desktops' and not hint(),
             'the Desktops popup replaces the hover hint')
        desk.send('mousemove', *point(panel()['window_button']))
        wait(lambda: panel()['menu']['page'] == 'window' and not hint(),
             'crossing the top bar switches to Window without a hint')
        desk.send('key', 'Escape')
        wait(lambda: not panel()['menu']['visible'] and notes()['active'], 'Escape returns focus to Notes')
        time.sleep(.8)
        screenshot('window-after-escape.png')
        assert not hint(), hint()
        desk.send('mousemove', 4, 105)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == note['id'], 'pointer returns to Notes')
        desk.send('mousemove', *point(panel()['window_button']))
        shown('Window menu')
        record('Window stays clear after switching from Desktops and dismissing until a fresh hover')

    def check_dismissed_header(key, box, label):
        if 'bundle' in result or desk.remote:
            return
        # Wait past the 600 ms hover delay with the pointer still on the button.
        time.sleep(.8)
        screenshot(key+'-after-escape.png')
        assert not hint(), (key, hint())
        desk.send('mousemove', 4, 105)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == note['id'], 'the pointer leaves '+key)
        desk.send('mousemove', *point(panel()[box]))
        shown(label)

    if 'shell/PanelClock.qml' in result['source_sha256']:
        assert panel().get('clock_date')
        desk.send('mousemove', *point(panel()['clock_geometry']))
        clock_hint = shown(panel()['clock_date'])
        assert not clock_hint['focused'] and notes()['active']
        # The opaque hint includes its own five-pixel shadow. Glass
        # receives an external compositor shadow instead.
        shadow = 5 if result['solid_hints'] else 0
        right = clock_hint['x'] + clock_hint['width']
        if 'bundle' in result:
            assert right in (315 + shadow, 320), clock_hint
        else:
            assert right - shadow == 315, clock_hint
        boxes['clock'] = clock_hint
        region = (round(clock_hint['x']+3), round(clock_hint['y']+3),
                  round(clock_hint['x']+clock_hint['width']-3),
                  round(clock_hint['y']+clock_hint['height']-3))
        wait(lambda: screenshot('clock-date.png').crop(region).tobytes() != before.crop(region).tobytes(),
             'the full calendar date appears at the right edge')
        if 'bundle' not in result:
            frame = screenshot('clock-date.png')
            y = round(clock_hint['y']) + 2
            tip = [x for x in range(frame.width) if frame.getpixel((x, y)) != before.getpixel((x, y))]
            # Sample the high-contrast clock glyphs, excluding the blank clickable margin.
            clock_box = panel()['clock_geometry']
            ink = [x for x in range(round(clock_box['x']), round(clock_box['x'] + clock_box['width']))
                   if any(min(frame.getpixel((x, row))[:3]) > 160 for row in range(5, 23))]
            assert ink and 3 <= len(tip) <= 10, (ink, tip)
            glyph_center = (ink[0] + ink[-1] + 1) / 2
            tip_center = (tip[0] + tip[-1] + 1) / 2
            assert abs(glyph_center - tip_center) <= 1, (glyph_center, tip_center)
            record('date hint points at the visible compact clock', glyph_center=glyph_center, tip_center=tip_center)
        desk.send('click', 1)
        wait(lambda: panel()['notification_center']['native_focused'] and not hint(),
             'the clock still opens notifications and retires the date')
        desk.send('key', 'Escape')
        wait(lambda: not panel()['notification_center']['visible'] and notes()['active'],
             'Escape restores the editor after a clock click')
        if result['clock_rollover']:
            old = panel()['clock']
            deadline = time.monotonic() + 65
            while panel()['clock'] == old:
                assert time.monotonic() < deadline, 'clock did not advance'
                time.sleep(.1)
            record('the clock advanced with the pointer parked after Escape', before=old, after=panel()['clock'])
        check_dismissed_header('clock', 'clock_geometry', panel()['clock_date'])
        record('the compact clock exposes its full date without borrowing editor focus')

    desk.send('mousemove', *point(panel()['notification_button']))
    shown('Notifications')
    desk.send('click', 1)
    wait(lambda: panel()['notification_center']['native_focused'] and not hint(),
         'the notification menu opens and the hint clears')
    desk.send('key', 'Escape')
    wait(lambda: not panel()['notification_center']['visible'] and notes()['active'],
         'closing the notification menu returns focus to the original note')
    check_dismissed_header('notifications', 'notification_button', 'Notifications')
    control_x, control_y = point(panel()['control_button'])
    desk.send('mousemove', control_x, control_y)
    shown('Control Center')
    if 'bundle' not in result and not desk.remote:
        desk.send('click', 1)
        wait(lambda: panel()['control_center']['native_focused'] and not hint(), 'controls replace the hover hint')
        desk.send('key', 'Escape')
        wait(lambda: not panel()['control_center']['visible'] and notes()['active'], 'controls return focus to Notes')
        check_dismissed_header('controls', 'control_button', 'Control Center')
        record('clock, notifications and controls stay clear after Escape until a fresh hover')
        desk.send('key', 'Super_L+F2')
        shown('Desktops menu')
        desk.send('mousemove', *point(panel()['notification_button']))
        shown('Notifications')
        desk.send('key', 'Escape')
        wait(lambda: notes()['active'], 'Escape leaves the menu bar after switching to pointer input')
        check_dismissed_header('pointer-exit', 'notification_button', 'Notifications')
        desk.send('mousemove', control_x, control_y)
        shown('Control Center')
    desk.send('key', 'Super_L+F2')
    shown('Desktops menu')
    desk.send('key', 'Right')
    window_hint = shown('Window menu')
    def keyboard_hint_painted():
        frame = screenshot('keyboard-over-hover.png')
        y = round(window_hint['y']) + 2
        tip = [x for x in range(frame.width) if frame.getpixel((x, y)) != before.getpixel((x, y))]
        center = point(panel()['window_button'])[0]
        # Focus can change the blurred background by one channel level.
        probe = (control_x, 4)
        delta = max(abs(a-b) for a, b in zip(frame.getpixel(probe), before.getpixel(probe)))
        return 3 <= len(tip) <= 10 and abs(sum(tip)/len(tip) - center) <= 1 and delta <= 2
    wait(keyboard_hint_painted, 'only the keyboard target is highlighted and its tip is painted')
    desk.send('mousemove', control_x+3, control_y)
    shown('Control Center')
    desk.send('mousemove', *point(panel()['notification_button']))
    shown('Notifications')
    desk.send('key', 'End')
    shown(panel()['clock_date'])
    desk.send('key', 'Home', 'Right')
    shown('Window menu')
    record('keyboard hints replace a parked pointer and follow fresh pointer motion')
    assert panel()['native_focused'] and desk.state()['dock_keyboard']['panel'] == 'menu_bar'
    desk.send('key', 'Down')
    wait(lambda: panel()['menu']['native_focused'] and panel()['menu']['page'] == 'window' and not hint(),
         'the original Window popup opens from the same keyboard header')
    desk.send('key', 'Escape')
    wait(lambda: not panel()['menu']['visible'] and (panel()['native_focused'] or notes()['active']),
         'the Window popup returns borrowed focus before the next key')
    if panel()['native_focused']:
        desk.send('key', 'Escape')
    wait(lambda: not panel()['menu']['visible'] and notes()['active'],
         'native keyboard focus returns to the original note')
    record('hover and keyboard hints disappear when the corresponding actual menus open')
    check_dismissed_header('parked-notifications', 'notification_button', 'Notifications')

    desk.send('mousemove', *point(panel()['desktop_button']))
    shown('Desktops menu')
    resize(640, 480)
    desk.send('mousemove', *point(panel()['desktop_button']))
    wait(lambda: not hint(), 'wide text headers remove the previous compact hint')
    assert notes()['id'] == note['id']
    record('enlarging the output retires the hint when the original header gains a visible text label')
    if 'clock' in boxes:
        resize(960, 540)
        wide = wait(lambda: p if not (p := panel())['compact'] and p['clock_geometry']['x'] > 720 else None,
                    'the wide clock restores its date')
        desk.send('mousemove', *point(wide['clock_geometry']))
        value = wait(lambda: h if (h := hint()).get('text') == wide['clock_date'] else None,
                     'the wide clock shows the localized date')
        assert 0 <= value['x'] < value['x'] + value['width'] <= 960
        assert notes()['active'] and not value['focused']
        assert panel()['clock_geometry'] == wide['clock_geometry']
        if 'bundle' not in result:
            assert value['x'] + value['width'] - shadow == 955, value
        screenshot('clock-date-wide.png')
        desk.send('mousemove', 4, 105)
        wait(lambda: not hint(), 'leaving the wide clock retires its date')
        record('wide clock stays in place through hover and leaves Notes focused')
        if 'bundle' not in result and not desk.remote:
            for scale in (1, 1.25, 2):
                width, height = 960, 540
                if scale != 1:
                    change = desk.control.request('configure_output', width=width, height=height, scale=scale)
                    assert change['status'] == 'accepted', change
                    wait(lambda: desk.state()['outputs'][0]['presented_configuration_id'] == change['configuration_id'],
                         'the compositor presents the scaled panel')
                wait(lambda: panel()['width'] == width, 'the panel follows the new output')
                clock_box = panel()['clock_geometry']
                desk.send('mousemove', *(round(v * scale) for v in point(clock_box)))
                wait(lambda: hint().get('text') == wide['clock_date'], 'the scaled clock shows its date')

                def highlight():
                    frame = screenshot(f'clock-highlight-{scale}.png').convert('L')
                    if frame.size != (round(width * scale), round(height * scale)):
                        return None
                    start = round(clock_box['x'] * scale)
                    end = round((clock_box['x'] + clock_box['width']) * scale)
                    ink = [x for x in range(start, end)
                           if any(frame.getpixel((x, y)) > 160 for y in range(round(6 * scale), round(22 * scale)))]
                    if not ink:
                        return None
                    # The glass outline is brightest on each side above the text.
                    y = round(4 * scale)
                    row = [frame.getpixel((x, y)) for x in range(start, frame.width)]
                    half = len(row) // 2
                    if min(max(row[:half]), max(row[half:])) < 60:
                        return None
                    left = start + row.index(max(row[:half]))
                    right = start + row.index(max(row[half:]), half)
                    return ((ink[0]+ink[-1]+1)/(2*scale), (left+right+1)/(2*scale))

                ink_x, face_x = wait(highlight, 'the clock and glass outline are painted')
                assert abs(ink_x - face_x) <= 1.5, (scale, ink_x, face_x)
                record(f'clock highlight centers on visible text at {scale}x', ink_x=ink_x, face_x=face_x)
                desk.send('mousemove', 4, 105)
                wait(lambda: not hint(), 'leaving the clock clears its hint')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--compact-menus', action='store_true', help='exercise menu geometry and actions on a compact dual output')
    mode.add_argument('--long-desktop-labels', action='store_true', help='verify long desktop labels in the compact right Dock menu')
    mode.add_argument('--dock-recovery', action='store_true', help='replace Shell while confirming in a compact right Dock menu')
    mode.add_argument('--live-resize', action='store_true', help='keep each top menu open during single-output resizing')
    mode.add_argument('--held-resize', action='store_true', help='resize both top menus with a real confirmation held')
    mode.add_argument('--header-hints', action='store_true', help='check hover and keyboard labels for icon-only menu headers')
    parser.add_argument('--clock-rollover', action='store_true', help='keep the pointer on the dismissed clock through a minute change')
    parser.add_argument('--solid-hints', action='store_true', help='exercise header hints with opaque popup faces')
    mode.add_argument('--keyboard-pages', action='store_true', help='page both top menus and cancel held confirmations')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.clock_rollover and (not args.header_hints or args.remote_input or args.installed_bundle):
        parser.error('--clock-rollover requires local source --header-hints')
    if args.solid_hints and not args.header_hints:
        parser.error("--solid-hints requires --header-hints")
    base = ROOT/'.local/verification'/f'overview-menu-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    product, manifest, launch = ROOT, None, helpers.launch
    if args.installed_bundle:
        product, manifest, launch = helpers.installed_launch(*args.installed_bundle)
    sources = [Path(__file__), *[ROOT/'shell'/name for name in ('WorkspaceMenu.qml', 'TopPanel.qml',
               'Shell.qml', 'WindowMenuContent.qml', 'PanelSymbol.qml', 'MenuActionButton.qml', 'main.py', 'workspace_actions.py',
               'popup_authority.py')],
               ROOT/'ui/tokens.json', ROOT/'tests/clients/atspi_probe.py',
               ROOT/'tests/clients/dock_thumbnail_probe.py', *[ROOT/'scripts'/name for name in
               ('verify-overview-accessibility.py', 'verify-window-overview.py', 'verify-session-profile.py',
                'verify-shell-accessibility.py', 'validation_dock.py', 'validation_remote.py',
                'validation_shell_supervision.py', 'capture.py')],
               *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    if not manifest:
        sources.extend([ROOT/'shell/PanelClock.qml', ROOT/'shell/PopupBackdrop.qml',
                        ROOT/'shell/SymbolShape.qml', ROOT/'shell/WorkspaceSymbol.qml', ROOT/'shell/SystemMenuSymbol.qml'])
    if (product/'shell/MenuNameJump.qml').is_file():
        sources.extend([ROOT/'shell/MenuNameJump.qml', ROOT/'ui/Luma/NameJump.qml'])
    product_sources = {'shell', 'crates', 'ui'}
    source_sha256 = {}
    for path in sources:
        relative = path.relative_to(ROOT)
        live_source = product/relative if relative.parts[0] in product_sources else path
        if manifest and relative == Path("shell/PanelSymbol.qml") and not live_source.exists():
            continue  # Older bundles predate the shared menu symbols.
        source_sha256[str(relative)] = hashlib.sha256(live_source.read_bytes()).hexdigest()
    result = dict(passed=False, checks=[], remote=args.remote_input, compact_menus=args.compact_menus,
                  window_page_width=360 if manifest and 'windowPageWidth' not in
                                    (product/'shell/Shell.qml').read_text() else 280,
                  legacy_window_outline=bool(manifest and 'PanelSymbol {' not in
                                             (product/'shell/WindowMenuContent.qml').read_text()),
                  long_desktop_labels=args.long_desktop_labels,
                  dock_recovery=args.dock_recovery,
                  live_resize=args.live_resize, held_resize=args.held_resize,
                  keyboard_pages=args.keyboard_pages, header_hints=args.header_hints, solid_hints=args.solid_hints,
                  clock_rollover=args.clock_rollover, source_sha256=source_sha256)

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in references]
    try:
        flags = ('--profile', manifest['profile'] if manifest else args.profile)
        if manifest:
            result['bundle'] = {key: manifest[key] for key in ('name', 'commit', 'profile', 'payload')}
        if args.header_hints and not manifest and not args.remote_input:
            flags += ('--max-output-size', '3200x2400')
        if args.compact_menus or args.dock_recovery or args.long_desktop_labels:
            flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
        profile = base/'profile'
        if args.live_resize or args.held_resize or args.solid_hints:
            # This check compares the outer gutter to the exact panel token.
            # First-login glass blends with wallpaper and is covered by dock-defaults.
            SessionProfile(profile).close()
            (profile/'config/luma').mkdir(mode=0o700, exist_ok=True)
            write_private_json(profile/'config/luma/appearance.json',
                               dict(version=1, scheme='light', translucent_popups=False,
                                    translucent_menu_bar=args.solid_hints))
        if args.long_desktop_labels:
            SessionProfile(profile).close()
            (profile/'config/luma').mkdir(mode=0o700)
            write_private_json(profile/'config/luma/appearance.json',
                               dict(version=1, scheme='light', dock_size='large', dock_position='right'))
            write_private_json(profile/'state/workspaces.json',
                               dict(version=1, active=1, ids=[1, *LONG_DESKTOPS], next=LONG_DESKTOPS[-1]+1))
        with launch(run, home, profile, remote=args.remote_input, demo=args.dock_recovery or args.header_hints,
                    extra_args=flags, extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (process, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                uses_a11y = args.long_desktop_labels or not (
                    remote or args.dock_recovery or args.live_resize or args.held_resize or args.keyboard_pages
                    or args.header_hints)
                a11y = Accessibility(session, run) if uses_a11y else None
                try:
                    if a11y:
                        wait(lambda: a11y.request('locate'), 'actual Shell AT-SPI registration')
                    if args.compact_menus or args.dock_recovery or args.long_desktop_labels:
                        exercise_compact_menus(desk, record, result, profile,
                                               recovery=args.dock_recovery, long_labels=args.long_desktop_labels, a11y=a11y)
                    elif args.live_resize or args.held_resize:
                        exercise_live_resize(desk, record, result, held_confirmation=args.held_resize)
                    elif args.keyboard_pages:
                        exercise_keyboard_pages(desk, record, result)
                    elif args.header_hints:
                        exercise_header_hints(desk, record, result)
                    else:
                        exercise(desk, a11y, record)
                finally:
                    if a11y:
                        a11y.close()
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in references] == original
        record('the private session exits with the reference display intact')
        result['passed'] = True
    finally:
        if manifest:
            record_bundle_seal(result, *args.installed_bundle, product, manifest)
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)
    if not result['passed']:
        raise SystemExit(result.get('seal_error', 'Installed bundle changed during verification'))


if __name__ == '__main__':
    main()
