#!/usr/bin/env python3
"""Exercise Dock pins through real input and across a session restart."""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import runpy
import signal
import stat
import subprocess
import sys
import tempfile

from PIL import ImageChops

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from profile_record import read_private_json, write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import open_dock_options
from validation_remote import RemoteInput
from validation_shell_supervision import pause_shell, send_owned
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
PROBE = 'org.luma.LauncherProbe'
NOTES = 'org.luma.Probe'
PROBE_ENTRY = PROBE+'.desktop'
NOTES_ENTRY = 'org.luma.Notes.desktop'


def request_output_size(desk, size):
    if desk.remote:
        desk.remote.configure_output(*size, 1)
    else:
        desk.send('windowsize', '--sync', desk.session['host_window'], *size)


def output_size(snapshot):
    output = snapshot['outputs'][0]
    return output['width'], output['height']


def compact_output(desk):
    request_output_size(desk, (640, 480))
    wait(lambda: output_size(desk.state()) == (640, 480), 'the private desktop really uses the compact output')


def resize_with_confirmation(desk, shell, key, size, ready, *, paused=False):
    assert output_size(desk.state()) != size
    reports_down = 'down' in wait(ready, 'the original preference button is focused')
    assert reports_down or not paused
    pid = desk.session['shell_pid']
    released = False
    desk.send('keydown', key)
    try:
        before = wait(lambda: metrics if (metrics := desk.control.request('metrics'))['keyboard_pressed_count'] == 1
                      else None, 'the original preference confirmation is physically held')
        press = before['shell_input']['last']
        assert (press['kind'], press['code'], press['state']) == ('key', 96 if key == 'KP_Enter' else 28, 1)
        assert before['shell_registration']['pid'] == pid and before['shell_popup_geometry']
        if reports_down:
            wait(lambda: (item := ready()) and item['down'], 'the original preference button is armed before resizing')
        if paused:
            pause_shell(pid)
        request_output_size(desk, size)
        wait(lambda: output_size(desk.state()) == size, 'Core commits the new output size', 2)
        if not paused:
            wait(lambda: output_size(shell()['state']) == size and (item := ready()) and not item.get('down'),
                 'the visible preference control is ready before the old key is released')
        resized = desk.control.request('metrics')
        assert resized['shell_input']['revoked'] > before['shell_input']['revoked']
        assert resized['shell_popup_geometry'] and resized['keyboard_pressed_count'] == 1
        desk.send('keyup', key)
        released = True
        after = wait(lambda: metrics if not (metrics := desk.control.request('metrics'))['keyboard_pressed_count']
                     else None, 'Core handles the release of the old confirmation', 2)
        assert after['shell_input']['issued'] == resized['shell_input']['issued']
        if paused:
            assert Path('/proc', str(pid), 'stat').read_text().rsplit(') ', 1)[1].startswith('T ')
            assert after['shell_registration'] == before['shell_registration']
    finally:
        if paused:
            send_owned(pid, signal.SIGCONT)
        if not released:
            desk.send('keyup', key)

def exercise(desk, profile, entry, phase, record, *, from_launcher=False, reorder=False, drag=False,
             drag_remove=None, drag_add=None, side_chooser=None, auto_hide=False, accessibility=None, resize_confirmation=False,
             open_stopped=False, pin_edges=False):
    pin_file = profile/'config/luma/dock-pins.json'

    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def rows():
        return shell().get('dock_applications', [])

    def row(desktop_id):
        return next((item for item in rows() if item['pin_id'] == desktop_id), None)

    def view():
        return shell().get('switcher_ui', {})

    def layout():
        return [item['pin_id'] for item in rows() if item['pinned']]

    def saved(expected):
        wait(lambda: layout() == expected, 'pinned entries appear in the saved order')
        assert read_private_json(pin_file, 4096) == dict(version=1, entries=expected)
        assert stat.S_IMODE(pin_file.stat().st_mode) == 0o600
        assert [item['pin_id'] for item in rows()[:len(expected)]] == expected

    def focus_button(desktop_id):
        if desk.state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
            wait(lambda: not desk.state()['dock_keyboard']['active'], 'leave prior Dock focus')
        current = wait(lambda: row(desktop_id), 'original Dock row')
        key = 'application:'+str(current['id'])
        desk.send('key', 'Super_L+F6')
        wait(lambda: view().get('dock_focus') == 'launcher', 'real Dock keyboard entry')
        selected = 'launcher'
        for _ in view()['dock_controls']:
            if selected == key:
                break
            desk.send('key', 'Tab')
            selected = wait(lambda: focus if (focus := view().get('dock_focus')) and focus != selected else None,
                            'Dock advances to next visible item')
        assert selected == key
        return current

    def dock_action(desktop_id, action, label, *, cancel=False, pointer=False, moves=None, atspi=False,
                    confirm='Return', other_confirm=None, resize=None, paused=False):
        current = focus_button(desktop_id)
        dock_id = current['id']

        def menu():
            return next((item for item in view().get('window_menus', []) if item['dock_id'] == dock_id), {})

        footer_keys = ('retry_action', 'desktop_action_toggle', 'window_actions_page', 'options_action',
                       'back_action', 'pin_action', 'pin_move_left', 'pin_move_right',
                       'pin_move_start', 'pin_move_end', 'open_action')

        def focus_signature(state):
            return (tuple(item['focused'] for item in state['items']),
                    tuple(item['focused'] for item in state['state_controls']),
                    tuple(item['focused'] for item in state['desktop_actions']),
                    tuple(state.get(key, {}).get('focused') for key in footer_keys))

        if pointer:
            dock = next(window for window in desk.state()['windows'] if window.get('shell_panel') == 'dock')
            box = next(item['geometry'] for item in view()['dock_controls'] if item['key'] == f'application:{dock_id}')
            scale = desk.state()['outputs'][0]['scale']
            desk.send('mousemove', round((dock['x'] + box['x'] + box['width']/2)*scale),
                      round((dock['y'] + box['y'] + box['height']/2)*scale), 'click', 3)
        else:
            desk.send('key', 'Down')

        def opened_menu():
            item = menu()
            if not (item.get('native_focused') and item['visible'] and item['opening']):
                return None
            # Qt can first restore the previously focused button on the reused
            # popup window. Wait for this opening's initial focus before Tab.
            retry = item['retry_action']
            if retry['visible'] and retry['enabled']:
                initial = retry
            else:
                footer = [item.get(key, {}) for key in footer_keys]
                controls = item['items'] or item['desktop_actions'] or [control for control in footer
                                                                        if control.get('visible') and control.get('enabled')]
                initial = controls[0] if controls else {}
            return item if initial.get('focused') else None

        opened = wait(opened_menu, 'the original Dock popup receives its initial focus')
        if pointer and opened.get('window_actions_page', {}).get('visible'):
            opening = opened['opening']
            assert not opened['thumbnail_enabled'] and not any(i['visible'] for i in opened['state_controls']
                if i['operation'] in ('minimize', 'maximize', 'close'))
            desk.send('key', 'Right')
            wait(lambda: (m := menu()).get('page') == 'window' and m['opening'] == opening
                 and any(i['focused'] and i['in_view'] for i in m['state_controls']), 'Window actions opens on the original selection')
            desk.send('key', 'Left')
            opened = wait(lambda: m if (m := menu()).get('page') == 'main' and m['opening'] == opening
                          and m['window_actions_page']['focused'] and not m['thumbnail_enabled'] else None,
                          'Left returns to Window actions in the same compact menu')
        if action.startswith('pin_'):
            opened = open_dock_options(desk, menu, opened)
        elif action == 'open_action' and 'options_action' in opened:
            original = pin_file.read_bytes()
            opening = opened['opening']
            count = desk.state()['launch_intents']['total_accepted']
            open_dock_options(desk, menu, opened)
            desk.send('keydown', 'Return')
            try:
                wait(lambda: menu()['pin_action']['down'], 'hold Remove from Dock in Options')
                desk.send('key', 'Escape')
                opened = wait(lambda: m if (m := menu()).get('opening') == opening and m['options_action']['focused']
                              and m['page'] == 'main' and desk.control.request('metrics').get('shell_popup_geometry')
                              else None, 'Escape returns to the active main menu')
            finally:
                desk.send('keyup', 'Return')
            assert pin_file.read_bytes() == original
            assert desk.state()['launch_intents']['total_accepted'] == count
        button = opened.get(action, {})
        assert button.get('visible') and button.get('name') == label, f'Dock menu does not offer {label}'
        if moves is not None:
            assert all(bool(opened.get(key, {}).get('visible')) == present for key, present in moves.items())
        for _ in range(len(opened['items']) + len(opened['state_controls']) + len(opened['desktop_actions'])
                       + len(footer_keys)):
            info = menu()
            if info[action]['focused']:
                break
            before = focus_signature(info)
            desk.send('key', 'Tab')
            wait(lambda: (current_menu := menu()).get('visible') and
                 focus_signature(current_menu) != before, 'the next menu item receives actual focus')

        def ready_to_confirm():
            current_menu = menu()
            if (current_menu.get('native_focused') and current_menu['opening'] == opened['opening']
                    and current_menu[action]['focused'] and current_menu[action]['in_view']):
                return current_menu[action]

        selected = wait(ready_to_confirm, f'{label} has focus and is visible in the original Dock menu')
        if atspi:
            accessibility.press(label, 'push button')
        elif pointer:
            desk.send('mousemove', round((dock['x'] + selected['x'] + selected['width']/2)*scale),
                      round((dock['y'] + selected['y'] + selected['height']/2)*scale), 'click', 1)
        else:
            if resize:
                original = pin_file.read_bytes(), pin_file.stat().st_ino
                resize_with_confirmation(desk, shell, confirm, resize, ready_to_confirm, paused=paused)
                wait(lambda: (item := ready_to_confirm()) and not item['down'],
                     'the same original preference control is disarmed after the resize')
                desk.send('key', 'shift+Tab')

                def advanced():
                    current = menu()
                    updated = pin_file.read_bytes(), pin_file.stat().st_ino
                    assert updated == original, (label, 'the obsolete key release changed the ordered pins', updated)
                    return (current.get('native_focused') and current['opening'] == opened['opening']
                            and not current[action]['focused'])

                wait(advanced, 'a new navigation key still works in the same preference menu')
                desk.send('key', 'Tab')
                wait(ready_to_confirm, 'the original preference action receives focus again')
                moment = ' and releasing before Shell resumes' if paused else ''
                record(f'{label} keeps the ordered pin file after resizing with {confirm} held{moment}')
            if cancel and action != 'pin_action':
                mixed = ('key', other_confirm) if other_confirm else ()
                desk.send('keydown', confirm, *mixed, 'key', 'Escape', 'keyup', confirm)
            else:
                desk.send('key', 'Escape' if cancel else confirm)
        if cancel and opened.get('page') == 'options':
            wait(lambda: (m := menu()).get('opening') == opened['opening']
                 and m['options_action']['focused'], 'Escape returns to Options without executing the held command')
            desk.send('key', 'Escape')
        wait(lambda: not menu().get('visible'), 'the original Dock menu closes')
        if action == 'open_action' and 'options_action' in opened:
            wait(lambda: not desk.control.request('metrics').get('shell_popup_geometry')
                 and not desk.control.request('metrics').get('pointer_grabbed'),
                 'the original popup and grab retire when the parent menu closes')
            assert pin_file.read_bytes() == original
            record('Escape disarms held Remove, preserves fresh Open and retires the grab on dismissal')
        return dock_id

    def change_pin(desktop_id, pinned, **options):
        return dock_action(desktop_id, 'pin_action', 'Pin to Dock' if pinned else 'Remove from Dock', **options)

    def state(desktop_id, launch_state):
        return wait(lambda: item if (item := row(desktop_id)) and item['launch_state'] == launch_state else None,
                    'Dock state '+launch_state)

    def probe_command(kind, *, instance=None, **arguments):
        if instance is None:
            instance = row(PROBE_ENTRY)['instance']
        directory = desk.run/'applications'/instance
        probe = wait(lambda: SESSION['read'](directory/'probe.json'), 'real launcher probe')
        command = directory/'command.pending'
        command.write_text(json.dumps(dict(sequence=probe['command_sequence']+1, command=kind, **arguments)))
        command.replace(directory/'command.json')

    def launch_entry_from_dock(desktop_id, app_id):
        focus_button(desktop_id)
        desk.send('key', 'space')
        return wait(lambda: window if (window := desk.window(app_id)) and window['active'] else None,
                    'ordinary Space launches and activates the stopped Dock entry')

    def running_probe():
        return wait(lambda: probe if (probe := row(PROBE_ENTRY)) and probe['instance']
                    and probe['window_count'] == 1 else None,
                    'the application service has associated the probe window with its instance')

    def focus_running_probe():
        running_probe()
        return focus_button(PROBE_ENTRY)

    def drag_state():
        return view().get('dock_pin_drag', {})

    def escape_drag():
        desk.send('key', 'Escape')
        wait(lambda: not drag_state().get('active') and not view().get('dock_name_hint')
             and desk.control.request('metrics')['pointer_buttons_pressed'] == 1,
             'Escape withdraws the Dock preview before the original button is released')

    def frame():
        session = desk.session
        return capture(session['display'], session['xauthority'], None, session['host_window'])

    def dock_point(panel, x, y):
        offset = panel['geometry_offset']
        return round(panel['x']-offset['x']+x), round(panel['y']-offset['y']+y)

    def dock_visible():
        return any(w['shell_panel'] == 'dock' and w['visible'] for w in desk.state()['windows'])

    def reveal_dock():
        if not auto_hide:
            return
        output = desk.state()['outputs'][0]
        side = drag_remove or drag_add
        if side == 'bottom':
            point = (output['width']//2, output['height']-2)
        else:
            point = (2 if side == 'left' else output['width']-2, (output['height']+28)//2)
        desk.send('mousemove', *point)
        wait(dock_visible, 'the pointer edge reveals the auto-hidden Dock')

    def start_grip(entry_id, click=False):
        focus_button(entry_id)
        reveal_dock()
        desk.send('key', 'Escape')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'leave keyboard navigation for pointer drag')
        box = wait(lambda: next((item['pin_grip'] for item in view()['dock_buttons']
                                if item['pin_id'] == entry_id and item['pin_grip']['visible']), None),
                   'the application shows a real drag grip')
        panel = next(w for w in desk.state()['windows'] if w['shell_panel'] == 'dock')
        x, y = dock_point(panel, box['x']+box['width']/2, box['y']+box['height']/2)
        desk.send('mousemove', x, y, 'click' if click else 'mousedown', 1)
        return panel, x, y

    def pin_preview(panel, original_frame, action, text, message):
        hint = wait(lambda: h if (h := view().get('dock_name_hint', {})).get('text') == text
                    and drag_state().get(action) else None, message)
        assert dock_visible()
        assert panel['id'] in desk.control.request('metrics')['presented_windows']
        x = panel['x'] + hint['x']
        y = panel['y'] + hint['y']
        crop = tuple(round(value) for value in (x, y, x+hint['width'], y+hint['height']))

        def painted():
            delta = ImageChops.difference(original_frame.crop(crop), frame().crop(crop)).getbbox()
            return delta and delta[2]-delta[0] > hint['width']/2 and delta[3]-delta[1] >= 12

        wait(painted, 'the Dock pin preview has actual pixels on the private output')

    def remove_pins_by_drag(side):
        def grip(entry_id):
            panel, x, y = start_grip(entry_id)
            if side == 'bottom':
                return panel, lambda distance: (x, panel['y']-distance)
            edge = panel['x']+panel['width'] if side == 'left' else panel['x']
            return panel, lambda distance: (edge+distance if side == 'left' else edge-distance, y)

        def preview(panel, original_frame):
            pin_preview(panel, original_frame, 'remove', 'Remove from Dock',
                        'a removal preview is shown during the original drag')

        if phase == 'reopen':
            saved([])
            assert row(NOTES_ENTRY) is None and row(PROBE_ENTRY) is None
            record('reopening the same profile does not restore either removed pin')
            return

        compact_output(desk)
        wait(lambda: desk.state()['dock_position'] == side
             and view().get('dock_scroll', {}).get('vertical') == (side != 'bottom'),
             'the requested Dock edge is presented')
        probe = launch_entry_from_dock(PROBE_ENTRY, PROBE)
        instance = running_probe()['instance']
        saved([PROBE_ENTRY, NOTES_ENTRY])
        original = pin_file.read_bytes(), pin_file.stat().st_ino

        panel, destination = grip(PROBE_ENTRY)
        try:
            desk.send('mousemove', *destination(32))
            wait(lambda: dock_visible() and drag_state().get('active') and not drag_state().get('anchor'),
                 'a short move outside the strip is a real drag')
            assert not drag_state().get('remove')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not drag_state().get('active'), 'short release ends the original drag')
        if auto_hide:
            wait(lambda: not dock_visible(), 'releasing outside returns the Dock to auto-hide')
        assert (pin_file.read_bytes(), pin_file.stat().st_ino) == original
        record('releasing a short distance outside the Dock preserves both pins')

        panel, destination = grip(PROBE_ENTRY)
        try:
            before = frame()
            desk.send('mousemove', *destination(100))
            preview(panel, before)
            assert (pin_file.read_bytes(), pin_file.stat().st_ino) == original
            desk.send('mousemove', *destination(32))
            wait(lambda: drag_state().get('active') and not drag_state().get('remove'),
                 'moving back towards the Dock clears the removal target')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not drag_state().get('active'), 'returning towards the Dock ends the drag')
        assert (pin_file.read_bytes(), pin_file.stat().st_ino) == original
        record('the removal preview is painted and moving back cancels it without rewriting pins')

        panel, destination = grip(PROBE_ENTRY)
        try:
            before = frame()
            desk.send('mousemove', *destination(100))
            preview(panel, before)
            escape_drag()
            if auto_hide:
                wait(lambda: not dock_visible(), 'Escape outside the reveal area hides the Dock')
            desk.send('mousemove', *destination(88), 'mousemove', *destination(100))
        finally:
            desk.send('mouseup', 1)
        assert (pin_file.read_bytes(), pin_file.stat().st_ino) == original
        assert not drag_state().get('active') and desk.window(PROBE)['id'] == probe['id']
        record('Escape cancels an armed removal and the old release preserves the pins and window')

        panel, destination = grip(PROBE_ENTRY)
        try:
            before = frame()
            desk.send('mousemove', *destination(100))
            preview(panel, before)
            dimensions = dict(width=720, height=540, scale=1.0)
            reply = (desk.remote.configure_output(**dimensions) if desk.remote else
                     desk.control.request('configure_output', **dimensions))
            assert reply['status'] == 'accepted', reply
            wait(lambda: desk.state()['outputs'][0]['presented_configuration_id'] == reply['configuration_id'],
                 'the newly sized output is presented')
            wait(lambda: not drag_state().get('active') and not view().get('dock_name_hint', {}),
                 'moving the Dock with the button held cancels the removal preview')
        finally:
            desk.send('mouseup', 1)
        assert (pin_file.read_bytes(), pin_file.stat().st_ino) == original
        compact_output(desk)
        record('changing the Dock layout during an armed drag preserves the pins after release')

        if desk.remote:
            panel, destination = grip(PROBE_ENTRY)
            try:
                before = frame()
                desk.send('mousemove', *destination(100))
                preview(panel, before)
                desk.remote.cancel_pointer()
                wait(lambda: not drag_state().get('active') and (not auto_hide or not dock_visible()),
                     'browser pointer cancellation retires the gesture and restores Dock visibility')
            finally:
                desk.send('mouseup', 1)
            assert (pin_file.read_bytes(), pin_file.stat().st_ino) == original
            record('cancelling the remote pointer over the removal target saves nothing')

        if desk.remote:
            panel, destination = grip(PROBE_ENTRY)
            before = frame()
            desk.send('mousemove', *destination(100))
            preview(panel, before)
            desk.remote.close(desk.control)
            wait(lambda: not drag_state().get('active') and not view().get('dock_name_hint', {}),
                 'retiring the RFB pointer clears the removal preview')
            if auto_hide:
                wait(lambda: not dock_visible(), 'the original Dock hides with the retired pointer')
            assert (pin_file.read_bytes(), pin_file.stat().st_ino) == original
            desk.remote = RemoteInput(desk.session, desk.run, desk.control)
            record('disconnecting over the removal target keeps both pins')
        else:
            panel, destination = grip(PROBE_ENTRY)
            session = desk.session
            other = X11Windows(session['display'], session['xauthority'])
            try:
                before = frame()
                desk.send('mousemove', *destination(100))
                preview(panel, before)
                window = other.create('Private Dock drag focus target')
                other.map(window)
                desk.send('windowfocus', '--sync', window)
                wait(lambda: not drag_state().get('active') and (not auto_hide or not dock_visible()),
                     'losing the host focus retires the held Dock drag')
            finally:
                other.close()
                desk.send('windowfocus', '--sync', session['host_window'])
                desk.send('mouseup', 1)
            assert (pin_file.read_bytes(), pin_file.stat().st_ino) == original
            record('losing native host focus over the removal target saves nothing')

        panel, destination = grip(PROBE_ENTRY)
        try:
            before = frame()
            desk.send('mousemove', *destination(100))
            preview(panel, before)
        finally:
            desk.send('mouseup', 1)
        saved([NOTES_ENTRY])
        running = wait(lambda: r if (r := row(PROBE_ENTRY)) and not r['pinned'] and r['instance'] == instance
                       else None, 'the same running instance remains in the running section')
        assert running['window_count'] == 1 and desk.window(PROBE)['id'] == probe['id']
        wait(lambda: not drag_state().get('active') and not view().get('dock_name_hint', {}),
             'confirming removal clears the preview')
        if auto_hide:
            wait(lambda: not dock_visible(), 'committing outside hides the Dock after the paired release')
        record('dropping a running pin removes its shortcut and keeps the same application and window')

        panel, destination = grip(NOTES_ENTRY)
        try:
            before = frame()
            desk.send('mousemove', *destination(100))
            preview(panel, before)
        finally:
            desk.send('mouseup', 1)
        saved([])
        assert row(NOTES_ENTRY) is None and desk.window(NOTES) is None
        assert desk.window(PROBE)['id'] == probe['id']
        record('the sole stopped pin can be removed by the same gesture without launching it')

    def add_pins_by_drag(side):
        files_entry = 'org.luma.Files.desktop'
        if phase == 'reopen':
            saved([NOTES_ENTRY, PROBE_ENTRY, files_entry])
            state(NOTES_ENTRY, 'stopped')
            state(PROBE_ENTRY, 'stopped')
            state(files_entry, 'stopped')
            assert not desk.window(NOTES) and not desk.window(PROBE)
            launch_entry_from_dock(PROBE_ENTRY, PROBE)
            record('the dragged pins survive restart in order and the original shortcut launches again')
            return

        def proposal(panel, anchor, after=False):
            area = view()['dock_area']
            vertical = side != 'bottom'
            if anchor:
                box = next(item['geometry'] for item in view()['dock_buttons'] if item['pin_id'] == anchor)
                fraction = .75 if after else .25
                x = box['x'] + box['width']*(.5 if vertical else fraction)
                y = box['y'] + box['height']*(fraction if vertical else .5)
            else:
                x = area['x'] + (area['width']/2 if vertical else 7)
                y = area['y'] + (7 if vertical else area['height']/2)
            before = frame()
            # Leave the strip first so the gesture crosses the drag distance
            # even when the grip is adjacent to the first insertion slot.
            desk.send('mousemove', *dock_point(panel, x-20 if vertical else x, y if vertical else -25))
            desk.send('mousemove', *dock_point(panel, x, y))
            wait(lambda: drag_state().get('anchor') == anchor and drag_state().get('insert')
                 and drag_state().get('after') == after, 'the requested insertion point is offered')
            pin_preview(panel, before, 'insert', 'Pin to Dock', 'the valid slot displays a pin preview')
            return dock_point(panel, x, y)

        compact_output(desk)
        wait(lambda: desk.state()['dock_position'] == side
             and view().get('dock_scroll', {}).get('vertical') == (side != 'bottom'),
             'the requested Dock edge is presented')
        reveal_dock()
        probe = desk.open_app('Launcher Probe', PROBE)
        original = running_probe()
        saved([])
        untouched = pin_file.read_bytes(), pin_file.stat().st_ino
        launches = desk.state()['launch_intents']['total_accepted']
        start_grip(PROBE_ENTRY, click=True)
        assert (pin_file.read_bytes(), pin_file.stat().st_ino) == untouched
        assert desk.state()['launch_intents']['total_accepted'] == launches
        assert desk.window(PROBE)['id'] == probe['id']
        record('clicking the running grip does not pin or start another instance')

        panel, x, y = start_grip(PROBE_ENTRY)
        try:
            proposal(panel, '')
            assert (pin_file.read_bytes(), pin_file.stat().st_ino) == untouched
            desk.send('mousemove', x, y-36 if side == 'bottom' else y+96)
            wait(lambda: drag_state().get('active') and not drag_state().get('insert'),
                 'moving away withdraws the pin preview')
        finally:
            desk.send('mouseup', 1)
        assert (pin_file.read_bytes(), pin_file.stat().st_ino) == untouched
        record('the empty pin section paints the insertion preview and an outside drop does not save')

        panel, _, _ = start_grip(PROBE_ENTRY)
        try:
            x, y = proposal(panel, '')
            escape_drag()
            desk.send('mousemove', x+2, y+2, 'mousemove', x, y)
        finally:
            desk.send('mouseup', 1)
        assert (pin_file.read_bytes(), pin_file.stat().st_ino) == untouched
        assert not drag_state().get('active') and desk.window(PROBE)['id'] == probe['id']
        record('Escape cancels the first insertion while held without saving a pin or changing the window')

        content = entry.read_bytes()
        replacement = entry.with_name('.'+entry.name+'.tmp')
        changed = b''.join(b'Exec=/usr/bin/true\n' if line.startswith(b'Exec=') else line
                           for line in content.splitlines(keepends=True))
        assert changed != content
        panel, _, _ = start_grip(PROBE_ENTRY)
        try:
            proposal(panel, '')
            replacement.write_bytes(changed)
            replacement.replace(entry)
            wait(lambda: (item := row(PROBE_ENTRY)) and item['entry_fingerprint']
                 and item['entry_fingerprint'] != original['entry_fingerprint']
                 and item['can_pin'] and not drag_state().get('active'),
                 'a still-pinnable replacement cancels the original armed drag')
        finally:
            desk.send('mouseup', 1)
            replacement.write_bytes(content)
            replacement.replace(entry)
        wait(lambda: row(PROBE_ENTRY)['entry_fingerprint'] == original['entry_fingerprint'],
             'restoring the directory entry allows a new drag')
        assert (pin_file.read_bytes(), pin_file.stat().st_ino) == untouched
        record('the pending release cannot pin a changed catalog entry with the same app ID')

        if desk.remote:
            panel, _, _ = start_grip(PROBE_ENTRY)
            proposal(panel, '')
            desk.remote.close(desk.control)
            wait(lambda: not drag_state().get('active') and not view().get('dock_name_hint'),
                 'retiring the RFB pointer clears the armed slot')
            assert (pin_file.read_bytes(), pin_file.stat().st_ino) == untouched
            desk.remote = RemoteInput(desk.session, desk.run, desk.control)
            record('retiring the remote pointer after showing the insertion point does not pin the app')

        panel, _, _ = start_grip(PROBE_ENTRY)
        try:
            proposal(panel, '')
        finally:
            desk.send('mouseup', 1)
        saved([PROBE_ENTRY])
        current = row(PROBE_ENTRY)
        assert (current['id'], current['instance'], current['window_count']) == (
            original['id'], original['instance'], 1)
        assert desk.window(PROBE)['id'] == probe['id']
        record('dropping into an empty pinned section preserves the original running app and window')

        reveal_dock()
        notes = desk.open_app('Luma Notes', NOTES, desktop_id=NOTES_ENTRY)
        original_notes = wait(lambda: (item := row(NOTES_ENTRY)) and item['window_count'] == 1 and item,
                              'the original Notes window is associated with the running row')
        panel, _, _ = start_grip(NOTES_ENTRY)
        try:
            proposal(panel, PROBE_ENTRY)
        finally:
            desk.send('mouseup', 1)
        saved([NOTES_ENTRY, PROBE_ENTRY])
        assert row(NOTES_ENTRY)['id'] == original_notes['id'] and desk.window(NOTES)['id'] == notes['id']
        assert row(PROBE_ENTRY)['id'] == original['id']
        record('dropping in front of a pin inserts the live Notes at the indicated position')

        reveal_dock()
        files = desk.open_app('Files', 'org.luma.Files', desktop_id=files_entry)
        original_files = wait(lambda: (item := row(files_entry)) and item['window_count'] == 1 and item,
                              'the original Files window is associated with the running row')
        panel, _, _ = start_grip(files_entry)
        try:
            proposal(panel, PROBE_ENTRY, after=True)
        finally:
            desk.send('mouseup', 1)
        saved([NOTES_ENTRY, PROBE_ENTRY, files_entry])
        assert row(files_entry)['id'] == original_files['id'] and desk.window('org.luma.Files')['id'] == files['id']
        record('dropping after the last pin adds Files at the end of the pinned section')

    def drag_pins():
        settings_entry = 'org.luma.Settings.desktop'
        files_entry = 'org.luma.Files.desktop'
        settings = desk.open_app('System Settings', 'org.luma.Settings')
        change_pin(settings_entry, True)
        first = [PROBE_ENTRY, NOTES_ENTRY, settings_entry]
        saved(first)
        # Four icons fit without scrolling at 640 px. Add two stopped
        # applications through Launcher so the last pin is off-screen.
        extras = ['org.luma.DragSlotA.desktop', 'org.luma.DragSlotB.desktop']
        for identity in extras:
            panel = next(w for w in desk.state()['windows'] if w['shell_panel'] == 'dock')
            desk.click(panel, view()['buttons']['launcher'])
            wait(lambda: view().get('catalog_actions', {}).get('search_focused'), 'Launcher search focus')
            desk.send('key', 'ctrl+a', 'type', '--clearmodifiers', '--', identity)
            wait(lambda: view()['catalog_actions'].get('result_desktop_id') == identity, 'stopped pin result')
            desk.send('key', 'Down', 'key', 'Right')
            wait(lambda: view()['catalog_actions'].get('pin_button', {}).get('focused'), 'stopped pin action')
            desk.send('key', 'Return')
            first.append(identity)
            saved(first)
            desk.send('key', 'Escape')
            wait(lambda: not view().get('catalog_popup_native_focused'), 'Launcher closes')
        compact_output(desk)
        desk.open_app('Files', 'org.luma.Files')

        def button(entry_id):
            return next(item for item in view()['dock_buttons'] if item['pin_id'] == entry_id)

        def point(x, y):
            dock = next(item for item in desk.state()['windows'] if item['shell_panel'] == 'dock')
            offset = dock['geometry_offset']
            return round(dock['x'] - offset['x'] + x), round(dock['y'] - offset['y'] + y)

        def grip(entry_id):
            return next((box for item in view().get('dock_buttons', [])
                         if item['pin_id'] == entry_id and (box := item['pin_grip'])['visible']
                         and box['x'] >= view()['dock_area']['x']
                         and box['x'] + box['width'] <= view()['dock_area']['x'] + view()['dock_area']['width']), None)

        def start(entry_id, *, click=False):
            focus_button(entry_id)
            desk.send('key', 'Escape')
            wait(lambda: not desk.state()['dock_keyboard']['active'], 'leave Dock keyboard navigation before dragging')
            box = wait(lambda: grip(entry_id), 'the real grip is visible in the Dock strip')
            position = point(box['x'] + box['width']/2, box['y'] + box['height']/2)
            desk.send('mousemove', *position, 'click' if click else 'mousedown', 1)
            return position

        def drag_state():
            return view().get('dock_pin_drag', {})

        def propose_at_edge(entry_id, anchor):
            area = view()['dock_area']
            desk.send('mousemove', *point(area['x'] + area['width'] - 8, area['y'] + area['height']/2))
            wait(lambda: (state := drag_state()).get('active') and state['source'] == entry_id
                 and state['anchor'] == anchor and state['after'], 'a real drag scrolls to the final insertion marker', 8)
            scroll = view()['dock_scroll']
            assert 0 < scroll['position'] < scroll['content_width'] - scroll['viewport_width']
            assert not scroll['dragging']

        original = pin_file.read_bytes()
        inode = pin_file.stat().st_ino
        start(PROBE_ENTRY, click=True)
        assert pin_file.read_bytes() == original and pin_file.stat().st_ino == inode
        assert desk.window('org.luma.Files')['active']
        record('clicking the grip alone neither activates the application nor rewrites the pins')

        x, y = start(PROBE_ENTRY)
        try:
            desk.send('mousemove', x, y + 18)
            wait(lambda: (state := drag_state()).get('active') and state['anchor'] == PROBE_ENTRY,
                 'the original slot is a valid no-op insertion')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not drag_state().get('active'), 'a no-op release clears the marker')
        saved(first)
        assert pin_file.stat().st_ino == inode
        record('an actual drag back to the original slot does not rewrite the pins')

        start(PROBE_ENTRY)
        try:
            propose_at_edge(PROBE_ENTRY, extras[-1])
            assert pin_file.read_bytes() == original and pin_file.stat().st_ino == inode
            area = view()['dock_area']
            desk.send('mousemove', *point(area['x'] + area['width']/2, area['y'] - 48))
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not drag_state().get('active'), 'releasing outside the strip clears the old marker')
        saved(first)
        assert pin_file.stat().st_ino == inode
        record('held movement scrolls the compact Dock while dropping outside keeps the original record')

        start(PROBE_ENTRY)
        try:
            propose_at_edge(PROBE_ENTRY, extras[-1])
            escape_drag()
        finally:
            desk.send('mouseup', 1)
        saved(first)
        assert (pin_file.read_bytes(), pin_file.stat().st_ino) == (original, inode)
        record('Escape clears the ordering marker without saving the new position on release')

        if desk.remote:
            start(PROBE_ENTRY)
            propose_at_edge(PROBE_ENTRY, extras[-1])
            desk.remote.close(desk.control)
            wait(lambda: not drag_state().get('active'), 'retiring the RFB pointer clears the held drag')
            saved(first)
            assert pin_file.stat().st_ino == inode
            desk.remote = RemoteInput(desk.session, desk.run, desk.control)
            record('retiring the real RFB lease over a valid insertion marker does not save the reordered pins')

        start(PROBE_ENTRY)
        try:
            propose_at_edge(PROBE_ENTRY, extras[-1])
            assert pin_file.read_bytes() == original and pin_file.stat().st_ino == inode
        finally:
            desk.send('mouseup', 1)
        saved([NOTES_ENTRY, settings_entry, *extras, PROBE_ENTRY])
        assert row(NOTES_ENTRY)['id'] == notes_id and row(PROBE_ENTRY)['id'] == probe_id
        assert desk.window('org.luma.Settings')['id'] == settings['id']
        record('dropping after the last pin moves the original first pin across four neighbors')

        area = view()['dock_area']
        desk.send('mousemove', *point(area['x'] + area['width']/2, area['y'] + area['height']/2))
        for _ in range(3):
            desk.send('click', 5)
        wait(lambda: (box := button(files_entry)['geometry'])['x'] + box['width']/2 <
             view()['dock_area']['x'] + view()['dock_area']['width'], 'the running-only app is visible')
        ordered = pin_file.stat().st_ino
        start(PROBE_ENTRY)
        try:
            box = button(PROBE_ENTRY)['geometry']
            desk.send('mousemove', *point(box['x'] + box['width']/2, box['y'] + box['height']/2))
            wait(lambda: drag_state().get('active') and drag_state()['anchor'] == PROBE_ENTRY,
                 'the drag starts before the end of the pinned region')
            box = button(files_entry)['geometry']
            desk.send('mousemove', *point(box['x'] + box['width']/2, box['y'] + box['height']/2))
            wait(lambda: drag_state().get('active') and not drag_state()['anchor'],
                 'the running-only item does not offer an insertion point')
        finally:
            desk.send('mouseup', 1)
        saved([NOTES_ENTRY, settings_entry, *extras, PROBE_ENTRY])
        assert pin_file.stat().st_ino == ordered
        record('a drop over a running-only application keeps the pinned order')

        focus_button(PROBE_ENTRY)
        desk.send('key', 'Escape')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'leave navigation before testing ordinary activation')
        box = button(PROBE_ENTRY)['geometry']
        click = point(box['x'] + box['width']/2, box['y'] + box['height']/2)
        desk.send('mousemove', *click, 'click', 1)
        wait(lambda: desk.window(PROBE)['active'], 'clicking the main app button still activates its original window')
        record('the main Dock button still activates the original window with a pointer click')
        for identity in reversed(extras):
            change_pin(identity, False)
        change_pin(settings_entry, False)
        saved([NOTES_ENTRY, PROBE_ENTRY])

    if side_chooser:
        saved([PROBE_ENTRY, NOTES_ENTRY])
        if phase == 'reopen':
            return
        launch_entry_from_dock(PROBE_ENTRY, PROBE)
        probe = running_probe()
        focus_button(PROBE_ENTRY)
        panel = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
        slot = next(b['geometry'] for b in view()['dock_buttons'] if b['key'] == f"application:{probe['id']}")
        sx, sy = dock_point(panel, slot['x'] + slot['width']/2, slot['y'] + slot['height']/2)

        bottom = side_chooser == 'bottom'

        def single_focus():
            image = frame()
            # Check both sides of the centered artwork, even with a chooser to its right.
            for offset in ((-29, 28) if bottom else (-26, 25)):
                r, g, b = image.getpixel((sx + offset, sy))
                if b - r < 100:
                    return None
            return image

        wait(single_focus, 'the keyboard outline surrounds the centered icon').save(desk.run/'single-focus.png')
        desk.send('key', 'Escape')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'leave single-window focus')
        probe_command('new_window', instance=probe['instance'])
        wait(lambda: row(PROBE_ENTRY)['window_count'] == 2, 'two windows share a pinned icon')
        focus_button(PROBE_ENTRY)
        desk.send('key', 'Tab')
        key = f"chooser:{probe['id']}"
        wait(lambda: view().get('dock_focus') == key, 'keyboard reaches the grouped chooser')
        box = next(c['geometry'] for c in view()['dock_controls'] if c['key'] == key)
        x, y = dock_point(panel, box['x'] + box['width']/2, box['y'])
        mark_x = panel['x'] + (13 if side_chooser == 'left' else panel['width'] - 13)
        mark_y = panel['y'] + round(box['y'] + box['height']/2)
        if bottom:
            mark_x = sx
            mark_y = panel['y'] + panel['height'] - 11

        def painted(focused):
            image = frame()
            def blue(px, py):
                red, green, b = image.getpixel((px, py))
                return b - red > 100 and b > green
            if bottom and blue(sx - 29, sy):
                return None  # The app focus ring has not retired yet.
            if blue(x, y+1) != focused or not blue(x-4, y+10):
                return None
            if not any(min(image.getpixel((px, py))) > 205
                       for px in range(x-3, x+4) for py in range(y+6, y+15)):
                return None
            # The running dot remains distinct from the chooser and grip.
            if min(image.getpixel((mark_x, mark_y))) < 225:
                return None
            return image

        wait(lambda: painted(True), 'the grouped badge has keyboard focus').save(desk.run/'chooser-focus.png')
        desk.send('key', 'Escape')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'leave keyboard navigation')
        desk.send('mousemove', x + 3, sy)
        wait(lambda: painted(False), 'hover keeps the grouped badge and dot visible').save(desk.run/'chooser-hover.png')
        if bottom:
            # The inner half of the badge is beyond the original edge target.
            desk.send('mousemove', x - 5, y + 10)
        desk.send('click', 1)
        wait(lambda: any(m['dock_id'] == probe['id'] and m['native_focused'] and len(m['items']) == 2
                         for m in view()['window_menus']), 'chooser presents both windows')
        desk.send('key', 'Escape')
        record('the Dock chooser opens the two windows of the pinned application')
        return

    if drag_remove:
        remove_pins_by_drag(drag_remove)
        return
    if drag_add:
        add_pins_by_drag(drag_add)
        return
    if resize_confirmation and not from_launcher:
        if phase == 'reopen':
            saved([NOTES_ENTRY])
            assert not desk.window(NOTES) and not desk.window(PROBE)
            record('the reopened session loads only the newly confirmed pin changes')
            return
        saved([PROBE_ENTRY, NOTES_ENTRY])
        dock_action(NOTES_ENTRY, 'pin_move_left', 'Move Left', confirm='KP_Enter', resize=(640, 480))
        saved([NOTES_ENTRY, PROBE_ENTRY])
        dock_action(PROBE_ENTRY, 'pin_action', 'Remove from Dock', resize=(960, 640), paused=True)
        saved([NOTES_ENTRY])
        assert not desk.window(NOTES) and not desk.window(PROBE)
        record('fresh confirmation moves and removes only the selected pins without launching either app')
        return

    if phase == 'create' and from_launcher:
        exercise_launcher(desk, entry, pin_file, shell, saved, record, accessibility,
                          resize_confirmation=resize_confirmation)
        launch_entry_from_dock(PROBE_ENTRY, PROBE)
        record('a pin created without launching can later open the ordinary app from the Dock')
        return

    if phase == 'create':
        original_probe = desk.open_app('Launcher Probe', PROBE)
        probe = focus_running_probe()
        if not reorder:
            probe_command('new_window', instance=probe['instance'])
            wait(lambda: row(PROBE_ENTRY)['window_count'] == 2, 'the unpinned app has two windows')
            focus_button(PROBE_ENTRY)
            desk.send('key', 'Tab')
            wait(lambda: view().get('dock_focus') == f"chooser:{probe['id']}",
                 'the two-window app’s chooser has actual keyboard focus')
            desk.send('keydown', 'space')
            try:
                probe_command('hide_window', instance=probe['instance'], index=1)
                wait(lambda: (current := row(PROBE_ENTRY)) and current['id'] == probe['id']
                     and current['window_count'] == 1, 'the same Dock app has one remaining window')
                app_key = f"application:{probe['id']}"
                wait(lambda: desk.state()['dock_keyboard']['active'] and view().get('dock_focus') == app_key,
                     'focus returns to the same app when its focused window chooser disappears')
            finally:
                desk.send('keyup', 'space')
            assert desk.state()['dock_keyboard']['active']
            desk.send('key', 'space')
            wait(lambda: (window := desk.window(PROBE)) and window['id'] == original_probe['id']
                 and window['active'], 'fresh Space activates the original remaining window')
            record('the disappearing window chooser returns focus to its own app and retires the held key')

            def live_menu():
                return next((item for item in view()['window_menus'] if item['dock_id'] == probe['id']
                             and item['visible'] and item['native_focused'] and item['opening']), None)

            def dock_control_focused(key):
                return desk.state()['dock_keyboard']['active'] and any(
                    item['key'] == key and item['focused'] and item['in_view'] for item in view()['dock_controls'])

            probe_command('new_window', instance=probe['instance'])
            wait(lambda: row(PROBE_ENTRY)['window_count'] == 2, 'the original app has a second visible window again')
            focus_button(PROBE_ENTRY)
            desk.send('key', 'Tab')
            chooser_key = f"chooser:{probe['id']}"
            wait(lambda: dock_control_focused(chooser_key), 'the chooser is focused and in view')

            def open_chooser(key):
                desk.send('key', key)
                return wait(lambda: item if (item := live_menu()) and len(item['items']) == 2
                            and any(window['focused'] for window in item['items']) else None,
                            f'{key} opens the native menu from the chooser')

            first_menu = open_chooser('space')
            desk.send('key', 'Escape')
            wait(lambda: not live_menu() and dock_control_focused(chooser_key),
                 'Escape returns to the chooser while both windows still exist')
            openings = [first_menu['opening']]
            original_windows = {item['window'] for item in first_menu['items']}
            for key in ('shift+F10', 'Menu'):
                opened = open_chooser(key)
                assert opened['opening'] not in openings
                assert {item['window'] for item in opened['items']} == original_windows
                openings.append(opened['opening'])
                desk.send('key', 'Escape')
                wait(lambda: not live_menu() and dock_control_focused(chooser_key),
                     f'Escape returns to the same chooser after {key}')
                record(f'{key} opens the original window list and Escape restores the chooser')
            previous = open_chooser('space')
            assert previous['opening'] not in openings
            record('fresh Space reopens the original chooser after the menu shortcuts')
            probe_command('hide_window', instance=probe['instance'], index=2)
            wait(lambda: (item := live_menu()) and item['opening'] == previous['opening']
                 and len(item['items']) == 1 and item['items'][0]['window'] == str(original_probe['id'])
                 and item['items'][0]['focused'], 'the original menu keeps the surviving window after the chooser hides')
            desk.send('key', 'Escape')
            wait(lambda: not live_menu() and view().get('root_focused'), 'Escape closes only the native popup')
            wait(lambda: dock_control_focused(app_key),
                 'the original application receives visible Dock focus after its chooser was removed')
            desk.send('key', 'space')
            wait(lambda: (window := desk.window(PROBE)) and window['id'] == original_probe['id'] and window['active'],
                 'fresh Space activates the same surviving window after Escape')
            record('Escape from a menu whose opener disappeared restores keyboard focus to the same app')

            focus_button(PROBE_ENTRY)
            desk.send('key', 'Down')
            wait(live_menu, 'Down opens the native menu from the primary button')
            desk.send('key', 'Escape')
            wait(lambda: not live_menu() and dock_control_focused(app_key),
                 'Escape returns focus to the primary button that opened the menu')
            record('Escape restores the primary Dock button after a keyboard menu opened from it')

            focus_button(PROBE_ENTRY)
            desk.send('key', 'Down')
            opened = wait(lambda: item if (item := live_menu()) and len(item['items']) == 1
                          and item['items'][0]['focused'] else None, 'the unpinned window menu focuses the last window')

            def pin_focused():
                menu = live_menu()
                if menu and menu['opening'] == opened['opening'] and not menu['items']:
                    pin = menu.get('options_action', menu['pin_action'])
                    if pin['focused'] and pin['enabled'] and pin['in_view']:
                        return pin

            desk.send('keydown', 'Return')
            try:
                probe_command('hide_window', instance=probe['instance'], index=0)
                background = state(PROBE_ENTRY, 'running_no_window')
                assert background['id'] == probe['id'] and background['instance'] == probe['instance']
                assert not background['pinned'] and background['window_count'] == 0
                pin = wait(pin_focused, 'the still-open unpinned menu focuses its available Pin to Dock')
                assert pin['name'] == ('Options' if 'options_action' in opened else 'Pin to Dock')
            finally:
                desk.send('keyup', 'Return')

            probe_command('new_window', instance=probe['instance'])
            replacement = wait(lambda: w if (w := desk.window(PROBE)) and w['id'] != original_probe['id'] else None,
                               'the same unpinned process opens a replacement window')
            assert replacement['pid'] == original_probe['pid']
            wait(lambda: (menu := live_menu()) and menu['opening'] == opened['opening']
                 and any(item['window'] == str(replacement['id']) for item in menu['items']),
                 'the old confirmation leaves the same menu open as the new window arrives')
            desk.send('key', 'Home')
            wait(lambda: (menu := live_menu()) and menu['opening'] == opened['opening']
                 and any(item['window'] == str(replacement['id']) and item['focused'] and item['in_view']
                         for item in menu['items']), 'Home focuses the exact new window in the original menu')
            desk.send('key', 'Return')
            wait(lambda: not live_menu() and any(w['id'] == replacement['id'] and w['active']
                                                 for w in desk.state()['windows']),
                 'a fresh confirmation activates the new window')
            assert not layout() and not pin_file.exists()
            record('the unpinned menu recovers focus when its last window hides and confirms only the new window')
            focus_button(PROBE_ENTRY)
        desk.send('keydown', 'space')
        try:
            probe_command('exit', instance=probe['instance'], code=0)
            wait(lambda: not rows() and not desk.window(PROBE), 'the last unpinned app really exits')
            wait(lambda: desk.state()['dock_keyboard']['active'] and view().get('dock_focus') == 'launcher',
                 'keyboard focus returns to Launcher when the last Dock app exits')
        finally:
            desk.send('keyup', 'space')
        assert not view().get('catalog_popup_native_focused')
        desk.send('key', 'space')
        wait(lambda: view().get('catalog_popup_native_focused'), 'a fresh Space opens the Launcher')
        desk.send('key', 'Escape')
        wait(lambda: not view().get('catalog_popup_native_focused'), 'Escape closes the Launcher')
        record('focus returns to Launcher after the last unpinned app exits and requires a new key gesture')

        if reorder:
            desk.open_app('Launcher Probe', PROBE)
        notes = desk.open_app('Luma Notes', NOTES, desktop_id=NOTES_ENTRY)
        if not reorder:
            desk.open_app('Launcher Probe', PROBE)
        probe = focus_running_probe()
        assert not probe['pinned']
        assert [app['pin_id'] for app in rows()] == ([PROBE_ENTRY, NOTES_ENTRY] if reorder else [NOTES_ENTRY, PROBE_ENTRY])
        if reorder:
            desk.send('key', 'Tab')
            wait(lambda: view().get('dock_focus') == f"chooser:{probe['id']}",
                 'the focused control is the running app’s inline menu button')
        notes_key = 'application:'+str(row(NOTES_ENTRY)['id'])
        probe_command('exit', instance=probe['instance'], code=0)
        wait(lambda: row(PROBE_ENTRY) is None, 'the focused running-only app leaves the Dock')
        wait(lambda: desk.state()['dock_keyboard']['active'] and view().get('dock_focus') == notes_key,
             'the surviving neighbor receives focus when the selected app exits')
        desk.send('key', 'space')
        wait(lambda: (window := desk.window(NOTES)) and window['id'] == notes['id'] and window['active'],
             'Space activates the original neighboring Notes window')
        record('spontaneous exit of the focused unpinned app allows immediate Space activation of its neighbor')
        reopened = desk.open_app('Launcher Probe', PROBE)
        wait(lambda: (window := desk.window(PROBE)) and window['id'] == reopened['id'] and window['active'],
             'the relaunched Probe receives its initial foreground focus')
        running_probe()
        change_pin(PROBE_ENTRY, True, cancel=True)
        assert not pin_file.exists() and not layout()
        probe_id = change_pin(PROBE_ENTRY, True)
        saved([PROBE_ENTRY])
        notes_id = change_pin(NOTES_ENTRY, True, pointer=True)
        saved([PROBE_ENTRY, NOTES_ENTRY])
        assert row(PROBE_ENTRY)['id'] == probe_id and row(NOTES_ENTRY)['id'] == notes_id
        record('cancel leaves preferences untouched, then keyboard and right-click pin two apps in order')

        if drag:
            drag_pins()

        if reorder:
            settings = desk.open_app('System Settings', 'org.luma.Settings')
            compact_output(desk)
            first, second = [PROBE_ENTRY, NOTES_ENTRY], [NOTES_ENTRY, PROBE_ENTRY]
            left, right = 'pin_move_left', 'pin_move_right'
            dock_action(NOTES_ENTRY, left, 'Move Left', cancel=True, moves={left:True,right:False})
            saved(first)
            for confirm, other in (('Return', 'KP_Enter'), ('KP_Enter', 'Return')):
                dock_action(NOTES_ENTRY, left, 'Move Left', cancel=True, confirm=confirm, other_confirm=other)
                saved(first)
            record('neither Enter key commits while a different Enter key is held and then cancelled')
            dock_action(NOTES_ENTRY, left, 'Move Left', confirm='KP_Enter')
            saved(second)
            assert row(NOTES_ENTRY)['id'] == notes_id and row(PROBE_ENTRY)['id'] == probe_id
            wait(lambda: view().get('dock_focus') == f'application:{notes_id}',
                 'the moved Dock button retains keyboard focus')
            assert rows()[-1]['pin_id'] == 'org.luma.Settings.desktop' and not rows()[-1]['pinned']
            assert desk.window('org.luma.Settings')['id'] == settings['id']
            record('cancelled confirmation leaves the order unchanged and a fresh key moves only the exact pin left')
            dock_action(NOTES_ENTRY, right, 'Move Right', pointer=True, moves={left:False,right:True})
            saved(first)
            dock_action(PROBE_ENTRY, right, 'Move Right')
            saved(second)
            record('pointer and keyboard can move different pins right and only valid directions appear')
            settings_entry = 'org.luma.Settings.desktop'
            change_pin(settings_entry, True)
            saved([NOTES_ENTRY, PROBE_ENTRY, settings_entry])
            dock_action(PROBE_ENTRY, right, 'Move Right', moves={left:True,right:True})
            saved([NOTES_ENTRY, settings_entry, PROBE_ENTRY])
            moved_key = f'application:{probe_id}'
            wait(lambda: any(item['key'] == moved_key and item['focused'] and item['in_view']
                             for item in view()['dock_controls']), 'the moved pin scrolls fully into the Dock viewport')
            dock_action(PROBE_ENTRY, left, 'Move Left')
            saved([NOTES_ENTRY, PROBE_ENTRY, settings_entry])
            dock_action(PROBE_ENTRY, left, 'Move Left', moves={left:True,right:True}, atspi=bool(accessibility))
            saved([PROBE_ENTRY, NOTES_ENTRY, settings_entry])
            change_pin(settings_entry, False)
            saved(first)
            dock_action(PROBE_ENTRY, right, 'Move Right')
            saved(second)
            record('the middle pin exposes both directions, scrolls into view at the end and can move back')

        if pin_edges:
            settings_entry = 'org.luma.Settings.desktop'
            settings = desk.open_app('System Settings', 'org.luma.Settings')
            compact_output(desk)
            settings_id = change_pin(settings_entry, True)
            original_order = [PROBE_ENTRY, NOTES_ENTRY, settings_entry]
            saved(original_order)
            start, end = 'pin_move_start', 'pin_move_end'
            dock_action(NOTES_ENTRY, 'pin_move_left', 'Move Left', cancel=True, moves={start:False,end:False})
            dock_action(PROBE_ENTRY, end, 'Move to End', cancel=True, moves={start:False,end:True})
            saved(original_order)
            record('adjacent pins retain their one-step commands and cancelling a move to the end preserves the order')

            moves_before = desk.state()['launch_intents']['total_accepted']
            dock_action(PROBE_ENTRY, end, 'Move to End', moves={start:False,end:True})
            saved([NOTES_ENTRY, settings_entry, PROBE_ENTRY])
            moved_key = f'application:{probe_id}'
            wait(lambda: any(item['key'] == moved_key and item['focused'] and item['in_view']
                             for item in view()['dock_controls']), 'the moved pin keeps focus inside the compact Dock')
            record('the keyboard moves the first pin directly to the end and keeps it focused and visible')

            dock_action(PROBE_ENTRY, start, 'Move to Start', pointer=True, moves={start:True,end:False})
            saved(original_order)
            assert row(PROBE_ENTRY)['id'] == probe_id and row(NOTES_ENTRY)['id'] == notes_id
            assert row(settings_entry)['id'] == settings_id and desk.window('org.luma.Settings')['id'] == settings['id']
            assert desk.state()['launch_intents']['total_accepted'] == moves_before
            change_pin(settings_entry, False)
            saved([PROBE_ENTRY, NOTES_ENTRY])
            record('the pointer moves the pin directly back to the start and preserves the application and other pin identities')

        probe_command('new_window')
        wait(lambda: row(PROBE_ENTRY)['window_count'] == 2, 'two real windows share the pinned app row')
        assert [item['id'] for item in rows() if item['pin_id'] == PROBE_ENTRY] == [probe_id]
        pinned = focus_button(PROBE_ENTRY)
        original_pid = desk.window(PROBE)['pid']
        desk.send('key', 'Down')

        def pin_menu():
            return next((item for item in view()['window_menus'] if item['dock_id'] == probe_id
                         and item['visible'] and item['native_focused']), None)

        opening = wait(lambda: current['opening'] if (current := pin_menu()) and current['opening']
                       and any(item['focused'] for item in current['items']) else None,
                       'the pinned app window menu has real keyboard focus')

        if reorder:
            original_windows = {item['window'] for item in pin_menu()['items']}
            desk.send('key', 'Down', 'Down')
            wait(lambda: (current := pin_menu()) and current['desktop_action_toggle']['focused'],
                 'the original window list reaches Actions')
            desk.send('key', 'Return')

            def opening_action_focused():
                current = pin_menu()
                return current and current['opening'] == opening and any(
                    item['action'] == 'OpenProbe' and item['focused'] for item in current['desktop_actions'])

            wait(opening_action_focused, 'the desktop action has focus in the original menu')
            desk.send('key', 'Tab')
            wait(lambda: (current := pin_menu()) and current['desktop_action_toggle']['focused'],
                 'Back has real focus while windows exist')
            probe_command('destroy_windows')
            wait(lambda: (current := pin_menu()) and not current['items'] and row(PROBE_ENTRY)['window_count'] == 0,
                 'the original app process loses its last window while Back is focused')
            wait(opening_action_focused, 'focus leaves the removed Back button for the available desktop action')
            assert row(PROBE_ENTRY)['instance'] == pinned['instance']

            probe_command('new_window')
            new_window = wait(lambda: next((item for item in (pin_menu() or {}).get('items', [])
                                           if item['window'] not in original_windows), None),
                              'a new window from the same process appears in the same menu')
            def remapped_focus():
                current = pin_menu()
                if current and current['opening'] == opening and (opening_action_focused()
                        or current['desktop_action_toggle']['focused']):
                    return current

            focused = wait(remapped_focus, 'the same menu retains a keyboard target after the window remaps')
            if not focused['desktop_action_toggle']['focused']:
                desk.send('key', 'Tab')
                wait(lambda: (current := pin_menu()) and current['desktop_action_toggle']['focused'],
                     'Back is keyboard reachable again')
            desk.send('key', 'shift+Tab')
            wait(opening_action_focused, 'reverse Tab reaches the desktop action after remapping')
            desk.send('key', 'Tab')
            wait(lambda: (current := pin_menu()) and current['desktop_action_toggle']['focused'],
                 'forward Tab returns to Back in the same menu')
            desk.send('key', 'Return')
            wait(lambda: (current := pin_menu()) and current['opening'] == opening and any(
                item['window'] == new_window['window'] and item['focused'] and item['in_view']
                for item in current['items']), 'Back returns focus to the new original-process window')
            assert desk.window(PROBE)['pid'] == original_pid
            record('the same pinned action menu keeps focus while Back disappears and returns as windows remap')

        def empty_pin_menu():
            current = pin_menu()
            if current and current['opening'] == opening and not current['items']:
                return current

        def stopped_focus():
            current = empty_pin_menu()
            if not current:
                return False
            if reorder:
                return any(item['action'] == 'OpenProbe' and item['focused'] for item in current['desktop_actions'])
            button = current.get('options_action', current['pin_action'])
            return button['focused'] and button['in_view']

        desk.send('keydown', 'Return')
        try:
            probe_command('exit', instance=pinned['instance'], code=0)
            stopped = state(PROBE_ENTRY, 'stopped')
            wait(stopped_focus, 'the same menu focuses an available control after the pinned app stops')
        finally:
            desk.send('keyup', 'Return')
        assert stopped['id'] == probe_id and stopped['window_count'] == 0
        if reorder:
            desk.send('key', 'Tab')
            wait(lambda: (current := empty_pin_menu()) and current.get('options_action', current['pin_action'])['focused'],
                 'the old Enter release leaves the pin menu available for navigation')
            desk.send('key', 'shift+Tab')
            wait(stopped_focus, 'reverse Tab returns to the action for the stopped app')
            assert not desk.window(PROBE)
            desk.send('key', 'Return')
            launched = state(PROBE_ENTRY, 'running')
            assert launched['id'] == probe_id
            window = wait(lambda: item if (item := desk.window(PROBE)) and item['active'] else None,
                          'the fresh action activates a new window')
            assert window['pid'] != original_pid
            process = wait(lambda: next((item for item in SESSION['read'](desk.run/'application-service-state.json').get('launches', [])
                                         if item['desktop_id'] == PROBE_ENTRY and item['pid'] == window['pid']), None),
                           'the new window belongs to an application-service launch')
            assert process['instance'] != pinned['instance']
            wait(lambda: pin_menu() is None, 'the fresh action closes the original menu')
            desk.send('key', 'ctrl+q')
            state(PROBE_ENTRY, 'stopped')
            record('closing the final pinned window keeps the same menu open and a fresh desktop action launches the app')
        else:
            options = open_dock_options(desk, empty_pin_menu, empty_pin_menu())
            move = next(key for key in ('pin_move_left', 'pin_move_right') if empty_pin_menu()[key]['visible'])
            desk.send('key', 'Tab')
            wait(lambda: (current := empty_pin_menu()) and current[move]['focused'],
                 'the old Enter release leaves the pin in place and navigation continues')
            desk.send('key', 'shift+Tab')
            if options.get('page') == 'options':
                wait(lambda: empty_pin_menu()['pin_action']['focused'], 'reverse Tab reaches Remove from Dock')
                desk.send('key', 'Left')
            wait(stopped_focus, 'reverse navigation returns to the original stopped menu')
            desk.send('key', 'Escape')
            wait(lambda: pin_menu() is None, 'Escape closes the original stopped pin menu')
            record('closing the final pinned window focuses Remove from Dock and an old Enter release keeps the pin')

        if open_stopped:
            launch_count = desk.state()['launch_intents']['total_accepted']
            dock_action(PROBE_ENTRY, 'open_action', 'Open', cancel=True)
            assert not desk.window(PROBE) and desk.state()['launch_intents']['total_accepted'] == launch_count
            record('holding Open and cancelling the stopped pin menu leaves the application stopped')
            prior_pid = original_pid
            for pointer in (False, True):
                assert dock_action(PROBE_ENTRY, 'open_action', 'Open', pointer=pointer) == probe_id
                launched = state(PROBE_ENTRY, 'running')
                assert launched['id'] == probe_id
                active = wait(lambda: w if (w := desk.window(PROBE)) and w['active'] else None,
                              'Open from the stopped pin maps and activates the new application')
                assert active['pid'] != prior_pid
                prior_pid = active['pid']
                saved([PROBE_ENTRY, NOTES_ENTRY])
                desk.send('key', 'ctrl+q')
                state(PROBE_ENTRY, 'stopped')
                wait(lambda: not desk.window(PROBE), 'the opened app exits before the next invocation')
                method = 'Pointer' if pointer else 'Keyboard'
                record(f'{method} Open launches a new process on the original Dock pin and preserves the pin order')

        launch_entry_from_dock(PROBE_ENTRY, PROBE)
        assert state(PROBE_ENTRY, 'running')['id'] == probe_id
        assert [item['id'] for item in rows() if item['pin_id'] == PROBE_ENTRY] == [probe_id]
        record('Space from the stopped pin launches and activates a single live Dock group')
        saved([NOTES_ENTRY, PROBE_ENTRY] if reorder or drag else [PROBE_ENTRY, NOTES_ENTRY])
    else:
        wait(lambda: shell().get('application_service_ready'), 'application catalog becomes ready')
        saved([NOTES_ENTRY, PROBE_ENTRY] if reorder or drag else [PROBE_ENTRY, NOTES_ENTRY])
        stopped = state(PROBE_ENTRY, 'stopped')
        state(NOTES_ENTRY, 'stopped')
        assert not desk.window(PROBE) and not desk.window(NOTES)
        record('a fresh session restores both stopped entries in the same order')
        if reorder:
            original_id = row(PROBE_ENTRY)['id']
            dock_action(PROBE_ENTRY, 'pin_move_left', 'Move Left')
            saved([PROBE_ENTRY, NOTES_ENTRY])
            assert row(PROBE_ENTRY)['id'] == original_id and not desk.window(PROBE)
            record('moving a stopped pin retains its Dock identity and does not open the application')

        original = entry.read_bytes()
        entry.unlink()
        missing = state(PROBE_ENTRY, 'unavailable')
        assert missing['id'] == stopped['id'] and not missing['entry_fingerprint']
        if open_stopped:
            focus_button(PROBE_ENTRY)
            desk.send('key', 'Down')
            menu = wait(lambda: next((item for item in view()['window_menus'] if item['dock_id'] == missing['id']
                                      and item['visible'] and item['native_focused']), None),
                        'the unavailable pin retains its menu')
            assert not menu['open_action']['visible']
            desk.send('key', 'Escape')
            wait(lambda: not any(item['visible'] for item in view()['window_menus']),
                 'the unavailable pin menu closes')
            record('the context menu leaves Open hidden while the pinned application is unavailable')
        focus_button(PROBE_ENTRY)
        desk.send('key', 'space')
        assert not desk.window(PROBE)
        entry.write_bytes(original)
        restored = state(PROBE_ENTRY, 'stopped')
        assert restored['id'] == stopped['id'] and restored['entry_fingerprint']
        record('uninstall and reinstall update the same pin without opening stale commands')

        change_pin(PROBE_ENTRY, False, confirm='space')
        wait(lambda: row(PROBE_ENTRY) is None, 'removing a stopped pin removes its entry')
        saved([NOTES_ENTRY])
        notes_key = 'application:'+str(row(NOTES_ENTRY)['id'])
        wait(lambda: desk.state()['dock_keyboard']['active'] and view().get('dock_focus') == notes_key,
             'removing the focused pin moves keyboard focus directly to the remaining app')
        desk.send('key', 'space')
        notes = wait(lambda: desk.window(NOTES), 'the remaining pin still launches')
        record('after removing the focused pin with Space, the next app can launch without reentering the Dock')
        change_pin(NOTES_ENTRY, False)
        saved([])
        assert desk.window(NOTES)['id'] == notes['id'] and row(NOTES_ENTRY)['window_count'] == 1
        record('removing a stopped or running pin updates the record and preserves the open window')


def exercise_launcher(desk, entry, pin_file, shell, saved, record, accessibility, *, resize_confirmation):
    compact_output(desk)

    def view():
        return shell().get('switcher_ui', {})

    def action():
        return view().get('catalog_actions', {})

    def dock():
        return next(window for window in desk.state()['windows'] if window.get('shell_panel') == 'dock')

    def search(text):
        wait(lambda: action().get('search_focused'), 'the Launcher search keeps real input focus')
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', text)
        wait(lambda: shell().get('catalog_query') == text, 'the actual Launcher search uses the new query')

    def observed_pin(entry_id, title, *, keyboard=True):
        current = action()
        pin = current.get('pin_button', {})
        if (current.get('desktop_id') == entry_id and pin.get('visible') and pin.get('enabled')
                and pin.get('text') == title and (pin.get('focused') or not keyboard)):
            return pin
        return None

    def ready(entry_id, title, *, keyboard=True):
        return wait(lambda: observed_pin(entry_id, title, keyboard=keyboard), 'the exact Launcher pin control for '+entry_id)

    def result_entry(entry_id):
        rows = shell().get('filtered_catalog', [])
        return len(rows) == 1 and rows[0]['desktop_id'] == entry_id

    original_launch_count = desk.state()['launch_intents']['total_accepted']
    box = wait(lambda: view().get('buttons', {}).get('launcher'), 'the real Launcher button')
    desk.click(dock(), box)
    wait(lambda: view().get('catalog_popup_native_focused'), 'the original Launcher is focused')
    search(PROBE_ENTRY)
    wait(lambda: result_entry(PROBE_ENTRY), 'one matching installed application')
    original_fingerprint = shell()['filtered_catalog'][0]['entry_fingerprint']
    desk.send('key', 'Down')
    desk.send('key', 'Right')
    ready(PROBE_ENTRY, 'Pin to Dock')
    assert not shell()['filtered_catalog']

    desk.send('keydown', 'Return')
    try:
        updated = entry.with_suffix('.new')
        lines = entry.read_text().splitlines()
        updated.write_text('\n'.join(line+' "fixture revision 2"' if line.startswith('Exec=') else line
                                      for line in lines)+'\n')
        updated.replace(entry)
        wait(lambda: any(item['desktop_id'] == PROBE_ENTRY and item['entry_fingerprint'] != original_fingerprint
                         for item in shell().get('application_catalog', [])), 'the live catalog replaces the held entry')
    finally:
        desk.send('keyup', 'Return')
    wait(lambda: 'application entry changed' in action().get('error', ''), 'the stale pin is rejected')
    assert not pin_file.exists() and desk.state()['launch_intents']['total_accepted'] == original_launch_count
    record('a held confirmation cannot pin a changed catalog entry')

    desk.send('key', 'Return')
    saved([PROBE_ENTRY])
    ready(PROBE_ENTRY, 'Remove from Dock')
    assert not desk.window(PROBE) and desk.state()['launch_intents']['total_accepted'] == original_launch_count
    record('keyboard pins an app with no desktop actions without launching it')

    if resize_confirmation:
        opening = action()['opening']
        request_output_size(desk, (960, 640))
        wait(lambda: output_size(shell()['state']) == (960, 640) and action()['opening'] == opening,
             'Launcher keeps the same opening when the output expands')
        for title, size, key, paused, updated in (
            ('Remove from Dock', (640, 480), 'KP_Enter', False, []),
            ('Pin to Dock', (960, 640), 'Return', True, [PROBE_ENTRY]),
        ):
            original = pin_file.read_bytes(), pin_file.stat().st_ino

            def same_pin():
                if view().get('catalog_popup_native_focused') and action()['opening'] == opening:
                    return observed_pin(PROBE_ENTRY, title)

            resize_with_confirmation(desk, shell, key, size, same_pin, paused=paused)
            desk.send('key', 'Left')
            wait(lambda: action()['opening'] == opening and result_entry(PROBE_ENTRY)
                 and action()['result_focused'], 'new navigation returns to the same application result')
            actual = pin_file.read_bytes(), pin_file.stat().st_ino
            assert actual == original, (title, 'the obsolete key release rewrote the Launcher pin file', actual)
            assert shell()['catalog_query'] == PROBE_ENTRY
            desk.send('key', 'Right')
            wait(same_pin, 'the same application actions reopen inside the original Launcher')
            desk.send('key', key)
            saved(updated)
            assert action()['opening'] == opening and not desk.window(PROBE)
            record(f'{title} is disarmed by resize and saves only on a fresh confirmation'
                   + (' after Shell resumes' if paused else ''))

        original = pin_file.read_bytes(), pin_file.stat().st_ino
        desk.send('keydown', 'Return')
        try:
            wait(lambda: (pin := observed_pin(PROBE_ENTRY, 'Remove from Dock')) and pin['down'],
                 'Return arms removal at the original button')
            desk.send('key', 'KP_Enter')
            wait(lambda: (metrics := desk.control.request('metrics'))['keyboard_pressed_count'] == 1
                 and metrics['shell_input']['last']['code'] == 96 and metrics['shell_input']['last']['state'] == 0,
                 'the unrelated keypad key is released while Return stays down')
            desk.send('key', 'Left')
            wait(lambda: action()['opening'] == opening and result_entry(PROBE_ENTRY) and action()['result_focused'],
                 'Launcher processed the second Enter before returning to its original result')
            assert (pin_file.read_bytes(), pin_file.stat().st_ino) == original
        finally:
            desk.send('keyup', 'Return')
        desk.send('key', 'Right')
        ready(PROBE_ENTRY, 'Remove from Dock')
        desk.send('key', 'space')
        saved([])
        ready(PROBE_ENTRY, 'Pin to Dock')
        desk.send('key', 'space')
        saved([PROBE_ENTRY])
        record('the second Enter key cannot commit the first, and fresh Space still toggles the pin')
        compact_output(desk)
        wait(lambda: output_size(shell()['state']) == (640, 480), 'Launcher has applied the compact layout')

    desk.click(dock(), ready(PROBE_ENTRY, 'Remove from Dock', keyboard=False))
    saved([])
    ready(PROBE_ENTRY, 'Pin to Dock', keyboard=False)
    desk.send('key', 'space')
    saved([PROBE_ENTRY])
    ready(PROBE_ENTRY, 'Remove from Dock')
    if accessibility:
        accessibility.press('Remove from Dock', 'push button')
        saved([])
        accessibility.press('Pin to Dock', 'push button')
        saved([PROBE_ENTRY])
        assert desk.state()['launch_intents']['total_accepted'] == original_launch_count
        record('native AT-SPI presses change only the pin in the original Launcher')
    desk.send('key', 'Left')
    wait(lambda: result_entry(PROBE_ENTRY) and not action()['desktop_id'], 'return to the same application result')
    assert shell()['catalog_query'] == PROBE_ENTRY
    record('pointer unpin and Space pin keep Launcher open and Back preserves the search')

    desk.send('key', 'Up')
    for query in ('> show desktop', '? launcher-probe-no-file'):
        search(query)
        assert not action()['pin_button']['visible'] and not action()['button']['visible']
    search(NOTES_ENTRY)
    wait(lambda: result_entry(NOTES_ENTRY), 'select the other stopped installed app')
    actions = wait(lambda: box if (box := action().get('button', {})).get('visible') and box['width'] > 0 else None,
                   'the compact Actions button can be clicked')
    desk.click(dock(), actions)
    desk.click(dock(), ready(NOTES_ENTRY, 'Pin to Dock', keyboard=False))
    saved([PROBE_ENTRY, NOTES_ENTRY])
    assert desk.state()['launch_intents']['total_accepted'] == original_launch_count and not desk.window(NOTES)
    desk.send('key', 'Escape')
    wait(lambda: not shell().get('catalog_popup_visible'), 'the same compact Launcher closes')
    record('the compact pointer route pins another stopped app and never offers pinning for other search modes')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--from-launcher', action='store_true', help='check pinning from Launcher before launch')
    mode.add_argument('--reorder', action='store_true', help='also check changing the order of existing Dock pins')
    mode.add_argument('--drag', action='store_true', help='check direct pointer reordering in the compact Dock')
    mode.add_argument('--open-stopped', action='store_true', help='open a stopped app from its real Dock menu')
    mode.add_argument('--pin-edges', action='store_true', help='move a pin to either end of the fixed Dock list')
    mode.add_argument('--side-chooser', choices=('left','right','bottom'), help='check grouped window controls on the selected Dock edge')
    mode.add_argument('--drag-remove', choices=('bottom','left','right'), help='check pointer removal on this Dock edge')
    mode.add_argument('--drag-add', choices=('bottom','left','right'), help='check pointer pinning on this Dock edge')
    parser.add_argument('--resize-confirmation', action='store_true', help='resize while holding a pin confirmation')
    parser.add_argument('--auto-hide', action='store_true', help='test the selected drag with auto-hide enabled')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.resize_confirmation and (args.reorder or args.drag or args.drag_remove or args.drag_add
                                     or args.open_stopped or args.pin_edges or args.side_chooser):
        parser.error('--resize-confirmation only combines with --from-launcher')
    if args.auto_hide and not (args.drag_remove or args.drag_add):
        parser.error('--auto-hide requires --drag-remove or --drag-add')
    target = Path(tempfile.mkdtemp(prefix='dock-pins-', dir=ROOT/'.local/verification'))
    print(target, flush=True)
    result = dict(passed=False, checks=[], remote_input=args.remote_input,
                  from_launcher=args.from_launcher, reorder=args.reorder, drag=args.drag,
                  drag_remove=args.drag_remove, drag_add=args.drag_add, side_chooser=args.side_chooser, auto_hide=args.auto_hide,
                  resize_confirmation=args.resize_confirmation, open_stopped=args.open_stopped,
                  pin_edges=args.pin_edges,
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    launcher, product = None, ROOT
    if args.installed_bundle:
        store, name = args.installed_bundle
        release = Releases(Path(store))
        product, manifest = release.validate(name)
        launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(release.store),
                    'launch', '--bundle', name, '--']
        result['bundle'] = manifest
    result['source_sha256'] = {file: hashlib.sha256((product/file).read_bytes()).hexdigest()
                              for file in ('shell/main.py', 'shell/Shell.qml', 'shell/dock_pins.py')}

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference = [path_identity(path) for path in refs]
    try:
        with tempfile.TemporaryDirectory(prefix='profile-', dir=target) as directory:
            home, profile = Path(directory)/'home', Path(directory)/'profile'
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            if args.drag:
                for slot in ('A', 'B'):
                    install_fixture_entry(profile/'data', f'org.luma.DragSlot{slot}.desktop',
                                          'Drag slot '+slot, ['/usr/bin/true'], visible=True)
            if args.drag_remove or args.drag_add or args.side_chooser:
                settings = profile/'config/luma'
                settings.mkdir(mode=0o700)
                write_private_json(settings/'appearance.json',
                                   dict(version=1, scheme='light', dock_position=args.drag_remove or args.drag_add or args.side_chooser,
                                        translucent_dock=bool(args.side_chooser), dock_magnification=args.side_chooser == 'bottom',
                                        dock_auto_hide=args.auto_hide))
                initial_pins = [PROBE_ENTRY, NOTES_ENTRY] if args.drag_remove or args.side_chooser else []
                write_private_json(settings/'dock-pins.json', dict(version=1, entries=initial_pins))
            if args.resize_confirmation and not args.from_launcher:
                settings = profile/'config/luma'
                settings.mkdir(mode=0o700)
                write_private_json(settings/'dock-pins.json', dict(version=1, entries=[PROBE_ENTRY, NOTES_ENTRY]))
            command = [ROOT/'.local/venv/bin/python', ROOT/'tests/clients/launcher_probe.py']
            entry = install_fixture_entry(profile/'data', PROBE_ENTRY, 'Launcher Probe', command,
                visible=True, app_ids=(PROBE,),
                desktop_actions=(('OpenProbe', 'Open Probe Window', command),) if args.reorder else ())
            for phase in ('create', 'reopen'):
                live = target/phase
                with SESSION['launch'](live, home, profile, demo=False, remote=args.remote_input,
                                       launcher=launcher, session_root=product,
                                       extra_args=('--profile', 'release'),
                                       extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}
                                       if (args.from_launcher or args.reorder) and not args.remote_input else None) as (process, session):
                    result['compositor'] = session['compositor_build']
                    with ControlClient(session['runtime']) as control, ExitStack() as cleanup:
                        remote = RemoteInput(session, live, control) if args.remote_input else None
                        desk = SESSION['Desktop'](live, session, control, remote)
                        if remote:
                            cleanup.callback(lambda: desk.remote.close(control))
                        accessibility = None
                        if (args.from_launcher or args.reorder) and not args.remote_input and phase == 'create':
                            probe = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                            accessibility = probe(session, live)
                            cleanup.callback(accessibility.close)
                        exercise(desk, profile, entry, phase, record, from_launcher=args.from_launcher,
                                 reorder=args.reorder, drag=args.drag, drag_remove=args.drag_remove,
                                 drag_add=args.drag_add, side_chooser=args.side_chooser, auto_hide=args.auto_hide, accessibility=accessibility,
                                 resize_confirmation=args.resize_confirmation, open_stopped=args.open_stopped,
                                 pin_edges=args.pin_edges)
                assert process.returncode == 0
                if phase == 'create':
                    checkpoint = Path(directory)/'checkpoint'
                    subprocess.run(['/usr/bin/python3', '-B', str(product/'scripts/profilectl.py'),
                                    'checkpoint', str(profile), str(checkpoint)],
                                   check=True, capture_output=True, timeout=10)
                    original = profile/'config/luma/dock-pins.json'
                    assert (checkpoint/'config/luma/dock-pins.json').read_bytes() == original.read_bytes()
                    record('the real offline profile checkpoint preserves the ordered pin record')
            assert [path_identity(path) for path in refs] == reference
            if args.installed_bundle:
                assert release.validate(name) == (product, manifest)
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (target/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
