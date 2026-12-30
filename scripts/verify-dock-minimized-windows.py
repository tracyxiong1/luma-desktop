#!/usr/bin/env python3
"""Restore original minimized windows from real separate Dock items."""

import argparse
import hashlib
import json
from pathlib import Path
import runpy
import signal
import tempfile

from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window_menu, open_window_menu
from validation_remote import RemoteInput
from validation_shell_supervision import presented_shell, send_owned


ROOT = Path(__file__).resolve().parents[1]
RECOVERY = runpy.run_path(str(ROOT / 'scripts/verify-notes-window-recovery.py'))
SESSION, NOTES = RECOVERY['helpers'], RECOVERY['notes']
ROOTS, FOCUS_NOTES = RECOVERY['roots'], RECOVERY['focused']
SETTING = 'Show minimized windows separately'
SETTINGS = 'org.luma.Settings'


def exercise(desk, preference, record, card_menu=False, cross_workspace=False, minimize_order=False,
             minimize_application=False, restore_application=False, move_operation=None):
    minimize_application |= restore_application
    def shell():
        return SESSION.read(desk.run / 'shell-state.json')

    def ui():
        return shell().get('switcher_ui', {})

    def window(identity):
        return next((w for w in desk.state()['windows'] if w['id'] == identity and w['mapped']), None)

    def entries():
        return {row['key']: row for row in ui().get('dock_controls', []) if row['key'].startswith('minimized:')}

    def key(w):
        return 'minimized:' + str(w['id'])

    def settings():
        return SESSION.read(desk.run / 'display-settings.json').get('ui', {})

    def dock_window():
        return next((w for w in desk.state()['windows'] if w['shell_panel'] == 'dock' and w['visible']), None)

    def spaces():
        return desk.state()['workspaces']

    def switch_workspace(direction, destination):
        desk.send('keydown', 'Super_L', 'key', direction, 'keyup', 'Super_L')
        wait(lambda: spaces()['active'] == destination, 'the real workspace shortcut reaches the expected desktop')

    def open_workspace_menu():
        panel = wait(dock_window, 'the workspace menu button is mapped')
        desk.click(panel, ui()['buttons']['desktops'])
        return wait(lambda: (popup := ui()['workspace_menu'])['native_focused'] and popup,
                    'the actual desktop menu receives keyboard focus')

    def new_workspace():
        origin = spaces()['active']
        open_workspace_menu()
        wait(lambda: (popup := ui()['workspace_menu'])['native_focused']
             and popup['focused_action'] == 'New Desktop' and popup['focused_visible'],
             'the real desktop menu selects New Desktop')
        desk.send('key', 'Return')
        destination = wait(lambda: (space := spaces()['active']) != origin and space,
                           'the desktop menu creates an actual workspace')
        wait(lambda: not ui()['workspace_menu']['visible'], 'the desktop menu has released its popup grab')
        return destination

    def menu(w, operation):
        return activate_window_menu(desk.control, desk.run, w['id'], desk.send, operation=operation)

    def scoped_action(w, operation):
        result = activate_window_menu(desk.control, desk.run, w['id'], desk.send,
                                      operation=operation, pointer=not desk.remote)
        reply = result['window_action']
        assert reply['action_state'] == 'applied', reply
        assert reply.get('application') == (None if operation == 'move_window_here' else str(w['application'])), reply
        return reply

    def minimize(w):
        before = window(w['id'])
        menu(w, 'minimize')
        wait(lambda: (row := window(w['id'])) and row['minimized'] and not row['visible'],
             'the original window is minimized')
        return before

    def restore(w, action):
        original = w['id']
        previous = (shell()['dock_actions']['last'] or {}).get('action_id')
        action()
        restored = wait(lambda: (row := window(original)) and row['active'] and row['visible']
                        and not row['minimized'] and row, 'the specific original window regains focus')
        def reply_for_window():
            reply = shell()['dock_actions']['last'] or {}
            return reply if (reply.get('event') == 'reply' and reply.get('window') == str(original)
                             and reply['action_id'] != previous and reply.get('consumed')) else None
        reply = wait(reply_for_window, 'the restore consumes the original Dock gesture')
        wait(lambda: key(w) not in entries(), 'the restored item leaves the minimized section')
        assert all(restored[name] == w[name] for name in ('id', 'pid', 'backend', 'window_generation',
                   'workspace', 'x', 'y', 'width', 'height', 'buffer', 'x11_id')), (w, restored)
        return reply

    def focus_dock(w, *, at_end=False):
        desk.send('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')

        def entered():
            current = desk.state()['dock_keyboard']
            diagnostic = shell()
            notice = diagnostic.get('dock_entry', {}).get('last') or {}
            return (current['active'] and diagnostic.get('shell_root_focused')
                    and diagnostic['state']['dock_keyboard']['generation'] == current['generation']
                    and notice.get('entry_generation') == current['generation'])

        wait(entered, 'the real Dock keyboard entry is consumed and focused')
        desk.send('key', 'End')
        for _ in range(8):
            focused = wait(lambda: next((row for row in entries().values() if row['focused']), None),
                           'the focused minimized item is recorded')
            if focused['key'] == key(w):
                return wait(lambda: (row := entries().get(key(w))) and row['focused'] and row['in_view'] and row,
                            'the exact Dock item scrolls into the viewport')
            assert not at_end, (focused['key'], key(w))
            desk.send('key', 'Up' if desk.state()['dock_position'] != 'bottom' else 'Left')
            wait(lambda: not entries().get(focused['key'], {}).get('focused'), 'the Dock focus moves one item')
        raise AssertionError('the requested minimized item is unreachable')

    def open_card_menu(w, action):
        previous = {menu['opening'] for menu in ui().get('window_menus', []) if menu['opening']}
        action()

        def focused_menu():
            for menu in ui().get('window_menus', []):
                if (menu['visible'] and menu['native_focused'] and menu['opening']
                        and menu['opening'] not in previous and any(
                            item['focused'] and item['window'] == str(w['id']) and item['in_view']
                            for item in menu['items'])):
                    return menu

        return wait(focused_menu, 'the actual menu selects the exact minimized window')

    def toggle_setting(w, enabled):
        menu(w, 'activate')
        desk.send('key', 'ctrl+f')
        wait(lambda: settings().get('finder', {}).get('field', {}).get('focused'),
             'the real setting finder is focused')
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', SETTING)
        wait(lambda: settings().get('finder', {}).get('names') == [SETTING], 'the new setting is discoverable')
        desk.send('key', 'Return')
        wait(lambda: (view := settings()).get('section') == 'appearance'
             and view.get('native_focused') and not view['finder']['visible']
             and view['dock_separate_minimized_control']['focused'],
             'the search result focuses the actual Appearance checkbox')
        desk.send('key', 'space')
        wait(lambda: settings().get('dock_separate_minimized') is enabled
             and ui().get('dock_separate_minimized') is enabled, 'Settings and the separate Shell agree')
        wait(lambda: SESSION.read(preference).get('dock_separate_minimized', False) is enabled,
             'the profile persists the switch')

    if desk.remote:
        response = desk.remote.configure_output(800, 600, 1.5)
        wait(lambda: (output := desk.state()['outputs'][0])['presented_configuration_id']
             == response['configuration_id'] and output['scale'] == 1.5,
             'the remote Dock renders against the 1.5x output')
    wait(lambda: ui().get('dock_separate_minimized') is False, 'an older preference defaults to grouped mode')
    first = desk.open_app('Luma Notes', NOTES.APP, desktop_id=NOTES.DESKTOP)
    FOCUS_NOTES(desk, first, 1)
    desk.send('type', '--clearmodifiers', '--', 'First dock draft')
    NOTES.note_state(desk.run, first, 'First dock draft', dirty=True)
    NOTES.click_button(desk, first, 'newNoteWindow')
    second = wait(lambda: next((w for w in ROOTS(desk.control) if w['id'] != first['id']), None),
                  'the same application opens a second Notes window')
    assert first['pid'] == second['pid']
    wait(lambda: window(first['id'])['application'] == window(second['id'])['application'],
         'both original windows obtain the same application identity')
    FOCUS_NOTES(desk, second, 2)
    desk.send('type', '--clearmodifiers', '--', 'Second dock draft')
    NOTES.note_state(desk.run, second, 'Second dock draft', dirty=True, slot=2)

    if move_operation == 'move_window_to_workspace':
        origin = spaces()['active']
        second_desktop, third_desktop, fourth_desktop = (new_workspace() for _ in range(3))
        original_name = next(entry['name'] for entry in spaces()['entries'] if entry['id'] == origin)
        original_action = f'Switch to {original_name}'
        popup = open_workspace_menu()
        for _ in popup['actions']:
            current = ui()['workspace_menu']['focused_action']
            if current == original_action:
                break
            desk.send('key', 'Down')
            wait(lambda: ui()['workspace_menu']['focused_action'] != current, 'desktop menu focus advances')
        else:
            raise AssertionError('The original desktop is not reachable in the desktop menu')
        desk.send('key', 'Return')
        wait(lambda: spaces()['active'] == origin and not ui()['workspace_menu']['visible'],
             'the original desktop is active and its menu has closed')
        other = wait(lambda: next((w for w in desk.state()['windows'] if w['title'] == 'Luma X11 Probe'
                                   and w['mapped'] and w['buffer']), None), 'the independent foreground application')
        ids = [entry['id'] for entry in spaces()['entries']]

        def send_to(target, workspace, peer):
            original, untouched = window(target['id']), window(peer['id'])
            shown_destinations = [identity for identity in ids if identity not in (origin, original['workspace'])]

            def inspect(button):
                current = next(popup for popup in ui()['window_menus'] if popup['visible'] and popup['native_focused'])
                assert [c['workspace'] for c in current['state_controls']
                        if c['operation'] == move_operation and c['visible']] == shown_destinations
                assert button['workspace'] == workspace

            reply = activate_window_menu(desk.control, desk.run, target['id'], desk.send, operation=move_operation,
                                         workspace=workspace, pointer=not desk.remote, inspect_action=inspect)['window_action']
            assert reply['action_state'] == 'applied'
            wait(lambda: window(target['id'])['workspace'] == workspace and window(other['id'])['active'],
                 'the selected window changes membership and the current desktop has focus')
            keys = ('pid', 'window_generation', 'application', 'x', 'y', 'width', 'height', 'minimized')
            assert all(window(target['id'])[key] == original[key] for key in keys)
            assert all(window(peer['id'])[key] == untouched[key] for key in (*keys, 'workspace'))
            assert spaces()['active'] == origin and not window(target['id'])['visible']
            NOTES.note_state(desk.run, first, 'First dock draft', dirty=True)
            NOTES.note_state(desk.run, second, 'Second dock draft', dirty=True, slot=2)
            record('the named destination moves only the original window without following it',
                   source=original['workspace'], minimized=original['minimized'], choices=shown_destinations, reply=reply)

        menu(other, 'activate')
        send_to(second, fourth_desktop, first)
        minimize(second)
        send_to(second, second_desktop, first)
        menu(first, 'activate')
        send_to(first, third_desktop, second)
        return

    if not minimize_application:
        first = minimize(first)
    if cross_workspace:
        origin = spaces()['active']
        destination = new_workspace()
        switch_workspace('Left', origin)
        menu(second, 'activate')
        desk.send('keydown', 'Super_L', 'keydown', 'Shift_L', 'key', 'Right', 'keyup', 'Shift_L', 'keyup', 'Super_L')
        wait(lambda: window(second['id'])['workspace'] == destination and spaces()['active'] == origin,
             'the second Notes window moves to the other workspace without following it')
        if move_operation is None:
            switch_workspace('Right', destination)
    if move_operation:
        move_one = move_operation == 'move_window_here'
        other = wait(lambda: next((w for w in desk.state()['windows'] if w['title'] == 'Luma X11 Probe'
                                   and w['mapped'] and w['buffer']), None), 'the separate XWayland application')
        menu(second, 'activate')
        NOTES.click_button(desk, second, 'newNoteWindow', slot=2)
        third = wait(lambda: next((w for w in ROOTS(desk.control) if w['id'] not in (first['id'], second['id'])), None),
                     'the same Notes application opens a third window on the other desktop')
        FOCUS_NOTES(desk, third, 3)
        desk.send('type', '--clearmodifiers', '--', 'Third dock draft')
        NOTES.note_state(desk.run, third, 'Third dock draft', dirty=True, slot=3)
        assert window(third['id'])['workspace'] == destination
        assert window(third['id'])['application'] == window(second['id'])['application']
        minimize(third)
        switch_workspace('Left', origin)
        for minimized in (False, True):
            if minimized:
                menu(second, 'activate')
                desk.send('keydown', 'Super_L', 'keydown', 'Shift_L', 'key', 'Right', 'keyup', 'Shift_L', 'keyup', 'Super_L')
                wait(lambda: window(second['id'])['workspace'] == destination, 'the same Notes window returns to its previous desktop')
                minimize(second)
            menu(other, 'activate')
            originals = [window(w['id']) for w in (first, second, third, other)]
            assert spaces()['active'] == origin and originals[1]['workspace'] == destination
            assert originals[0]['minimized'] and originals[1]['minimized'] == minimized
            assert originals[2]['minimized'] and originals[2]['workspace'] == (origin if minimized and not move_one else destination)
            reply = scoped_action(originals[1], move_operation)
            assert reply['workspace'] == origin, reply
            expected_workspaces = (origin, origin, destination if move_one else origin, origin)
            wait(lambda: window(second['id'])['workspace'] == origin and window(other['id'])['active'],
                 'the selected window moves here and the previous application keeps focus')
            for original, workspace in zip(originals, expected_workspaces, strict=True):
                current = window(original['id'])
                assert current['workspace'] == workspace and all(current[key] == original[key] for key in
                    ('pid', 'window_generation', 'application', 'x', 'y', 'width', 'height', 'minimized'))
            assert window(second['id'])['visible'] == (not minimized)
            assert spaces()['active'] == origin and not any(window(w['id'])['visible'] for w in (first, third))
            NOTES.note_state(desk.run, first, 'First dock draft', dirty=True)
            NOTES.note_state(desk.run, second, 'Second dock draft', dirty=True, slot=2)
            NOTES.note_state(desk.run, third, 'Third dock draft', dirty=True, slot=3)
            record('the original move keeps the window layout, drafts and current focus',
                   moved=[w['id'] for w, t in zip(originals, expected_workspaces, strict=True) if w['workspace'] != t],
                   second_minimized=minimized, destination=origin, reply=reply)
        read_menu, opened, _ = open_window_menu(desk.control, desk.run, first['id'], desk.send)
        for _ in opened['items']:
            selected = wait(lambda: next((item for item in read_menu()['items'] if item['focused']), None),
                            'a row in the original menu takes focus')['window']
            if window(int(selected))['workspace'] == origin:
                break
            desk.send('key', 'Down')
            wait(lambda: any(item['focused'] and item['window'] != selected for item in read_menu()['items']),
                 'focus moves to another original window')
        else:
            raise AssertionError('A window on this desktop should be reachable')
        controls = wait(lambda: (popup := read_menu()) and popup['state_controls']
                        and all(c['window'] == selected for c in popup['state_controls']) and popup['state_controls'],
                        'the selected window action grid renders')
        assert any(c['visible'] for c in controls)
        assert not any(c['operation'] == move_operation and c['visible'] for c in controls)
        if move_one:
            assert any(c['operation'] == 'move_application_here' and c['visible'] for c in controls)
        desk.send('key', 'Escape')
        record('the completed move disappears for the scope already on this desktop')
        return
    if minimize_application:
        first, second = (window(w['id']) for w in (first, second))
        other = wait(lambda: next((w for w in desk.state()['windows'] if w['title'] == 'Luma X11 Probe'
                                   and w['mapped'] and w['buffer']), None), 'the separate XWayland application')
        previous_desktop = spaces()['active']
        assert not other['minimized'] and not first['minimized'] and not second['minimized']
        def minimize_both(anchor):
            scoped_action(anchor, 'minimize_application')
            wait(lambda: all((row := window(w['id'])) and row['minimized'] and not row['visible']
                             for w in (first, second)), 'one Dock action minimizes both original Notes windows')

        minimize_both(second)
        current_other = window(other['id'])
        assert spaces()['active'] == previous_desktop and not current_other['minimized']
        assert current_other['window_generation'] == other['window_generation']
        record('Minimize All Windows applies to both Notes roots while leaving the other application alone',
               workspaces=[first['workspace'], second['workspace']])
        if restore_application:
            if cross_workspace:
                switch_workspace('Left', origin)
            menu(other, 'activate')
            desktop = spaces()['active']
            scoped_action(first, 'restore_application')
            wait(lambda: all((row := window(w['id'])) and not row['minimized'] and not row['restoring']
                             for w in (first, second)), 'both original windows leave the minimized state')
            for original in (first, second):
                restored = window(original['id'])
                assert all(restored[key] == original[key] for key in
                           ('pid', 'window_generation', 'application', 'workspace', 'x', 'y', 'width', 'height'))
                assert restored['visible'] == (original['workspace'] == desktop)
            assert spaces()['active'] == desktop
            dock_focus = desk.state()['dock_keyboard']
            if dock_focus['active']:
                assert dock_focus['return_window'] == other['id']
                desk.send('key', 'Escape')
            wait(lambda: window(other['id'])['active'], 'leaving the Dock returns to the original application')
            NOTES.note_state(desk.run, first, 'First dock draft', dirty=True)
            NOTES.note_state(desk.run, second, 'Second dock draft', dirty=True, slot=2)
            record('Restore All Windows preserves both original windows, their drafts and the current desktop focus',
                   focused=other['id'], desktop=desktop)
            minimize_both(first)
    else:
        second = minimize(second)
    if cross_workspace and spaces()['active'] != origin:
        switch_workspace('Left', origin)
    assert not entries()
    record('an older profile groups both minimized Notes windows with their application')

    preferences = desk.open_app('System Settings', SETTINGS)
    toggle_setting(preferences, True)
    separate = wait(lambda: (rows := entries()) and set(rows) == {key(first), key(second)} and rows,
                    'each minimized Notes window has its own accessible Dock item')
    assert all(row['name'].startswith('Restore ') for row in separate.values()), separate
    record('Appearance creates separate items for two windows in one application', controls=separate)

    if cross_workspace:
        labels = {item['id']: item['name'] for item in spaces()['entries']}
        assert first['title'] == second['title'] and first['workspace'] != second['workspace']
        names = {key(w): f"Restore {w['title']} on {labels[w['workspace']]}" for w in (first, second)}
        wait(lambda: all(entries().get(key, {}).get('name') == name for key, name in names.items()),
             'both same-title minimized cards have a distinct accessible desktop name')
        control = focus_dock(second)
        hint = wait(lambda: (value := ui()['dock_name_hint']).get('source') == 'keyboard'
                    and value.get('text') == f"{second['title']} · {labels[destination]}" and value,
                    'the off-desktop card displays its original desktop in the keyboard hint')
        context = open_card_menu(second, lambda: desk.send('key', 'Shift_L+F10'))
        assert spaces()['active'] == origin and window(second['id'])['minimized']
        desk.send('key', 'Escape')
        wait(lambda: (row := entries().get(key(second))) and row['focused']
             and not any(item['visible'] for item in ui().get('window_menus', [])),
             'Escape keeps the current workspace and returns to the same thumbnail')
        assert spaces()['active'] == origin
        record('same-title cards identify both desktops and the remote-workspace menu preserves focus',
               names=names, hint=hint, opening=context['opening'])

        if desk.remote:
            reply = restore(second, lambda: desk.send('key', 'space'))
        else:
            adapter = runpy.run_path(str(ROOT / 'scripts/verify-shell-accessibility.py'))['Accessibility']
            current, _, _, _ = wait(lambda: presented_shell(desk.control, desk.run), 'the original Shell is ready')
            actor = adapter(current, desk.run)
            try:
                node = actor.node(control['name'], 'push button', focused=True)
                assert node['name'] == names[key(second)]
                reply = restore(second, lambda: actor.press(control['name'], 'push button'))
                assert reply['actor'] == 'native_accessibility'
            finally:
                actor.close()
        assert spaces()['active'] == destination and window(first['id'])['minimized'] and key(first) in entries()
        NOTES.note_state(desk.run, second, 'Second dock draft', dirty=True, slot=2)
        record('restoring the named original window enters its desktop and preserves both drafts',
               workspace=destination, reply=reply)
        desk.send('keydown', 'Super_L', 'keydown', 'Shift_L', 'key', 'Left', 'keyup', 'Shift_L', 'keyup', 'Super_L')
        wait(lambda: window(second['id'])['workspace'] == origin, 'the actual shortcut moves Notes back')
        switch_workspace('Left', origin)
        second = minimize(second)

    if minimize_order:
        focus_dock(first)
        restore(first, lambda: desk.send('key', 'space'))
        first = minimize(first)
        ordered = [key(second), key(first)]
        wait(lambda: list(entries()) == ordered,
             'minimizing the older Notes window again appends it after the still-minimized window')
        focus_dock(first, at_end=True)
        record('re-minimizing an older window appends its card and End reaches it', order=ordered)

        probe = wait(lambda: next((w for w in desk.state()['windows'] if w['title'] == 'Luma X11 Probe'
                                   and w['visible'] and w['buffer']), None), 'the actual XWayland probe')
        probe = minimize(probe)
        ordered = [*ordered, key(probe)]
        wait(lambda: list(entries()) == ordered, 'a different application appends its newly minimized window last')
        old, _, _, generation = wait(lambda: presented_shell(desk.control, desk.run), 'the original Dock is ready')
        send_owned(old['shell_pid'], signal.SIGKILL)
        replaced, _, _, new_generation = wait(
            lambda: presented_shell(desk.control, desk.run, previous=old['shell_pid']),
            'the replacement Dock is presented', 20)
        assert int(new_generation) > int(generation) and replaced['compositor_pid'] == old['compositor_pid']
        wait(lambda: list(entries()) == ordered, 'the replacement Dock keeps the compositor order across applications')
        focus_dock(probe, at_end=True)
        restore(probe, lambda: desk.send('key', 'space'))
        wait(lambda: list(entries()) == ordered[:-1], 'restoring the tail removes only that item')
        record('Shell replacement keeps the mixed-application order and restores the same XWayland window',
               order=ordered, old_generation=generation, new_generation=new_generation)

    if card_menu:
        control = focus_dock(second)
        keyboard = open_card_menu(second, lambda: desk.send('key', 'Shift_L+F10'))
        desk.send('key', 'Escape')
        wait(lambda: (row := entries().get(key(second))) and row['focused'] and row['in_view']
             and not any(menu['visible'] for menu in ui().get('window_menus', [])),
             'Escape returns focus to the original minimized card')
        record('the menu shortcut selects the second window and Escape returns to its card',
               opening=keyboard['opening'])

        panel = wait(dock_window, 'the actual Dock is visible for the secondary click')
        box = control['geometry']
        scale = desk.state()['outputs'][0]['scale']
        point = [round((panel[axis] - panel['geometry_offset'][axis] + box[axis]
                        + box[extent] / 2) * scale)
                 for axis, extent in (('x', 'width'), ('y', 'height'))]
        pointer = open_card_menu(second, lambda: desk.send('mousemove', *point, 'click', 3))
        desk.send('key', 'Return')
        wait(lambda: (row := window(second['id'])) and row['active'] and row['visible']
             and not row['minimized'] and key(second) not in entries()
             and not any(menu['visible'] for menu in ui().get('window_menus', [])),
             'Return restores the original window from the card menu')
        assert window(first['id'])['minimized'] and key(first) in entries()
        NOTES.note_state(desk.run, second, 'Second dock draft', dirty=True, slot=2)
        record('a secondary click opens the second card menu and Return restores only that draft',
               opening=pointer['opening'], point=point)
        second = minimize(second)

    control = focus_dock(first)
    panel = wait(dock_window, 'the actual Dock is visible for the click')
    first_reply = restore(first, lambda: desk.click(panel, control['geometry']))
    assert window(second['id'])['minimized'] and key(second) in entries()
    NOTES.note_state(desk.run, first, 'First dock draft', dirty=True)
    record('clicking the first item restores exactly its original geometry and draft', reply=first_reply)

    focus_dock(second)
    previous = shell()['dock_actions']['last']
    desk.send('keydown', 'KP_Enter')
    try:
        wait(lambda: shell()['dock_actions']['pending'] == 1, 'keypad Enter prepares a card restore')
        desk.send('key', 'Home')
        wait(lambda: ui().get('dock_focus') == 'launcher' and not shell()['dock_actions']['pending'],
             'moving off the minimized card cancels the held restore')
    finally:
        desk.send('keyup', 'KP_Enter')
    desk.send('key', 'End')
    wait(lambda: (row := entries().get(key(second))) and row['focused'] and row['in_view'],
         'the original card is still reachable after releasing keypad Enter')
    assert window(second['id'])['minimized'] and shell()['dock_actions']['last'] == previous
    record('releasing keypad Enter after moving focus leaves the second Notes window minimized')

    reply = restore(second, lambda: desk.send('key', 'Return'))
    assert reply['actor'] == 'input'
    NOTES.note_state(desk.run, second, 'Second dock draft', dirty=True, slot=2)
    record('Return on the separate card restores the exact second Notes window and draft', reply=reply)
    second = minimize(second)

    focus_dock(second)
    old, _, _, generation = wait(lambda: presented_shell(desk.control, desk.run), 'original Shell is ready')
    desk.send('keydown', 'space')
    try:
        wait(lambda: shell()['dock_actions']['pending'] == 1, 'the original item holds a physical Space press')
        send_owned(old['shell_pid'], signal.SIGKILL)
        replacement, _, diagnostic, new_generation = wait(
            lambda: presented_shell(desk.control, desk.run, previous=old['shell_pid']),
            'the replacement Shell rebuilds the real Dock', 20)
        assert int(new_generation) > int(generation) and replacement['compositor_pid'] == old['compositor_pid']
        assert diagnostic['dock_actions']['pending'] == 0
    finally:
        desk.send('keyup', 'space')
    wait(lambda: key(second) in entries() and window(second['id'])['minimized'],
         'the saved preference exposes the same minimized window after restart')
    record('the Dock rebuilds after Shell replacement without completing the older held restore',
           old_generation=generation, new_generation=new_generation)
    focus_dock(second)
    reply = restore(second, lambda: desk.send('key', 'space'))
    NOTES.note_state(desk.run, second, 'Second dock draft', dirty=True, slot=2)
    record('a new Space press restores the second Notes window and its draft', reply=reply)

    x11 = wait(lambda: next((w for w in desk.state()['windows'] if w['title'] == 'Luma X11 Probe'
                            and w['visible'] and w['buffer']), None), 'the actual XWayland probe')
    x11 = minimize(x11)
    control = focus_dock(x11)
    if card_menu:
        context = open_card_menu(x11, lambda: desk.send('key', 'Menu'))
        desk.send('key', 'Escape')
        control = wait(lambda: (row := entries().get(key(x11))) and row['focused'] and row['in_view'] and row,
                       'the original XWayland card regains focus after its context menu')
        record('the Menu key also selects and returns to the original XWayland card',
               opening=context['opening'])
    panel = wait(dock_window, 'the mapped Dock contains the XWayland item')
    reply = restore(x11, lambda: desk.click(panel, control['geometry']))
    record('the separate item restores the original XWayland client and buffer', reply=reply)

    first = minimize(first)
    wait(lambda: key(first) in entries(), 'the first minimized item appears again')
    if not desk.remote:
        adapter = runpy.run_path(str(ROOT / 'scripts/verify-shell-accessibility.py'))['Accessibility']
        accessibility = adapter(replacement, desk.run)
        try:
            control = focus_dock(first)
            reply = restore(first, lambda: accessibility.press(control['name'], 'push button'))
            assert reply['actor'] == 'native_accessibility'
            record('native AT-SPI can press the separate restore button', reply=reply)
        finally:
            accessibility.close()
        first = minimize(first)
    toggle_setting(preferences, False)
    wait(lambda: not entries() and window(first['id'])['minimized'], 'grouping removes the separate item')
    menu(first, 'activate')
    NOTES.note_state(desk.run, first, 'First dock draft', dirty=True)
    record('turning off separate items keeps grouped restoration and the original draft')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--card-menu', action='store_true')
    parser.add_argument('--cross-workspace', action='store_true')
    parser.add_argument('--minimize-order', action='store_true')
    parser.add_argument('--minimize-application', action='store_true')
    parser.add_argument('--restore-application', action='store_true')
    move = parser.add_mutually_exclusive_group()
    move.add_argument('--move-application-here', action='store_true')
    move.add_argument('--move-window-here', action='store_true')
    move.add_argument('--move-window-to-workspace', action='store_true')
    parser.add_argument('--installed-bundle', required=True, nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    move_operation = None
    if args.move_application_here or args.move_window_here:
        if args.minimize_application or args.restore_application or args.minimize_order or args.card_menu:
            parser.error('workspace moves use a separate cross-desktop scenario')
        args.cross_workspace = True
        move_operation = 'move_window_here' if args.move_window_here else 'move_application_here'
    if args.move_window_to_workspace:
        if args.cross_workspace or args.minimize_application or args.restore_application or args.minimize_order or args.card_menu:
            parser.error('--move-window-to-workspace runs its own four-desktop scenario')
        move_operation = 'move_window_to_workspace'
    base = Path(tempfile.mkdtemp(prefix='dock-minimized-windows-', dir=ROOT / '.local/verification'))
    print(base, flush=True)
    product, manifest, launch = SESSION.installed_launch(*args.installed_bundle)
    result = dict(passed=False, bundle=manifest, remote=args.remote_input, card_menu=args.card_menu,
                  cross_workspace=args.cross_workspace, minimize_order=args.minimize_order,
                  minimize_application=args.minimize_application, restore_application=args.restore_application,
                  move_application_here=args.move_application_here,
                  move_window_here=args.move_window_here,
                  move_window_to_workspace=args.move_window_to_workspace,
                  checks=[],
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    home, profile, run = (base / name for name in ('home', 'profile', 'session'))
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    preference = profile / 'config/luma/appearance.json'
    preference.parent.mkdir(mode=0o700)
    write_private_json(preference, dict(version=1, scheme='light', reduce_motion=True,
                                        dock_position='right' if args.remote_input else 'bottom'))
    try:
        environment = {'LUMA_VERIFY_NOTE_DIGEST': '1'}
        if not args.remote_input:
            environment['QT_LINUX_ACCESSIBILITY_ALWAYS_ON'] = '1'
        with launch(run, home, profile, demo=False, remote=args.remote_input,
                    extra_args=('--with-x11',), extra_env=environment) as (process, session):
            assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True).is_relative_to(product)
            result['core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION.Desktop(run, session, control, remote), preference, record,
                             args.card_menu, args.cross_workspace, args.minimize_order,
                             args.minimize_application, args.restore_application, move_operation)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0
        assert SESSION.installed_launch(*args.installed_bundle)[:2] == (product, manifest)
        result['passed'] = True
    finally:
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
