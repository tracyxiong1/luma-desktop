#!/usr/bin/env python3
"""Verify graceful window close from actual Dock and menu-bar input."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import tempfile
import traceback

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from validation import shell_receipts_source, wait
from validation_dock import activate_window_menu, open_window_menu, window_control_point
from validation_remote import RemoteInput
from validation_shell_supervision import presented_shell, send_owned

ROOT = Path(__file__).resolve().parents[1]
RECOVERY = runpy.run_path(str(ROOT/'scripts/verify-notes-window-recovery.py'))
HELPERS, NOTES = RECOVERY['helpers'], RECOVERY['notes']
ROOTS, FOCUS_NOTES = RECOVERY['roots'], RECOVERY['focused']


def exercise(desk, record, desktop_contexts, shell_recovery, minimized, resize_menu, hotplug_menu,
             dual_resize_menu=False, scale_menu_return=False, right_dock=False, check_decoration=False):
    def shell():
        return HELPERS.read(desk.run/'shell-state.json')

    def panel():
        return shell().get('top_panel', {})

    def top_menu():
        return panel().get('menu', {})

    def find_window(identity):
        return next((window for window in desk.state()['windows'] if window['id'] == identity
                     and window['mapped']), None)

    def top_window(window_id):
        desk.send('key', 'Super_L+F2')
        wait(lambda: panel().get('native_focused') and panel().get('desktop_focused'), 'the actual menu bar is focused')
        desk.send('key', 'Right')
        wait(lambda: panel().get('window_focused'), 'the original Window title is focused')
        desk.send('key', 'space')
        return wait(lambda: menu if (menu := top_menu()).get('visible') and menu.get('native_focused')
                    and menu.get('window') == str(window_id) and menu.get('actions') else None,
                    'the Window page binds to the original window')

    def focus_top_close(window_id):
        opened = top_window(window_id)
        for _ in opened['actions']:
            current = top_menu()
            assert current['opening'] == opened['opening']
            if current['focused_action'] == 'Close Window':
                wait(lambda: any(row['name'] == 'Close Window' and row['visible'] and row['enabled']
                                 for row in top_menu()['actions']), 'the selected Close Window button scrolls into view')
                return opened
            desk.send('key', 'Tab')
            wait(lambda: top_menu()['focused_action'] != current['focused_action'], 'the actual Window menu advances')
        raise AssertionError('Close Window is not keyboard reachable')

    def close_from_top(window_id):
        opened = focus_top_close(window_id)
        previous = (shell()['window_actions']['last'] or {}).get('action_id')
        desk.send('key', 'Return')

        def submitted():
            reply = shell()['window_actions']['last'] or {}
            parts = opened['opening'].split(':')
            if (reply.get('action_id') != previous and reply.get('window') == str(window_id)
                    and reply.get('popup') == parts[0] and reply.get('opening') == parts[-1]
                    and reply.get('operation') == 'close' and reply.get('action_state') == 'submitted'
                    and reply.get('consumed') and not top_menu().get('visible')):
                return reply

        return wait(submitted, 'the original menu submits an application close for the selected window')

    def focus_dock_close(window_id, *, pointer_entry=False, from_focused_app=False, via_chooser=False):
        if from_focused_app:
            desk.send('key', 'space' if via_chooser else 'Down')

            def menu():
                return next((row for row in shell()['switcher_ui']['window_menus']
                             if row['visible'] and row['native_focused']
                             and any(item['window'] == str(window_id) for item in row['items'])), None)
            opened = wait(menu, 'the focused application opens a new window menu')
        elif pointer_entry:
            # Super+F6 requires a clean key chord. A real pointer can open the
            # next popup while the original Return is still physically down.
            state = desk.state()
            dock = next(w for w in state['windows'] if w['shell_panel'] == 'dock' and w['visible'])
            app = find_window(window_id)['application']
            entry = next(row['geometry'] for row in shell()['switcher_ui']['dock_buttons']
                         if row['application'] == app and row['geometry']['visible'])
            offset, scale = dock['geometry_offset'], state['outputs'][0]['scale']
            desk.send('mousemove', round((dock['x']-offset['x']+entry['x']+entry['width']/2)*scale),
                      round((dock['y']-offset['y']+entry['y']+entry['height']/2)*scale), 'click', 3)

            def menu():
                return next((row for row in shell()['switcher_ui']['window_menus']
                             if row['visible'] and row['native_focused'] and row['application'] == app), None)
            opened = wait(menu, 'the replacement window menu opens with a real right click')
        else:
            menu, opened, _ = open_window_menu(desk.control, desk.run, window_id, desk.send, via_chooser=via_chooser)
        for _ in opened['items']:
            row = wait(lambda: next((item for item in menu()['items'] if item['focused']), None),
                       'an original window row is focused')
            if row['window'] == str(window_id):
                break
            desk.send('key', 'Down')
            wait(lambda: any(item['focused'] and item['window'] != row['window'] for item in menu()['items']),
                 'the focused window row advances')
        else:
            raise AssertionError('the original window is absent from the Dock menu')
        desk.send('key', 'Right')
        for _ in opened['state_controls']:
            control = wait(lambda: next((item for item in menu()['state_controls'] if item['focused']), None),
                           'an original window control is focused')
            assert control['window'] == str(window_id)
            if control['operation'] == 'close':
                wait(lambda: any(item['focused'] and item['in_view'] and item['geometry']['enabled']
                                 and item['operation'] == 'close' and item['window'] == str(window_id)
                                 for item in menu()['state_controls']), 'the original Close Window is in view')
                return menu, opened
            desk.send('key', 'Right')
            wait(lambda: any(item['focused'] and item['operation'] != control['operation']
                             for item in menu()['state_controls']), 'the focused window control advances')
        raise AssertionError('the original Close Window control is absent')

    first = desk.open_app('Luma Notes', NOTES.APP, desktop_id=NOTES.DESKTOP)
    FOCUS_NOTES(desk, first, 1)
    desk.send('type', '--clearmodifiers', '--', 'First unsaved note')
    NOTES.note_state(desk.run, first, 'First unsaved note', dirty=True)
    NOTES.click_button(desk, first, 'newNoteWindow')
    second = wait(lambda: next((window for window in ROOTS(desk.control) if window['id'] != first['id']), None),
                  'the same Notes process opens a second window')
    assert first['pid'] == second['pid']
    FOCUS_NOTES(desk, second, 2)
    desk.send('type', '--clearmodifiers', '--', 'Second unsaved note')
    NOTES.note_state(desk.run, second, 'Second unsaved note', dirty=True, slot=2)
    FOCUS_NOTES(desk, first, 1)

    def discard_visible():
        return NOTES.diagnostic(desk.run, first)[1].get('chrome', {}).get('discardNote')

    if minimized:
        activate_window_menu(desk.control, desk.run, first['id'], desk.send, operation='minimize')
        wait(lambda: (window := find_window(first['id'])) and window['minimized'] and not window['visible'],
             'the original unsaved Notes window is actually minimized')
        assert not discard_visible()
        assert find_window(first['id'])['can_close'], 'the minimized Notes window should offer graceful close'
        reply = activate_window_menu(desk.control, desk.run, first['id'], desk.send, operation='close',
                                     pointer=not desk.remote)['window_action']
        assert reply['action_state'] == 'submitted', reply
        wait(discard_visible, 'the minimized Notes window receives its own unsaved prompt')
        wait(lambda: (window := find_window(first['id'])) and window['active'] and window['visible']
             and not window['minimized'] and first['id'] in desk.control.request('metrics')['presented_windows'],
             'the same Notes window is restored and can receive confirmation')
        desk.send('key', 'Escape')
        wait(lambda: not discard_visible(), 'Escape reaches the restored Notes prompt')
        NOTES.note_state(desk.run, first, 'First unsaved note', dirty=True)
        NOTES.note_state(desk.run, second, 'Second unsaved note', dirty=True, slot=2)
        record('the minimized Notes window offers Close and keeps both drafts after cancellation', reply=reply)

    focus_top_close(first['id'])
    if check_decoration:
        def chrome(window, slot):
            return NOTES.diagnostic(desk.run, window, slot)[1].get('chrome', {}).get('chrome', {})

        def only_original_decorated():
            owner, other = chrome(first, 1), chrome(second, 2)
            return (owner.get('menuBarOwner') and owner['decoratedActive']
                    and other.get('menuBarOwner') is False and not other['decoratedActive']
                    and top_menu()['native_focused'] and not find_window(first['id'])['active'])

        wait(only_original_decorated, 'only the menu owner stays decorated across two Notes windows')
        record('the menu holds input while only its original Notes document stays decorated')
    previous = shell()['window_actions']['last']
    desk.send('keydown', 'Return')
    wait(lambda: shell()['window_actions']['pending'] == 1, 'the original Close Window button holds its real press')
    desk.send('key', 'Escape')
    wait(lambda: not top_menu().get('visible') and shell()['window_actions']['pending'] == 0,
         'Escape dismisses the menu and cancels its held Close Window gesture')
    desk.send('keyup', 'Return')
    # Popup dismissal and native focus restoration arrive on separate frames.
    # Only send the second Escape if the bar actually took keyboard focus.
    destination = wait(lambda: 'notes' if find_window(first['id'])['active'] else
                       'panel' if panel().get('native_focused') else None,
                       'focus returns to Notes or the menu bar after dismissal')
    if destination == 'panel':
        desk.send('key', 'Escape')
    wait(lambda: find_window(first['id'])['active'], 'the original Notes retains actual focus')
    if check_decoration:
        wait(lambda: chrome(first, 1).get('menuBarOwner') is False, 'menu decoration released')
    assert shell()['window_actions']['last'] == previous and not discard_visible()
    NOTES.note_state(desk.run, first, 'First unsaved note', dirty=True)
    record('Escape cancels a held Close Window confirmation and the original draft remains editable')

    assert find_window(first['id'])['can_close']
    if scale_menu_return:
        def configure_scale(scale):
            size = dict(width=640, height=480, scale=scale)
            change = (desk.remote.configure_output(**size) if desk.remote
                      else desk.control.request('configure_output', **size))
            assert change['status'] == 'accepted', change
            wait(lambda: (out := desk.state()['outputs'][0])['presented_configuration_id'] == change['configuration_id']
                 and out['scale'] == scale, 'the compositor presents the new scale')

        configure_scale(1)
        for via_chooser, scale, held_key in ((False, 1.5, 'Return'), (True, 2, 'KP_Enter')):
            menu, opened = focus_dock_close(first['id'], via_chooser=via_chooser)
            navigation = desk.state()['dock_keyboard']
            control = 'chooser' if via_chooser else 'application'
            app_key = f'{control}:{opened["dock_id"]}'
            previous = shell()['window_actions']['last']
            desk.send('keydown', held_key)
            try:
                wait(lambda: shell()['window_actions']['pending'] == 1, 'Close Window holds the physical confirmation')
                configure_scale(scale)
                wait(lambda: not menu() and shell()['window_actions']['pending'] == 0,
                     'the old popup closes and its pending confirmation is retired')
            finally:
                desk.send('keyup', held_key)

            def drained():
                metrics = desk.control.request('metrics')
                return metrics if metrics['keyboard_pressed_count'] == 0 else None

            released = wait(drained, 'the old key release drains')
            assert released['keyboard_forwarded_pressed_count'] == 0
            assert not discard_visible() and shell()['window_actions']['last'] == previous
            record('changing scale closes the menu and the old release does not close either window',
                   retired_opening=opened['opening'], scale=scale, opener=app_key, held_key=held_key)

            def returned():
                ui = shell()['switcher_ui']
                return ui.get('root_focused') and any(item['key'] == app_key and item['focused']
                                                      and item['in_view'] for item in ui['dock_controls'])

            try:
                wait(returned, 'the closing menu restores focus to its original Dock opener')
                assert desk.state()['dock_keyboard'] == navigation
                record('the original Dock opener regains focus in the same navigation session',
                       control=app_key, generation=navigation['generation'])
                fresh_menu, fresh = focus_dock_close(first['id'], from_focused_app=True, via_chooser=via_chooser)
                assert fresh['dock_id'] == opened['dock_id'] and fresh['opening'] != opened['opening']
            except AssertionError:
                diagnostic = shell()
                (desk.run/'dock-scale-return-failure.json').write_text(json.dumps(dict(
                    original=app_key, navigation=navigation, current=desk.state()['dock_keyboard'],
                    root_focused=diagnostic.get('shell_root_focused'),
                    live_focus=diagnostic.get('dock_keyboard_focus'),
                    dock_focus=diagnostic['switcher_ui'].get('dock_focus'),
                    controls=diagnostic['switcher_ui']['dock_controls']), indent=2)+'\n')
                raise
            desk.send('key', 'Return')
            wait(lambda: not fresh_menu() and discard_visible(), 'a real press in the new menu reaches the original Notes')
            # Notes can draw the prompt before the Shell publishes the Core
            # reply. The interim submitted event has no outcome fields.
            popup, *_, opening = fresh['opening'].split(':')

            def fresh_reply():
                last = shell()['window_actions']['last'] or {}
                if (last.get('event') == 'reply' and last.get('popup') == popup
                        and last.get('opening') == opening
                        and last.get('action_id') != (previous or {}).get('action_id')):
                    return last

            reply = wait(fresh_reply, 'the new Dock menu receives its own close reply')
            assert (reply['window'], reply['operation'], reply['status'], reply['action_state']) == (
                str(first['id']), 'close', 'accepted', 'submitted'), reply
            assert reply['consumed'] and not reply['replayed'], reply
            desk.send('key', 'Escape')
            wait(lambda: not discard_visible() and find_window(first['id'])['active'],
                 'Escape returns to the original Note')
            NOTES.note_state(desk.run, first, 'First unsaved note', dirty=True)
            NOTES.note_state(desk.run, second, 'Second unsaved note', dirty=True, slot=2)
            record('the new menu action reaches the exact original window and both unsaved notes survive', reply=reply)
        return

    if hotplug_menu:
        def toggle_secondary(connected):
            reply = (desk.remote.set_secondary_connected(connected) if desk.remote else
                     desk.control.request('set_virtual_secondary_connected', connected=connected))
            assert reply['status'] == 'accepted', reply

            def ready():
                state = desk.state()
                view = shell()
                outputs, observed = state['outputs'], view['state']['outputs']
                if (len(outputs) == len(observed) == (2 if connected else 1)
                        and outputs[0]['presented_configuration_id'] == reply['configuration_id']
                        and observed[0]['configuration_id'] == reply['configuration_id']
                        and view['top_panel']['width'] == outputs[0]['width']
                        and any(w['title'] == 'Luma Desktop Background: winit-right' and w['visible'] and w['buffer']
                                for w in state['windows']) == connected):
                    return state

            return wait(ready, 'the original primary and its Shell present the requested connector change')

        def surface(state, name):
            return next(w for w in state['windows'] if w.get('shell_panel') == name and w['visible'] and w['buffer'])

        original = desk.state()
        primary = original['outputs'][0]
        dock_id, bar_id = (surface(original, panel)['id'] for panel in ('dock', 'menu_bar'))
        menu, opened = focus_dock_close(first['id'])

        def focused_close(current):
            return next((row for row in current['state_controls'] if row['operation'] == 'close'
                         and row['window'] == str(first['id']) and row['focused'] and row['in_view']
                         and row['geometry']['enabled']), None)

        before = wait(lambda: box if (box := desk.control.request('metrics')['shell_popup_geometry'])
                      and box['height'] == 520 else None, 'the full dual-output menu geometry')
        before_button = wait(lambda: focused_close(row) if (row := menu()) else None,
                             'the full dual-output menu exposes its original Close button')['geometry']
        samples = []
        for connected in (False, True):
            wait(lambda: desk.control.request('metrics')['keyboard_pressed_count'] == 0,
                 'all physical keys are released before hotplug')
            state = toggle_secondary(connected)
            output = state['outputs'][0]
            bar, dock = (surface(state, panel) for panel in ('menu_bar', 'dock'))
            assert (dock['id'], bar['id'], output['name'], output['scale']) == (
                dock_id, bar_id, primary['name'], primary['scale'])
            assert output['width'] == primary['width'] * (1 if connected else 2)
            sample = dict(connected=connected, output=[output['width'], output['height']], dock_y=dock['y'])
            samples.append(sample)

            def actionable():
                current = menu()
                box = desk.control.request('metrics')['shell_popup_geometry']
                sample['observed_opening'] = current and current['opening']
                sample['popup'] = box
                if not current or current['opening'] != opened['opening'] or not current['native_focused'] or not box:
                    return None
                can_transfer = any(row['operation'] == 'move_to_other_display' and row['visible']
                                   for row in current['state_controls'])
                if can_transfer != connected or (connected and box != before):
                    return None
                action = focused_close(current)
                if not action:
                    return None
                geometry = action['geometry']
                if connected and geometry != before_button:
                    return None
                offset = dock['geometry_offset']
                x = dock['x'] - offset['x'] + geometry['x']
                y = dock['y'] - offset['y'] + geometry['y']
                sample['action'] = [x, y, geometry['width'], geometry['height']]
                if (0 <= box['x'] <= output['width'] - box['width'] and bar['y'] + bar['height'] <= box['y']
                        and box['y'] + box['height'] <= dock['y']
                        and box['x'] <= x <= box['x'] + box['width'] - geometry['width']
                        and box['y'] <= y <= box['y'] + box['height'] - geometry['height']):
                    return round((x + geometry['width']/2)*output['scale']), round((y + geometry['height']/2)*output['scale'])

            try:
                point = wait(actionable, 'the same focused Close Window fits above the Dock after hotplug')
            except AssertionError:
                (desk.run/'dock-hotplug-menu-failure.json').write_text(json.dumps(dict(
                    opening=opened['opening'], popup_before=before, samples=samples, current_menu=menu()), indent=2)+'\n')
                raise
        assert samples[0]['popup']['x'] != samples[1]['popup']['x'], samples
        if not desk.remote:
            screenshot = desk.run/'dock-menu-after-hotplug.png'
            capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
            desk.send('mousemove', *point, 'click', 1)
        else:
            screenshot = None
            desk.send('key', 'Return')
        popup, *_, opening = opened['opening'].split(':')

        def submitted_dock_close():
            last = shell()['window_actions']['last'] or {}
            if (last.get('popup') == popup and last.get('opening') == opening and last.get('consumed')
                    and last.get('operation') == 'close' and last.get('window') == str(first['id']) and menu() is None):
                return last

        try:
            reply = wait(submitted_dock_close, 'the original menu submits Close to the original Notes')
        except AssertionError:
            metrics = desk.control.request('metrics')
            (desk.run/'dock-hotplug-click-failure.json').write_text(json.dumps(dict(
                samples=samples, click=point, popup=metrics['shell_popup_geometry'], menu=menu(),
                input=metrics['shell_input']), indent=2)+'\n')
            raise
        record('the original Dock menu and focused Close Window survive unplug and replug',
               opening=opened['opening'], samples=samples, reply=reply,
               screenshot=str(screenshot.relative_to(ROOT)) if screenshot else None)
    elif resize_menu:
        output = desk.state()['outputs'][0]
        narrow = (640, 480) if desk.remote else (320, 320)
        wide = (output['width'], output['height'])
        if dual_resize_menu:
            assert len(desk.state()['outputs']) == 2
            wide = (1600, 800)
            if desk.remote:
                narrow = (640, 480) if right_dock else (1280, 480)
            else:
                narrow = (640, 320)
        scale = output['scale']
        layout = [(entry['name'], entry['scale'], entry['rotation']) for entry in desk.state()['outputs']]

        def resize(width, height):
            if right_dock:
                physical = (round(width * scale), round(height * scale))
                subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                                *map(str, physical)], env=desk.env, check=True, timeout=5)
            elif desk.remote:
                desk.remote.configure_output(width, height, scale)
            else:
                desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
            def settled():
                state = desk.state()
                current = state['outputs'][0]
                published = shell()['state']
                shell_output = published['outputs'][0]
                if dual_resize_menu:
                    physical = (round(width * scale), round(height * scale))
                    canvas = state.get('output_canvas', {})
                    current_layout = [(entry['name'], entry['scale'], entry['rotation'])
                                      for entry in state['outputs']]
                    return (len(state['outputs']) == len(published['outputs']) == 2
                            and current_layout == layout
                            and (canvas.get('physical_width'), canvas.get('physical_height')) == physical
                            and current['configuration_id'] == current['presented_configuration_id']
                            and all((a['width'], a['height']) == (b['width'], b['height'])
                                    for a, b in zip(state['outputs'], published['outputs'])))
                return (current['width'], current['height']) == (width, height) \
                    and current['configuration_id'] == current['presented_configuration_id'] \
                    and (shell_output['width'], shell_output['height']) == (width, height)

            wait(settled, 'Core presents the requested size and Shell observes it')

        if dual_resize_menu:
            resize(*wide)
        if right_dock:
            appearance = Path(desk.session['session_profile'])/'config/luma/appearance.json'
            appearance.parent.mkdir(mode=0o700, exist_ok=True)
            write_private_json(appearance, dict(version=1, scheme='light', dock_position='right'))
            wait(lambda: desk.state()['dock_position'] == shell()['state']['dock_position'] == 'right',
                 'Core and Shell apply the live right Dock preference')
        menu, opened = focus_dock_close(first['id'])
        popup_before = desk.control.request('metrics')['shell_popup_geometry']

        def right_gap(popup):
            dock = next(w for w in desk.state()['windows'] if w['shell_panel'] == 'dock' and w['visible'])
            return dock['x'] - popup['x'] - popup['width']

        expected_gap = right_gap(popup_before) if right_dock else None
        if right_dock:
            assert expected_gap == 8, popup_before
        resize(*narrow)

        def focused_close():
            current = menu()
            if not current or current['opening'] != opened['opening'] or not current['native_focused']:
                return None
            return next((item for item in current['state_controls']
                         if item['operation'] == 'close' and item['window'] == str(first['id'])
                         and item['focused'] and item['in_view'] and item['geometry']['enabled']), None)

        popup, *_, opening = opened['opening'].split(':')

        def submitted_dock_close():
            last = shell()['window_actions']['last'] or {}
            return last if last.get('popup') == popup and last.get('opening') == opening \
                and last.get('operation') == 'close' and last.get('window') == str(first['id']) \
                and last.get('consumed') and menu() is None else None

        try:
            close_button = wait(focused_close, 'resizing keeps the focused Close Window within the original menu viewport')
            dimension = 'width' if right_dock else 'height'
            popup_after = wait(lambda: rect if (rect := desk.control.request('metrics')['shell_popup_geometry'])
                               and rect[dimension] < popup_before[dimension] else None,
                               'Core presents the resized geometry for the original popup')
            if right_dock:
                def anchored():
                    box = desk.control.request('metrics')['shell_popup_geometry']
                    # Width and height can arrive in separate commits. Do not
                    # save the old height as the reference for the next resize.
                    if not box or box['width'] >= popup_before['width'] or right_gap(box) != expected_gap:
                        return None
                    state = desk.state()
                    primary = state['outputs'][0]
                    button = focused_close()
                    if not button or box['y'] + box['height'] > primary['y'] + primary['height']:
                        return None
                    dock = next(w for w in state['windows'] if w['shell_panel'] == 'dock' and w['visible'])
                    if window_control_point(button, dock, box, scale):
                        return box, button

                try:
                    popup_after, close_button = wait(anchored, 'the resized menu stays next to the right Dock', 4)
                except AssertionError as error:
                    box = desk.control.request('metrics')['shell_popup_geometry']
                    raise AssertionError(dict(before=popup_before, after=box, expected_gap=expected_gap,
                                              actual_gap=right_gap(box))) from error
            resize(*wide)
            wait(lambda: focused_close()
                 and desk.control.request('metrics')['shell_popup_geometry'] == popup_before,
                 'the same popup restores its original geometry and focus when widened')
            resize(*narrow)
            wait(lambda: focused_close()
                 and desk.control.request('metrics')['shell_popup_geometry'] == popup_after,
                 'the same popup fits when narrowed again')
            state = desk.state()
            dock = next(w for w in state['windows'] if w['shell_panel'] == 'dock' and w['visible'])
            bar = next(w for w in state['windows'] if w['shell_panel'] == 'menu_bar' and w['visible'])
            primary = state['outputs'][0]
            assert primary['x'] <= popup_after['x']
            assert popup_after['x'] + popup_after['width'] <= primary['x'] + primary['width']
            assert bar['y'] + bar['height'] <= popup_after['y']
            if right_dock:
                assert popup_after['y'] + popup_after['height'] <= primary['y'] + primary['height']
                assert right_gap(popup_after) == expected_gap
            else:
                assert popup_after['y'] + popup_after['height'] <= dock['y']
            if desk.remote:
                desk.send('key', 'Return')
            else:
                def button_center():
                    chosen = focused_close()
                    if not chosen:
                        return None
                    rect = chosen['geometry']
                    offset = dock['geometry_offset']
                    x = dock['x'] - offset['x'] + rect['x'] + rect['width'] / 2
                    y = dock['y'] - offset['y'] + rect['y'] + rect['height'] / 2
                    if (popup_after['x'] <= x < popup_after['x'] + popup_after['width']
                            and popup_after['y'] <= y < popup_after['y'] + popup_after['height']):
                        return round(x * output['scale']), round(y * output['scale'])

                desk.send('mousemove', *wait(button_center, 'the original Close button is inside the resized popup'),
                          'click', 1)
            reply = wait(submitted_dock_close, 'the same resized popup submits Close for the original window')
        except AssertionError:
            snapshot = shell()
            core = desk.control.request('metrics')
            (desk.run/'resized-window-menu-failure.json').write_text(json.dumps(
                dict(opened=opened, current=menu(), shell=snapshot,
                     popup_before=popup_before, popup_after=core['shell_popup_geometry'],
                     core_input=core['shell_input']), indent=2)+'\n')
            raise
        record('the focused Close Window follows the narrowed viewport and still targets the original window',
               before=list(wide), after=list(narrow), button=close_button, outputs=len(state['outputs']),
               popup_before=popup_before, popup_after=popup_after, gap_to_right_dock=expected_gap, reply=reply)
    else:
        reply = activate_window_menu(desk.control, desk.run, first['id'], desk.send, operation='close',
                                     pointer=not desk.remote)['window_action']
    assert reply['action_state'] == 'submitted'

    wait(discard_visible, 'the original Notes receives its real unsaved document prompt')
    assert find_window(first['id']) and find_window(second['id'])
    wait(lambda: find_window(first['id'])['active'] and not desk.state()['dock_keyboard']['active'],
         'keyboard focus leaves the Dock for the requesting window')
    desk.send('keydown', 'alt', 'keydown', 'space')
    try:
        wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 2,
             'Core observes Alt+Space while the real application prompt has focus')
    finally:
        desk.send('keyup', 'space', 'keyup', 'alt')
    wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0,
         'both shortcut keys are released')
    assert discard_visible() and not NOTES.diagnostic(desk.run, first)[1]['chrome']['chrome']['menuOpened']
    desk.send('key', 'Escape')
    wait(lambda: not discard_visible(), 'cancel dismisses the application prompt')
    NOTES.note_state(desk.run, first, 'First unsaved note', dirty=True)
    NOTES.note_state(desk.run, second, 'Second unsaved note', dirty=True, slot=2)
    record('the Dock reaches the original Notes prompt, Alt+Space leaves it focused and Escape keeps both drafts',
           reply=reply)
    if hotplug_menu:
        menu, opened = focus_dock_close(first['id'])
        previous = shell()['window_actions']['last']
        desk.send('keydown', 'Return')
        try:
            wait(lambda: shell()['window_actions']['pending'] == 1, 'the original Dock Close Window is held')
            toggle_secondary(False)
            wait(lambda: menu() is None and shell()['window_actions']['pending'] == 0,
                 'hotplug retires the original held confirmation')
        finally:
            desk.send('keyup', 'Return')
        if desk.state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
        wait(lambda: find_window(first['id'])['active'], 'the original Notes regains actual focus')
        wait(lambda: desk.control.request('metrics')['keyboard_pressed_count'] == 0, 'the held key release drains')
        assert shell()['window_actions']['last'] == previous and not discard_visible()
        if not NOTES.diagnostic(desk.run, first)[1].get('focused'):
            NOTES.click_button(desk, find_window(first['id']), 'noteEditor')
        wait(lambda: NOTES.diagnostic(desk.run, first)[1].get('focused'), 'the original Notes editor has focus')
        desk.send('key', 'End', 'type', '--clearmodifiers', '--', ' after unplug')
        NOTES.note_state(desk.run, first, 'First unsaved note after unplug', dirty=True)
        NOTES.note_state(desk.run, second, 'Second unsaved note', dirty=True, slot=2)
        record('hotplug cancels a held confirmation and original Notes accepts new typing', retired=opened['opening'])
    if resize_menu:
        resize(*wide)
        menu, opened = focus_dock_close(first['id'])
        previous = shell()['window_actions']['last']
        desk.send('keydown', 'Return')
        try:
            wait(lambda: shell()['window_actions']['pending'] == 1, 'the original Dock button holds its confirmation')
            pressed = desk.control.request('metrics')['shell_input']
            assert (pressed['last']['kind'], pressed['last']['code'], pressed['last']['state']) == ('key', 28, 1)
            resize(*narrow)
            wait(lambda: focused_close() and shell()['window_actions']['pending'] == 0,
                 'the same resized menu keeps Close Window focused and retires the held confirmation')
            retired = desk.control.request('metrics')['shell_input']
            assert retired['revoked'] > pressed['revoked'] and retired['last'] != pressed['last']
        finally:
            desk.send('keyup', 'Return')
        desk.send('key', 'Left')
        wait(lambda: menu() and menu()['opening'] == opened['opening']
             and any(item['focused'] and item['operation'] != 'close' for item in menu()['state_controls']),
             'a new navigation key reaches another control in the original menu')
        desk.send('key', 'Right')
        wait(focused_close, 'fresh navigation returns to the original Close Window control')
        assert shell()['window_actions']['last'] == previous and not discard_visible()
        popup, *_, opening = opened['opening'].split(':')
        desk.send('key', 'KP_Enter')
        reply = wait(submitted_dock_close, 'a new keypad confirmation submits Close from the same resized menu')
        wait(discard_visible, 'the original Notes receives the prompt after the new confirmation')
        desk.send('key', 'Escape')
        wait(lambda: not discard_visible() and find_window(first['id'])['active'], 'the original Notes regains focus')
        NOTES.note_state(desk.run, first, 'First unsaved note', dirty=True)
        NOTES.note_state(desk.run, second, 'Second unsaved note', dirty=True, slot=2)
        resize(*wide)
        record('resizing retires held Return while the same Dock menu accepts a fresh Close Window action',
               preserved_opening=opened['opening'], revoked_before=pressed['revoked'],
               revoked_after=retired['revoked'], reply=reply)

    if desktop_contexts:
        create_workspace = runpy.run_path(str(ROOT/'scripts/verify-window-overview.py'))['create_workspace']
        create_workspace(desk)
        desk.send('key', 'Super_L+Left')
        wait(lambda: desk.state()['workspaces']['active'] == '1', 'return to the original Notes desktop')
        FOCUS_NOTES(desk, second, 2)
        desk.send('key', 'Super_L+Shift_L+Right')
        wait(lambda: find_window(second['id'])['workspace'] == '2', 'move only the other Notes window')
        desk.send('key', 'Super_L+Right')
        wait(lambda: find_window(second['id'])['active'] and desk.state()['workspaces']['active'] == '2',
             'the other draft has focus on Desktop 2')
        assert find_window(first['id'])['workspace'] == '1' and not find_window(first['id'])['visible']
        if shell_recovery:
            menu, old = focus_dock_close(first['id'])
            manifest, _, _, generation = wait(lambda: presented_shell(desk.control, desk.run),
                                               'the original Shell generation is presented')
            original_workspaces = desk.state()['workspaces']
            epoch = desk.control.epoch
            desk.send('keydown', 'Return')
            try:
                wait(lambda: shell()['window_actions']['pending'] == 1,
                     'the original Dock owns a pending Close Window press')
                assert menu()['opening'] == old['opening'] and not discard_visible()
                held = desk.control.request('metrics')
                assert held['keyboard_pressed_count'] == held['system_keys']['physical_keys'] == 1
                send_owned(manifest['shell_pid'], signal.SIGKILL)
                replacement, _, diagnostic, new_generation = wait(
                    lambda: presented_shell(desk.control, desk.run, previous=manifest['shell_pid']),
                    'the replacement Shell authenticates and presents both panels', 20)
                assert replacement['shell_last_exit']['pid'] == manifest['shell_pid']
                assert replacement['shell_last_exit']['exit_code'] == -signal.SIGKILL
                assert replacement['compositor_pid'] == manifest['compositor_pid']
                assert int(new_generation) > int(generation) and desk.control.epoch == epoch
                assert not any(row['visible'] for row in diagnostic['switcher_ui']['window_menus'])
                assert diagnostic['window_actions']['pending'] == 0 and not discard_visible()
                assert desk.state()['workspaces'] == original_workspaces
                wait(lambda: find_window(second['id'])['active'] and not desk.state()['dock_keyboard']['active'],
                     'actual focus returns to the other draft on Desktop 2')
                retired = desk.control.request('metrics')
                keys = retired['system_keys']
                assert retired['keyboard_pressed_count'] == 0 and keys['physical_keys'] == keys['consumed_keys'] == 1, keys
                record('replacing the Shell retires a held Close Window action and restores the original workspace focus',
                       old_shell=manifest['shell_pid'], new_shell=replacement['shell_pid'],
                       old_generation=generation, new_generation=new_generation,
                       workspace=original_workspaces['active'], focused_window=second['id'],
                       retired_seat_keys=retired['keyboard_pressed_count'], retired_system_keys=keys)
                fresh, reopened = focus_dock_close(first['id'], pointer_entry=True)
                assert reopened['opening'] != old['opening']
            finally:
                desk.send('keyup', 'Return')
            def released():
                current = desk.control.request('metrics')
                keys = current['system_keys']
                return current['keyboard_pressed_count'] == keys['physical_keys'] == keys['consumed_keys'] == 0

            wait(released, 'the old physical Return release is consumed')
            # In the compact right-click popup Left returns to the main page.
            nested = fresh().get('page') == 'window'
            desk.send('key', 'Right' if nested else 'Left')
            wait(lambda: (current := fresh()) and any(item['focused'] and item['operation'] != 'close'
                 for item in current['state_controls']), 'the replacement popup processes a new key after the old release')
            if nested:
                desk.send('key', 'Left')
                wait(lambda: (current := fresh()) and current['page'] == 'main'
                     and current['window_actions_page']['focused'], 'Left returns to the same Window actions entry')
            assert fresh()['opening'] == reopened['opening'] and shell()['window_actions']['pending'] == 0
            assert not shell()['window_actions']['last'] and not discard_visible()
            if desk.remote:
                lease = desk.control.request('remote_input_status')['remote_input']
                assert lease['phase'] == 'active' and lease['browser_lease'] == desk.remote.lease
            desk.send('key', 'Escape')
            wait(lambda: fresh() is None, 'Escape closes only the replacement popup')
            if desk.state()['dock_keyboard']['active']:
                desk.send('key', 'Escape')
            wait(lambda: find_window(second['id'])['active'], 'the original draft receives input after recovery')
            NOTES.note_state(desk.run, first, 'First unsaved note', dirty=True)
            desk.send('key', 'End', 'type', '--clearmodifiers', '--', '!')
            NOTES.note_state(desk.run, second, 'Second unsaved note!', dirty=True, slot=2)
            desk.send('key', 'BackSpace')
            NOTES.note_state(desk.run, second, 'Second unsaved note', dirty=True, slot=2)
            record('releasing the old key cannot close a window from the replacement popup',
                   old_opening=old['opening'], new_opening=reopened['opening'])
        for source in ('another desktop', 'Show Desktop'):
            minimize_first = minimized and source == 'another desktop'
            if minimize_first:
                activate_window_menu(desk.control, desk.run, first['id'], desk.send, operation='minimize')
                wait(lambda: find_window(first['id'])['minimized'], 'the original draft is minimized on Desktop 1')
                assert desk.state()['workspaces']['active'] == '2'
            if source == 'Show Desktop':
                desk.send('key', 'Super_L+d')
                wait(lambda: desk.state()['workspaces']['desktop_shown'] and not find_window(first['id'])['visible'],
                     'Show Desktop hides the original draft')
            before = desk.state()['workspaces']
            reply = activate_window_menu(desk.control, desk.run, first['id'], desk.send, operation='close',
                                         pointer=not desk.remote)['window_action']
            assert reply['action_state'] == 'submitted'
            wait(discard_visible, f'Notes receives its real unsaved document prompt from {source}')
            wait(lambda: desk.state()['workspaces']['active'] == '1'
                 and not desk.state()['workspaces']['desktop_shown']
                 and find_window(first['id'])['active'] and find_window(first['id'])['visible']
                 and first['id'] in desk.control.request('metrics')['presented_windows']
                 and not desk.state()['dock_keyboard']['active'], f'the prompt is visible and receives focus from {source}')
            desk.send('key', 'Escape')
            wait(lambda: not discard_visible(), f'Escape reaches the original draft after closing from {source}')
            NOTES.note_state(desk.run, first, 'First unsaved note', dirty=True)
            NOTES.note_state(desk.run, second, 'Second unsaved note', dirty=True, slot=2)
            assert find_window(first['id'])['workspace'] == '1' and find_window(second['id'])['workspace'] == '2'
            record(f'Close Window from {source} reveals the selected draft and allows cancellation', reply=reply,
                   from_workspace=before['active'], desktop_was_shown=before['desktop_shown'],
                   target_workspace=find_window(first['id'])['workspace'], other_window=second['id'],
                   was_minimized=minimize_first)

        choose_workspace = runpy.run_path(str(ROOT/'scripts/verify-workspace-profile.py'))['choose']
        assert desk.state()['workspaces']['last_window'] == str(first['id'])
        desk.send('key', 'Super_L+Right')
        wait(lambda: desk.state()['workspaces']['active'] == '2' and find_window(second['id'])['active'],
             'the second editor is active before its desktop closes')
        choose_workspace(desk, 'Close current Desktop')
        wait(lambda: desk.state()['workspaces']['active'] == '1' and find_window(second['id'])['workspace'] == '1',
             'closing Desktop 2 moves its original editor to Desktop 1')
        active = next((w['id'] for w in desk.state()['windows'] if w['active']), None)
        assert active == second['id'], dict(expected=second['id'], active=active, previous_neighbor=first['id'])
        desk.send('key', 'End', 'type', '--clearmodifiers', '--', '!')
        NOTES.note_state(desk.run, second, 'Second unsaved note!', dirty=True, slot=2)
        NOTES.note_state(desk.run, first, 'First unsaved note', dirty=True)
        desk.send('key', 'BackSpace')
        NOTES.note_state(desk.run, second, 'Second unsaved note', dirty=True, slot=2)
        record('closing the active desktop keeps typing in the same migrated editor',
               focused_window=active, neighbor_window=first['id'])

        choose_workspace(desk, 'New Desktop')
        wait(lambda: desk.state()['workspaces']['active'] == '3', 'the new desktop is active before switching back')
        desk.send('key', 'Super_L+Left')
        wait(lambda: desk.state()['workspaces']['active'] == '1' and find_window(second['id'])['active'],
             'the previous active editor returns after switching back')
        desk.send('key', 'Super_L+Shift_L+Right')
        wait(lambda: find_window(second['id'])['workspace'] == '3', 'the second editor moves to the new desktop')
        FOCUS_NOTES(desk, first, 1)
        desk.send('key', 'Super_L+Right')
        wait(lambda: desk.state()['workspaces']['active'] == '3' and find_window(second['id'])['active'],
             'the second editor owns focus on the third desktop')
        desk.send('key', 'Super_L+d')
        wait(lambda: desk.state()['workspaces']['desktop_shown'] and not find_window(second['id'])['visible'],
             'Show Desktop hides the second editor before another closure')
        choose_workspace(desk, 'Close current Desktop')
        wait(lambda: desk.state()['workspaces']['active'] == '1' and find_window(first['id'])['active'],
             'closing a desktop with its windows hidden restores neighbor focus')
        assert find_window(second['id'])['workspace'] == '1'
        record('closing from Show Desktop restores the neighboring desktop editor',
               focused_window=first['id'], migrated_window=second['id'])

    FOCUS_NOTES(desk, first, 1)
    reply = close_from_top(first['id'])
    wait(discard_visible, 'the Window menu also reaches the original application prompt')
    NOTES.click_button(desk, first, 'discardNote')
    wait(lambda: not find_window(first['id']), 'confirming discard closes only the requested window')
    assert find_window(second['id'])['pid'] == second['pid']
    NOTES.note_state(desk.run, second, 'Second unsaved note', dirty=True, slot=2)
    record('the Window menu closes only the originally selected window after its own confirmation', reply=reply)

    x11 = wait(lambda: next((window for window in desk.state()['windows'] if window['title'] == 'Luma X11 Probe'
                            and window['mapped'] and window['can_close']), None),
               'an actual XWayland GTK window advertises graceful close')
    x11_env = dict(os.environ, DISPLAY=desk.session['xwayland_display'], XAUTHORITY=desk.session['xwayland_authority'])

    def property_command(*args):
        return subprocess.check_output(['xprop', '-id', str(x11['x11_id']), *args], env=x11_env, text=True, timeout=5)

    assert 'WM_DELETE_WINDOW' in property_command('WM_PROTOCOLS')
    property_command('-remove', 'WM_PROTOCOLS')
    wait(lambda: not find_window(x11['id'])['can_close'], 'the live X11 protocol change disables Close Window')
    activate_window_menu(desk.control, desk.run, x11['id'], desk.send)
    disabled = top_window(x11['id'])
    assert any(row['name'] == 'Close Window' and not row['enabled'] for row in disabled['actions'])
    desk.send('key', 'Escape')
    wait(lambda: not top_menu().get('visible') and panel().get('native_focused'), 'the menu returns to the title bar')
    desk.send('key', 'Escape')
    wait(lambda: find_window(x11['id'])['active'], 'the legacy X11 window remains open and receives focus')
    record('an XWayland window without a close protocol remains open and its menu disables Close Window')

    if minimized:
        activate_window_menu(desk.control, desk.run, x11['id'], desk.send, operation='minimize')
        wait(lambda: (window := find_window(x11['id'])) and window['minimized'] and not window['visible'],
             'the original XWayland window is actually minimized')
        assert not find_window(x11['id'])['can_close']

    property_command('-f', 'WM_PROTOCOLS', '32a', '-set', 'WM_PROTOCOLS', 'WM_DELETE_WINDOW')
    assert 'WM_DELETE_WINDOW' in property_command('WM_PROTOCOLS')
    wait(lambda: find_window(x11['id'])['can_close'], 'the original X11 window restores graceful close support')
    if minimized:
        reply = activate_window_menu(desk.control, desk.run, x11['id'], desk.send, operation='close',
                                     pointer=not desk.remote)['window_action']
        assert reply['action_state'] == 'deferred', reply
    else:
        reply = close_from_top(x11['id'])
    wait(lambda: not find_window(x11['id']), 'the GTK client handles its actual WM_DELETE_WINDOW message')
    assert find_window(second['id'])['pid'] == second['pid']
    FOCUS_NOTES(desk, second, 2)
    desk.send('key', 'End', 'type', '--clearmodifiers', '--', '.')
    NOTES.note_state(desk.run, second, 'Second unsaved note.', dirty=True, slot=2)
    record('an advertised WM_DELETE_WINDOW closes only the selected XWayland app and leaves Notes editable', reply=reply)
    if minimized:
        record('closing minimized XWayland waits for restore and honors the live close protocol', reply=reply)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--desktop-contexts', action='store_true')
    parser.add_argument('--minimized', action='store_true', help='close minimized Notes and XWayland windows through the Dock')
    parser.add_argument('--shell-recovery', action='store_true', help='replace the Shell while holding Close Window across workspaces')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--resize-menu', action='store_true', help='shrink the output while the Dock Close Window button has focus')
    modes.add_argument('--dual-resize-menu', action='store_true',
                       help='resize a mixed-scale canvas without disconnecting its secondary')
    modes.add_argument('--hotplug-menu', action='store_true', help='unplug and replug the secondary with the Dock window menu open')
    modes.add_argument('--scale-menu-return', action='store_true',
                       help='change scale during a held Dock confirmation, then check keyboard focus and reopen')
    parser.add_argument('--right-dock', action='store_true', help='test width changes next to the right-side Dock')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.right_dock and not args.dual_resize_menu:
        parser.error('--right-dock requires --dual-resize-menu')
    base = Path(tempfile.mkdtemp(prefix='window-menu-close-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    desktop_contexts = args.desktop_contexts or args.shell_recovery
    result = dict(passed=False, remote=args.remote_input, desktop_contexts=desktop_contexts,
                  shell_recovery=args.shell_recovery, minimized=args.minimized, resize_menu=args.resize_menu,
                  hotplug_menu=args.hotplug_menu, dual_resize_menu=args.dual_resize_menu,
                  scale_menu_return=args.scale_menu_return, right_dock=args.right_dock, checks=[])

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    try:
        product, bundle, launch = ROOT, None, HELPERS.launch
        if args.installed_bundle:
            product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
            result['installed_bundle'] = {name: bundle[name] for name in ('name', 'commit', 'profile')}
        profile_name = bundle['profile'] if bundle else 'release'
        flags = ('--profile', profile_name, '--with-x11')
        sources = [(ROOT, 'scripts/verify-window-menu-close.py'), (product, 'shell/Shell.qml'),
                   (product, 'shell/WorkspaceMenu.qml')]
        if args.scale_menu_return and not args.remote_input:
            flags += ('--max-output-size', '3200x2400')
        if args.hotplug_menu or args.dual_resize_menu:
            flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
            sources.extend([(product, shell_receipts_source(product)),
                            (product, 'crates/luma-compositor/src/control.rs'),
                            (product, 'crates/luma-compositor/src/handlers/xdg_shell.rs')])
        result['source_sha256'] = {name: hashlib.sha256((store/name).read_bytes()).hexdigest()
                                   for store, name in sources}
        with tempfile.TemporaryDirectory(prefix='luma-menu-close-') as temp:
            home, profile = (Path(temp)/name for name in ('home', 'profile'))
            home.mkdir(mode=0o700)
            run = base/'session'
            with launch(run, home, profile, remote=args.remote_input, demo=False,
                        extra_args=flags,
                        extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'}) as (process, session), \
                    ControlClient(session['runtime']) as control:
                result['compositor'] = session['compositor_build']
                if bundle:
                    assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                        product/'target'/profile_name/'luma-compositor')
                    assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(HELPERS.Desktop(run, session, control, remote), record, desktop_contexts,
                             args.shell_recovery, args.minimized, args.resize_menu or args.dual_resize_menu,
                             args.hotplug_menu, args.dual_resize_menu, args.scale_menu_return, args.right_dock,
                             check_decoration=not bundle)
                finally:
                    if remote:
                        remote.close(control)
            assert process.returncode == 0
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
