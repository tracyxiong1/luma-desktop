#!/usr/bin/env python3
"""Verify Dock launch state, actual screen-reader speech and keyboard retry."""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import runpy
import sys
import tempfile
import time

from PIL import Image

from application_model import install_fixture_entry
from control_client import ControlClient
from profile_record import write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window_menu
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
Accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
NAME = 'Launcher Probe'
ENTRY = 'org.luma.LauncherProbe.desktop'
MISSING_PIN = 'org.luma.UnavailableDockFixture.desktop'


def exercise(desk, accessibility, orca, result, record, *, position, retry_menu):
    run = desk.run
    vertical = position != 'bottom'
    menu_hint = 'Press Shift+F10 for the application menu.' if vertical else 'Press Down for the application menu.'
    window_shapes = {}
    popup_gap = json.loads((ROOT / 'ui/tokens.json').read_text())['space']['md']

    def shell():
        return SESSION['read'](run/'shell-state.json')

    def view():
        return shell().get('switcher_ui', {})

    def app():
        return next((row for row in shell().get('dock_applications', []) if row['desktop_id'] == ENTRY), None)

    def launches():
        rows = SESSION['read'](run/'application-service-state.json').get('launches', [])
        return [row for row in rows if row['desktop_id'] == ENTRY]

    def launch():
        rows = launches()
        return rows[-1] if rows else None

    def sidebar_menu_geometry(key, *, changed_from=None, matching=None):
        def placed():
            frame = desk.control.request('metrics')['shell_popup_geometry']
            if not frame or frame['width'] <= 0 or frame['height'] <= 0:
                return None
            if changed_from and frame['height'] == changed_from['frame']['height']:
                return None
            desktop = desk.state()
            output = desktop['outputs'][0]
            panel = next(w for w in desktop['windows'] if w['shell_panel'] == 'dock')
            row = next(item['geometry'] for item in view()['dock_buttons'] if item['key'] == key)
            bar = next(w for w in desktop['windows'] if w['shell_panel'] == 'menu_bar')
            # The same icon centre anchors every page, including the shorter Retry menu.
            anchor_y = panel['y'] - panel['geometry_offset']['y'] + row['y'] + row['height'] / 2
            top = bar['y'] + bar['height']
            bottom = output['y'] + output['height'] - popup_gap
            expected_y = max(top, min(anchor_y - frame['height'] / 2, bottom - frame['height']))
            expected_x = (panel['x'] + panel['width'] + popup_gap if position == 'left'
                          else panel['x'] - popup_gap - frame['width'])
            if (top <= frame['y'] and frame['y'] + frame['height'] <= bottom
                    and abs(frame['x'] - expected_x) <= 1 and abs(frame['y'] - expected_y) <= 1):
                geometry = dict(frame=frame, anchor_y=anchor_y, expected_y=expected_y, expected_x=expected_x)
                if matching is None or geometry == matching:
                    return geometry

        return wait(placed, 'native popup centres on the sidebar icon and respects the menu bar and edge gap')

    def verify_sidebar_action_page(application, window):
        key = f'application:{application["id"]}'

        def menu():
            return next((item for item in view()['window_menus'] if item['dock_id'] == application['id']), {})

        def focused_window():
            current = menu()
            if current.get('native_focused') and current['opening'] and any(
                    item['window'] == str(window['id']) and item['focused'] for item in current['items']):
                return current

        def focus_actions(opening):
            operations = [item['operation'] for item in opening['state_controls']
                          if item['visible'] and item['geometry']['enabled']]
            for operation in operations:
                desk.send('key', 'Tab')
                wait(lambda: any(item['operation'] == operation and item['focused'] and item['in_view']
                                 for item in menu()['state_controls']), f'Tab reaches the visible {operation} control')
            desk.send('key', 'Tab')
            wait(lambda: menu()['desktop_action_toggle']['focused'], 'Tab reaches the Actions control')

        desk.send('key', 'shift+F10')
        opened = wait(focused_window, 'the selected sidebar window has native menu focus')
        assert len(opened['items']) == 1
        result['menu_reopen_focus'] = observations = []

        def focus_events(node, after):
            return [event for event in accessibility.request('events', after=after)
                    if event['sender'] == node['service'] and event['member'] == 'StateChanged'
                    and event['args'][:2] == ['focused', 1]]

        for _ in range(3):
            focus_actions(opened)
            previous = accessibility.node('Application actions', 'push button', focused=True)
            events = accessibility.request('events')
            closing = events[-1]['sequence'] if events else 0
            desk.send('key', 'Escape')
            wait(lambda: not menu().get('visible') and view()['dock_focus'] == key,
                 'Escape closes the popup and keeps the original Dock row')
            anchor = accessibility.node(f'Activate {NAME}', 'push button', focused=True)
            returned = wait(lambda: next((event for event in focus_events(anchor, closing)
                                          if event['path'] == anchor['path']), None),
                            'AT-SPI sees focus return to the Dock before reopening')
            after = returned['sequence']
            speech = orca.checkpoint()
            desk.send('key', 'shift+F10')
            reopened = wait(focused_window, 'the reopened menu focuses the original window')
            assert reopened['opening'] != opened['opening']
            item = reopened['items'][0]
            name = ', '.join(filter(None, (item['title'], item['workspace_label'])))
            selected = accessibility.node(name, 'menu item', focused=True)

            def reported_focus():
                focus = focus_events(selected, after)
                if any(event['path'] == selected['path'] for event in focus):
                    return focus

            focus = wait(reported_focus, 'AT-SPI reports focus on the original window row')
            observations.append(dict(previous=previous['path'], selected=selected['path'], focus=focus))
            assert not any(event['path'] == previous['path'] for event in focus), observations[-1]
            observations[-1]['speech'] = orca.hear(speech, name, exact=True)
            opened = reopened
        record('reopening the sidebar menu focuses and speaks the window without refocusing the old action')
        focus_actions(opened)
        windows = sidebar_menu_geometry(key)
        desk.send('key', 'Return')
        wait(lambda: any(item['name'] == 'Run Helper' and item['focused']
                         for item in menu()['desktop_actions']), 'the Actions page focuses Run Helper')
        actions = sidebar_menu_geometry(key, changed_from=windows)
        desk.send('key', 'Tab')
        back = wait(lambda: button if (button := menu()['desktop_action_toggle'])['focused'] else None,
                    'Tab reaches the Back control')
        dock = next(w for w in desk.state()['windows'] if w['shell_panel'] == 'dock')
        desk.click(dock, back)
        returned = wait(focused_window, 'clicking Back restores the selected window')
        assert returned['opening'] == opened['opening']
        restored = sidebar_menu_geometry(key, matching=windows)
        focus_actions(returned)
        accessibility.press('Application actions', 'push button')
        wait(lambda: any(item['name'] == 'Run Helper' and item['focused']
                         for item in menu()['desktop_actions']), 'AT-SPI opens the Actions page and focuses its first action')
        accessibility.press('Back to windows', 'push button')
        assert wait(focused_window, 'AT-SPI Back restores the selected window')['opening'] == opened['opening']
        desk.send('key', 'Escape')
        wait(lambda: not menu().get('visible') and view()['dock_focus'] == key, 'Escape returns to the sidebar row')
        record('window and Actions pages fit beside the same sidebar row, and pointer and AT-SPI Back restore the selection',
               windows=windows, actions=actions, restored=restored)

    def retry_from_menu(failed, original):
        def menu():
            return next((item for item in view()['window_menus'] if item['dock_id'] == failed['id']), {})

        def opened():
            current = menu()
            if (current.get('native_focused') and current['retry_action']['focused']
                    and current['retry_action']['in_view']):
                return current

        def open_retry(*, capture_menu=False):
            desk.send('key', 'shift+F10' if vertical else 'Down')
            popup = wait(opened, 'the real Dock menu focuses Retry')
            assert popup['retry_action']['name'] == 'Retry'
            assert popup['launch_failure'] == 'Application exited with code 28'
            control = accessibility.node('Retry', 'menu item', focused=True)
            assert popup['launch_failure'] in control['description']
            if vertical:
                placement = sidebar_menu_geometry(f'application:{failed["id"]}')
                if capture_menu:
                    record('the short Retry menu opens beside its original sidebar row', placement=placement)
            if capture_menu:
                from capture import capture

                wait(lambda: rect if (rect := desk.control.request('metrics')['shell_popup_geometry'])
                     and rect['width'] > 0 and rect['height'] > 0 else None, 'the failed menu has committed geometry')
                capture(desk.session['display'], desk.session['xauthority'], run/'dock-retry-menu.png',
                        desk.session['host_window'])
            return popup

        first = open_retry(capture_menu=True)
        desk.send('keydown', 'Return')
        wait(lambda: shell()['launch_actions']['presses'] == 1, 'Retry captures the actual key press')
        desk.send('key', 'Escape', 'keyup', 'Return')
        wait(lambda: not menu().get('visible') and shell()['launch_actions']['presses'] == 0
             and view()['dock_focus'] == f'application:{failed["id"]}', 'dismissal retires the original Retry press')
        history = launches()
        assert len(history) == 1 and history[0]['instance'] == original['instance'] and history[0]['exit_code'] == 28
        record('the real failed menu shows the exit reason and Escape cancels a held Retry without launching')

        fresh = open_retry()
        assert fresh['opening'] != first['opening']
        if retry_menu == 'pointer':
            dock = next(w for w in desk.state()['windows'] if w['shell_panel'] == 'dock')
            desk.click(dock, fresh['retry_action'])
        elif retry_menu == 'accessibility':
            accessibility.press('Retry', 'menu item')
        else:
            desk.send('key', 'Return')
        wait(lambda: not menu().get('visible'), 'the accepted Retry closes its own menu')
        record(f'the {retry_menu} Retry confirms the fresh opening')

    def state(name):
        return wait(lambda: row if (row := app()) and row['launch_state'] == name else None, 'Dock '+name)

    def visual(kind, desktop_id=ENTRY):
        from capture import capture

        def sample():
            view_ = view()
            row = next((item for item in view_['dock_buttons'] if item['desktop_id'] == desktop_id), None)
            if row is None:
                return None
            mark = row.get('status_mark', {})
            if mark.get('kind') != kind:
                return None
            box = mark['geometry']
            if kind == 'stopped':
                return mark if not box['visible'] else None
            area = view_['dock_area']
            if not box['visible'] or any(box[axis] < area[axis] or box[axis]+box[size] > area[axis]+area[size]
                                        for axis, size in (('x', 'width'), ('y', 'height'))):
                return None
            scene = desk.state()
            output = scene['outputs'][0]
            scale = output['scale']
            dock = next((w for w in scene['windows'] if w['shell_panel'] == 'dock' and w['visible']), None)
            if not dock:
                return None
            offset = dock['geometry_offset']
            x, y = dock['x']-offset['x']+box['x'], dock['y']-offset['y']+box['y']
            bounds = tuple(round(n*scale) for n in (x, y, x+box['width'], y+box['height']))
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            crop = frame.crop(bounds)
            ink = tuple(bytes.fromhex(mark['color'].lstrip('#')))
            def is_ink(pixel):
                # Qt antialiases both small glyphs and fractional-scale circles.
                return max(abs(actual-intended) for actual, intended in zip(pixel, ink)) <= 24
            mask = bytes(is_ink(pixel) for pixel in crop.getdata())
            pixels = sum(mask)
            if pixels < 2:
                return None
            center = crop.getpixel((crop.width//2, crop.height//2))
            if kind in ('running', 'running_no_window') and is_ink(center) != (kind == 'running'):
                return None
            shape = hashlib.sha256(mask).hexdigest()
            if kind in ('running', 'minimized'):
                other = 'running' if kind == 'minimized' else 'minimized'
                if shape == window_shapes.get(other):
                    return None
                window_shapes[kind] = shape
            if kind == 'failed':
                frame.save(run/('sidebar-failed.png' if vertical else 'bottom-failed.png'))
            return dict(mark, pixel_count=pixels, center=center, physical=bounds, shape_sha256=shape,
                        output=[output['width'], output['height'], scale])

        witnessed = wait(sample, f'the {kind} Dock mark is present in the actual output')
        label = 'the Dock leaves a stopped pin unmarked' if kind == 'stopped' else (
            f'the Dock paints the expected {kind} state')
        record(label, mark=witnessed)

    def node(boundary, key):
        previous = result['observations'].get('background') if boundary == 'failure' else None
        entry_events = accessibility.request('events') if previous else []
        after = entry_events[-1]['sequence'] if entry_events else 0
        desk.send('key', 'Super_L+F6')
        wait(lambda: view().get('dock_focus') == 'launcher', 'real Dock keyboard entry')
        if previous:
            launcher = accessibility.node('Applications', 'push button', focused=True)

            def entry_focus():
                focused = [event for event in accessibility.request('events', after=after)
                           if event['sender'] == launcher['service']
                           and event['member'] == 'StateChanged' and event['args'][:2] == ['focused', 1]]
                if any(event['path'] == launcher['path'] for event in focused):
                    return focused

            focused = wait(entry_focus, 'AT-SPI sees the new Dock entry focus')
            assert not any(event['path'] == previous['path'] for event in focused), focused
            record('reentering the Dock focuses Applications without publishing focus on the old app button')
        focus = 'launcher'
        checkpoint = None
        for _ in view()['dock_controls']:
            if focus == key:
                break
            checkpoint = orca.checkpoint()
            desk.send('key', 'Down' if vertical else 'Tab')
            focus = wait(lambda: current if (current := view().get('dock_focus')) and current != focus else None,
                         'focus advances to the next visible Dock control')
        assert focus == key and checkpoint is not None
        def focused():
            return next((row for row in view()['dock_controls']
                         if row['key'] == key and row['focused'] and row['in_view']), None)

        current = wait(focused, 'keyboard focus scrolls the real Dock button into view')
        accessible = accessibility.node(current['name'], 'push button', focused=True)
        result['observations'][boundary] = accessible
        return accessible, checkpoint

    def command(row, name, **fields):
        work = run/'applications'/row['instance']
        wait((work/'probe.json').is_file, 'the launched Qt client writes its state')
        sequence = SESSION['read'](work/'probe.json')['command_sequence'] + 1
        pending = work/'command.pending'
        pending.write_text(json.dumps(dict(sequence=sequence, command=name, **fields)))
        pending.replace(work/'command.json')

    initial_speech = orca.start(key_echo=False, debug=result['orca_debug'])
    subscriptions = {'object:statechanged:focused', 'window:activate'}
    wait(lambda: subscriptions <= {value.casefold().replace('-', '').rstrip(':')
                                   for value in accessibility.request('registered_event_types')},
         'Orca observes focus')
    record('Orca synthesizes the startup message and subscribes to real focus events', speech=initial_speech)

    if position != 'bottom':
        wait(lambda: desk.state().get('dock_position') == position and view().get('dock_scroll', {}).get('vertical'),
             'the original session presents the selected sidebar')
    measure = not vertical and 'bundle' not in result
    if measure and desk.remote:
        desk.remote.configure_output(800, 600, 1.5)
        wait(lambda: (out := desk.state()['outputs'][0])['width'] == 800 and out['scale'] == 1.5,
             'fractional scale applies before the first launch')
    stopped = state('stopped') if not vertical else None
    visual('stopped', 'org.luma.Settings.desktop' if vertical else ENTRY)
    visual('unavailable', MISSING_PIN)
    if measure:
        from capture import capture
        dock = next(w for w in desk.state()['windows'] if w['shell_panel'] == 'dock')
        initial = next(item for item in view()['dock_buttons'] if item['desktop_id'] == ENTRY)
        box = initial['geometry']
        scale = desk.state()['outputs'][0]['scale']
        x = round((dock['x'] - dock['geometry_offset']['x'] + box['x'] + box['width']/2)*scale)
        y = round((dock['y'] - dock['geometry_offset']['y'])*scale)
        half, height = round(31*scale), round(dock['height']*scale)
        def icon_edge():
            image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            strip = image.crop((x-half, y, x+half, y+height))
            rows = [i for i in range(height) if strip.getpixel((half, i)) == (20, 230, 125)]
            if not rows:
                return None
            cols = [i for i in range(strip.width) if strip.getpixel((i, rows[len(rows)//2])) == (20, 230, 125)]
            return (rows[-1] if result['hover_launch'] else rows[0], strip, len(rows), len(cols), rows[-1])
        if result['hover_launch']:
            desk.send('mousemove', x, y + height//2)
            wait(lambda: next(item for item in view()['dock_buttons'] if item['desktop_id'] == ENTRY)['icon_scale'] > 1.24,
                 'the pinned icon fully magnifies')
        expected_size = round((60 if result['hover_launch'] else 48)*scale)
        rest, original_icon, _, _, _ = wait(lambda: sample if (sample := icon_edge()) and abs(sample[2]-expected_size) <= 1 else None,
                                         'fixture icon painted at its full size before launch')
        original_icon.save(run/'rest.png')
    if result['hover_launch']:
        desk.click(dock, box)
    else:
        desk.request_app(ENTRY)
    starting = state('starting')
    if stopped:
        assert stopped['id'] == starting['id']
    if measure:
        start = time.monotonic()
        frames = []
        while time.monotonic() - start < .85:
            current = icon_edge()
            if current:
                frames.append(current)
        assert frames, "launch icon disappeared"
        top, peak, _, _, _ = min(frames, key=lambda frame: frame[0])
        peak.save(run/'lift.png')
        frames[-1][1].save(run/'land.png')
        reduced = view()['motion']['reduced']
        assert reduced == result['reduce_motion']
        expected = 0 if reduced else 5 if result['hover_launch'] else 10
        # A square icon must stay square, even at the top of the viewport.
        shape_error = max(abs(h-w) for _, _, h, w, _ in frames)
        assert shape_error <= 2, (shape_error, [(h, w) for _, _, h, w, _ in frames])
        mark = next(item for item in view()['dock_buttons'] if item['desktop_id'] == ENTRY)['status_mark']
        assert mark['kind'] == 'starting'
        mark_box = mark['geometry']
        cy = int((mark_box['y'] + mark_box['height']/2)*scale)
        ink = tuple(bytes.fromhex(mark['color'].lstrip('#')))
        def dots(strip):
            line = [max(abs(c-v) for c, v in zip(strip.getpixel((i, cy)), ink)) < 32
                    for i in range(half-round(8*scale), half+round(8*scale))]
            return sum(on and not previous for previous, on in zip([False]+line, line))
        # Initial captures may precede the first presentation of the starting state.
        marked = [dots(strip) for _, strip, _, _, _ in frames]
        assert 3 in marked and all(n == 3 for n in marked[marked.index(3):]), marked
        clearance = min(cy-bottom for _, _, _, _, bottom in frames)
        assert clearance >= 3*scale, clearance
        assert frames[-1][0] == rest and abs(rest-top-expected*scale) <= (0 if reduced else 1), (rest, top, frames[-1][0])
        # Compare the contact patch with its wings on the same glass row.
        # The indicator sits below it and must remain three separate dots.
        base = frames[-1][-1]
        def depth(image, row):
            sides = [image.getpixel((half + round(dx*scale), row))[0] for dx in (-18, 18)]
            return sum(sides)/2 - image.getpixel((half, row))[0]
        # After landing, sample just below the icon so it cannot mask residue.
        landed = depth(frames[-1][1], base+1)
        baseline = depth(original_icon, base+1)
        assert abs(landed - baseline) <= 3, (landed, baseline)
        peak_depth = depth(peak, base+1 if reduced else base-round(scale))
        if reduced:
            assert all(abs(depth(frame[1], base+1)) <= 2 for frame in frames)
        else:
            assert peak_depth >= 5, peak_depth
        record('launch shadow stays on the Dock and clears on landing', depth=peak_depth, landed=landed)
        assert next(item for item in view()['dock_buttons'] if item['desktop_id'] == ENTRY)['geometry'] == box
        record('launch lift respects motion preferences and lands at the original position', lift=rest-top, reduced=reduced, scale=scale, shape_error=shape_error, clearance=clearance)
    visual('starting')
    starting_node = accessibility.node(f'{NAME}, starting', 'push button')
    result['observations']['starting'] = starting_node
    record('the Dock button exposes its starting state', node=starting_node)
    row = state('running_no_window')
    if vertical or desk.remote:
        if desk.remote:
            desk.remote.configure_output(640, 480, 1.5)
        else:
            desk.send('windowsize', '--sync', desk.session['host_window'], 640, 480)
        expected_scale = 1.5 if desk.remote else 1
        wait(lambda: (out := desk.state()['outputs'][0])['width'] == 640 and out['height'] == 480
             and out['scale'] == expected_scale,
             'the compact desktop applies')
    if vertical:
        wait(lambda: (scroll := view()['dock_scroll'])['content_height'] > scroll['viewport_height'],
             'the configured sidebar has more accessible entries than can fit')
    original = launch()
    key = f'application:{row["id"]}'
    assert original['pid'] and Path(f'/proc/{original["pid"]}').exists() and row['window_count'] == 0
    assert starting['id'] == row['id']
    background, checkpoint = node('background', key)
    if position != 'bottom':
        assert view()['dock_scroll']['position'] > 0
        record('Down reaches and reveals an initially clipped sidebar entry')
    visual('running_no_window')
    assert starting_node['path'] == background['path'] and starting_node['service'] == background['service']
    assert background['name'] == f'{NAME}, running without open windows', background
    assert menu_hint in background['description'], background
    phrase = 'running without open windows'
    try:
        background_speech = orca.hear(checkpoint, phrase)
    finally:
        result['background_synthesis'] = orca.synthesis_events_since(checkpoint, phrase)
    record('Dock speaks that the running application has no open windows and exposes its menu',
           node=background, speech=background_speech)

    if vertical:
        assert key == [row['key'] for row in view()['dock_controls']
                       if row['key'].startswith('application:')][-1]
        checkpoint = orca.checkpoint()
        desk.send('key', 'Home')
        first = accessibility.node('Applications', 'push button', focused=True)
        first_speech = orca.hear(checkpoint, 'Applications')

        checkpoint = orca.checkpoint()
        desk.send('key', 'End')
        wait(lambda: any(row['key'] == key and row['focused'] and row['in_view']
                         for row in view()['dock_controls']), 'End reveals the final app row')
        last = accessibility.node(background['name'], 'push button', focused=True)
        assert (last['service'], last['path']) == (background['service'], background['path'])
        record('Home and End focus and speak Applications and the original last app',
               first=first, first_speech=first_speech, last=last,
               last_speech=orca.hear(checkpoint, 'running without open windows'))

    checkpoint = orca.checkpoint()
    events = accessibility.request('events')
    after = events[-1]['sequence'] if events else 0
    standard = any(value.casefold().rstrip(':') == 'object:announcement'
                   for value in accessibility.request('registered_event_types'))
    focus = desk.state()['dock_keyboard']
    assert focus['active'] and view()['dock_focus'] == key
    command(original, 'exit', code=28)
    failed = state('failed')
    assert failed['id'] == row['id'] and failed['window_count'] == 0 and launch()['exit_code'] == 28
    focused_failure = accessibility.node(f'Retry {NAME}', 'push button', focused=True)
    assert (focused_failure['service'], focused_failure['path']) == (background['service'], background['path'])
    assert desk.state()['dock_keyboard'] == focus and view()['dock_focus'] == key
    result['observations']['live_failure'] = focused_failure
    reason = 'Application exited with code 28'
    speech = orca.hear(checkpoint, reason)
    announcements = [event for event in accessibility.request('events', after=after)
                     if event['sender'] == focused_failure['service'] and event['member'] == 'Announcement'
                     and event['args'][3] == reason]
    assert len(announcements) == int(standard), announcements
    assert all(event['path'] == focused_failure['path'] for event in announcements)
    record('the application exit is spoken while the original Dock button stays focused',
           speech=speech, standard=standard, announcements=announcements)
    desk.send('key', 'Escape')
    wait(lambda: not desk.state()['dock_keyboard']['active'], 'Dock returns keyboard access')
    failure, checkpoint = node('failure', key)
    visual('failed')
    assert failure['path'] == background['path'] and failure['service'] == background['service']
    assert failure['name'] == f'Retry {NAME}' and 'Application exited with code 28' in failure['description'], failure
    assert menu_hint in failure['description'], failure
    record('Dock exposes retry and the real failure reason on the same accessible object',
           node=failure, speech=orca.hear(checkpoint, f'Retry {NAME}'),
           reason=orca.hear(checkpoint, 'Application exited with code 28'))

    if retry_menu:
        retry_from_menu(failed, original)
    else:
        desk.send('key', 'space')
    retry = wait(lambda: item if (item := launch()) and item['pid'] and item['pid'] != original['pid'] else None,
                 'keyboard retry starts a fresh owned process')
    assert retry['instance'] != original['instance']
    command(retry, 'show')
    window = wait(lambda: current if (current := desk.window('org.luma.LauncherProbe'))
                  and current['pid'] == retry['pid'] else None, 'the retried app maps a real window')
    ready = state('running')
    assert ready['window_count'] == 1
    if desk.state()['dock_keyboard']['active']:
        desk.send('key', 'Escape')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'leave the previous Dock focus')
    running, checkpoint = node('running', f'application:{ready["id"]}')
    assert running['name'] == f'Activate {NAME}' and '1 window.' in running['description'], running
    visual('running')
    spoken = orca.hear(checkpoint, f'Activate {NAME}')
    if vertical and retry_menu:
        verify_sidebar_action_page(ready, window)
    desk.send('key', 'space')
    wait(lambda: desk.window('org.luma.LauncherProbe')['active'] and not desk.state()['dock_keyboard']['active'],
         'the running Dock item activates the retried window')
    desk.send('type', '--clearmodifiers', '--', 'retry succeeded')
    probe = run/'applications'/retry['instance']/'probe.json'
    wait(lambda: SESSION['read'](probe).get('windows', [{}])[0].get('text') == 'retry succeeded',
         'actual input reaches the retried window')
    if retry_menu:
        assert [item['instance'] for item in launches()] == [original['instance'], retry['instance']]
    record('retry launches a fresh app and its Dock control activates the editable window',
           window=window['id'], node=running, speech=spoken)
    activate_window_menu(desk.control, run, window['id'], desk.send, operation='minimize')
    visual('minimized')
    if desk.state()['dock_keyboard']['active']:
        desk.send('key', 'Escape')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'leave the previous Dock focus')
    activate_window_menu(desk.control, run, window['id'], desk.send)
    visual('running')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--orca-runtime', required=True, type=Path)
    parser.add_argument('--orca-debug', action=argparse.BooleanOptionalAction, default=True,
                        help='record verbose Orca events in the private run directory')
    parser.add_argument('--hover-launch', action='store_true')
    parser.add_argument('--reduce-motion', action='store_true')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--dock-position', choices=('left', 'bottom', 'right'), default='bottom')
    parser.add_argument('--scheme', choices=('light', 'dark'), default='light')
    parser.add_argument('--retry-menu', choices=('keyboard', 'pointer', 'accessibility'))
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.hover_launch and (args.dock_position != 'bottom' or args.installed_bundle):
        parser.error('--hover-launch requires the worktree bottom Dock')
    base = Path(tempfile.mkdtemp(prefix='dock-launch-atspi-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    live = base/'live'
    product, launcher = ROOT, None
    result = dict(passed=False, checks=[], observations={}, remote=args.remote_input, dock_position=args.dock_position,
                  scheme=args.scheme, retry_menu=args.retry_menu, hover_launch=args.hover_launch, reduce_motion=args.reduce_motion,
                  orca=args.orca_runtime.resolve().parent.name, orca_debug=args.orca_debug)
    if args.installed_bundle:
        store, version = args.installed_bundle
        releases = Releases(Path(store))
        product, manifest = releases.validate(version)
        launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', version, '--']
        result['bundle'] = manifest
    result['shell_sha256'] = hashlib.sha256((product/'shell/Shell.qml').read_bytes()).hexdigest()
    motion = product/'shell/DockLaunchMotion.qml'
    if motion.is_file():
        result['motion_sha256'] = hashlib.sha256(motion.read_bytes()).hexdigest()
    result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    try:
        with tempfile.TemporaryDirectory(prefix='dock-launch-profile-', dir=base) as work:
            home, profile = Path(work)/'home', Path(work)/'profile'
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            config = profile/'config/luma'
            config.mkdir(mode=0o700)
            if args.dock_position != 'bottom' or args.scheme != 'light' or args.reduce_motion or args.hover_launch:
                write_private_json(config/'appearance.json',
                                   dict(version=1, scheme=args.scheme, dock_position=args.dock_position, reduce_motion=args.reduce_motion,
                                        dock_magnification=args.hover_launch, translucent_dock=args.hover_launch))
            pins = ([ENTRY, MISSING_PIN] if args.dock_position == 'bottom'
                    else ['org.luma.Settings.desktop', 'org.luma.Files.desktop', MISSING_PIN])
            write_private_json(config/'dock-pins.json', dict(version=1, entries=pins))
            icon = None
            if args.dock_position == 'bottom' and not args.installed_bundle:
                icon = str(Path(work)/'launch.png')
                Image.new('RGB', (96, 96), (20, 230, 125)).save(icon)
            install_fixture_entry(profile/'data', ENTRY, NAME,
                [ROOT/'.local/venv/bin/python', ROOT/'tests/clients/launcher_probe.py', '--no-window'],
                visible=True, icon=icon, app_ids=('org.luma.LauncherProbe',),
                desktop_actions=(('Helper', 'Run Helper', ['/bin/true']),))
            with SESSION['launch'](live, home, profile, remote=args.remote_input, session_root=product,
                                   launcher=launcher, extra_args=('--profile', 'release'),
                                   extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1',
                                              'GSETTINGS_BACKEND': 'memory'}) as (process, session):
                result['compositor'] = session['compositor_build']
                with ControlClient(session['runtime']) as control, ExitStack() as cleanup:
                    remote = RemoteInput(session, live, control) if args.remote_input else None
                    if remote:
                        cleanup.callback(remote.close, control)
                    accessibility = Accessibility(session, live)
                    cleanup.callback(accessibility.close)
                    orca = OrcaSpeech(args.orca_runtime, session, live)
                    cleanup.callback(orca.close)
                    desk = SESSION['Desktop'](live, session, control, remote)
                    exercise(desk, accessibility, orca, result, record, position=args.dock_position,
                             retry_menu=args.retry_menu)
            assert process.returncode == 0
        if args.installed_bundle:
            assert releases.validate(version) == (product, manifest)
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
