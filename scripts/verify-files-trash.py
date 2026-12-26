#!/usr/bin/env python3
"""Exercise browsing and restoring Trash and the Files Dock actions through real input."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import traceback
from urllib.parse import quote_from_bytes

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import verification_root, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APP['helpers'], APP['FILES']


def fixture(home, trash, volume=None, *, nested=False):
    (trash/'files').mkdir(mode=0o700, parents=True)
    trash.chmod(0o700)
    (trash/'info').mkdir(mode=0o700)
    destination = (volume or home)/'Documents'
    destination.mkdir()

    def add(key, original, when, content):
        (trash/'files'/key).write_bytes(content)
        encoded = quote_from_bytes(os.fsencode(original))
        (trash/'info'/(key+'.trashinfo')).write_text(
            '[Trash Info]\nDeletionDate='+when+'\nComment=External trash fixture\nPath='+encoded+'\n')

    report = destination/'Report.txt'
    report.write_bytes(b'existing original location')
    raw = destination/os.fsdecode(b'.draft-\xff.txt')
    stale = destination/'Stale.txt'
    add('first', report, '2026-12-07T12:00:00', b'trashed report')
    add('second', raw, '2026-12-07T11:59:00', b'raw pathname')
    add('third', stale, '2026-12-07T11:58:00', b'keep the changed metadata')
    for number in range(63):
        folder = destination/'Archive'/'Reference material' if nested and number == 1 else destination
        add(f'older-{number:02d}', folder/f'Older {number:02d}.txt', '2026-12-01T08:00:00', b'older item')
    (trash/'files'/'Unpaired.bin').write_bytes(b'recoverable emergency data')
    return report, raw, stale


def exercise_dock_action(desk, home, profile, record, *, open_trash, compact_edge=None):
    action_id, label = ('OpenTrash', 'Open Trash') if open_trash else ('NewWindow', 'New Window')
    operation, capability = ('open_files_trash', 'can_open_files_trash') if open_trash else (
        'new_files_window', 'can_open_files_window')
    trash = profile/'data/Trash'
    original, _, _ = fixture(home, trash)
    tabs_path = profile/'state/files-tabs.json'
    original_window = desk.open_app('Files', FILES)
    desk.send('key', 'ctrl+t')
    APP['navigate'](desk, original.parent)
    APP['expect_tabs'](desk.run, [home, original.parent], 1)
    tabs = wait(lambda: tabs_path.read_bytes() if tabs_path.is_file()
                and os.fsencode(original.parent) in tabs_path.read_bytes() else None,
                'the original two tabs are saved before invoking the Dock action')
    item = trash/'files/first'
    metadata = trash/'info/first.trashinfo'
    original_trash = item.read_bytes(), metadata.read_bytes()

    def shell():
        return HELPERS.read(desk.run/'shell-state.json')

    def dock_point(box):
        dock = next(window for window in desk.state()['windows'] if window['shell_panel'] == 'dock')
        scale = desk.state()['outputs'][0]['scale']
        offset = dock['geometry_offset']
        x = round((dock['x'] - offset['x'] + box['x'] + box['width']/2)*scale)
        y = round((dock['y'] - offset['y'] + box['y'] + box['height']/2)*scale)
        return x, y

    def dock_control(row):
        return wait(lambda: next((control['geometry'] for control in shell()['switcher_ui']['dock_controls']
                                  if control['key'] == row['key'] and control['in_view']), None),
                    'the primary Dock control is in the presented strip')

    def popup_point(action, popup=None):
        if not (box := action.get('popup_geometry')):
            return dock_point(action['geometry'])
        if popup is None:
            popup = desk.control.request('metrics')['shell_popup_geometry']
        assert popup and 0 <= box['x'] < box['x'] + box['width'] <= popup['width']
        assert 0 <= box['y'] < box['y'] + box['height'] <= popup['height']
        scale = desk.state()['outputs'][0]['scale']
        return (round((popup['x'] + box['x'] + box['width']/2)*scale),
                round((popup['y'] + box['y'] + box['height']/2)*scale))

    def presented(action, popup):
        # Shell diagnostics can precede the native configure after a resize.
        box = action.get('popup_geometry')
        return not box or (popup and 0 <= box['x'] < box['x'] + box['width'] <= popup['width']
                           and 0 <= box['y'] < box['y'] + box['height'] <= popup['height'])

    def invoke_pinned(menu, opening):
        def current_action():
            current = menu()
            if current and current['opening'] == opening:
                popup = desk.control.request('metrics').get('shell_popup_geometry')
                return next((item for item in current['desktop_actions']
                             if item['action'] == action_id and item['name'] == label
                             and item['geometry']['visible'] and item['geometry']['enabled']
                             and item['in_view'] and presented(item, popup)), None)

        action = wait(current_action, f'the original Files popup offers {label}')
        desk.send('mousemove', *popup_point(action))
        wait(lambda: (item := current_action()) and item['hovered'], 'the pointer reaches the original action')
        desk.send('mousedown', 1)
        try:
            wait(lambda: shell()['launch_actions']['presses'] == 1,
                 f'the original menu captures the real {label} press')
        finally:
            desk.send('mouseup', 1)

    def invoke_compact(receiver):
        width, height = (320, 240) if compact_edge == 'bottom' else (400, 300)
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: shell()['state']['dock_position'] == compact_edge
             and (shell()['state']['outputs'][0]['width'], shell()['state']['outputs'][0]['height']) == (width, height)
             and (desk.state()['outputs'][0]['width'], desk.state()['outputs'][0]['height']) == (width, height),
             f'the compact {compact_edge} Dock follows the new output size')

        def dock_entry():
            return next((row for row in shell()['switcher_ui']['dock_buttons']
                         if row['application'] == receiver['application'] and row['geometry']['visible']), None)

        entry = wait(dock_entry, 'the original Files Dock button is visible')
        # Output size can arrive before the vertical strip has reflowed.
        # Track the same control through its final position before pressing.
        last_point = None
        def entered():
            nonlocal last_point
            point = dock_point(dock_control(entry))
            if point != last_point:
                desk.send('mousemove', *point)
                last_point = point
            dock = next(row for row in desk.state()['windows'] if row['shell_panel'] == 'dock')
            hit = dock_entry()
            return hit and hit.get('hovered', True) and desk.control.request('metrics')['pointer_window'] == dock['id']
        wait(entered, 'the pointer enters the presented Dock')
        desk.send('click', 3)

        def menu():
            return next((row for row in shell()['switcher_ui']['window_menus']
                         if row['application'] == receiver['application'] and row['visible']
                         and row['opening'] and row['native_focused']), None)

        opened = wait(menu, 'right click opens the actual Files window menu')
        opening = opened['opening']

        def actions():
            current = menu()
            if not current or current['opening'] != opening:
                return None
            names = {'new_files_window', 'open_files_trash'}
            visible = {row['operation']: row for row in current['state_controls']
                       if row['operation'] in names and row['window'] == str(receiver['id'])
                       and row['geometry']['enabled'] and row['in_view']}
            popup = desk.control.request('metrics').get('shell_popup_geometry')
            if set(visible) == names and all(presented(item, popup) for item in visible.values()):
                return visible

        buttons = wait(actions, 'both Files commands are in view when the compact Dock menu opens')
        popup = wait(lambda: desk.control.request('metrics')['shell_popup_geometry'], 'native popup geometry')
        scale = desk.state()['outputs'][0]['scale']
        for action in buttons.values():
            x, y = popup_point(action, popup)
            assert popup['x'] <= x/scale < popup['x'] + popup['width']
            assert popup['y'] <= y/scale < popup['y'] + popup['height']
        desk.send('mousemove', *popup_point(buttons[operation]))
        wait(lambda: (current := actions()) and current[operation]['hovered'], 'the fixed command receives the actual pointer')
        desk.send('mousedown', 1)
        try:
            wait(lambda: shell()['window_actions']['pending'] == 1, 'the original popup captures the press')
        finally:
            desk.send('mouseup', 1)

        def accepted():
            last = shell()['window_actions']['last']
            return (last and last['event'] == 'reply' and last['operation'] == operation
                    and last['popup'] == opening.split(':')[0] and last['opening'] == opening.split(':')[-1]
                    and last['window'] == str(receiver['id']) and last['status'] == 'accepted'
                    and last['consumed'] and not last['replayed'] and menu() is None)

        wait(accepted, 'the exact visible command reaches the running Files window')
        record(f'{label} is reachable by pointer as soon as the compact {compact_edge} menu opens')

    def diagnostic_mtime(slot):
        path = desk.run / ('files-state.json' if slot == 1 else f'files-state-{slot}.json')
        try:
            return path.stat().st_mtime_ns
        except FileNotFoundError:
            return 0

    def opened_window(slot=1, *, exclude=(), after=0):
        window = next((row for row in desk.state()['windows'] if row['app_id'] == FILES
                       and row['id'] != original_window['id'] and row['id'] not in exclude
                       and row['visible'] and row['active']
                       and row['mapped'] and row['buffer']), None)
        if not window or diagnostic_mtime(slot) <= after:
            return None
        state = APP['files_state'](desk.run, slot)
        view = state.get('ui', {})
        if not view.get('rootActive') or state.get('busy', True):
            return None
        if open_trash:
            if view.get('trashVisible') and view.get('trashTotal', 0) >= 66 and not view.get('trashLoading'):
                return window
        elif (not view.get('trashVisible') and state['path'] == str(home)
              and [tab['path'] for tab in state['tabs']] == [str(home)]):
            return window

    def receiver_for(window_id):
        return wait(lambda: next((row for row in desk.state()['windows']
                                 if row['id'] == window_id and row.get(capability)), None),
                    f'the original Files surface accepts {label}')

    def assert_grouped(window, receiver):
        assert window['pid'] == receiver['pid']
        wait(lambda: any(row['id'] == window['id'] and row['application'] == receiver['application']
                         for row in desk.state()['windows']), 'the new window joins the original Files application')
        wait(lambda: [row['window_count'] for row in shell()['switcher_ui']['dock_buttons']
                      if row['pin_id'] == FILES+'.desktop' and row['window_count']] == [2],
             'one Files Dock entry lists both windows')

    def dismiss_trash(slot):
        if open_trash:
            def view():
                return APP['files_state'](desk.run, slot)['ui']

            if view()['trashFilter']:
                desk.send('key', 'Escape')
                wait(lambda: not view()['trashFilter'] and not view()['trashLoading'],
                     'Escape closes the retained Trash filter before closing the view')
            desk.send('key', 'Escape')
            wait(lambda: not view()['trashVisible'], 'Escape closes the Trash view')

    receiver = receiver_for(original_window['id'])
    APP['choose_desktop'](desk, 'New Desktop')
    wait(lambda: desk.state()['workspaces']['active'] == '2', 'the second desktop is active')
    previous_view = diagnostic_mtime(2)
    if compact_edge:
        invoke_compact(receiver)
    else:
        activate_window_menu(desk.control, desk.run, receiver['id'], desk.send,
                             operation=operation, pointer=bool(desk.remote))
    window = wait(lambda: opened_window(2, after=previous_view), f'{label} opens the requested view')
    assert_grouped(window, receiver)
    assert window['workspace'] == desk.state()['workspaces']['active'] == '2'
    assert next(row for row in desk.state()['windows'] if row['id'] == original_window['id'])['workspace'] == '1'

    def saved_windows():
        saved = json.loads(tabs_path.read_bytes())['windows']
        return saved if len(saved) == 2 else None

    saved = wait(saved_windows, 'both managed windows are recorded')
    assert saved[0] == json.loads(tabs)['windows'][0]
    assert saved[1]['tabs'] == [APP['tab_history'](home)]
    assert (item.read_bytes(), metadata.read_bytes()) == original_trash
    record(f'{label} opens the requested view in the current workspace under the existing Files Dock group')

    if open_trash:
        desk.send('key', 'ctrl+f')
        wait(lambda: APP['files_state'](desk.run, 2)['ui']['trashFilter'].get('focused'), 'the original Trash filter gains focus')
        desk.send('type', '--clearmodifiers', '--', 'report')
        wait(lambda: APP['files_state'](desk.run, 2)['ui']['trashAppliedFilter'] == 'report',
             'the existing Trash window has a search to retain')
        original_windows = {original_window['id'], window['id']}
        original_geometry = tuple(window[key] for key in ('x', 'y', 'width', 'height'))
        original_launches = desk.state()['launch_intents']['total_accepted']
        saved_with_trash = tabs_path.read_bytes()
        activate_window_menu(desk.control, desk.run, original_window['id'], desk.send)
        wait(lambda: desk.state()['workspaces']['active'] == '1', 'the original Files window switches to its workspace')
        activate_window_menu(desk.control, desk.run, receiver['id'], desk.send,
                             operation=operation, pointer=bool(desk.remote))

        def reused_trash():
            active = desk.state()
            windows = {row['id']: row for row in active['windows'] if row['app_id'] == FILES and row['mapped']}
            assert set(windows) == original_windows, 'repeated Open Trash must preserve the two original Files windows'
            actual = windows[window['id']]
            return actual if actual['active'] and active['workspaces']['active'] == '2' else None

        reused = wait(reused_trash, 'opening Trash returns to the exact existing window on its own workspace')
        assert reused['workspace'] == '2'
        assert tuple(reused[key] for key in ('x', 'y', 'width', 'height')) == original_geometry
        assert desk.state()['launch_intents']['total_accepted'] == original_launches
        assert APP['files_state'](desk.run, 2)['ui']['trashAppliedFilter'] == 'report'
        assert tabs_path.read_bytes() == saved_with_trash
        assert (item.read_bytes(), metadata.read_bytes()) == original_trash
        record('Open Trash refocuses the same searched window on its original workspace without creating another')

    dismiss_trash(2)
    desk.send('key', 'ctrl+w')
    wait(lambda: all(row['id'] != window['id'] for row in desk.state()['windows']), 'only the action window closes')
    activate_window_menu(desk.control, desk.run, original_window['id'], desk.send)
    APP['expect_tabs'](desk.run, [home, original.parent], 1)
    assert tabs_path.read_bytes() == tabs
    record('the original Files window keeps its original tabs and active folder after closing the action window')

    desk.send('key', 'ctrl+q')
    wait(lambda: all(row['app_id'] != FILES for row in desk.state()['windows']), 'Files has no open window')
    wait(lambda: any(row['pid'] == original_window['pid'] and row['exit_code'] == 0
                     for row in HELPERS.read(desk.run/'application-service-state.json').get('launches', ())),
         'the original Files process has finished saving its closed-window state')
    closed_tabs = tabs_path.read_bytes()
    pinned = wait(lambda: next((row for row in shell()['switcher_ui']['dock_buttons']
                               if row['pin_id'] == FILES+'.desktop' and row['window_count'] == 0
                               and row['geometry']['visible']), None), 'the stopped Files pin is visible')
    desk.send('mousemove', *dock_point(dock_control(pinned)), 'click', 3)

    def pinned_menu():
        return next((row for row in shell()['switcher_ui']['window_menus'] if f"application:{row['dock_id']}" == pinned['key']
                     and row['opening'] and row['visible'] and row['native_focused']), None)

    opened = wait(pinned_menu, 'the stopped Files pin opens its own native menu')
    assert not opened['items']
    if compact_edge:
        def available_actions():
            current = pinned_menu()
            if current:
                return {row['action'] for row in current['desktop_actions']
                        if row['in_view'] and row['geometry']['enabled']}
        required = {'NewWindow', 'OpenTrash'}
        wait(lambda: available_actions() in (required, required | {'ReviewEmptyTrash'}),
             'both actions are visible on the stopped Files pin')
    previous_view = diagnostic_mtime(1)
    invoke_pinned(pinned_menu, opened['opening'])
    pinned_window = wait(lambda: opened_window(after=previous_view), f'the pinned action starts Files with {label}')
    assert sum(row['app_id'] == FILES for row in desk.state()['windows']) == 1
    assert tabs_path.read_bytes() == closed_tabs and (item.read_bytes(), metadata.read_bytes()) == original_trash
    record(f'a stopped pinned Files entry offers {label} directly without replacing the saved normal session')
    dismiss_trash(1)
    pinned_window = receiver_for(pinned_window['id'])
    previous_view = diagnostic_mtime(2)
    activate_window_menu(desk.control, desk.run, pinned_window['id'], desk.send,
                         operation=operation, pointer=not bool(desk.remote))
    next_window = wait(lambda: opened_window(2, exclude=(pinned_window['id'],), after=previous_view),
                       f'{label} reuses the process launched by the pin')
    assert_grouped(next_window, pinned_window)
    assert tabs_path.read_bytes() == closed_tabs and (item.read_bytes(), metadata.read_bytes()) == original_trash
    record(f'repeating {label} from a cold-launched Files instance keeps a single Dock group')


def pin_files_for_dock_action(profile, compact_edge=None):
    SessionProfile(profile).close()
    config = profile/'config/luma'
    config.mkdir(mode=0o700, exist_ok=True)
    write_private_json(config/'dock-pins.json', dict(version=1, entries=[FILES+'.desktop']))
    if compact_edge:
        write_private_json(config/'appearance.json', dict(version=1, scheme='light', dock_position=compact_edge))


def exercise_dock_trash_tile(desk, home, profile, record, *, compact_edge=None, screenshot=False, menu_mode=False, modern_menu=False):
    trash = profile/'data/Trash'
    trashed = trash/'files/first'
    if not menu_mode:
        fixture(home, trash)
        previous_contents = trashed.read_bytes()
    if compact_edge:
        width, height = (320, 240) if compact_edge == 'bottom' else (400, 300)
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: desk.state()['dock_position'] == compact_edge and desk.state()['outputs'][0]['width'] == width,
             'the compact Dock follows the smaller output')

    def shell():
        return HELPERS.read(desk.run/'shell-state.json')

    def switcher():
        return shell()['switcher_ui']

    def tile():
        return next((row for row in switcher()['dock_controls'] if row['key'] == 'trash' and row['in_view']), None)

    def invoke(*, menu=False, control_click=False):
        button = wait(tile, 'the independent Trash control is visible')
        assert button['name'] == 'Trash'
        if desk.remote and not control_click:
            if not (desk.state()['dock_keyboard']['active'] and switcher()['dock_focus'] == 'trash'):
                desk.send('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
                wait(lambda: desk.state()['dock_keyboard']['active'] and switcher()['dock_focus'] == 'launcher',
                     'the Dock accepts keyboard focus')
            for _ in range(16):
                old = switcher()['dock_focus']
                if old == 'trash':
                    break
                desk.send('key', 'Tab')
                if wait(lambda: (focus := switcher()['dock_focus']) and focus != old and focus,
                        'focus advances to the next Dock control') == 'trash':
                    break
            else:
                raise AssertionError('the dedicated Trash tile is unreachable from the end of the Dock')
            desk.send('key', 'shift+F10' if menu else 'space')
        else:
            def presented_button():
                dock = next(w for w in desk.state()['windows'] if w['shell_panel'] == 'dock')
                if not (current := tile()):
                    return None
                box = current['geometry']
                offset = dock['geometry_offset']
                x, y = box['x'] - offset['x'], box['y'] - offset['y']
                trailing_gap = (dock['height'] - y - box['height'] if compact_edge in ('left', 'right')
                                else dock['width'] - x - box['width'])
                if (0 <= x < x + box['width'] <= dock['width'] and 0 <= y < y + box['height'] <= dock['height']
                        and 0 <= trailing_gap <= 24):
                    scale = desk.state()['outputs'][0]['scale']
                    return (dock['id'], round((dock['x'] + x + box['width']/2)*scale),
                            round((dock['y'] + y + box['height']/2)*scale))

            aimed = None

            def aim():
                nonlocal aimed
                if not (point := presented_button()):
                    return False
                dock, x, y = point
                if point == aimed and desk.control.request('metrics')['pointer_window'] == dock:
                    return True
                desk.send('mousemove', x, y)
                aimed = point
                return False

            wait(aim, 'the pointer reaches the Trash button at the trailing edge of the presented Dock')
            if modern_menu and menu and compact_edge == 'bottom' and shell()['dock_trash']['contents'] == 'empty':
                hint = wait(lambda: h if (h := switcher().get('dock_name_hint', {})).get('text') == 'Trash is empty'
                            else None, 'compact Trash has a passive hint')
                assert hint['y'] + hint['height'] <= 0 and not hint['truncated'], hint
                if screenshot:
                    capture(desk.session['display'], desk.session['xauthority'], desk.run/'trash-hint.png',
                            desk.session['host_window'])
                record('the compact Trash hint stays above the Dock and allows a right click')
            button = 3 if menu and not control_click else 1
            if control_click:
                desk.send('keydown', 'Control_L')
            desk.send('mousedown', button)
            try:
                if menu:
                    wait(lambda: desk.control.request('metrics')['pointer_internal_pressed_count'] == 1,
                         'the physical menu press reaches the Dock')
                else:
                    wait(lambda: shell()['launch_actions']['presses'] == 1 or shell()['dock_actions']['pending'] == 1,
                         'the dedicated Trash button captures the physical press')
            finally:
                desk.send('mouseup', button)
                if control_click:
                    desk.send('keyup', 'Control_L')

        if menu:
            opened = wait(lambda: (value := switcher().get('trash_menu', {})).get('visible') and value.get('opening')
                          and value.get('native_focused') and value.get('open_focused') and value,
                          'the actual Trash menu opens and focuses Open Trash')
            if modern_menu and compact_edge not in ('left', 'right'):
                observed = {}
                def positioned():
                    popup = desk.control.request('metrics').get('shell_popup_geometry')
                    if not popup:
                        return False
                    state = desk.state()
                    dock = next(w for w in state['windows'] if w['shell_panel'] == 'dock')
                    box = tile()['geometry']
                    center = dock['x'] + box['x'] - dock['geometry_offset']['x'] + box['width']/2
                    right = state['outputs'][0]['width'] - popup['width'] - 12
                    left = max(12, min(right, center - popup['width']/2))
                    observed.update(popup=popup, expected_left=left, dock_y=dock['y'], tile=box)
                    return (abs(popup['x'] - left) <= 1
                            and dock['y'] - popup['y'] - popup['height'] == 8)
                try:
                    wait(positioned, 'Trash menu centers on its icon within screen margins')
                except AssertionError as error:
                    raise AssertionError(observed) from error
                if screenshot:
                    capture(desk.session['display'], desk.session['xauthority'], desk.run/'trash-anchor.png',
                            desk.session['host_window'])
            return opened

    def showing_trash(state):
        return next((window for window in state['windows'] if window['app_id'] == FILES
                     and window['showing_trash'] and window['active']), None)

    if menu_mode:
        exercise_dock_trash_menu(desk, home, trash, record, invoke, shell, switcher, showing_trash, screenshot, modern_menu)
        return

    assert not any(row['desktop_id'] == FILES+'.desktop' for row in switcher()['dock_buttons'])
    invoke()
    original = wait(lambda: showing_trash(desk.state()), 'the dedicated control starts Files in Trash')
    assert original['workspace'] == '1'

    def trash_ui():
        return (HELPERS.read(desk.run/f"files-state-{original['pid']}.json") or {}).get('ui', {})

    wait(lambda: (view := trash_ui()).get('trashVisible') and view.get('rootActive')
         and not view.get('trashLoading', True) and view.get('trashTotal', 0) >= 66,
         'the original Files window has painted the populated Trash view')
    if screenshot:
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'dock-trash-tile.png',
                desk.session['host_window'])
    record('the independent Trash tile starts Files with the Trash view open while Files is unpinned')

    desk.send('key', 'ctrl+f')
    wait(lambda: trash_ui().get('trashFilter', {}).get('focused'), 'the Trash filter is ready')
    desk.send('type', '--clearmodifiers', '--', 'report')
    wait(lambda: trash_ui().get('trashAppliedFilter') == 'report', 'the search is applied')

    APP['choose_desktop'](desk, 'New Desktop')
    wait(lambda: desk.state()['workspaces']['active'] == '2', 'the second desktop is active')
    desk.request_app(FILES+'.desktop')
    other = wait(lambda: next((row for row in desk.state()['windows'] if row['app_id'] == FILES
                               and row['pid'] != original['pid'] and row['active'] and row['can_open_files_trash']), None),
                 'another Files instance is active on the second desktop')
    assert other['workspace'] == '2' and not other['showing_trash']
    before = desk.state()['launch_intents']['total_accepted']
    invoke()
    reused = wait(lambda: showing_trash(desk.state()), 'the dedicated tile focuses the original Trash window')
    assert reused['id'] == original['id'] and reused['workspace'] == '1'
    state = desk.state()
    assert state['workspaces']['active'] == '1' and state['launch_intents']['total_accepted'] == before
    assert {row['id'] for row in state['windows'] if row['app_id'] == FILES and row['mapped']} == {original['id'], other['id']}
    wait(lambda: (view := trash_ui()).get('trashAppliedFilter') == 'report' and view.get('rootActive'),
         'the original active Trash window retains its filter')
    assert trashed.read_bytes() == previous_contents
    record('the Trash tile favors the original searched window over the other active Files instance without launching')


def exercise_dock_trash_menu(desk, home, trash, record, invoke, shell, switcher, showing_trash, screenshot, modern_menu):
    def state(window):
        return HELPERS.read(desk.run/f"files-state-{window['pid']}.json") or {}

    def review(*, other_pid=None):
        assert invoke(menu=True)['review_enabled']
        if modern_menu:
            desk.send('key', 'End')
            wait(lambda: switcher()['trash_menu']['review_focused'], 'End selects the enabled review')
            desk.send('keydown', 'Return')
            try:
                desk.send('key', 'Home')
                wait(lambda: switcher()['trash_menu']['open_focused'], 'Home returns to Open Trash')
            finally:
                desk.send('keyup', 'Return')
            if screenshot and other_pid is None:
                box = desk.control.request('metrics')['shell_popup_geometry']
                ink = tuple(bytes.fromhex(json.loads((ROOT/'ui/tokens.json').read_text())['colors']['light']['text'][1:]))
                def painted():
                    frame = capture(desk.session['display'], desk.session['xauthority'], None,
                                    desk.session['host_window'])
                    x, y = box['x'] + box['width']//2, box['y'] + box['height']//2
                    background = frame.getpixel((x, y-1))[:3]
                    expected = [round(a*0.82 + b*0.18) for a, b in zip(background, ink)]
                    actual = frame.getpixel((x, y))[:3]
                    return frame if all(abs(a-b) <= 2 for a, b in zip(actual, expected)) else None
                wait(painted, 'the Trash menu paints its center divider').save(desk.run/'trash-actions.png')
            record('Home cancels a held review before Return is released')
        desk.send('key', 'Down')
        wait(lambda: switcher()['trash_menu']['review_focused'], 'the menu focuses Empty Trash')
        desk.send('key', 'Return')
        window = wait(lambda: (w := showing_trash(desk.state())) and w['pid'] != other_pid and w,
                      'the authorized menu item opens a dedicated Files review window')
        wait(lambda: (ui := state(window).get('ui', {})).get('rootActive') and ui.get('trashDeleteVisible')
             and ui.get('trashDeleteCancel', {}).get('focused'), 'the review is visible and focused on Cancel')
        return window

    wait(lambda: shell()['dock_trash']['contents'] == 'empty', 'Dock observes the empty isolated Trash')
    if modern_menu:
        assert not invoke(menu=True, control_click=True)['review_enabled']
        desk.send('key', 'Escape')
        wait(lambda: not switcher()['trash_menu']['visible'], 'Escape closes the Control-click menu')
        assert not showing_trash(desk.state())
        record('Control-click opens the Trash menu without opening Files')
    assert not invoke(menu=True)['review_enabled']
    if modern_menu and screenshot:
        def open_painted(selected):
            box = desk.control.request('metrics').get('shell_popup_geometry')
            if not box:
                return None
            image = capture(desk.session['display'], desk.session['xauthority'], None,
                            desk.session['host_window'])
            x, y = box['x'], box['y'] + box['height']//2 - 18
            low, high = image.crop((x+10, y-9, x+42, y+9)).convert('L').getextrema()
            r, _, b = image.getpixel((x+box['width']-20, y))[:3]
            if high-low > 80 and (b-r > 100 if selected else r > 150 and b-r < 45):
                return image
        wait(lambda: open_painted(bool(desk.remote)), 'Trash highlights Open only for keyboard entry').save(
            desk.run/'trash-initial.png')
        if not desk.remote:
            desk.send('key', 'Down')
            wait(lambda: open_painted(True), 'Down reveals Open Trash').save(desk.run/'trash-down.png')
        record('Trash opening and first navigation paint the expected selection')
    if modern_menu:
        desk.send('key', 'End')
        assert switcher()['trash_menu']['open_focused']
    desk.send('key', 'Down')
    assert not switcher()['trash_menu']['review_focused']
    if desk.remote:
        desk.send('key', 'Escape')
        wait(lambda: not switcher()['trash_menu']['visible'] and switcher()['dock_focus'] == 'trash',
             'Escape restores focus to the keyboard opener')
        invoke(menu=True)
    desk.send('key', 'Return')
    empty_window = wait(lambda: showing_trash(desk.state()), 'Open Trash works from a cold menu with Files closed')
    wait(lambda: (ui := state(empty_window).get('ui', {})).get('trashVisible') and not ui.get('trashLoading'),
         'the empty Trash is loaded')
    assert not state(empty_window)['ui']['trashDeleteVisible']
    desk.send('key', 'Escape', 'key', 'ctrl+q')
    wait(lambda: not any(w['app_id'] == FILES for w in desk.state()['windows']), 'the cold Files process closes')
    record('the empty Trash menu disables Empty Trash, and Open Trash starts Files with no deletion review')

    outside, _, _ = fixture(home, trash)
    store = trash/'files'
    before = {path.name: path.read_bytes() for path in store.iterdir()}
    wait(lambda: shell()['dock_trash']['contents'] == 'full', 'Dock observes the populated Trash')
    first = review()
    assert state(first)['ui']['emptyTrashCount'] == len(before) and not state(first)['batches']
    if screenshot:
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'dock-trash-menu-confirm.png', desk.session['host_window'])
    desk.send('key', 'Return')
    wait(lambda: state(first).get('ui', {}).get('trashVisible') and not state(first)['ui']['trashDeleteVisible'],
         'Return cancels from the default focus and returns to the Trash browser')
    assert {path.name: path.read_bytes() for path in store.iterdir()} == before and not state(first)['batches']
    record('Empty Trash from Dock opens a full-count review and Enter defaults to Cancel without queuing a deletion')

    desk.send('key', 'ctrl+f')
    wait(lambda: state(first)['ui']['trashFilter'].get('focused'), 'search in the first Trash window is ready')
    desk.send('type', '--clearmodifiers', '--', 'report')
    wait(lambda: state(first)['ui'].get('trashAppliedFilter') == 'report', 'the first Trash window applies its filter')
    before_launch = desk.state()['launch_intents']['total_accepted']
    invoke(menu=True)
    desk.send('key', 'Return')
    wait(lambda: not switcher()['trash_menu']['visible'] and (w := showing_trash(desk.state())) and w['id'] == first['id'],
         'the menu Open Trash returns to the existing window')
    assert desk.state()['launch_intents']['total_accepted'] == before_launch
    assert state(first)['ui']['trashAppliedFilter'] == 'report'
    record('Open Trash reuses the already open Trash window and keeps its search')

    second = review(other_pid=first['pid'])
    assert state(second)['ui']['emptyTrashCount'] == len(before)
    late = store/'unreviewed arrival'
    late.write_bytes(b'Arrived after the review')
    desk.send('key', 'Tab')
    wait(lambda: state(second)['ui']['trashDeleteAccept']['focused'], 'keyboard focus reaches explicit confirmation')
    desk.send('key', 'Return')
    batch = wait(lambda: next((row for row in state(second).get('batches', ()) if row['operation'] == 'empty_trash'
                              and row['state'] == 'completed'), None), 'the confirmed fixture batch completes', timeout=70)
    assert batch['total'] == batch['counts']['completed'] == len(before) and not batch['can_undo_completed']
    assert set(store.iterdir()) == {late} and late.read_bytes() == b'Arrived after the review'
    assert not list((trash/'info').iterdir()) and outside.read_bytes() == b'existing original location'
    record('explicit confirmation deletes the reviewed fixture batch and preserves the unreviewed arrival and outside file')


def exercise(desk, home, trash, record, screenshot, undo_restore, volume=None, purge=False, empty=False,
             restore_to=False, browse_restore=False, batch_restore=False, keyboard=False, speech=None,
             resize_actions=False, name_filter=False, delete_selection=False, *, menu_clicks, worktree=False):
    report, raw, stale = fixture(home, trash, volume, nested=name_filter)
    if volume is not None:
        assert report.stat().st_dev != (trash/'files').stat().st_dev
    original_report_info = (trash/'info/first.trashinfo').read_bytes()
    original_report_inode = (trash/'files/first').stat().st_ino
    desk.open_app('Files', FILES)
    APP['expect_tabs'](desk.run, [home], 0)

    def state():
        return APP['files_state'](desk.run)

    def ui():
        return state()['ui']

    def click(geometry):
        desk.click(desk.window(FILES), geometry)

    def control(name):
        button = wait(lambda: (value := ui().get(name, {})).get('enabled') and value, f'{name} is enabled')
        click(button)

    def action_layout():
        window = desk.window(FILES)
        view = ui()
        frame = view.get('resizeFrame', {})
        # Undo can appear one layout pass before Actions moves to the left.
        # A click on the stale Actions rectangle would undo the last task.
        actions = view.get('fileActionsButton', {})
        if view.get('undoTaskVisible') and actions.get('x', 0) + actions.get('width', 0) > view['undoTask']['x']:
            return None
        if (window and window['active'] and not window['layout_pending'] and view.get('rootActive')
                and (frame.get('width'), frame.get('height')) == (window['width'], window['height'])):
            return window, view

    def opened_actions():
        layout = action_layout()
        if layout and layout[1]['compactActionsOpen']:
            return layout

    def open_actions():
        menu_clicks.clear()
        stable = []

        def settled():
            layout = action_layout()
            if not layout or state()['task_busy'] or state()['busy']:
                stable.clear()
                return None
            window, view = layout
            geometry = (window['width'], window['height'], view['fileActionsButton'], view['undoTaskVisible'])
            if stable and stable[-1] != geometry:
                stable.clear()
            stable.append(geometry)
            return layout if len(stable) >= 3 else None

        window, view = wait(settled, 'the Files controls settle after the task and toolbar update')
        menu_clicks['button'] = dict(window=window, geometry=view['fileActionsButton'])
        desk.click(window, view['fileActionsButton'])
        return wait(opened_actions, 'the Files action menu opens in the configured window')

    def next_action(before):
        desk.send('key', 'Down')
        return wait(lambda: (layout := opened_actions()) and layout[1]['compactActionsIndex'] != before and layout,
                    'keyboard advances within the action menu')

    def action(name):
        window, view = open_actions()
        for _ in range(28):
            item = next((row for row in view['compactActions'] if row['name'] == name), None)
            if item and item['inView']:
                menu_clicks['item'] = dict(window=window, item=item, viewport=view['compactActionsViewport'],
                                           focused_index=view['compactActionsIndex'])
                desk.click(window, item['geometry'])
                return
            window, view = next_action(view['compactActionsIndex'])
        raise AssertionError(f'{name} is unreachable in the real action menu')

    def page(number, total):
        return wait(lambda: (view := ui())['trashVisible'] and not view['trashLoading']
                    and view['trashTotal'] == total and view['trashPage'] == number and view,
                    f'Trash page {number+1} lists {total} entries')

    def entry(name):
        return wait(lambda: next((row for row in ui()['trashRows'] if row['name'] == name), None),
                    f'{name} appears in Trash')

    def restore(name):
        button = wait(lambda: (row := entry(name))['restore'].get('enabled') and row['restore'],
                      f'Restore is enabled for {name}')
        click(button)
        wait(lambda: not ui()['trashVisible'], 'Trash closes before the queued restore completes')

    def error(fragment):
        wait(lambda: not state()['task_busy'] and fragment in state()['task_message'], fragment)
        assert state()['path'] == str(home)

    if delete_selection:
        files, info = trash/'files', trash/'info'
        outside = home/'outside hard link.txt'
        outside.hardlink_to(files/'first')
        (files/'older-00').unlink()
        (files/'older-00').hardlink_to(files/'first')
        (info/'older-61.trashinfo').write_text('unreadable original path metadata\n')
        total = 67
        external = None
        if volume is not None:
            external = volume/f'.Trash-{os.getuid()}'
            (external/'files').mkdir(mode=0o700, parents=True)
            external.chmod(0o700)
            (external/'info').mkdir(mode=0o700)
            (external/'files/selected').write_bytes(b'external selected')
            (external/'info/selected.trashinfo').write_text(
                '[Trash Info]\nPath=Documents/Volume%20selected.txt\nDeletionDate=2026-12-07T08:00:00\n')
            total += 1

        def select(name, count):
            click(entry(name)['select'])
            wait(lambda: ui()['trashSelectedCount'] == count and entry(name)['selected'], f'{count} items are selected')

        def search(query):
            desk.send('key', 'ctrl+f')
            wait(lambda: ui()['trashFilter'].get('focused'), 'Trash name filter has focus')
            desk.send('key', 'ctrl+a')
            desk.send('type', '--clearmodifiers', '--', query)
            wait(lambda: ui()['trashAppliedFilter'] == query, 'the requested name filter is applied')
            page(0, 1)

        def prepare(count):
            control('trashDeleteSelected')
            wait(lambda: ui()['trashDeleteVisible'] and ui()['trashDeleteSelectedCount'] == count,
                 'the confirmation includes every checked item')
            assert ui()['emptyTrashCount'] == 0 and ui()['trashDeleteCancel']['focused']

        action('openTrash')
        page(0, total)
        select(report.name, 1)
        select(stale.name, 2)
        search('Older 00')
        select('Older 00.txt', 3)
        search('older-61')
        select('older-61', 4)
        assert not ui()['trashRestoreSelected']['enabled'] and not ui()['trashRestoreSelectedTo']['enabled']
        count = 4
        if external:
            search('Volume selected')
            count += 1
            select('Volume selected.txt', count)
        prepare(count)
        desk.send('key', 'Return')
        wait(lambda: not ui()['trashDeleteVisible'] and ui()['trashVisible'], 'Cancel returns to the filtered selection')
        assert ui()['trashSelectedCount'] == count and not state()['batches']
        assert (files/'first').is_file() and (files/'older-00').is_file() and (files/'older-61').is_file()
        record('the confirmation counts checked files hidden by filters and Return defaults to Cancel')

        prepare(count)
        changed = info/'third.trashinfo'
        changed.write_text(changed.read_text().replace('Stale.txt', 'Changed.txt'))
        late = files/'Late arrival.txt'
        late.write_bytes(b'arrived after confirmation')
        control('trashDeleteAccept')
        wait(lambda: not ui()['trashDeleteVisible'] and not ui()['trashVisible'], 'the reviewed selection is submitted')
        batch = wait(lambda: next((row for row in state()['batches'] if row['operation'] == 'purge_trash'
                                  and row['total'] == count and row['state'] == 'partial'), None),
                     'the queue reports both deleted and changed items', timeout=60)
        assert batch['counts'] == {'completed': count - 1, 'failed': 1} and not batch['can_undo_completed']
        assert not ui()['undoTask'].get('enabled')
        assert all(not (files/key).exists() and not (info/f'{key}.trashinfo').exists()
                   for key in ('first', 'older-00', 'older-61'))
        assert outside.stat().st_nlink == 1 and outside.read_bytes() == b'trashed report'
        assert report.read_bytes() == b'existing original location'
        assert (files/'third').read_bytes() == b'keep the changed metadata' and 'Changed.txt' in changed.read_text()
        assert (files/'Unpaired.bin').is_file() and late.read_bytes() == b'arrived after confirmation'
        if external:
            assert not (external/'files/selected').exists() and not (external/'info/selected.trashinfo').exists()
            record('a checked item on the independent filesystem is deleted by the same confirmation')
        record('only unchanged checked slots are deleted and no Undo is offered for the permanent operation')
        record('both selected hard links and unusable metadata can be removed while the file outside Trash survives')

        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '240'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: ui()['compactWidth'] and (output := desk.state()['outputs'][0])['width'] == 320
             and output['height'] == 240 and not desk.window(FILES)['layout_pending'],
             'the original Files window settles at 320 × 240')
        action('openTrash')
        page(0, total - count + 2)
        search('Older 01')
        select('Older 01.txt', 1)
        view = ui()
        buttons = sorted((view[name] for name in ('trashClose', 'trashRestoreSelected',
                                                 'trashRestoreSelectedTo', 'trashDeleteSelected')), key=lambda box: box['x'])
        assert buttons[0]['x'] >= 0 and buttons[-1]['x'] + buttons[-1]['width'] <= 320
        assert all(left['x'] + left['width'] <= right['x'] for left, right in zip(buttons, buttons[1:]))
        prepare(1)
        control('trashDeleteCancel')
        wait(lambda: not ui()['trashDeleteVisible'] and ui()['trashVisible'], 'the compact Cancel keeps Trash open')
        assert (files/'older-01').is_file() and not ui()['undoTask'].get('enabled')
        record('the 320 × 240 footer exposes both restores, Delete Selection and Close without overlap')
        return

    if name_filter:
        def key(name):
            desk.send('key', name)

        def type_filter(query):
            wait(lambda: ui()['trashFilter'].get('focused'), 'the Trash filter field is focused')
            key('ctrl+a')
            desk.send('type', '--clearmodifiers', '--', query)

        def result_page(query, total):
            wait(lambda: ui()['trashAppliedFilter'] == query, f'{query!r} is the applied name filter')
            return page(0, total)

        action('openTrash')
        page(0, 67)
        click(entry(report.name)['select'])
        wait(lambda: ui()['trashSelectedCount'] == 1, 'the original file is selected before filtering')
        key('ctrl+f')
        type_filter('OLDER 00')
        view = result_page('OLDER 00', 1)
        assert [item['name'] for item in view['trashRows']] == ['Older 00.txt']
        assert view['trashFilter']['focused'] and view['trashSelectedCount'] == 1
        assert not view['trashNext']['enabled'] and not view['emptyTrash']['enabled']
        record('the case-insensitive query finds an item beyond the first unfiltered page and disables Empty Trash')

        key('Return')
        wait(lambda: entry('Older 00.txt')['select'].get('focused'), 'Return focuses the sole match')
        key('space')
        wait(lambda: ui()['trashSelectedCount'] == 2, 'both entries remain selected')
        key('ctrl+f')
        type_filter('Unpaired')
        result_page('Unpaired', 1)
        assert entry('Unpaired.bin')['select']['enabled']
        type_filter('No results here')
        view = result_page('No results here', 0)
        if screenshot and not desk.remote:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'trash-filter-empty.png',
                    desk.session['host_window'])
        assert view['trashStatus'] == 'No matching names' and view['trashFilter']['focused']
        assert view['trashSelectedCount'] == 2 and not view['emptyTrash']['enabled']
        key('Escape')
        view = result_page('', 67)
        assert not view['trashFilter'] and view['emptyTrash']['enabled'] and entry(report.name)['selected']
        record('unpaired payloads are searchable, and clearing an empty result restores the full page and selection')

        control('trashFilterButton')
        type_filter('Older 00')
        result_page('Older 00', 1)
        assert entry('Older 00.txt')['selected']
        target = home/'Selected matches'
        target.mkdir()
        control('trashRestoreSelectedTo')
        wait(lambda: ui()['trashRestoreToField'].get('focused'), 'batch destination is focused from filtered Trash')
        desk.send('type', '--clearmodifiers', '--', str(target))
        wait(lambda: ui()['trashRestoreToFolder'] == str(target), 'the destination is entered')
        control('trashRestoreToAccept')
        wait(lambda: not ui()['trashVisible'] and not state()['task_busy']
             and (target/report.name).is_file() and (target/'Older 00.txt').is_file(),
             'both selected files are restored after confirmation')
        assert (target/report.name).read_bytes() == b'trashed report'
        assert (target/'Older 00.txt').read_bytes() == b'older item'
        record('batch restoration includes the selected match and the selected entry hidden by the filter')

        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '240'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: ui()['compactWidth'] and (output := desk.state()['outputs'][0])['width'] == 320
             and output['height'] == 240 and not desk.window(FILES)['layout_pending'],
             'the original Files window settles at 320 × 240')
        action('openTrash')
        view = page(0, 65)
        assert not view['trashFilter'] and not view['trashFilterText']
        control('trashFilterButton')
        type_filter('Older 01')
        result_page('Older 01', 1)
        key('Return')
        select = wait(lambda: (box := entry('Older 01.txt')['select']).get('focused') and box,
                      'the compact result can be reached through the filter')
        match = entry('Older 01.txt')
        if 'truncated' in match:
            assert not match['truncated'], match
            for key_name in ('restore', 'restoreTo', 'purge'):
                button = match[key_name]
                assert button['y'] >= select['y'] + select['height'], button
                assert button['y'] + button['height'] <= ui()['trashViewport']['y'] + ui()['trashViewport']['height']
            record('the compact result keeps the full name above all three visible actions')
        if screenshot and not desk.remote:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'trash-filter-compact.png',
                    desk.session['host_window'])
        if 'locationBox' in match:
            window = desk.window(FILES)
            desk.send('mousemove', *desk.hit_point(window, match['locationBox']))
            hint = wait(lambda: entry('Older 01.txt')['locationHint'], 'hover reveals the original location')
            if screenshot and not desk.remote:
                capture(desk.session['display'], desk.session['xauthority'], desk.run/'trash-location-hint.png',
                        desk.session['host_window'])
            assert hint['text'] == match['location'] and not hint['truncated'], hint
            box = hint['geometry']
            assert 0 <= box['x'] and box['x'] + box['width'] <= window['width'], box
            assert 0 <= box['y'] and box['y'] + box['height'] <= match['locationBox']['y'], box
            desk.send('mousemove', 1, 1)
            wait(lambda: not entry('Older 01.txt')['locationHint'], 'leaving the path dismisses the hint')
            record('compact Trash shows the complete original location above the path until pointer exit')
        viewport = ui()['trashViewport']
        assert viewport['y'] <= select['y'] and select['y'] + select['height'] <= viewport['y'] + viewport['height']
        key('Escape')
        wait(lambda: not ui()['trashVisible'], 'Escape dismisses the compact Trash dialog')
        record('the filter resets on reopen and the keyboard-focused match is visible at 320 × 240')
        return

    if resize_actions:
        def resize(width, height):
            subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                            str(width), str(height)], env=desk.env, check=True, timeout=5)
            wait(lambda: (output := desk.state()['outputs'][0])['width'] == width and output['height'] == height,
                 f'the isolated output switches to {width} × {height}')

        def focused_trash(view):
            return next((row for row in view['compactActions'] if row['name'] == 'openTrash'
                         and row['geometry']['focused']), None)

        def visible_trash(viewport_height):
            layout = opened_actions()
            if layout:
                _, view = layout
                row = focused_trash(view)
                if row and row['inView'] and view['compactActionsViewport']['height'] == viewport_height:
                    return row

        for width, height in ((960, 640), (480, 360), (320, 240)):
            resize(width, height)
            for _ in range(8):
                action('openTrash')
                page(0, 67)
                desk.send('key', 'Escape')
                wait(lambda: not ui()['trashVisible'], 'Escape dismisses this Trash dialog')
            record(f'eight pointer invocations open Trash in the {width} × {height} output')

        resize(320, 360)
        _, view = open_actions()
        for _ in range(28):
            if focused_trash(view):
                break
            _, view = next_action(view['compactActionsIndex'])
        viewport_height = view['compactActionsViewport']['height']
        original = wait(lambda: visible_trash(viewport_height), 'keyboard brings Open Trash into view before resize')
        resize(320, 240)
        retained = wait(lambda: visible_trash(viewport_height - 120),
                        'the focused Open Trash row is fully visible after the open menu shrinks')
        assert retained['index'] == original['index']
        desk.send('key', 'Return')
        page(0, 67)
        record('the open Actions menu reveals the same focused item after shrinking and Enter opens Trash')
        return

    if keyboard:
        def key(name):
            desk.send('key', name)

        def focused(name):
            def visible_focus():
                view = ui()
                viewport = view.get('trashViewport')
                for row in view['trashRows']:
                    box = row['select']
                    if row['name'] != name or not box.get('focused'):
                        continue
                    if not viewport or (viewport['y'] <= box['y']
                            and box['y'] + box['height'] <= viewport['y'] + viewport['height']):
                        return row
            return wait(visible_focus, f'{name} is visible and has real keyboard focus')

        def selected(count):
            wait(lambda: ui()['trashSelectedCount'] == count, f'{count} items are selected')

        checkpoint = speech.checkpoint() if speech else None
        action('openTrash')
        page(0, 67)
        focused(report.name)
        if speech:
            speech.hear(checkpoint, report.name)
            checkpoint = speech.checkpoint()
            key('space')
            selected(1)
            speech.hear(checkpoint, '1 selected')
            checkpoint = speech.checkpoint()
            key('space')
            selected(0)
            speech.hear(checkpoint, '0 selected')
            record('Orca synthesizes the focused file name and both selection counts')
        key('Down')
        assert not focused(os.fsencode(raw.name).decode('utf-8', 'replace'))['selected']
        key('Home')
        focused(report.name)
        key('Page_Down')
        wait(lambda: ui()['trashPage'] == 0 and any(
            row['name'] != report.name and row['select'].get('focused') for row in ui()['trashRows']),
            'Page Down moves through the visible rows within the current Trash page')
        key('Page_Up')
        focused(report.name)
        key('space')
        selected(1)
        key('End')
        focused('Older 02.txt')
        key('space')
        selected(2)
        record('Trash opens on the first checkbox and row navigation reveals offscreen items without altering selection')

        key('ctrl+Page_Down')
        page(1, 67)
        focused('Older 01.txt')
        key('space')
        selected(3)
        key('End')
        focused('Unpaired.bin')
        key('space')
        selected(4)
        assert not ui()['trashRestoreSelected']['enabled']
        key('space')
        selected(3)
        key('ctrl+Page_Up')
        page(0, 67)
        assert focused(report.name)['selected']
        selected(3)
        record('keyboard paging preserves checked items and supports selecting unpaired payloads without an original location')

        key('Tab')
        wait(lambda: entry(report.name)['restore'].get('focused'), 'Tab moves to the current item’s Restore action')
        key('Tab')
        wait(lambda: entry(report.name)['restoreTo'].get('focused'), 'Tab moves to the current item’s Restore To action')
        key('space')
        wait(lambda: ui()['trashRestoreToField'].get('focused'), 'Restore To opens with destination focused')
        key('Escape')
        assert focused(report.name)['selected']
        def focus_state():
            return (view := ui())['focusItem'], tuple(view[name].get('focused') for name in (
                'trashRestoreSelected', 'trashRestoreSelectedTo', 'trashClose', 'trashPrevious', 'trashNext', 'emptyTrash'))

        for _ in range(9):
            if ui()['trashRestoreSelectedTo'].get('focused'):
                break
            before = focus_state()
            key('Tab')
            wait(lambda: focus_state() != before, 'Tab moves to the next Trash control')
        wait(lambda: ui()['trashRestoreSelectedTo'].get('focused'), 'Tab reaches Restore Selected To')
        key('space')
        wait(lambda: ui()['trashRestoreToField'].get('focused'), 'Restore Selected To opens with destination focused')
        key('Escape')
        focused(report.name)
        key('Escape')
        wait(lambda: not (view := ui())['trashVisible']
             and (view['focusItem'] == 'files-list' or view['focusItem'].startswith('file-row-')),
             'Escape returns focus to Files')
        record('keyboard Tab can reach row and batch restore actions and Escape returns to the selected row and file list')

        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '240'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: ui()['compactWidth'] and (output := desk.state()['outputs'][0])['width'] == 320
             and output['height'] == 240 and not desk.window(FILES)['layout_pending'],
             'the original Files window settles at 320 × 240')
        action('openTrash')
        page(0, 67)
        assert not focused(report.name)['selected']
        key('End')
        focused('Older 02.txt')
        key('ctrl+Page_Down')
        page(1, 67)
        focused('Older 01.txt')
        key('space')
        selected(1)
        key('Escape')
        wait(lambda: not ui()['trashVisible'], 'the compact Trash dialog closes')
        record('keyboard focus remains visible during row navigation, paging and selection at 320 × 240')
        return

    if batch_restore:
        files, info = trash/'files', trash/'info'
        missing = raw.parent/'Missing folder'/raw.name
        (info/'second.trashinfo').write_text('[Trash Info]\nPath='+quote_from_bytes(os.fsencode(missing))
                                           +'\nDeletionDate=2026-12-07T11:59:00\n')
        raw_name = os.fsencode(raw.name).decode('utf-8', 'replace')
        oldest = report.parent/'Older 00.txt'
        oldest_metadata = (info/'older-00.trashinfo').read_bytes()
        stale_metadata = (info/'third.trashinfo').read_bytes()

        def select(name, count):
            row = entry(name)
            assert row['select']['enabled'] and not row['selected']
            click(row['select'])
            wait(lambda: entry(name)['selected'] and ui()['trashSelectedCount'] == count, f'{name} is selected')

        def finished(total, succeeded):
            status = 'completed' if total == succeeded else 'partial'
            batch = wait(lambda: next((item for item in state()['batches']
                                      if item['operation'] == 'restore_trash' and item['total'] == total
                                      and item['state'] == status), None), 'the selected batch settles', timeout=25)
            assert batch['counts'].get('completed') == succeeded
            assert batch['counts'].get('failed', 0) == total - succeeded
            return batch

        def undo_batch(batch, count):
            control('queueButton')
            name = 'undo-batch-' + batch['id']
            button = wait(lambda: next((row['geometry'] for row in ui()['batchButtons'] if row['name'] == name), None),
                          'Queue offers Undo completed for the restore batch')
            click(button)
            wait(lambda: not state()['task_busy'] and any(
                row['id'] == batch['id'] and row['counts'].get('undone') == count for row in state()['batches']),
                'the completed restores were undone')
            control('queueClose')
            wait(lambda: not ui()['queueVisible'], 'Queue closes')

        action('openTrash')
        page(0, 67)
        select(report.name, 1)
        select(raw_name, 2)
        select(stale.name, 3)
        control('trashNext')
        page(1, 67)
        select('Older 01.txt', 4)
        select('Older 00.txt', 5)
        control('trashPrevious')
        page(0, 67)
        assert ui()['trashSelectedCount'] == 5 and all(entry(name)['selected'] for name in (report.name, raw_name, stale.name))
        control('trashNext')
        page(1, 67)
        assert all(entry(name)['selected'] for name in ('Older 01.txt', 'Older 00.txt'))
        if screenshot:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-trash-batch-restore.png',
                    desk.session['host_window'])
        record('the selected items follow the user across Trash pages and retain the checkmarks on return')

        changed = info/'older-01.trashinfo'
        changed.write_text(changed.read_text().replace('Older%2001.txt', 'Replaced%20metadata.txt'))
        control('trashRestoreSelected')
        wait(lambda: not ui()['trashVisible'], 'Restore Selected closes the Trash dialog')
        first = finished(5, 2)
        assert report.read_bytes() == b'existing original location'
        assert {p for p in ('first', 'second', 'older-01') if (files/p).is_file()} == {'first', 'second', 'older-01'}
        assert not missing.exists() and 'Replaced%20metadata.txt' in changed.read_text()
        assert stale.read_bytes() == b'keep the changed metadata' and oldest.read_bytes() == b'older item'
        record('a collision, missing original folder and changed metadata fail individually while the other two items restore')

        undo_batch(first, 2)
        assert not oldest.exists() and not stale.exists()
        assert (files/'older-00').read_bytes() == b'older item'
        assert (info/'older-00.trashinfo').read_bytes() == oldest_metadata
        assert (info/'third.trashinfo').read_bytes() == stale_metadata
        record('Queue undoes only the successful restores and returns their original information and payload')

        target = (volume or home)/'Selected recovery'
        target.mkdir()
        action('openTrash')
        page(0, 67)
        assert ui()['trashSelectedCount'] == 0
        select(report.name, 1)
        control('trashNext')
        page(1, 67)
        select('Unpaired.bin', 2)
        assert not ui()['trashRestoreSelected']['enabled']
        control('trashRestoreSelectedTo')
        wait(lambda: ui()['trashRestoreToVisible'] and ui()['trashRestoreToField']['focused'],
             'Restore Selected To opens the shared destination dialog')
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', str(target))
        wait(lambda: ui()['trashRestoreToFolder'] == str(target), 'the alternate batch folder is entered')
        control('trashRestoreToAccept')
        second = finished(2, 2)
        assert (target/report.name).read_bytes() == b'trashed report'
        assert (target/'Unpaired.bin').read_bytes() == b'recoverable emergency data'
        assert not (info/'Unpaired.bin.trashinfo').exists()
        undo_batch(second, 2)
        assert not list(target.iterdir()) and not (info/'Unpaired.bin.trashinfo').exists()
        assert (files/'Unpaired.bin').read_bytes() == b'recoverable emergency data'
        record('Restore Selected To handles a mixed selection with an orphan and preserves its missing metadata on Undo')

        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '240'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: ui()['compactWidth'] and (output := desk.state()['outputs'][0])['width'] == 320
             and output['height'] == 240 and not desk.window(FILES)['layout_pending'],
             'the original Files window settles at 320 × 240')
        action('openTrash')
        page(0, 67)
        select(report.name, 1)
        control('trashRestoreSelectedTo')
        wait(lambda: ui()['trashRestoreToVisible'], 'the compact batch destination dialog opens')
        control('trashRestoreToCancel')
        wait(lambda: not ui()['trashRestoreToVisible'] and ui()['trashVisible']
             and ui()['trashSelectedCount'] == 1, 'the compact dialog cancels without clearing the selection')
        control('trashClose')
        wait(lambda: not ui()['trashVisible'], 'the compact Trash window still has a reachable Close button')
        record('the selection, batch action, Cancel and Close remain reachable at 320 × 240')
        return

    if browse_restore:
        parent = desk.window(FILES)
        target = (volume or home)/'Picker destination'
        target.mkdir()
        moving = home/'Moving folder'
        moving.mkdir()

        def picker_window():
            return next((window for window in desk.state()['windows']
                         if window.get('mapped') and window.get('buffer') and window.get('visible')
                         and window.get('title', '').startswith('Select Restore Folder')), None)

        def picker_state():
            return HELPERS.read(desk.run/'restore-folder-chooser.json')

        def picker_control(name):
            box = wait(lambda: (value := picker_state().get('ui', {}).get(name, {})).get('enabled') and value,
                       f'chooser control {name} is enabled')
            desk.click(picker_window(), box)

        def navigate(folder):
            desk.send('key', 'ctrl+l')
            wait(lambda: picker_state().get('ui', {}).get('addressFocused'), 'keyboard reaches the chooser address')
            desk.send('type', '--clearmodifiers', '--', str(folder))
            wait(lambda: picker_state()['ui']['addressText'] == str(folder), 'the chooser address contains the folder')
            desk.send('key', 'Return')
            wait(lambda: (value := picker_state()).get('path') == str(folder) and not value['browser_busy'],
                 'the chooser lists the entered folder')

        def browse():
            action('openTrash')
            page(0, 67)
            click(entry(report.name)['restoreTo'])
            wait(lambda: ui()['trashRestoreToVisible'] and ui()['trashRestoreToField']['focused'],
                 'Restore To opens with a focused path field')
            original = ui()['trashRestoreToFolder']

            def browse_box():
                # The field can have focus before its row moves clear of Cancel.
                view = ui()
                button, cancel = view['trashRestoreToBrowse'], view['trashRestoreToCancel']
                if not (button and cancel):
                    return None
                boxes = [[box[k] for k in ('x', 'y', 'width', 'height')] for box in (button, cancel)]
                history = menu_clicks.setdefault('browse_and_cancel', [])
                if not history or history[-1] != boxes:
                    history.append(boxes)
                    del history[:-3]
                if button['y'] + button['height'] <= cancel['y']:
                    return button

            desk.click_settled(FILES, browse_box, 'the enabled Browse button settles above Cancel')
            window = wait(lambda: (child := picker_window()) and child['active'] and child['parent'] == parent['id'] and child,
                          'the active folder chooser is attached to the original Files window')
            assert window['pid'] == parent['pid'] and window['id'] != parent['id']
            wait(lambda: (value := picker_state()).get('mode') == 'directory' and value['ui']['active']
                 and not value['browser_busy'], 'the native folder picker finishes listing')
            return original

        def selected(folder):
            wait(lambda: not picker_window() and ui()['trashRestoreToVisible']
                 and ui()['trashRestoreToFolder'] == str(folder)
                 and ui()['trashRestoreToAccept']['enabled'],
                 'the chooser closes and returns its selected folder without starting a task')

        original = browse()
        navigate(target)
        if screenshot:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-trash-browse-restore.png',
                    desk.session['host_window'])
        picker_control('cancel')
        selected(original)
        assert (trash/'files/first').is_file() and not list(target.iterdir())
        control('trashRestoreToCancel')
        wait(lambda: not ui()['trashRestoreToVisible'] and ui()['trashVisible'],
             'the Restore To dialog can still be cancelled after the chooser')
        control('trashClose')
        wait(lambda: not ui()['trashVisible'], 'the original Trash dialog closes')
        record('Browse opens the Files folder chooser as an attached window and Cancel preserves the original draft')

        browse()
        row = wait(lambda: next((row for row in picker_state()['ui']['rows'] if row['name'] == moving.name), None),
                   'the writable destination is listed in the directory chooser')
        desk.click(picker_window(), row['geometry'])
        picker_control('accept')
        selected(moving)
        old = home/'Renamed after choosing'
        moving.rename(old)
        moving.mkdir()
        control('trashRestoreToAccept')
        error('The selected destination folder changed')
        assert not list(moving.iterdir()) and not list(old.iterdir()) and (trash/'files/first').is_file()
        record('the selected folder identity survives the picker and rejects a replacement before confirmation')

        browse()
        navigate(target)
        picker_control('newFolder')
        name = wait(lambda: (value := picker_state())['ui']['newFolderOpen'] and value['ui']['folderName'],
                    'the chooser opens its New Folder dialog')
        desk.click(picker_window(), name)
        desk.send('type', '--clearmodifiers', '--', 'Recovered')
        picker_control('createFolder')
        output = target/'Recovered'
        wait(lambda: (value := picker_state())['path'] == str(output) and not value['browser_busy'],
             'the chooser enters the new folder')
        picker_control('currentFolder')
        selected(output)
        assert not (output/report.name).exists()
        control('trashRestoreToAccept')
        error('Restored from Trash.')
        assert (output/report.name).read_bytes() == b'trashed report' and report.read_bytes() == b'existing original location'
        control('undoTask')
        wait(lambda: (trash/'files/first').is_file() and not state()['task_busy'], 'Undo returns the item to Trash')
        assert not (output/report.name).exists()
        record('creating and choosing a folder in the picker restores only after explicit confirmation and remains undoable')

        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '360'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: ui()['compactWidth'] and (output := desk.state()['outputs'][0])['width'] == 320
             and output['height'] == 360 and not desk.window(FILES)['layout_pending'],
             'the original Files window settles at 320 × 360')
        browse()
        assert picker_state()['ui']['width'] <= 320
        picker_control('cancel')
        selected(original)
        assert (trash/'files/first').is_file()
        record('Browse and Cancel remain reachable under the 320-pixel output')
        return

    if restore_to:
        destination = (volume or home)/'Recovered'
        destination.mkdir()
        same_device = destination.stat().st_dev == (trash/'files').stat().st_dev
        missing_original = raw.parent/'Missing folder'/raw.name
        raw_info = trash/'info/second.trashinfo'
        raw_info.write_text('[Trash Info]\nPath='+quote_from_bytes(os.fsencode(missing_original))
                            +'\nDeletionDate=2026-12-07T11:59:00\n')
        raw_metadata = raw_info.read_bytes()
        drawn_name = os.fsencode(raw.name).decode('utf-8', 'replace')
        orphan = trash/'files/Unpaired.bin'
        orphan_ino = orphan.stat().st_ino

        def open_to(name):
            button = wait(lambda: (row := entry(name))['restoreTo'].get('enabled') and row['restoreTo'],
                          f'Restore To is available for {name}')
            click(button)
            wait(lambda: ui()['trashRestoreToVisible'] and ui()['trashRestoreToField']['focused'],
                 'the destination field is focused')
            assert ui()['trashRestoreToFolder'] == str(home)

        def edit(folder):
            desk.send('key', 'ctrl+a')
            desk.send('type', '--clearmodifiers', '--', str(folder))
            wait(lambda: ui()['trashRestoreToFolder'] == str(folder), 'the destination path is entered')

        def send_to(folder):
            edit(folder)
            control('trashRestoreToAccept')
            wait(lambda: not ui()['trashVisible'] and not ui()['trashRestoreToVisible'],
                 'the alternate-folder restore is submitted')

        action('openTrash')
        page(0, 67)
        open_to(report.name)
        edit('relative/folder')
        assert not ui()['trashRestoreToAccept']['enabled']
        control('trashRestoreToCancel')
        wait(lambda: not ui()['trashRestoreToVisible'] and ui()['trashVisible'],
             'cancelling returns to the same Trash page')
        assert (trash/'files/first').read_bytes() == b'trashed report'
        record('the destination opens at the current folder, rejects relative paths, and Cancel keeps the item')

        open_to(drawn_name)
        open_result = destination/raw.name
        if screenshot:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-trash-restore-to.png',
                    desk.session['host_window'])
        send_to(destination)
        error('Restored from Trash.')
        assert open_result.read_bytes() == b'raw pathname' and not raw_info.exists()
        assert not missing_original.exists() and not missing_original.parent.exists()
        control('undoTask')
        wait(lambda: (trash/'files/second').is_file() and not state()['task_busy'],
             'Undo restores the original Trash slot')
        assert not open_result.exists() and raw_info.read_bytes() == raw_metadata
        record('a missing original parent is bypassed, the raw filename is preserved and Undo restores its exact metadata')

        action('openTrash')
        page(0, 67)
        open_to(report.name)
        existing = destination/report.name
        existing.write_bytes(b'keep this destination')
        send_to(destination)
        error('The selected destination is occupied')
        assert existing.read_bytes() == b'keep this destination' and report.read_bytes() == b'existing original location'
        assert (trash/'files/first').read_bytes() == b'trashed report'
        record('the alternate restore preserves both ends when the chosen name is occupied')

        action('openTrash')
        page(0, 67)
        open_to(report.name)
        send_to(trash/'files')
        error('Choose a destination outside Trash')
        assert (trash/'files/first').read_bytes() == b'trashed report'
        record('the restore declines an explicit path inside the Trash store')

        action('openTrash')
        page(0, 67)
        control('trashNext')
        page(1, 67)
        assert not entry(orphan.name)['restore']
        open_to(orphan.name)
        send_to(destination)
        error('Restored from Trash.')
        recovered = destination/orphan.name
        assert recovered.read_bytes() == b'recoverable emergency data'
        orphan_info = trash/'info/Unpaired.bin.trashinfo'
        assert not orphan_info.exists() and not orphan.exists()
        if same_device:
            assert recovered.stat().st_ino == orphan_ino
        control('undoTask')
        wait(lambda: orphan.is_file() and not state()['task_busy'], 'Undo puts the orphan back')
        assert orphan.read_bytes() == b'recoverable emergency data'
        assert not recovered.exists() and not orphan_info.exists()
        record('the orphan can be rescued under its stored name and undone without synthesizing Trash information')

        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '240'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: ui()['compactWidth'] and (output := desk.state()['outputs'][0])['width'] == 320
             and output['height'] == 240 and not desk.window(FILES)['layout_pending'],
             'the original Files window settles at 320 × 240')
        action('openTrash')
        page(0, 67)
        open_to(report.name)
        control('trashRestoreToCancel')
        wait(lambda: not ui()['trashRestoreToVisible'] and ui()['trashVisible'],
             'the compact destination dialog dismisses through its visible button')
        assert not list(destination.glob('.luma-task-*')) and not list(trash.glob('.luma-retired-*'))
        record('the 320 × 240 destination field and Cancel remain reachable and no transfer stage remains')
        return

    if empty:
        files = trash/'files'
        outside = home/'outside.txt'
        outside.write_bytes(b'outside the confirmed Trash')
        (files/'first-hardlink').hardlink_to(outside)
        (files/'second-hardlink').hardlink_to(outside)
        total = 69
        external = None
        if volume is not None:
            external = volume/f'.Trash-{os.getuid()}'
            (external/'files').mkdir(mode=0o700, parents=True)
            external.chmod(0o700)
            (external/'info').mkdir(mode=0o700)
            (external/'files/volume-item').write_bytes(b'independent filesystem')
            (external/'info/volume-item.trashinfo').write_text(
                '[Trash Info]\nPath=Documents/Volume%20note\nDeletionDate=2026-12-07T09:00:00\n')
            total += 1

        def prepare(count):
            control('emptyTrash')
            wait(lambda: ui()['trashDeleteVisible'] and ui()['emptyTrashCount'] == count,
                 'the confirmation shows the number of items across all Trash pages')

        def cancel():
            assert ui()['trashDeleteCancel']['focused']
            desk.send('key', 'Return')
            wait(lambda: not ui()['trashDeleteVisible'] and ui()['trashVisible'],
                 'the focused Cancel closes the confirmation without closing Trash')

        def complete(count, completed, failed):
            terminal = 'partial' if failed else 'completed'
            control('trashDeleteAccept')
            wait(lambda: not ui()['trashDeleteVisible'] and not ui()['trashVisible'],
                 'the confirmation is submitted')
            batch = wait(lambda: next((row for row in state()['batches']
                                      if row['operation'] == 'empty_trash' and row['total'] == count
                                      and row['state'] == terminal), None),
                         'the confirmed batch finishes with individual outcomes', timeout=80)
            assert batch['counts'].get('completed', 0) == completed
            assert batch['counts'].get('failed', 0) == failed and not batch['can_undo_completed']
            assert not ui()['undoTask'].get('enabled')

        action('openTrash')
        page(0, total)
        control('trashNext')
        page(1, total)
        prepare(total)
        if screenshot:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-trash-empty.png',
                    desk.session['host_window'])
        cancel()
        assert len(list(files.iterdir())) == 69 and not state()['batches']
        record('Empty Trash shows the full count from the last page and Enter defaults to Cancel')

        prepare(total)
        # Stay beside the centered review, including its taller icon header.
        button = ui()['trashDeleteCancel']
        window = desk.window(FILES)
        desk.click(window, dict(x=24, y=button['y'], width=1, height=1))
        wait(lambda: not ui()['trashDeleteVisible'] and ui()['trashVisible'],
             'clicking outside dismisses only the confirmation')
        assert len(list(files.iterdir())) == 69 and not state()['batches']
        prepare(total)
        record('outside dismissal retires the pending review so a fresh confirmation can open')
        late = files/'late arrival.txt'
        late.write_bytes(b'arrived after confirmation')
        old = home/'parked original.txt'
        (files/'third').rename(old)
        (files/'third').write_bytes(b'replacement in confirmed slot')
        complete(total, total - 1, 1)
        assert {path.name for path in files.iterdir()} == {'third', late.name}
        assert (files/'third').read_bytes() == b'replacement in confirmed slot'
        assert (trash/'info/third.trashinfo').is_file()
        assert old.read_bytes() == b'keep the changed metadata'
        assert late.read_bytes() == b'arrived after confirmation'
        assert outside.read_bytes() == b'outside the confirmed Trash' and outside.stat().st_nlink == 1
        assert report.read_bytes() == b'existing original location'
        assert not list(trash.glob('.luma-*')) and not raw.exists()
        if external is not None:
            assert not any((external/'files').iterdir()) and not any((external/'info').iterdir())
        record('confirmed entries on every page settle individually while arrivals and replacements are kept')
        record('hard-linked entries are removed while the shared file outside Trash remains intact')
        if external is not None:
            record('the same confirmation includes and empties the independent filesystem Trash')

        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '240'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: ui()['compactWidth'] and (output := desk.state()['outputs'][0])['width'] == 320
             and output['height'] == 240 and not desk.window(FILES)['layout_pending'],
             'the original Files window settles at 320 × 240')
        action('openTrash')
        page(0, 2)
        prepare(2)
        control('trashDeleteCancel')
        wait(lambda: not ui()['trashDeleteVisible'], 'compact Cancel closes the confirmation')
        assert late.is_file()
        prepare(2)
        complete(2, 2, 0)
        assert not list(files.iterdir()) and not list((trash/'info').iterdir())
        action('openTrash')
        page(0, 0)
        assert not ui()['emptyTrash']['enabled']
        record('the compact confirmation cancels, empties the remaining items after a fresh confirmation, and settles at zero')
        return

    if purge:
        def begin_delete(name):
            button = wait(lambda: (row := entry(name))['purge'].get('enabled') and row['purge'],
                          f'Delete Permanently is enabled for {name}')
            click(button)
            wait(lambda: ui()['trashDeleteVisible'] and ui()['trashDeleteName'] == name,
                 'the confirmation names the selected Trash item')

        def confirm():
            control('trashDeleteAccept')
            wait(lambda: not ui()['trashDeleteVisible'] and not ui()['trashVisible'],
                 'the confirmation and Trash close')

        action('openTrash')
        page(0, 67)
        begin_delete(report.name)
        assert ui()['trashDeleteCancel']['focused']
        if screenshot:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-trash-delete.png',
                    desk.session['host_window'])
        desk.send('key', 'Return')
        wait(lambda: not ui()['trashDeleteVisible'], 'Return activates the focused Cancel button')
        assert ui()['trashVisible'] and (trash/'files/first').is_file()
        assert (trash/'info/first.trashinfo').read_bytes() == original_report_info
        record('the displayed Trash name and default Cancel are verified with real keyboard input')

        begin_delete(stale.name)
        changed = trash/'info/third.trashinfo'
        changed.write_text(changed.read_text().replace('Stale.txt', 'New.txt'))
        confirm()
        error('The Trash item has changed')
        assert (trash/'files/third').read_bytes() == b'keep the changed metadata'
        assert 'New.txt' in changed.read_text()
        record('a metadata change after confirmation was opened preserves the original payload')

        action('openTrash')
        page(0, 67)
        begin_delete(report.name)
        source = trash/'files/first'
        moved = home/'moved-original.txt'
        source.rename(moved)
        source.write_bytes(b'replacement payload')
        confirm()
        error('The Trash item has changed')
        assert source.read_bytes() == b'replacement payload' and moved.read_bytes() == b'trashed report'
        assert (trash/'info/first.trashinfo').read_bytes() == original_report_info
        record('a replaced Trash payload is preserved with the original item and metadata')

        source.unlink()
        tree = source
        tree.mkdir()
        nested = tree/'nested'
        nested.mkdir()
        (tree/'linked-dir').symlink_to(report.parent, target_is_directory=True)
        (nested/'data').write_bytes(b'hardlink contents')
        (tree/'another-link').hardlink_to(nested/'data')
        action('openTrash')
        page(0, 67)
        begin_delete(report.name)
        confirm()
        error('Deleted permanently.')
        assert not tree.exists() and not (trash/'info/first.trashinfo').exists()
        assert report.read_bytes() == b'existing original location' and moved.read_bytes() == b'trashed report'
        assert not ui()['undoTask'].get('enabled')
        batch = next(row for row in state()['batches'] if row['operation'] == 'purge_trash')
        assert batch['state'] == 'completed' and not batch['can_undo_completed']
        record('permanent deletion removes the directory, hard links and matched metadata without following symlinks')

        action('openTrash')
        page(0, 66)
        control('trashNext')
        page(1, 66)
        assert not entry('Unpaired.bin')['restore']
        begin_delete('Unpaired.bin')
        confirm()
        error('Deleted permanently.')
        assert not (trash/'files/Unpaired.bin').exists()
        assert changed.is_file() and (trash/'files/third').is_file()
        record('an orphan without original metadata can be deleted without affecting its neighbors')

        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '240'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: ui()['compactWidth'] and (output := desk.state()['outputs'][0])['width'] == 320
             and output['height'] == 240 and not desk.window(FILES)['layout_pending'],
             'the original Files window settles at 320 × 240')
        action('openTrash')
        page(0, 65)
        name = os.fsencode(raw.name).decode('utf-8', 'replace')
        view = ui()
        button = entry(name)['purge']
        assert view['trashNext']['y'] + view['trashNext']['height'] <= button['y']
        assert button['y'] + button['height'] <= view['trashClose']['y']
        begin_delete(name)
        control('trashDeleteCancel')
        wait(lambda: not ui()['trashDeleteVisible'] and ui()['trashVisible'],
             'the compact confirmation closes through its visible Cancel button')
        assert (trash/'files/second').read_bytes() == b'raw pathname'
        record('the short confirmation fits the window and its Cancel retains the selected item')
        return

    action('openTrash')
    page(0, 67)
    first = entry(report.name)
    assert first['location'] == str(report) and first['deleted'] == '2026-12-07T12:00:00'
    if screenshot:
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-trash.png',
                desk.session['host_window'])
    control('trashNext')
    page(1, 67)
    orphan = entry('Unpaired.bin')
    assert not orphan['location'] and not orphan['restore']
    control('trashClose')
    wait(lambda: not ui()['trashVisible'], 'Trash closes')
    record('Trash reads the decoded original location and date, pages all entries, and reports an orphan without Restore')

    action('openTrash')
    page(0, 67)
    restore(report.name)
    # Historical bundles returned an error instead of asking about the collision.
    dialog = wait(lambda: 'dialog' if ui().get('conflictOpened') else
                  not state()['task_busy'] and 'The original location is occupied' in state()['task_message']
                  and 'occupied', 'the occupied location blocks automatic restoration')
    if dialog == 'dialog':
        assert ui()['keepBoth']['enabled'] and not ui()['replaceTask']['enabled']
        control('cancelConflict')
        error('Cancelled')
        record('cancelling the single restore leaves the occupied file and Trash entry untouched')
    else:
        assert not worktree or volume is not None
    assert report.read_bytes() == b'existing original location' and (trash/'files/first').read_bytes() == b'trashed report'
    assert (trash/'info/first.trashinfo').is_file()
    stable_actions = worktree and undo_restore and volume is None
    if stable_actions:
        original_actions = wait(lambda: view['fileActionsButton'] if not (view := ui())['undoTaskVisible']
                                and view['undoReservedWidth'] > 0 else None, 'Undo is hidden before the restore')
    preserved = report.with_name('Preserved report.txt')
    report.rename(preserved)
    action('openTrash')
    page(0, 67)
    restore(report.name)
    wait(report.is_file, 'the report returns to its actual original folder')
    error('Restored from Trash.')
    assert report.read_bytes() == b'trashed report' and preserved.read_bytes() == b'existing original location'
    assert not (trash/'info/first.trashinfo').exists() and not (trash/'files/first').exists()
    record('a collision preserves both objects and a new restore uses the original path and retires the exact metadata')

    if stable_actions:
        wait(lambda: ui()['undoTaskVisible'], 'Undo appears after restoring the report')
        click(original_actions)
        _, view = wait(opened_actions, 'the old Actions position opens the menu after Undo appears')
        assert report.is_file() and view['undoTaskVisible']
        for key in ('x', 'y', 'width', 'height'):
            assert original_actions[key] == view['fileActionsButton'][key]
        record(f"Actions stays at x={original_actions['x']} and the original click opens the menu after Undo appears")
        desk.send('key', 'Escape')
        wait(lambda: not ui()['compactActionsOpen'], 'close the Actions menu')

    if undo_restore:
        meta = trash/'info/first.trashinfo'
        meta.write_bytes(original_report_info)
        control('undoTask')
        error('The original Trash slot is occupied')
        assert report.read_bytes() == b'trashed report' and meta.read_bytes() == original_report_info
        assert not (trash/'files/first').exists()
        meta.unlink()
        batch = next(row for row in state()['batches']
                     if row['operation'] == 'restore_trash' and row['state'] == 'completed')
        control('queueButton')
        name = 'undo-batch-' + batch['id']
        button = wait(lambda: next((row['geometry'] for row in ui()['batchButtons']
                                   if row['name'] == name), None), 'Queue offers Undo completed for the restore')
        click(button)
        wait(lambda: not report.exists() and not state()['task_busy'] and any(
            row['id'] == batch['id'] and row['state'] == 'undone' for row in state()['batches']),
            'the restored result returns to the original Trash slot')
        if volume is None:
            assert (trash/'files/first').stat().st_ino == original_report_inode
        assert (trash/'files/first').read_bytes() == b'trashed report'
        assert meta.read_bytes() == original_report_info
        control('queueClose')
        wait(lambda: not ui()['queueVisible'], 'Queue closes after undoing the restore')
        record('Undo refuses occupied metadata and Queue restores the original Trash slot, inode and deletion time'
               if volume is None else 'cross-filesystem Undo refuses occupied metadata and returns the bytes and deletion time')

        action('openTrash')
        page(0, 67)
        restore(report.name)
        error('Restored from Trash.')
        assert report.read_bytes() == b'trashed report' and not meta.exists()
        wait(lambda: not state()['busy'] and ui()['listingFocused'] and ui()['undoTask']['enabled'],
             'the restored folder and toolbar are ready before reopening Trash')

    action('openTrash')
    page(0, 66)
    entry(stale.name)
    changed = trash/'info/third.trashinfo'
    changed.write_text(changed.read_text().replace('Stale.txt', 'New.txt'))
    restore(stale.name)
    error('The Trash item has changed')
    assert not stale.exists() and not (stale.parent/'New.txt').exists() and changed.exists()
    assert (trash/'files/third').read_bytes() == b'keep the changed metadata'
    record('changing a third-party information file after rendering cancels the original restore')

    action('openTrash')
    page(0, 66)
    raw_visible = os.fsencode(raw.name).decode('utf-8', 'replace')
    restore(raw_visible)
    wait(raw.is_file, 'the hidden raw-byte file returns')
    error('Restored from Trash.')
    assert raw.read_bytes() == b'raw pathname' and not (trash/'info/second.trashinfo').exists()
    record('the restore preserves the original hidden filename bytes and keeps the active Files directory')

    if undo_restore:
        raw.write_bytes(b'edited after the restore')
        control('undoTask')
        error('The result changed since the task completed')
        assert raw.read_bytes() == b'edited after the restore' and not (trash/'info/second.trashinfo').exists()
        record('Undo of a changed result leaves the edited original and the Trash slot intact')

    local = home/'Local note.txt'
    local.write_bytes(b'Luma Trash round trip')
    row = wait(lambda: next((item for item in ui()['visibleRows'] if item['name'] == local.name), None),
               'Files sees the ordinary local item')
    click(row['geometry'])
    action('trashTask')
    wait(lambda: ui()['operationVisible'] and ui()['operationKind'] == 'trash', 'the normal Trash confirmation opens')
    control('operationAccept')
    wait(lambda: not local.exists() and not state()['task_busy'] and not state()['busy']
         and ui()['undoTaskVisible'], 'the actual Files worker moves the item to Trash')
    action('openTrash')
    page(0, 66)
    restore(local.name)
    error('Restored from Trash.')
    assert local.read_bytes() == b'Luma Trash round trip'
    record('an item moved to Trash by Files is listed and restored by the same UI')

    if undo_restore:
        control('undoTask')
        wait(lambda: not local.exists() and not state()['task_busy'], 'Undo places the Luma item back in Trash')
        control('undoTask')
        wait(lambda: local.exists() and not state()['task_busy'], 'the old Trash action can also be undone')
        assert local.read_bytes() == b'Luma Trash round trip'
        record('after undoing a restore, the earlier Move to Trash receipt can still restore the same object')

    subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '240'],
                   env=desk.env, check=True, timeout=5)
    wait(lambda: (output := desk.state()['outputs'][0])['width'] == 320 and output['height'] == 240
         and (window := desk.window(FILES))['buffer'] and not window['layout_pending']
         and ui()['compactWidth'], 'the original Files window settles at 320 × 240')
    action('openTrash')
    page(0, 65)
    control('trashNext')
    page(1, 65)
    assert not entry('Unpaired.bin')['restore']
    control('trashClose')
    wait(lambda: not ui()['trashVisible'], 'the short Trash dialog closes through its visible button')
    record('the 320 × 240 desktop can open Trash, page to an orphan and dismiss the dialog')
    if volume is not None:
        assert not list(report.parent.glob('.luma-retired-*')) and not list(trash.glob('.luma-retired-*'))
        record('cross-filesystem restorations and Undo leave no retired copies after completion')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--screenshot', action='store_true')
    parser.add_argument('--undo-restore', action='store_true')
    parser.add_argument('--purge', action='store_true', help='verify explicit permanent deletion of isolated test items')
    parser.add_argument('--empty', action='store_true', help='verify clearing a confirmed snapshot of isolated test items')
    parser.add_argument('--restore-to', action='store_true', help='verify alternate-folder and orphan Trash restoration')
    parser.add_argument('--browse-restore', action='store_true', help='verify the attached destination folder chooser')
    parser.add_argument('--batch-restore', action='store_true', help='verify selecting and restoring Trash items across pages')
    parser.add_argument('--keyboard', action='store_true', help='verify keyboard selection and actions across Trash pages')
    parser.add_argument('--orca-runtime', type=Path, help='also check Trash keyboard selection with a private Orca runtime')
    parser.add_argument('--resize-actions', action='store_true', help='verify repeated pointer invocation from Actions as the output shrinks')
    parser.add_argument('--name-filter', action='store_true', help='verify filtering Trash names before pagination')
    parser.add_argument('--delete-selection', action='store_true', help='verify permanent deletion of a confirmed selection')
    parser.add_argument('--dock-open-trash', action='store_true', help='open the populated Trash from the Files Dock action')
    parser.add_argument('--dock-new-window', action='store_true', help='open a new Home window from the Files Dock action')
    parser.add_argument('--dock-trash-tile', action='store_true', help='open and reuse Trash from the dedicated Dock control')
    parser.add_argument('--dock-trash-menu', action='store_true', help='open Trash and confirm an isolated batch from the dedicated Dock menu')
    parser.add_argument('--dock-compact-edge', choices=('bottom', 'left', 'right'),
                        help='invoke the running Files Dock action directly by pointer on a compact output')
    parser.add_argument('--cross-volume', type=Path, help='isolated mounted test volume for original paths')
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    source.add_argument('--worktree', action='store_true', help='test Dock actions, name filtering or restore and undo from source')
    args = parser.parse_args()
    if args.purge and (args.undo_restore or args.cross_volume is not None):
        parser.error('--purge uses a separate Trash fixture')
    if sum((args.empty, args.purge, args.undo_restore, args.restore_to, args.browse_restore,
            args.batch_restore, args.keyboard, args.resize_actions, args.name_filter, args.delete_selection,
            args.dock_open_trash, args.dock_new_window, args.dock_trash_tile, args.dock_trash_menu)) > 1:
        parser.error('each specialized workflow uses a separate Trash fixture')
    if args.orca_runtime and not args.keyboard:
        parser.error('--orca-runtime requires --keyboard')
    if args.worktree and not (args.undo_restore or args.name_filter or args.dock_trash_tile or args.dock_trash_menu or args.dock_new_window or args.dock_open_trash):
        parser.error('--worktree requires a Dock scenario, --undo-restore or --name-filter')
    base = Path(tempfile.mkdtemp(prefix='files-trash-', dir=verification_root(ROOT)))
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    home.mkdir()
    dock_action = args.dock_open_trash or args.dock_new_window
    trash_tile = args.dock_trash_tile or args.dock_trash_menu
    if args.dock_compact_edge and not (dock_action or trash_tile):
        parser.error('--dock-compact-edge requires a Files Dock action')
    if dock_action:
        pin_files_for_dock_action(profile, args.dock_compact_edge)
    elif trash_tile:
        # The tile scenario needs Files unpinned. A first login now pins it.
        SessionProfile(profile).close()
    if trash_tile and args.dock_compact_edge:
        config = profile/'config/luma'
        config.mkdir(mode=0o700, exist_ok=True, parents=True)
        write_private_json(config/'appearance.json', dict(version=1, scheme='light', dock_position=args.dock_compact_edge))
    if args.worktree:
        product, launch = ROOT, runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))['launch']
        build_profile = 'release'
        metadata = None
    else:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
        build_profile = bundle['profile']
        metadata = dict(name=bundle['name'], commit=bundle['commit'], payload_sha256=bundle['payload']['sha256'])
    result = dict(passed=False, remote_input=args.remote_input, cross_volume=args.cross_volume is not None,
                  purge=args.purge, empty=args.empty, restore_to=args.restore_to, browse_restore=args.browse_restore,
                  batch_restore=args.batch_restore, keyboard=args.keyboard, orca=bool(args.orca_runtime),
                  resize_actions=args.resize_actions, name_filter=args.name_filter, delete_selection=args.delete_selection,
                  dock_open_trash=args.dock_open_trash, dock_new_window=args.dock_new_window, dock_trash_tile=args.dock_trash_tile,
                  dock_trash_menu=args.dock_trash_menu, dock_compact_edge=args.dock_compact_edge,
                  checks=[], bundle=metadata, worktree=args.worktree)
    if dock_action or trash_tile or args.name_filter or args.worktree:
        result['source_sha256'] = {
            str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (Path(__file__), ROOT/'files/main.py', ROOT/'files/Files.qml',
                         ROOT/'files/FileTrashPanel.qml', ROOT/'files/FileTaskDialog.qml',
                         ROOT/'files/TaskResultsView.qml', ROOT/'files/TaskPageButton.qml',
                         ROOT/'files/file_queue.py', ROOT/'files/task_worker.py',
                         ROOT/'scripts/run-session.py', ROOT/'scripts/validation_dock.py',
                         ROOT/'scripts/application_model.py', ROOT/'shell/Shell.qml', ROOT/'shell/DockArtwork.qml',
                         ROOT/'shell/launch_owners.py')
        }

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        diagnostics = {}
        if trash_tile:
            diagnostics['LUMA_FILES_STATE_PER_PROCESS'] = '1'
        if args.browse_restore:
            diagnostics['LUMA_CHOOSER_STATE_LOG'] = str(run/'restore-folder-chooser.json')
        if args.orca_runtime:
            diagnostics['QT_LINUX_ACCESSIBILITY_ALWAYS_ON'] = '1'
        with launch(run, home, profile, remote=args.remote_input, demo=False, extra_env=diagnostics,
                    extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                product/'target'/build_profile/'luma-compositor')
            result['running_core_sha256'] = session['compositor_build']['sha256']
            client = RemoteInput(session, run, control) if args.remote_input else None
            desk = HELPERS.Desktop(run, session, control, client)
            speech = None
            menu_clicks = {}
            try:
                if args.orca_runtime:
                    from validation_orca import OrcaSpeech
                    speech = OrcaSpeech(args.orca_runtime.resolve(), session, run)
                    result['speech_start'] = speech.start(key_echo=False)
                if trash_tile:
                    exercise_dock_trash_tile(desk, home, profile, record, compact_edge=args.dock_compact_edge,
                                             screenshot=args.screenshot, menu_mode=args.dock_trash_menu,
                                             modern_menu='const revealFirst = awaitingCommand' in (product/'shell/Shell.qml').read_text())
                elif dock_action:
                    exercise_dock_action(desk, home, profile, record, open_trash=args.dock_open_trash,
                                         compact_edge=args.dock_compact_edge)
                else:
                    exercise(desk, home, profile/'data/Trash', record,
                             args.screenshot, args.undo_restore, args.cross_volume, args.purge, args.empty,
                             args.restore_to, args.browse_restore, args.batch_restore, args.keyboard, speech,
                             args.resize_actions, args.name_filter, args.delete_selection, menu_clicks=menu_clicks, worktree=args.worktree)
            except Exception:
                # Detaching the remote seat can close popups and clear focus in the diagnostics file.
                result['menu_clicks_before_failure'] = menu_clicks
                try:
                    result['files_state_before_teardown'] = APP['files_state'](run)
                except (OSError, ValueError) as diagnosis_error:
                    result['files_state_before_teardown_error'] = str(diagnosis_error)
                raise
            finally:
                if speech:
                    result['speech_cleanup'] = speech.close(wake=lambda: desk.send('key', 'shift+Tab'))
                if client:
                    client.close(control)
            if speech:
                assert result['speech_cleanup']
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
