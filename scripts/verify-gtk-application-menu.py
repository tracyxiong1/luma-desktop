#!/usr/bin/env python3
"""Exercise GTK's actual per-window Gio menubar in an isolated Luma desktop."""
import argparse
from contextlib import closing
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
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
COMPAT = ROOT/'.local/compat/usr/lib'


def exercise_compact_panel(desk, panel, window, exporter_action, record, result):
    def bar():
        return next((row for row in desk.state()['windows'] if row.get('shell_panel') == 'menu_bar'
                     and row['mapped'] and row['buffer']), None)

    def resize(canvas_width, height):
        # The private host can go smaller than the browser's dual-output minimum.
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                        str(canvas_width), str(height)], env=desk.env, check=True, timeout=5)
        width = canvas_width // 2
        wait(lambda: (top := bar()) and top['buffer']['width'] == width and panel().get('width') == width,
             'the top bar presents at the requested primary width')

    def headers_fit():
        snapshot = panel()
        headers = {key: snapshot[key+'_button'] for key in ('desktop', 'window', 'control', 'notification')}
        headers['application'] = snapshot['application_menu']['button']
        headers['clock'] = snapshot['clock_geometry']
        headers['title'] = snapshot['application_geometry']
        result['last_headers'] = dict(width=snapshot['width'], boxes=headers, name=snapshot['name'],
                                     title_truncated=snapshot['truncated'])
        assert snapshot['application_menu']['visible'] and snapshot['clock']
        title, app = headers['title'], headers['application']
        assert app['x'] < headers['desktop']['x']
        assert headers['notification']['x'] < headers['control']['x'] < headers['clock']['x']
        targets = dict(headers)
        for index, root in enumerate(snapshot['application_menu']['headers']):
            targets[f'root{index}'] = root
        if snapshot['width'] >= 600 or 'installed_bundle' not in result:
            # Compact layouts also use the title as the menu target.
            assert snapshot['application_menu']['label'] == snapshot['name'], snapshot['application_menu']['label']
            assert app['x'] <= title['x'] and title['width'] > 0
            assert title['x'] + title['width'] <= app['x'] + app['width']
            del targets['title']
        else:
            assert title['x'] < app['x']
        previous_edge = 0
        for bounds in sorted(targets.values(), key=lambda rect: rect['x']):
            assert previous_edge <= bounds['x'] and bounds['width'] > 0, headers
            previous_edge = bounds['x'] + bounds['width']
        assert previous_edge <= snapshot['width'], result['last_headers']

    def original_focused():
        return next((row for row in desk.state()['windows'] if row['id'] == window['id'] and row['active']), None)

    def confirm_popup(state, open_key, focus_key):
        wait(lambda: panel()[state][open_key] and panel()[state][focus_key], 'the selected popup receives real focus')
        def presented():
            bounds = desk.control.request('metrics').get('shell_popup_geometry')
            return bounds if bounds and bounds['width'] > 0 and bounds['height'] > 0 else None
        bounds = wait(presented, 'the native popup commits a nonempty geometry')
        result['popup_bounds'].append(bounds)
        output = desk.state()['outputs'][0]
        assert 0 <= bounds['x'] <= output['width'] - bounds['width'], bounds
        assert 0 <= bounds['y'] <= output['height'] - bounds['height'], bounds
        desk.send('key', 'Escape')
        wait(lambda: not panel()[state][open_key], 'Escape closes the actual popup')
        if desk.state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
        wait(original_focused, 'the original GTK window receives focus again')

    resize(640, 480)
    if not desk.remote:
        screenshot = desk.run/'compact-panel.png'
        capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
        result['compact_screenshot'] = str(screenshot.relative_to(ROOT))
    headers_fit()
    result['compact_headers'] = result['last_headers']
    title = result['compact_headers']['boxes']['title']
    assert not result['compact_headers']['title_truncated'], result['compact_headers']
    if 'installed_bundle' in result:
        assert title['width'] >= 100, result['compact_headers']
    else:
        # The name is now the clickable label. Spare room belongs after Window.
        assert title['width'] + 6 == result['compact_headers']['boxes']['application']['width']
        assert not panel()['application_menu']['headers']
    assert panel()['application_menu']['label_fits'], 'the application menu label fits its natural text width'
    record('the full current app name, all menu headers and the clock fit the 320-pixel primary output')
    accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
    result['popup_bounds'] = []
    with closing(accessibility(desk.session, desk.run)) as actor:
        wait(lambda: actor.request('locate'), 'the actual Shell accessibility bus')
        for name in ('Desktops menu', 'Window menu', 'Control Center', 'Notifications', 'Application Menu'):
            actor.node(name, 'push button')
        record('all compact menu headers retain their full AT-SPI names')
        desk.send('key', 'Super_L+F2')
        actor.node('Desktops menu', 'push button', focused=True)
        entry = desk.state()['dock_keyboard']
        desk.send('key', 'Home')
        actor.node('Application Menu', 'push button', focused=True)
        wait(lambda: panel()['selected_menu'] == 'application', 'the live menu bar selects the first header')
        if not desk.remote and 'installed_bundle' not in result:
            resize(448, 480)
            compact = panel()
            clock = compact['clock_geometry']
            assert clock['x'] + clock['width'] <= compact['width'], clock
            assert compact['truncated']
            wait(lambda: panel()['header_hint'].get('text') == compact['name'],
                 'keyboard selection reveals the truncated application name')
            desk.send('key', 'Right')
            wait(lambda: panel()['header_hint'].get('text') == 'Desktops menu', 'the keyboard hint follows focus')
            button = compact['application_menu']['button']
            desk.send('mousemove', round(button['x'] + button['width']/2), 14)
            wait(lambda: panel()['header_hint'].get('text') == compact['name'],
                 'pointer motion returns the full application name')
            def painted_name():
                frame = capture(desk.session['display'], desk.session['xauthority'], desk.run/'narrow-title.png',
                                desk.session['host_window'])
                return frame.crop((15, 42, 85, 59)).convert('L').getextrema()[0] < 100

            wait(painted_name, 'the full title appears above the GTK toolbar')
            desk.send('key', 'Home')
            resize(640, 480)
            wait(lambda: not panel()['header_hint'], 'the full title retires the hint')
            record('the application title yields to the clock and exposes its full name by keyboard and hover')
        desk.send('key', 'End')
        wait(lambda: panel()['clock_geometry']['focused'], 'End reaches the last visible header')
        desk.send('key', 'Left')
        actor.node('Control Center', 'push button', focused=True)
        desk.send('key', 'Home')
        desk.send('key', 'Right')
        actor.node('Desktops menu', 'push button', focused=True)
        focus = desk.state()['dock_keyboard']
        assert focus['generation'] == entry['generation'] and focus['return_window'] == window['id']
        assert not desk.control.request('metrics')['shell_popup_geometry']
        desk.send('key', 'Home')
        actor.node('Application Menu', 'push button', focused=True)
        exporter_action('show-menu', 'false')
        wait(lambda: not panel()['application_menu']['visible'], 'the exporter withdraws the first header')
        actor.node('Control Center', 'push button', focused=True)
        if 'installed_bundle' not in result:
            original = result['compact_headers']['boxes']
            def stationary():
                top = panel()
                return (top['application_geometry']['x'] == original['title']['x']
                        and top['desktop_button']['x'] == original['desktop']['x']
                        and top['window_button']['x'] == original['window']['x'])
            wait(stationary, 'withdrawing the compact menu preserves all three title positions')
        desk.send('key', 'Home')
        actor.node('Desktops menu', 'push button', focused=True)
        desk.send('key', 'End')
        wait(lambda: panel()['clock_geometry']['focused'], 'End reaches the last visible header')
        desk.send('key', 'Left')
        actor.node('Control Center', 'push button', focused=True)
        exporter_action('show-menu', 'true')
        wait(lambda: panel()['application_menu']['visible'], 'the same exporter restores its header')
        if 'installed_bundle' not in result:
            wait(stationary, 'restoring the compact menu preserves all three title positions')
            record('application, Spaces and Window stay aligned across menu withdrawal and restoration')
        actor.node('Control Center', 'push button', focused=True)
        desk.send('key', 'Home')
        actor.node('Application Menu', 'push button', focused=True)
        assert desk.state()['dock_keyboard']['generation'] == entry['generation']
        assert panel()['application_menu']['instantiated'] is False
        actor.press('Application Menu', 'push button')
        if desk.remote:
            wait(lambda: (SESSION['read'](desk.run/'shell-state.json')['popup_authority']['last'] or {})
                 .get('reason') == 'native_accessibility_unavailable',
                 'remote sessions reject native AT-SPI popup activation')
            assert not panel()['application_menu']['opened']
            desk.send('key', 'Return')
        wait(lambda: panel()['application_menu']['opened'], 'the focused application opens its first popup')
        assert panel()['application_menu']['instantiated'] is True
        confirm_popup('application_menu', 'opened', 'focused')
    record('Home and End survive header withdrawal and the first popup respects the session input mode')

    if not desk.remote and 'installed_bundle' not in result:
        resize(448, 480)
        title_button = panel()['application_menu']['button']
        title_x = round(title_button['x'] + title_button['width']/2)
        desk.send('mousemove', 120, 100, 'mousemove', title_x, 14)
        wait(lambda: panel()['header_hint'].get('text') == compact['name'], 'the title receives pointer hover')
        desk.send('click', 1)
        wait(lambda: panel()['application_menu']['focused'], 'click opens the narrow application menu')
        assert not panel()['header_hint']
        confirm_popup('application_menu', 'opened', 'focused')
        time.sleep(.8)
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'after-dismiss.png',
                desk.session['host_window'])
        assert not panel()['header_hint'], panel()['header_hint']
        desk.send('mousemove', 120, 100)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == window['id'], 'the pointer leaves the bar')
        desk.send('mousemove', title_x, 14)
        wait(lambda: panel()['header_hint'].get('text') == panel()['name'], 'fresh hover restores the name')
        desk.send('mousemove', 120, 100)
        wait(lambda: not panel()['header_hint'], 'leaving the title clears the name')
        desk.send('mousemove', title_x, 14, 'mousemove', 120, 100)
        time.sleep(.8)
        assert not panel()['header_hint']
        resize(640, 480)
        record('closing the application menu and quickly crossing its title leave no stale hints')

    menus = ('desktops', 'window', 'notifications', 'controls', 'clock', 'application')
    for index, name in enumerate(menus):
        desk.send('key', 'Super_L+F2')
        wait(lambda: panel().get('desktop_focused'), 'Super+F2 focuses the original top bar')
        for selected in menus[1:index+1]:
            desk.send('key', 'Right')
            wait(lambda: panel().get('selected_menu') == selected, 'focus follows the real top bar item')
        key = 'Return' if index % 2 == 0 else 'KP_Enter'
        desk.send('key', key)
        if name in ('desktops', 'window'):
            wait(lambda: panel()['menu']['page'] == name, 'the selected menu page is displayed')
            confirm_popup('menu', 'visible', 'native_focused')
        elif name == 'application':
            confirm_popup('application_menu', 'opened', 'focused')
        else:
            confirm_popup('control_center' if name == 'controls' else 'notification_center', 'visible', 'native_focused')
        record(f'{key} opens {name} inside the primary output and restores the original app')

    for state in ('desktop', 'window', 'control', 'notification', 'application'):
        info = panel()
        box = info['application_menu']['button'] if state == 'application' else info[state+'_button']
        desk.click(bar(), box)
        if state in ('desktop', 'window'):
            page = 'desktops' if state == 'desktop' else 'window'
            wait(lambda: panel()['menu']['page'] == page, 'the clicked header opens its original menu page')
            confirm_popup('menu', 'visible', 'native_focused')
        elif state == 'application':
            confirm_popup('application_menu', 'opened', 'focused')
        else:
            confirm_popup(state+'_center', 'visible', 'native_focused')
        record(f'the original {state} header remains a usable pointer target')

    if 'installed_bundle' not in result:
        resize(960, 600)
        headers_fit()
        title = panel()['application_geometry']
        assert not panel()['truncated']
        roots = panel()['application_menu']['headers']
        result['medium_roots'] = roots
        assert roots
        root = roots[0]
        desk.send('mousemove', round(root['x'] + root['width']/2), 0, 'click', 1)
        wait(lambda: panel()['application_menu']['title'] == root['label'], 'direct menu page at 480px')
        confirm_popup('application_menu', 'opened', 'focused')
        record('the first exported menu opens directly from the top edge at 480px')
        desk.send('mousemove', round(title['x'] + title['width']/2), 0, 'click', 1)
        confirm_popup('application_menu', 'opened', 'focused')
        record('clicking the bold title at the top edge opens the 480px application menu')

    resize(1280, 800)
    headers_fit()
    record('the same panel restores its wide layout and preserves the complete set of headers')


def exercise(desk, session, record, xwayland, compact_result=None, check_glass=False, switch_cycles=1, high_contrast=False):
    def panel():
        return SESSION['read'](desk.run/'shell-state.json').get('top_panel', {})

    def menu():
        return panel().get('application_menu', {})

    initial_title = 'Luma X11 Probe' if xwayland else 'Luma GTK Probe'
    window = wait(lambda: next((w for w in desk.state()['windows']
                                if w['mapped'] and w.get('gtk_menu') and w['title'] == initial_title), None),
                  'the real GTK application exports its window menu')
    assert window['backend'] == ('x11' if xwayland else 'wayland')
    if xwayland:
        assert window['x11_owner']['pid'] == session['x11_pid']
    notes = wait(lambda: next((w for w in desk.state()['windows']
                               if w['title'] == 'Luma Notes' and w['mapped'] and w['buffer']), None),
                 'the Notes window is ready as a focus target')
    if not any(w['id'] == window['id'] and w['active'] for w in desk.state()['windows']):
        activate_window(desk.control, desk.run, window['id'], desk.send)

    def finish_action():
        rows = menu().get('entries', [])
        if len(rows) == 1 and rows[0]['kind'] == 'submenu':
            tools = rows[0]['children']
            if len(tools) == 2 and tools[1]['kind'] == 'submenu':
                return tools[1]['children'][0]
        return None

    assert wait(finish_action, 'Shell obtains the nested Gio actions') == {
        'kind': 'action', 'label': 'Finish Sample', 'enabled': False, 'action': 1,
    }
    assert menu()['window'] == str(window['id'])
    assert menu()['visible'] and menu()['instantiated'] is False and not menu()['opened']
    record('the exported menu header is visible before its popup is created')
    record('the actual GTK window supplies the original hierarchy and the real disabled action state')
    endpoint = dict(window['gtk_menu'], pid=os.getpid())
    env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
               PYTHONPATH=str(COMPAT/'python3/dist-packages'),
               GI_TYPELIB_PATH=str(COMPAT/'x86_64-linux-gnu/girepository-1.0'),
               LD_LIBRARY_PATH=str(COMPAT/'x86_64-linux-gnu'))

    def exporter_action(name, *parameters):
        subprocess.run(['/usr/bin/python3', '-c', """
import sys
from gi.repository import Gio, GLib
bus = Gio.bus_get_sync(Gio.BusType.SESSION)
parameters = [GLib.Variant('b', value == 'true') for value in sys.argv[4:]]
bus.call_sync(sys.argv[1], sys.argv[2], 'org.gtk.Actions', 'Activate',
              GLib.Variant('(sava{sv})', (sys.argv[3], parameters, {})),
              GLib.VariantType.new('()'), Gio.DBusCallFlags.NONE, 1000, None)
""", endpoint['bus'], endpoint['window_actions'], name, *parameters], env=env, check=True, timeout=5)

    if check_glass:
        header = wait(lambda: next((h for h in menu()['headers'] if h['label'] == 'Tools'), None),
                      'Tools appears in the menu bar')
        x, y, w, h = (round(header[k]) for k in ('x', 'y', 'width', 'height'))

        def sample(name, low, high):
            def matches():
                frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                crop = frame.crop((x, y, x+w, y+h)).convert('L')
                peak = crop.getextrema()[1]
                if 100 <= crop.getpixel((2, h//2)) <= 120 and low <= peak <= high:
                    frame.save(desk.run/(name+'.png'))
                    return peak
            return wait(matches, name)

        sample('tools-enabled', 245, 255)
        exporter_action('toggle-tools')
        wait(lambda: not menu()['entries'][0]['enabled'], 'Tools becomes unavailable')
        sample('tools-disabled', 195, 230)
        exporter_action('toggle-tools')
        wait(lambda: menu()['entries'][0]['enabled'], 'Tools becomes available')
        sample('tools-restored', 245, 255)
        record('disabled Tools remains legible and visibly dimmer on glass over white')

    if compact_result is not None:
        exercise_compact_panel(desk, panel, window, exporter_action, record, compact_result)
        return

    rejected = subprocess.run(['/usr/bin/python3', str(ROOT/'scripts/gtk_menu_worker.py'), json.dumps(endpoint)],
                              env=env, capture_output=True, timeout=5)
    assert rejected.returncode == 2 and not rejected.stdout, rejected.stderr
    record('a different process cannot bind the GTK window to the real exporter bus name')
    if xwayland:
        owner = window['x11_owner']
        stale = dict(endpoint, pid=owner['pid'], start_ticks=str(int(owner['start_ticks'])+1))
        rejected = subprocess.run(['/usr/bin/python3', str(ROOT/'scripts/gtk_menu_worker.py'), json.dumps(stale)],
                                  env=env, capture_output=True, timeout=5)
        assert rejected.returncode == 2 and not rejected.stdout, rejected.stderr
        record('the real D-Bus PID must also match the original XRes process start time')

        def property_command(*args):
            x11_env = dict(os.environ, DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
            return subprocess.check_output(['xprop', '-id', str(window['x11_id']), *args],
                                           env=x11_env, timeout=5, text=True)

        # Exercise an ordinary property update on the owned GTK test window.
        property_command('-f', '_NET_WM_PID', '32c', '-set', '_NET_WM_PID', str(os.getpid()))
        claimed = wait(lambda: next((w for w in desk.state()['windows']
                                     if w['id'] == window['id'] and w['pid'] == os.getpid()), None),
                       'the X11 PID property really changed')
        assert claimed['x11_owner'] == owner and finish_action()
        record('a changed client PID property leaves the XRes-verified menu identity intact')

    def focus_menu_header():
        if not panel().get('native_focused'):
            desk.send('key', 'Super_L+F2')
            wait(lambda: panel().get('native_focused') and panel().get('desktop_focused'), 'panel keyboard entry')
        if panel().get('selected_menu') != 'application':
            desk.send('key', 'Home')
        wait(lambda: panel().get('selected_menu') == 'application', 'application menu button selected')

    def open_menu():
        focus_menu_header()
        desk.send('key', 'Return')
        wait(lambda: menu().get('opened') and menu().get('focused'), 'Return opens the focused application menu')

    def pointer_open():
        wait(lambda: not menu().get('opened'), 'previous popup is closed')
        bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')
        desk.click(bar, menu()['button'])
        wait(lambda: menu().get('opened') and menu().get('focused'), 'pointer opens the focused application menu')

    def level(depth, title):
        wait(lambda: menu().get('opened') and menu().get('depth') == depth and menu().get('title') == title,
             'original submenu level '+str(depth))

    def advanced():
        level(0, '')
        desk.send('key', 'Right')
        level(1, 'Tools')
        desk.send('key', 'Down')
        wait(lambda: menu().get('selection') == 1, 'Advanced selected')
        desk.send('key', 'Right')
        level(2, 'Advanced')

    open_menu()
    assert menu()['instantiated'] is True and menu()['opening'] and menu()['window'] == str(window['id'])
    if panel()['width'] >= 720:
        view = panel()
        header = view['application_menu']
        assert header['label'] == view['name'] and header['label']
        title, box = view['application_geometry'], header['button']
        assert box['x'] <= title['x'] < title['x'] + title['width'] <= box['x'] + box['width']
        wait(lambda: (popup := desk.control.request('metrics').get('shell_popup_geometry'))
             and popup['x'] == round(box['x']), 'popup stays within the output')
        capture(session['display'], session['xauthority'], desk.run/'named-menu.png', session['host_window'])
        record('the application name is the menu button and its popup stays on screen')
    record('the first keyboard open creates a native popup for the original GTK window')
    advanced()
    desk.send('key', 'Return')
    level(2, 'Advanced')
    assert any(w['id'] == window['id'] and w['title'] == initial_title for w in desk.state()['windows'])
    desk.send('key', 'Left')
    level(1, 'Tools')
    wait(lambda: menu().get('selection') == 1, 'the original submenu is reselected on return')
    record('keyboard opens nested pages, skips a disabled action and restores the parent selection')

    desk.send('key', 'Up', 'Return')
    wait(lambda: any(w['id'] == window['id'] and w['title'] == 'GTK menu applied sample-target'
                     for w in desk.state()['windows']), 'original GTK window receives its typed parameter')
    wait(lambda: (row := finish_action()) and row['enabled'], 'action enabled signal updates the menu')
    record('keyboard invokes the original typed GAction and the enabled state updates from the exporter')

    if panel()['width'] >= 970:
        bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')
        tools = next(header for header in menu()['headers'] if header['label'] == 'Tools')
        assert menu()['button']['x'] + menu()['button']['width'] <= tools['x']
        assert tools['x'] + tools['width'] <= panel()['desktop_button']['x']
        desk.click(bar, tools)
        level(1, 'Tools')
        wait(lambda: menu()['focused'] and menu()['selection'] == 0, 'Tools owns native focus')
        wait(lambda: (bounds := desk.control.request('metrics').get('shell_popup_geometry'))
             and bounds['x'] == round(tools['x']) and bounds['height'] == 76, 'direct menu omits the duplicate heading')
        capture(session['display'], session['xauthority'], desk.run/'tools-menu.png', session['host_window'])
        bounds = desk.control.request('metrics')['shell_popup_geometry']
        scale = desk.state()['outputs'][0]['scale']
        opening = menu()['opening']
        desk.send('mousemove', round((bounds['x'] + 180)*scale), round((bounds['y'] + 54)*scale))
        level(2, 'Advanced')
        def expanded():
            popup = desk.control.request('metrics').get('shell_popup_geometry')
            return popup if popup and popup['width'] == 2*bounds['width'] and popup['x'] == bounds['x'] else None
        child = wait(expanded, 'Advanced opens alongside Tools')
        assert menu()['opening'] == opening
        def painted_arrow():
            frame = capture(session['display'], session['xauthority'], desk.run/'tools-cascade.png', session['host_window'])
            cx, cy = child['x'] + bounds['width'] - 16, child['y'] + 54
            # Popup geometry can precede presentation of the second column.
            for dx in (-40, 180):
                r, _, b = frame.getpixel((round((cx+dx)*scale), round(cy*scale)))[:3]
                if b-r <= 100:
                    return False
            if high_contrast:
                # Sample the middle of each inset stroke, away from text.
                # The parent retains its solid fill while only the child has focus.
                for dy in (-12, 12):
                    parent = frame.getpixel((round((cx-40)*scale), round((cy+dy)*scale)))[:3]
                    active = frame.getpixel((round((cx+180)*scale), round((cy+dy)*scale)))[:3]
                    if parent[2] - parent[0] <= 100 or min(active) < 230:
                        return False
            box = tuple(round(v*scale) for v in (cx-8, cy-8, cx+8, cy+8))
            red = frame.crop(box).getchannel('R')
            mark = red.point(lambda v: 255 if v > 140 else 0).getbbox()
            return (mark and mark[2]-mark[0] >= 5*scale and mark[3]-mark[1] >= 8*scale
                    and abs(mark[1]+mark[3]-red.height) <= 3*scale and mark[2] < red.width)
        wait(painted_arrow, 'selected submenu arrow is centered and visible')
        record(f'Advanced disclosure aligns with the selected row at {scale}x')
        desk.send('mousemove', round((bounds['x'] + 100)*scale), round((bounds['y'] + 22)*scale))
        level(1, 'Tools')
        wait(lambda: menu()['selection'] == 0, 'pointer restores Apply Sample in the parent')
        desk.send('mousemove', round((bounds['x'] + 180)*scale), round((bounds['y'] + 54)*scale))
        level(2, 'Advanced')
        child = wait(expanded, 'returning to Advanced restores the second column')
        assert menu()['opening'] == opening
        record('hover opens Advanced beside Tools and returns to its parent in the original popup')
    else:
        pointer_open()
        advanced()
    if panel()['width'] >= 970:
        desk.send('mousemove', round((child['x'] + bounds['width'] + 80)*scale),
                  round((child['y'] + 54)*scale), 'click', 1)
    else:
        desk.send('key', 'Return')
    wait(lambda: any(w['id'] == window['id'] and w['title'] == 'GTK menu finished 1'
                     for w in desk.state()['windows']), 'newly enabled action actually executes')
    record('the pointer opens the application menu and the newly enabled action can be selected')

    # Exercise fresh presses across repeated popup teardown and Dock focus changes.
    routes = [False, True] if panel()['width'] >= 970 else [False]

    def click_across_close(*args):
        if args[-2:] != ('click', 1):
            return desk.send(*args)
        desk.send(*args[:-2], 'mousedown', 1)
        try:
            wait(lambda: not menu().get('opened'), 'the menu closes before releasing the Dock button')
            assert not any(w['id'] == notes['id'] and w['active'] for w in desk.state()['windows'])
        finally:
            desk.send('mouseup', 1)

    for index, direct in enumerate(routes * switch_cycles):
        split = (index // len(routes)) % 2 == 1
        if direct:
            desk.click(bar, next(header for header in menu()['headers'] if header['label'] == 'Tools'))
            level(1, 'Tools')
            desk.send('key', 'Down', 'Right')
            level(2, 'Advanced')
        else:
            pointer_open()
            advanced()
        desk.send('keydown', 'Return')
        try:
            assert menu()['opened']
            activate_window(desk.control, desk.run, notes['id'], click_across_close if split else desk.send)
        finally:
            desk.send('keyup', 'Return')
        wait(lambda: not menu().get('visible') and not menu().get('opened') and menu().get('window') == '',
             'GTK actions withdraw as focus moves to an unsupported window')
        assert any(w['id'] == window['id'] and w['title'] == 'GTK menu finished 1' for w in desk.state()['windows'])
        record('switching windows revokes the held action from '+('Tools' if direct else 'the application menu')
               + (' with a held Dock press' if split else ''))

        activate_window(desk.control, desk.run, window['id'], desk.send)
        wait(finish_action, 'the GTK window advertises its menu again')

    pointer_open()
    advanced()
    desk.send('keydown', 'Return')
    try:
        exporter_action('revise-menu')
        wait(lambda: not menu().get('opened') and (row := finish_action())
             and row['label'] == 'Replacement Sample', 'exporter structural change retires the popup')
    finally:
        desk.send('keyup', 'Return')
    assert any(w['id'] == window['id'] and w['title'] == 'GTK menu finished 1' for w in desk.state()['windows'])
    pointer_open()
    advanced()
    desk.send('key', 'Return')
    wait(lambda: any(w['id'] == window['id'] and w['title'] == 'GTK menu finished 2'
                     for w in desk.state()['windows']), 'the replacement submenu action remains usable')
    record('a live structure change cancels a held action and the reopened menu dispatches the replacement')

    if xwayland:
        pointer_open()
        advanced()
        desk.send('keydown', 'Return')
        try:
            property_command('-remove', '_GTK_UNIQUE_BUS_NAME')
            wait(lambda: not menu().get('opened') and not menu().get('visible'),
                 'withdrawing the X11 property closes the original popup')
        finally:
            desk.send('keyup', 'Return')
        assert any(w['id'] == window['id'] and w['title'] == 'GTK menu finished 2' for w in desk.state()['windows'])
        property_command('-f', '_GTK_UNIQUE_BUS_NAME', '8u', '-set', '_GTK_UNIQUE_BUS_NAME', endpoint['bus'])
        wait(finish_action, 'the restored property republishes the original menu')
        pointer_open()
        advanced()
        desk.send('key', 'Return')
        wait(lambda: any(w['id'] == window['id'] and w['title'] == 'GTK menu finished 3'
                         for w in desk.state()['windows']), 'the restored endpoint accepts fresh input')
        record('removing an X11 address cancels the held action and restoring it allows a fresh activation')

    expected_title = 'GTK menu finished 3' if xwayland else 'GTK menu finished 2'
    fixture = 'x11' if xwayland else 'gtk'
    geometry = desk.run/f'{fixture}-geometry.json'
    state_log = desk.run/f'{fixture}-state.json'
    x, y, width, height = wait(lambda: SESSION['read'](geometry).get('entry'), 'original GTK editor geometry')
    original = next(w for w in desk.state()['windows'] if w['id']==window['id'])
    desk.click(original, dict(x=x, y=y, width=width, height=height))
    desk.send('key', 'ctrl+a', 'type', '--clearmodifiers', '--', 'continues')
    text = 'continues'
    wait(lambda: SESSION['read'](state_log).get('text')==text, 'original GTK editor receives the baseline text')
    for popup_open in (False, True):
        if popup_open:
            open_menu()
            advanced()
            desk.send('keydown', 'Return')
        else:
            focus_menu_header()
        borrow = desk.state()['dock_keyboard']
        try:
            exporter_action('show-menu', 'false')
            wait(lambda: not menu()['visible'] and not menu()['opened'], 'the exporter withdraws its last menu')
            wait(lambda: panel()['native_focused'] and panel()['control_button']['focused'],
                 'the previous visible header receives actual focus after withdrawal')
        finally:
            if popup_open:
                desk.send('keyup', 'Return')
        original = next(w for w in desk.state()['windows'] if w['id']==window['id'])
        assert original['title'] == expected_title
        if xwayland:
            assert original['x11_owner'] == window['x11_owner']
        else:
            assert original['pid'] == window['pid']
        resumed = desk.state()['dock_keyboard']
        assert resumed['generation']==borrow['generation'] and resumed['return_window']==window['id']
        assert panel()['selected_menu']=='controls'
        exporter_action('show-menu', 'true')
        wait(lambda: menu()['visible'] and finish_action(), 'the original exporter republishes its menu')
        assert panel()['control_button']['focused'] and not menu()['opened']
        desk.send('key', 'Return')
        wait(lambda: panel()['control_center']['native_focused'], 'fresh Return opens Control Center')
        desk.send('key', 'Escape')
        wait(lambda: panel()['native_focused'] and not panel()['control_center']['visible'],
             'Escape returns to the top bar')
        desk.send('key', 'Escape')
        wait(lambda: any(w['id']==window['id'] and w['active'] for w in desk.state()['windows']),
             'a second Escape returns to the original exporting window')
        suffix = '-popup' if popup_open else '-header'
        desk.send('key', 'End', 'type', '--clearmodifiers', '--', suffix)
        text += suffix
        wait(lambda: SESSION['read'](state_log).get('text')==text, 'the same original GTK editor accepts new input')
        record('withdrawing the application '+('popup' if popup_open else 'header')+
               ' focuses Notifications and keeps fresh keyboard input usable')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--xwayland', action='store_true')
    appearance = parser.add_mutually_exclusive_group()
    appearance.add_argument('--with-material', action='store_true')
    appearance.add_argument('--high-contrast', action='store_true')
    parser.add_argument('--switch-cycles', type=int, default=2,
                        help='repeat the held Return and single Dock click sequence')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--compact-panel', action='store_true', help='check all top bar menus at a 320-pixel primary width')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--scale', type=float, choices=(1.25, 1.5))
    args = parser.parse_args()
    if args.switch_cycles < 1:
        parser.error('--switch-cycles must be positive')
    if args.scale and (not args.remote_input or args.compact_panel):
        parser.error('--scale requires --remote-input without --compact-panel')
    base = Path(tempfile.mkdtemp(prefix='gtk-application-menu-', dir=ROOT/'.local/verification'))
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in refs]
    sources = ('scripts/verify-gtk-application-menu.py', 'scripts/gtk_menu_worker.py', 'tests/clients/gtk_probe.py',
               'ui/Luma/SubmenuChevron.qml', 'ui/Luma/ShortcutLabel.qml', 'shell/MenuShortcutLabel.qml', 'shell/gtk_menu.py', 'shell/main.py', 'shell/TopPanel.qml', 'shell/GtkApplicationMenu.qml',
               'shell/WorkspaceMenu.qml', 'shell/NotificationCenter.qml', 'shell/ControlCenter.qml', 'scripts/capture.py',
               'scripts/verify-shell-accessibility.py', 'tests/clients/atspi_probe.py',
               'crates/luma-compositor/src/control.rs', 'crates/luma-compositor/src/gtk_shell.rs',
               'crates/luma-compositor/src/focus.rs',
               'protocols/gtk-shell.xml', 'scripts/x11_client_identity.py', 'scripts/run-session.py',
               'dependencies/smithay/source.json', 'dependencies/smithay/0024-x11-gtk-menu-properties.patch')
    result = dict(passed=False, remote=args.remote_input, xwayland=args.xwayland, with_material=args.with_material, high_contrast=args.high_contrast,
                  compact_panel=args.compact_panel, scale=args.scale, switch_cycles=args.switch_cycles,
                  checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        backend = '--with-x11' if args.xwayland else '--with-gtk'
        profile_path = base/'profile' if args.with_material or args.high_contrast else None
        if profile_path is not None:
            with closing(SessionProfile(profile_path)) as profile:
                config = profile.path/'config/luma'
                config.mkdir(mode=0o700)
                from PIL import Image
                Image.new('RGB', (1280, 720), 'white').save(config.parent/'wallpaper.png')
                (config.parent/'wallpaper.png').chmod(0o600)
                if args.high_contrast:
                    (config/'appearance.json').write_text('{"version":1,"scheme":"light","high_contrast":true}\n')
                else:
                    (config/'appearance.json').write_text('{"version":1,"scheme":"light","translucent_popups":true,"translucent_menu_bar":true}\n')
        flags = (backend, '--profile', args.profile)
        launcher = None
        if args.installed_bundle:
            store, name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle = releases.validate(name)
            flags = (backend,)
            launcher = ['/usr/bin/python3', '-B', str(ROOT/'scripts/releasectl.py'), '--store',
                        str(releases.store), 'launch', '--bundle', name, '--']
            result['installed_bundle'] = dict(name=name, commit=bundle['commit'], profile=bundle['profile'],
                top_panel_sha256=hashlib.sha256((product/'shell/TopPanel.qml').read_bytes()).hexdigest())
        environment = {'LUMA_GTK_MENU_FIXTURE': '1'}
        if args.compact_panel:
            flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
            environment['QT_LINUX_ACCESSIBILITY_ALWAYS_ON'] = '1'
        with SESSION['launch'](run, home, profile_path, remote=args.remote_input, extra_args=flags,
                               extra_env=environment, launcher=launcher) as (proc, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            if args.installed_bundle:
                binary = product/'target'/bundle['profile']/'luma-compositor'
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve() == binary
                assert Path('/proc', str(session['shell_pid']), 'cwd').resolve() == product
                assert session['compositor_build']['profile'] == bundle['profile']
                assert result['compositor_sha256'] == hashlib.sha256(binary.read_bytes()).hexdigest()
                record('the compositor and Shell run from the selected sealed installation')
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = SESSION['Desktop'](run, session, control, remote)
                    if args.scale:
                        remote.configure_output(1120, 720, args.scale)
                        wait(lambda: desk.state()['outputs'][0]['scale'] == args.scale,
                             'requested fractional scale is active')
                    exercise(desk, session, record, args.xwayland,
                             switch_cycles=args.switch_cycles,
                             high_contrast=args.high_contrast,
                             check_glass=args.with_material and not (args.scale or args.installed_bundle or args.compact_panel),
                             compact_result=result if args.compact_panel else None)
                finally:
                    if remote:
                        remote.close(control)
        assert proc.returncode == 0 and [path_identity(path) for path in refs] == original
        if args.installed_bundle:
            result['installed_bundle']['sealed_after_run'] = releases.validate(name)[1] == bundle
            assert result['installed_bundle']['sealed_after_run']
        record('the private session shuts down with the existing display untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
