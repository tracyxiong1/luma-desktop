#!/usr/bin/env python3
"""Drive live overview controls with native AT-SPI and authenticated pointer input."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import time

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
common = runpy.run_path(str(ROOT/'scripts/verify-overview-accessibility.py'))
helpers = common['helpers']
overview_helpers = common['overview_helpers']
Accessibility = common['accessibility_helpers'].Accessibility

NEXT = 'Next overview window'
PREVIOUS = 'Previous overview window'
ACTIVATE = 'Activate selected overview window'
CLOSE_WINDOW = 'Close selected window'
MOVE_DISPLAY = 'Move selected window to another display'
CLOSE = 'Close overview'
CREATE = 'Create workspace'
CLOSE_WORKSPACE = 'Close current workspace'
CHOOSE_CLOSE = 'Choose a workspace to close'
CANCEL_CHOOSE_CLOSE = 'Cancel choosing a workspace'


def overview_button_point(desk, a11y, name):
    frame = a11y.node('Luma Overview', 'frame')
    item = a11y.node(name, 'push button')
    state = desk.state()
    panel = next(row for row in state['windows'] if row.get('shell_panel') == 'overview' and row['visible'])
    x, y, width, height = item['rect']
    frame_x, frame_y, *_ = frame['rect']
    scale = state['outputs'][0]['scale']
    return (round((panel['x']+x-frame_x+width/2)*scale),
            round((panel['y']+y-frame_y+height/2)*scale))


def resize_primary(desk, width, height, *, output_count=1):
    subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                    str(width), str(height)], env=desk.env, check=True, timeout=5)

    def presented():
        state = desk.state()
        outputs = state['outputs']
        if len(outputs) != output_count:
            return False
        configuration = state['output_canvas'] or outputs[0]
        return (outputs[0]['width'] == width//output_count
                and configuration['physical_height'] == height
                and configuration['configuration_id'] == configuration['presented_configuration_id'])

    wait(presented, 'the isolated host presents the requested canvas size')


def exercise_close_workspace(desk, a11y, record):
    state, send, run = desk.state, desk.send, desk.run
    first, second = (row['id'] for row in overview_helpers.launch_probe(desk, 'wayland'))

    def overview():
        return state().get('overview')

    def close_control():
        return a11y.find(CLOSE_WORKSPACE, 'push button')

    def reply():
        return helpers.read(run/'shell-state.json').get('preview_actions', {}).get('last') or {}

    def window(identity):
        return next(row for row in state()['windows'] if row['id'] == identity)

    def workspace_ids():
        return [row['id'] for row in state()['workspaces']['entries']]

    send('key', 'Super_L+F10')
    wait(lambda: (view := overview()) and view['scope'] == 'application', 'application overview opens')
    wait(lambda: a11y.find(CLOSE, 'push button'), 'the application panel is available to accessibility')
    assert close_control() is None
    send('key', 'Escape', 'key', 'Super_L+F9')
    wait(lambda: (view := overview()) and view['scope'] == 'workspace', 'workspace overview opens')
    wait(lambda: (button := close_control()) and 'enabled' not in button['states'],
         'the workspace overview shows its disabled close control')
    assert workspace_ids() == ['1']
    record('the workspace close control is scoped to workspace overview and disabled on the last desktop')

    send('key', 'Insert')
    wait(lambda: workspace_ids() == ['1', '2'], 'a second workspace is created')
    send('key', 'Escape')
    wait(lambda: overview() is None, 'overview exits before moving the two test windows')
    for identity in (first, second):
        activate_window_menu(desk.control, run, identity, send)
        send('key', 'Super_L+Shift_L+Right')
        wait(lambda: window(identity)['workspace'] == '2', 'window moves to Desktop 2')
    activate_window_menu(desk.control, run, second, send, operation='minimize')
    wait(lambda: window(second)['minimized'], 'the second window remains minimized on Desktop 2')
    activate_window_menu(desk.control, run, first, send)
    wait(lambda: state()['workspaces']['active'] == '2' and window(first)['active'],
         'Desktop 2 owns keyboard focus before closing')
    send('key', 'Super_L+F9')
    original = wait(overview, 'overview opens on Desktop 2')
    wait(lambda: (button := close_control()) and 'enabled' in button['states'], 'the close control is enabled')
    send('mousemove', *overview_button_point(desk, a11y, CLOSE_WORKSPACE), 'mousedown', 1)
    wait(lambda: helpers.read(run/'shell-state.json')['preview_actions']['pending'] == 1,
         'the panel captures the close gesture')
    send('key', 'Tab')
    wait(lambda: overview()['revision'] != original['revision'], 'a new selection changes overview revision')
    send('mouseup', 1)
    wait(lambda: reply().get('reason') == 'overview_changed', 'release of the old close gesture is rejected')
    assert workspace_ids() == ['1', '2'] and state()['workspaces']['active'] == '2'
    assert all(window(identity)['workspace'] == '2' for identity in (first, second))
    record('a stale overview close gesture leaves workspace membership and focus intact')

    a11y.press(CLOSE_WORKSPACE, 'push button')
    actor = 'input' if desk.remote else 'native_accessibility'
    if desk.remote:
        wait(lambda: reply().get('reason') == 'native_accessibility_unavailable',
             'remote sessions refuse native accessibility as a close actor')
        assert workspace_ids() == ['1', '2']
        send('mousemove', *overview_button_point(desk, a11y, CLOSE_WORKSPACE), 'click', 1)
    wait(lambda: overview() is None and workspace_ids() == ['1'] and window(first)['active'],
         'closing Desktop 2 returns keyboard focus to the original window on Desktop 1')
    assert all(window(identity)['workspace'] == '1' for identity in (first, second))
    assert window(second)['minimized'] and state()['workspaces']['active'] == '1'
    receipt = wait(lambda: row if (row := reply()).get('actor') == actor
                   and row.get('action_state') == 'applied' else None, 'core accepts the exact close gesture')
    assert receipt['action']['workspace'] == '2' and receipt['action']['operation'] == 'close_workspace'
    assert receipt['consumed'] and not receipt['replayed']
    record('the overview close action merges the current desktop and preserves windows and focus', receipt=receipt)


def exercise_close_background_workspace(desk, a11y, record, *, keyboard=False):
    state, send, run = desk.state, desk.send, desk.run
    first, moved = (row['id'] for row in overview_helpers.launch_probe(desk, 'wayland'))

    def overview():
        return state().get('overview')

    def workspace_ids():
        return [row['id'] for row in state()['workspaces']['entries']]

    def window(identity):
        return next(row for row in state()['windows'] if row['id'] == identity)

    def click(name):
        send('mousemove', *overview_button_point(desk, a11y, name), 'click', 1)

    def operate(name):
        if desk.remote:
            click(name)
        else:
            a11y.press(name, 'push button')

    def reply():
        return helpers.read(run/'shell-state.json').get('preview_actions', {}).get('last') or {}

    def overview_windows():
        scene = desk.control.request('metrics')['overview'] or {}
        return {slot['window'] for slot in scene.get('slots', ()) if slot.get('window') is not None}

    send('key', 'Super_L+F9')
    wait(overview, 'workspace overview opens')
    for expected in (['1', '2'], ['1', '2', '3']):
        send('key', 'Insert')
        wait(lambda: workspace_ids() == expected, 'the expected workspace becomes available')
    send('key', 'Escape')
    wait(lambda: overview() is None, 'overview leaves the source workspace')
    activate_window_menu(desk.control, run, moved, send)
    send('key', 'Super_L+Shift_L+Right')
    wait(lambda: window(moved)['workspace'] == '2', 'the original window moves to Desktop 2')
    activate_window_menu(desk.control, run, moved, send)
    activate_window_menu(desk.control, run, moved, send, operation='minimize')
    activate_window_menu(desk.control, run, first, send)
    assert window(moved)['minimized'] and state()['workspaces']['active'] == '1'
    resize_primary(desk, 320, 240)
    send('key', 'Super_L+F9')
    wait(lambda: (view := overview()) and view['selection']['name'] == 'Thumbnail probe 0',
         'overview keeps the existing Desktop 1 selection')
    source_windows = overview_windows()
    assert first in source_windows and moved not in source_windows

    if keyboard:
        def select_workspace(key, target):
            send('key', key)
            wait(lambda: (view := overview()) and view.get('keyboard_workspace') == target,
                 f'keyboard selects Desktop {target}')

        def key_released():
            wait(lambda: not desk.control.request('metrics')['system_keys']['physical_keys'],
                 'the close key and any modifiers have been released')

        send('key', 'Delete')
        key_released()
        assert workspace_ids() == ['1', '2', '3'] and overview()['keyboard_workspace'] is None
        select_workspace('Page_Down', '2')
        assert a11y.node('Switch to workspace 2', 'push button')['description'] == '1 window'
        assert a11y.node('Switch to workspace 3', 'push button')['description'] == 'Empty'
        wait(lambda: any(node.get('name') == 'Window overview. Desktop 2 · 1 window'
                         and 'showing' in node.get('states', ()) for node in a11y.snapshot()),
             'keyboard caption announces the target count without a minimized app or document name')
        record('compact overview distinguishes a minimized root from an empty workspace without naming the app')
        send('key', 'Control_L+Delete')
        key_released()
        assert workspace_ids() == ['1', '2', '3'] and overview()['keyboard_workspace'] == '2'
        record('closing requires an explicitly selected workspace and an unmodified Delete key')

        send('key', 'Delete')
        wait(lambda: (view := overview()) and view['workspaces'] == ['1', '3']
             and view['keyboard_workspace'] is None and source_windows | {moved} <= overview_windows(),
             'Delete closes only Desktop 2 and joins the migrated window to the same overview')
        assert state()['workspaces']['active'] == '1' and window(first)['active']
        assert overview()['selection']['name'] == 'Thumbnail probe 0'
        assert window(moved)['workspace'] == '1' and window(moved)['minimized']
        send('key', 'Delete')
        key_released()
        assert workspace_ids() == ['1', '3']
        record('keyboard close of a background desktop preserves the selection and migrates the minimized window once')

        select_workspace('Page_Up', '1')
        hint = wait(lambda: next((node for node in a11y.snapshot()
                                 if 'Desktop 1' in node.get('name', '')
                                 and 'Press Delete to close this workspace' in node.get('description', '')
                                 and 'showing' in node.get('states', ())), None),
                    'the selected desktop exposes its close shortcut to assistive technology')
        capture(desk.session['display'], desk.session['xauthority'], run/'keyboard-close-workspace.png',
                window=desk.session['host_window'])
        send('key', 'Delete')
        wait(lambda: overview() is None and workspace_ids() == ['3'] and window(first)['active'],
             'closing the selected active desktop focuses the original window after it migrates')
        assert window(first)['workspace'] == window(moved)['workspace'] == '3' and window(moved)['minimized']
        send('key', 'Super_L+F9')
        view = wait(overview, 'workspace overview reopens on the surviving desktop')
        assert not view['can_close_workspace']
        send('key', 'Page_Up', 'Delete')
        key_released()
        assert workspace_ids() == ['3'] and overview()['keyboard_workspace'] is None
        record('keyboard close merges the active desktop and protects the last desktop', accessible_hint=hint['description'])
        return

    choose = wait(lambda: a11y.find(CHOOSE_CLOSE, 'push button'), 'the compact panel exposes its close chooser')
    frame = a11y.node('Luma Overview', 'frame')['rect']
    x, y, width, height = choose['rect']
    assert frame[2] == 288 and frame[0] <= x < x + width <= frame[0] + frame[2]
    assert frame[1] <= y < y + height <= frame[1] + frame[3]
    operate(CHOOSE_CLOSE)
    target = 'Close workspace 2'
    wait(lambda: a11y.find(target, 'push button'), 'the chooser describes Desktop 2 as a close target')
    assert workspace_ids() == ['1', '2', '3'] and window(first)['active']
    operate(CANCEL_CHOOSE_CLOSE)
    wait(lambda: a11y.find('Switch to workspace 2', 'push button'),
         'cancelling returns the numbered controls to switching')
    record('the close chooser fits the compact panel and can be cancelled without changing workspaces')

    operate(CHOOSE_CLOSE)
    send('mousemove', *overview_button_point(desk, a11y, target), 'mousedown', 1)
    wait(lambda: helpers.read(run/'shell-state.json')['preview_actions']['pending'] == 1,
         'the compositor records the original close button press')
    send('key', 'Insert')
    wait(lambda: workspace_ids() == ['1', '2', '3', '4'], 'another workspace changes the overview')
    wait(lambda: a11y.find('Switch to workspace 2', 'push button'), 'a workspace list change resets the chooser')
    send('mouseup', 1)
    wait(lambda: helpers.read(run/'shell-state.json')['preview_actions']['pending'] == 0,
         'the old close press is retired')
    assert workspace_ids() == ['1', '2', '3', '4'] and window(moved)['workspace'] == '2'
    record('a workspace list change discards a pending close when its button changes operation')

    send('key', 'Page_Down')
    wait(lambda: (view := overview()) and view.get('keyboard_workspace') == '2',
         'keyboard navigation selects the exact background workspace before it retires')
    operate(CHOOSE_CLOSE)
    wait(lambda: a11y.find(target, 'push button'), 'the exact background desktop can be chosen again')
    actor = 'input' if desk.remote else 'native_accessibility'
    a11y.press(target, 'push button')
    if desk.remote:
        wait(lambda: reply().get('reason') == 'native_accessibility_unavailable',
             'the authenticated viewer denies the native close actor')
        assert workspace_ids() == ['1', '2', '3', '4']
        click(target)
    try:
        wait(lambda: (view := overview()) and view['workspaces'] == ['1', '3', '4']
             and source_windows | {moved} <= overview_windows(),
             'the original overview remains open and joins the migrated window')
    except AssertionError as error:
        error.add_note(str(dict(overview=overview(), scene=desk.control.request('metrics')['overview'],
                                workspace_ids=workspace_ids(), first=window(first), moved=window(moved),
                                receipt=reply())))
        raise
    assert state()['workspaces']['active'] == '1' and window(first)['active']
    assert overview()['selection']['name'] == 'Thumbnail probe 0'
    assert window(moved)['workspace'] == '1' and window(moved)['minimized']
    receipt = wait(lambda: row if (row := reply()).get('actor') == actor
                   and row.get('action_state') == 'applied' else None, 'core applies the exact close operation')
    assert receipt['action']['workspace'] == '2' and receipt['action']['operation'] == 'close_workspace'
    assert receipt['consumed'] and not receipt['replayed']
    record('closing a background desktop migrates its original window and keeps the source overview and focus',
           receipt=receipt, compact_panel=frame)

    wait(lambda: any('Desktop 2 unavailable' in node.get('name', '') for node in a11y.snapshot()),
         'the selected workspace is announced as unavailable after it closes')
    send('key', 'Return')
    wait(lambda: (view := overview()) and view.get('keyboard_workspace') is None,
         'confirmation of a removed workspace returns keyboard navigation to the windows')
    assert state()['workspaces']['active'] == '1' and window(first)['active']
    record('confirming a removed keyboard workspace preserves the original overview and focus')

    send('key', 'Page_Down')
    wait(lambda: (view := overview()) and view.get('keyboard_workspace') == '3',
         'keyboard navigation selects the next surviving background desktop')
    operate(CHOOSE_CLOSE)
    wait(lambda: a11y.find('Close workspace 3', 'push button'), 'another exact close target is available')
    operate('Close workspace 3')
    wait(lambda: workspace_ids() == ['1', '4'], 'Desktop 3 has closed before the move confirmation')
    send('key', 'Shift_L+Return')
    wait(lambda: (view := overview()) and view.get('keyboard_workspace') is None,
         'Shift+Enter drops the unavailable move target')
    assert state()['workspaces']['active'] == '1' and window(first)['active']
    assert window(first)['workspace'] == window(moved)['workspace'] == '1'
    record('moving to a removed keyboard workspace leaves both original windows on their desktop')


def exercise_close_window(desk, a11y, record):
    state, send, run = desk.state, desk.send, desk.run
    first, second = overview_helpers.launch_probe(desk, 'wayland')
    launch = wait(lambda: next((row for row in helpers.read(run/'application-service-state.json').get('launches', [])
                              if row['desktop_id'] == overview_helpers.APP+'.desktop'
                              and row['pid'] == second['pid']), None),
                  'the original client has its private state directory')
    directory = run/'applications'/launch['instance']
    mode = directory/'overview-close-mode'
    events = directory/'overview-close-events.jsonl'
    mode.write_text('refuse')

    def received():
        return [json.loads(line) for line in events.read_text().splitlines()] if events.exists() else []

    def live(window):
        return next((row for row in state()['windows'] if row['id'] == window['id'] and row['mapped']), None)

    def reply():
        return helpers.read(run/'shell-state.json').get('preview_actions', {}).get('last') or {}

    def selected(window):
        view = state().get('overview')
        return view if view and (view['selection'] or {}).get('name') == window['title'] else None

    def select_second():
        send('key', 'Super_L+F10')
        wait(lambda: state().get('overview'), 'the application overview opens')
        if not selected(second):
            send('key', 'Tab')
        return wait(lambda: selected(second), 'overview selects the original second window')

    def point():
        return overview_button_point(desk, a11y, CLOSE_WINDOW)

    def click_close():
        wait(lambda: any(second['title'] in node.get('name', '') and 'showing' in node.get('states', ())
                         for node in a11y.snapshot()), 'the panel announces the selected original window')
        send('mousemove', 8, 8)
        send('mousemove', *point(), 'mousedown', 1)
        wait(lambda: helpers.read(run/'shell-state.json')['preview_actions']['pending'] == 1,
             'the fresh close gesture captures a pointer receipt')
        send('mouseup', 1)

    def accepted(actor):
        row = wait(lambda: entry if (entry := reply()).get('actor') == actor
                   and entry.get('action_state') == 'submitted' else None, 'the close request is submitted')
        assert row['action']['window'] == str(second['id']) and row['action']['operation'] == 'close_window'
        assert row['consumed'] and not row['replayed']
        return row

    activate_window_menu(desk.control, run, second['id'], send, operation='minimize')
    activate_window_menu(desk.control, run, first['id'], send)
    resize_primary(desk, 320, 240)
    original = select_second()
    button = wait(lambda: (item := a11y.find(CLOSE_WINDOW, 'push button'))
                  and 'enabled' in item['states'] and item, 'the compact panel exposes the window close button')
    x, y, width, height = a11y.node('Luma Overview', 'frame')['rect']
    bx, by, bw, bh = button['rect']
    assert width == 288 and x <= bx < bx + bw <= x + width and y <= by < by + bh <= y + height

    send('mousemove', *point(), 'mousedown', 1)
    wait(lambda: helpers.read(run/'shell-state.json')['preview_actions']['pending'] == 1,
         'the close control captures the original press')
    send('key', 'Tab')
    wait(lambda: (view := selected(first)) and view['revision'] != original['revision'],
         'the other original window becomes selected during the held pointer gesture')
    send('mouseup', 1)
    wait(lambda: reply().get('reason') == 'overview_changed', 'the stale close cannot act on either window')
    assert not received() and live(first) and live(second)
    record('the compact close control rejects a release after overview selection changes')

    send('key', 'Tab')
    wait(lambda: selected(second), 'the second window is selected again')
    if desk.remote:
        a11y.press(CLOSE_WINDOW, 'push button')
        wait(lambda: reply().get('reason') == 'native_accessibility_unavailable',
             'authentication does not enable a native accessibility command')
        assert selected(second) and not received()
    click_close()
    expected = [dict(window=second['title'], refused=True)]
    wait(lambda: received() == expected and live(second)['active'] and live(second)['visible'],
         'the exact minimized window restores and may refuse the normal close request')
    assert state().get('overview') is None and live(first)
    record('a real pointer close restores the selected minimized client and honors its refusal',
           receipt=accepted('input'))

    mode.write_text('accept')
    select_second()
    if desk.remote:
        click_close()
    else:
        a11y.press(CLOSE_WINDOW, 'push button')
    expected.append(dict(window=second['title'], refused=False))
    wait(lambda: received() == expected and live(second) is None and live(first) and not state().get('overview'),
         'only the selected window closes when its own client accepts')
    record('the selected client can close while its sibling remains mapped',
           receipt=accepted('input' if desk.remote else 'native_accessibility'))


def exercise(desk, a11y, record, compact_application=False):
    state, send, run = desk.state, desk.send, desk.run
    first, second = (row['id'] for row in overview_helpers.launch_probe(desk, 'wayland'))

    def active():
        return next((row['id'] for row in state()['windows'] if row['active']), None)

    def minimized():
        return next(row['minimized'] for row in state()['windows'] if row['id'] == second)

    def model():
        return state().get('overview')

    def selected(index):
        return (view := model()) and view['selection']['name'] == f'Thumbnail probe {index}'

    def reply():
        return helpers.read(run/'shell-state.json').get('preview_actions', {}).get('last') or {}

    def accepted(operation, actor):
        def matching():
            row = reply()
            return row if row.get('event') == 'reply' and row.get('actor') == actor \
                and row.get('action', {}).get('operation') == operation and row.get('consumed') else None
        result = wait(matching, f'core consumes {operation} from {actor}')
        assert result['status'] == 'accepted' and result['action']['type'] == 'overview' and not result['replayed']
        return result

    def open_panel(index):
        send('key', 'Super_L+F10')
        wait(lambda: selected(index), 'original selection appears')
        return a11y.node(NEXT, 'push button')

    def point(name):
        return overview_button_point(desk, a11y, name)

    def exercise_workspaces():
        before = active()
        send('key', 'Super_L+F9')
        original = wait(model, 'workspace overview opens on the source desktop')
        assert original['scope'] == 'workspace' and original['can_create_workspace']
        wait(lambda: (button := a11y.find(CREATE, 'push button')) and 'enabled' in button['states'],
             'the presented overview enables its create control')
        send('mousemove', *point(CREATE), 'mousedown', 1)
        wait(lambda: helpers.read(run/'shell-state.json').get('preview_actions', {}).get('pending') == 1,
             'the panel captures the original create press')
        send('key', 'Tab')
        wait(lambda: model()['revision'] != original['revision'], 'selecting a different card changes the revision')
        send('mouseup', 1)
        wait(lambda: reply().get('reason') == 'overview_changed', 'stale create press is rejected')
        assert len(state()['workspaces']['entries']) == 1 and active() == before

        actor = 'input' if desk.remote else 'native_accessibility'
        a11y.press(CREATE, 'push button')
        if desk.remote:
            wait(lambda: reply().get('reason') == 'native_accessibility_unavailable',
                 'the remote session refuses the native AT create actor')
            assert len(state()['workspaces']['entries']) == 1
            send('mousemove', *point(CREATE), 'click', 1)
        wait(lambda: (view := model()) and view['workspaces'] == ['1', '2']
             and state()['workspaces']['active'] == '1' and active() == before,
             'a fresh action adds Desktop 2 without leaving Desktop 1')
        assert accepted('create_workspace', actor)['action_state'] == 'applied'
        record('a fresh overview control adds a workspace without switching away or accepting a stale press')

        if desk.remote:
            send('mousemove', *point('Switch to workspace 2'), 'click', 1)
        else:
            a11y.press('Switch to workspace 2', 'push button')
        wait(lambda: model() is None and state()['workspaces']['active'] == '2',
             'the new Desktop 2 is immediately operable from overview')
        send('key', 'Super_L+F9')
        wait(lambda: (view := model()) and view['scope'] == 'workspace' and not view['selection'],
             'workspace overview opens on the empty destination')
        workspace_one = 'Switch to workspace 1'
        summary = a11y.node(workspace_one, 'push button')['description']
        assert summary == f"{original['windows']} windows · Thumbnail Probe", summary
        record('the background workspace names the registered application and counts only root windows', summary=summary)
        a11y.press(workspace_one, 'push button')
        if desk.remote:
            wait(lambda: reply().get('reason') == 'native_accessibility_unavailable',
                 'the remote session refuses the native AT actor for workspace selection')
            assert model() and state()['workspaces']['active'] == '2'
            send('mousemove', *point(workspace_one), 'click', 1)
        wait(lambda: model() is None and state()['workspaces']['active'] == '1' and active() == before,
             'selecting workspace 1 from the overview restores the original window focus')
        receipt = accepted('switch_workspace', actor)
        assert receipt['action']['workspace'] == '1' and receipt['action_state'] == 'applied'
        record('workspace controls select an exact desktop from an empty overview with destination focus restored',
               receipt=receipt)

        send('key', 'Super_L+F9')
        revision = wait(model, 'overview opens on the first workspace')['revision']
        target = 'Switch to workspace 2'
        send('mousemove', *point(target), 'mousedown', 1)
        wait(lambda: helpers.read(run/'shell-state.json').get('preview_actions', {}).get('pending') == 1,
             'overview captures the original workspace press')
        send('key', 'Tab')
        wait(lambda: model()['revision'] != revision, 'the selection changes before releasing the press')
        send('mouseup', 1)
        wait(lambda: reply().get('reason') == 'overview_changed', 'the old workspace gesture is rejected')
        assert model() and state()['workspaces']['active'] == '1' and active() == before
        if desk.remote:
            send('mousemove', *point(target), 'click', 1)
        else:
            a11y.press(target, 'push button')
        wait(lambda: model() is None and state()['workspaces']['active'] == '2',
             'fresh workspace selection switches to workspace 2')
        assert accepted('switch_workspace', actor)['action']['workspace'] == '2'
        record('a stale workspace press cannot switch desktops and a fresh selection succeeds')

        activate_window_menu(desk.control, run, second, send)
        send('key', 'Super_L+Shift_L+Right')
        wait(lambda: any(row['id'] == second and row['workspace'] == '2' for row in state()['windows']),
             'the selected application window moves to Desktop 2')
        activate_window_menu(desk.control, run, second, send)
        activate_window_menu(desk.control, run, second, send, operation='minimize')
        wait(minimized, 'the selected application window is minimized in Desktop 2')
        send('key', 'Super_L+Left')
        wait(lambda: state()['workspaces']['active'] == '1', 'the user returns to Desktop 1')
        activate_window_menu(desk.control, run, second, send, operation='application_overview')
        wait(lambda: selected(1) and model()['selection']['workspace'] == '2',
             'the overview reports the selected window’s destination workspace')
        wait(lambda: any('Thumbnail probe 1' in node.get('name', '') and 'Desktop 2' in node.get('name', '')
                         for node in a11y.snapshot()), 'the accessible overview caption names Desktop 2')
        if compact_application:
            resize_primary(desk, 320, 240)

            def compact_panel():
                nodes = {(node.get('role'), node.get('name')): node for node in a11y.snapshot()}
                frame = nodes.get(('frame', 'Luma Overview'))
                names = [('push button', name) for name in (PREVIOUS, NEXT, ACTIVATE, CLOSE)]
                panel = next((row for row in state()['windows'] if row.get('shell_panel') == 'overview'
                              and row['visible']), None)
                if not (panel and frame and frame['rect'][2] == panel['width'] == 288
                        and all(name in nodes for name in names)):
                    return None
                x, y, width, height = frame['rect']
                buttons = [nodes[name]['rect'] for name in names]
                caption = next((node for node in nodes.values() if 'Thumbnail probe 1' in node.get('name', '')
                                and 'Desktop 2' in node.get('name', '') and 'showing' in node['states']), None)
                if all(x <= bx < bx+bw <= x+width and y <= by < by+bh <= y+height
                       for bx, by, bw, bh in buttons) and caption:
                    return dict(panel=frame['rect'], buttons=buttons, caption=caption['rect'])
                return None

            compact = wait(compact_panel, 'all controls fit on the compact overview panel')
            capture(desk.session['display'], desk.session['xauthority'], run/'compact-application-overview.png',
                    desk.session['host_window'])
            x, y, width, _ = compact['panel']
            cx, cy, cw, ch = compact['caption']
            assert cw >= width / 2 and x <= cx < cx + cw <= x + width, compact
            assert y <= cy < cy + ch <= min(button[1] for button in compact['buttons']), compact
        if desk.remote:
            send('mousemove', *point(ACTIVATE), 'click', 1)
        else:
            a11y.press(ACTIVATE, 'push button')
        wait(lambda: model() is None and state()['workspaces']['active'] == '2'
             and active() == second and not minimized(), 'overview Open restores the window on its own desktop')
        record('the accessible caption identifies the destination and overview Open restores the exact window there',
               activation=accepted('activate', actor))
        if compact_application:
            record('the overview remains operable across desktops after resizing to 320 by 240',
                   layout=compact, screenshot='compact-application-overview.png')

    activate_window_menu(desk.control, run, second, send, operation='minimize')
    wait(minimized, 'real original second window is minimized')
    activate_window_menu(desk.control, run, first, send)
    wait(lambda: active() == first, 'first is active before opening')
    open_panel(0)

    if desk.remote:
        a11y.press(NEXT, 'push button')
        wait(lambda: reply().get('reason') == 'native_accessibility_unavailable',
             'remote session refuses the local native AT actor')
        assert selected(0) and active() == first
        send('mousemove', *point(NEXT), 'click', 1)
        wait(lambda: selected(1), 'real RFB pointer action advances the selection')
        receipt = accepted('next', 'input')
        send('mousemove', *point(ACTIVATE), 'click', 1)
        wait(lambda: model() is None and active() == second and not minimized(),
             'authenticated pointer restores the exact window')
        record('authenticated pointer controls work and the remote session denies the native AT actor',
               receipt=receipt, activation=accepted('activate', 'input'))
        exercise_workspaces()
        return

    a11y.press(NEXT, 'push button')
    wait(lambda: selected(1), 'AT-SPI advances to the minimized window')
    first_reply = accepted('next', 'native_accessibility')
    a11y.press(PREVIOUS, 'push button')
    wait(lambda: selected(0) and active() == first, 'AT-SPI returns to the original selection without activating it')
    record('native AT-SPI selects in both directions with focus preserved',
           next=first_reply, previous=accepted('previous', 'native_accessibility'))

    original = model()['revision']
    send('mousemove', *point(ACTIVATE), 'mousedown', 1)
    wait(lambda: helpers.read(run/'shell-state.json').get('preview_actions', {}).get('pending') == 1,
         'native panel holds the original press receipt')
    send('key', 'Tab', 'Tab')
    wait(lambda: selected(0) and model()['revision'] != original,
         'keyboard leaves and returns to the original title at a new revision')
    send('mouseup', 1)
    wait(lambda: reply().get('reason') == 'overview_changed', 'release retires the old revision')
    assert selected(0) and active() == first
    record('selection round trip invalidates the old physical activation gesture', stale=reply())

    a11y.press(NEXT, 'push button')
    wait(lambda: selected(1), 'AT-SPI selects the minimized window again')
    a11y.press(ACTIVATE, 'push button')
    wait(lambda: model() is None and active() == second and not minimized(),
         'AT-SPI uses real focus authority to restore the selected window')
    record('native AT-SPI activates and restores the selected window',
           activation=accepted('activate', 'native_accessibility'))

    open_panel(1)
    a11y.press(CLOSE, 'push button')
    wait(lambda: model() is None and active() == second, 'AT closes overview while the original remains active')
    record('native AT-SPI closes overview with focus preserved', closure=accepted('cancel', 'native_accessibility'))
    exercise_workspaces()


def exercise_display_move(desk, a11y, backend, record):
    state, send = desk.state, desk.send
    shortcut = 'Super_L+Shift_L+Up'
    resize_primary(desk, 1280, 720, output_count=2)
    first, second = (row['id'] for row in overview_helpers.launch_probe(desk, backend))
    activate_window_menu(desk.control, desk.run, first, send)

    def overview():
        return state().get('overview')

    def selected(identity):
        view = overview()
        return view if view and (view['selection'] or {}).get('window') == str(identity) else None

    def window(identity):
        return next(row for row in state()['windows'] if row['id'] == identity)

    def locations():
        metrics = desk.control.request('metrics')['overview']
        return {row['window']: row['output'] for row in metrics['slots'] if row['window'] is not None}

    def select(identity):
        for _ in locations():
            if selected(identity):
                return
            revision = overview()['revision']
            send('key', 'Tab')
            wait(lambda: overview()['revision'] != revision, 'Tab selects a different visible card')
        assert selected(identity), 'the requested card is in the overview tab order'

    def reply():
        return helpers.read(desk.run/'shell-state.json').get('preview_actions', {}).get('last') or {}

    def button(enabled=True):
        node = a11y.find(MOVE_DISPLAY, 'push button')
        return node if node and ('enabled' in node['states']) == enabled else None

    def stable():
        wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0,
             'the physical chord releases')

    def leave_dock(focus):
        if state()['dock_keyboard']['active']:
            send('key', 'Escape')
        wait(lambda: window(focus)['active'] and not state()['dock_keyboard']['active'],
             'leaving the Dock returns focus to the original window')

    def moved(identity, destination):
        output = state()['outputs'][destination-1]
        view = wait(lambda: row if (row := selected(identity)) and row['selection']['display'] == destination
                    and locations().get(identity) == output['name'] else None,
                    'the selected original window commits to the other display')
        assert output['x'] <= window(identity)['x'] < output['x']+output['width']
        assert view['active_workspace'] == window(identity)['workspace'] == '1' and window(first)['active']
        return view

    send('keydown', 'Super_L', 'key', 'F9')
    initial = wait(lambda: selected(first), 'the original focused window is selected in workspace overview')
    wait(button, 'the dual-output move button is accessible')
    original = locations()
    send('keydown', 'Shift_L', 'key', 'Up', 'keyup', 'Shift_L', 'keyup', 'Super_L')
    stable()
    assert overview()['revision'] == initial['revision'] and locations() == original
    send('key', 'Control_L+' + shortcut)
    stable()
    assert overview()['revision'] == initial['revision'] and locations() == original
    send('key', shortcut)
    assert moved(first, 2)['scope'] == 'workspace' and locations()[second] == original[second]
    record('a fresh exact shortcut moves only the selected window while overview keeps focus')

    wait(button, 'the selected window can return to its original display')
    before_press = locations()
    send('mousemove', *overview_button_point(desk, a11y, MOVE_DISPLAY), 'mousedown', 1)
    wait(lambda: helpers.read(desk.run/'shell-state.json')['preview_actions']['pending'] == 1,
         'the panel captures the original move press')
    send('key', 'Tab')
    wait(lambda: overview()['selection']['window'] != str(first),
         'the overview selection changes while the move press is held')
    send('mouseup', 1)
    wait(lambda: reply().get('reason') == 'overview_changed', 'the stale move press is rejected')
    assert locations() == before_press
    assert window(first)['active']
    record('a held move button cannot transfer a different window after a selection change')

    select(first)
    wait(button, 'the move button follows the current selection')
    a11y.press(MOVE_DISPLAY, 'push button')
    actor = 'input' if desk.remote else 'native_accessibility'
    if desk.remote:
        wait(lambda: reply().get('reason') == 'native_accessibility_unavailable',
             'the RFB path uses the authenticated pointer for the action')
        assert locations()[first] != original[first]
        send('mousemove', 4, 96)
        send('mousemove', *overview_button_point(desk, a11y, MOVE_DISPLAY), 'mousedown', 1)
        wait(lambda: helpers.read(desk.run/'shell-state.json')['preview_actions']['pending'] == 1,
             'the authenticated pointer captures a new move press')
        send('mouseup', 1)
    moved(first, 1)
    receipt = wait(lambda: row if (row := reply()).get('actor') == actor
                   and row.get('action_state') == 'applied' else None, 'the move receipt is applied')
    assert receipt['action']['operation'] == 'move_to_other_display' and receipt['action']['window'] == str(first)
    record('the native accessible action or authenticated pointer transfers the exact original window', receipt=receipt)

    send('key', 'Insert')
    wait(lambda: overview()['can_close_workspace'], 'the second desktop adds the remaining compact controls')
    resize_primary(desk, 640, 240, output_count=2)
    wait(button, 'the move button still appears on the compact primary display')

    def compact():
        names = {PREVIOUS, NEXT, ACTIVATE, CLOSE_WINDOW, MOVE_DISPLAY, CREATE, CLOSE_WORKSPACE, CHOOSE_CLOSE, CLOSE}
        nodes = a11y.snapshot()
        frame = next((node for node in nodes if node.get('name') == 'Luma Overview' and node.get('role') == 'frame'), None)
        controls = {node['name']: node['rect'] for node in nodes if node.get('role') == 'push button'
                    and node.get('name') in names and 'showing' in node['states']}
        if not frame or frame['rect'][2] != 288 or controls.keys() != names:
            return None
        x, y, width, height = frame['rect']
        boxes = sorted(controls.values())
        fitted = all(x <= bx < bx+bw <= x+width and y <= by < by+bh <= y+height for bx, by, bw, bh in boxes)
        separate = all(left[0]+left[2] <= right[0] for left, right in zip(boxes, boxes[1:]))
        return boxes if fitted and separate else None

    boxes = wait(compact, 'the nine overview controls fit inside the 320×240 primary display')
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'overview-compact-display-move.png',
            window=desk.session['host_window'])
    record('every workspace overview control fits within a 320×240 primary display', controls=boxes)

    resize_primary(desk, 1280, 720, output_count=2)
    send('key', 'Escape', 'key', 'Super_L+F10')
    wait(lambda: (view := selected(first)) and view['scope'] == 'application', 'application overview selects the original window')
    send('key', shortcut)
    assert moved(first, 2)['scope'] == 'application'
    record('application overview also moves the selected window while remaining open')

    send('key', 'Escape')
    wait(lambda: overview() is None, 'application overview closes for setup')
    activate_window_menu(desk.control, desk.run, second, send, operation='minimize')
    wait(lambda: window(second)['minimized'], 'the other window is minimized')
    send('key', 'Super_L+F10')
    wait(lambda: selected(first), 'the application overview opens on the visible window')
    send('key', 'Tab')
    wait(lambda: selected(second), 'the minimized window is selected')
    wait(button, 'the minimized selection can move to another display')
    send('key', shortcut)
    stable()
    moved(second, 2)
    assert window(second)['minimized'] and not window(second)['visible'] and not window(second)['layout_pending']
    record('the shortcut assigns another display without restoring the minimized selection')
    send('key', 'Escape')
    wait(lambda: overview() is None and window(first)['active'], 'the original focus remains active after Escape')

    activate_window_menu(desk.control, desk.run, second, send, operation='move_to_other_display')
    primary = state()['outputs'][0]
    wait(lambda: primary['x'] <= window(second)['x'] < primary['x']+primary['width'],
         'the Dock window menu assigns the original display while minimized')
    leave_dock(first)
    assert window(second)['minimized'] and not window(second)['visible'] and window(first)['active']
    activate_window_menu(desk.control, desk.run, second, send)
    restored = wait(lambda: row if (row := window(second))['visible'] and row['active'] else None,
                    'the original window restores only after the explicit activation')
    assert primary['x'] <= restored['x'] < primary['x']+primary['width']
    record('the Dock moves a minimized window and explicit restoration uses the assigned display')

    settings = desk.open_app('System Settings', 'org.luma.Settings')['id']
    secondary = state()['outputs'][1]
    placement_path = desk.run.parent/'profile/state/window-placements.json'
    secondary_path = placement_path.with_name('window-secondary-placements.json')
    activate_window_menu(desk.control, desk.run, settings, send, operation='maximize')
    wait(lambda: (row := window(settings))['maximized'] and not row['layout_pending'],
         'Settings commits a filled layout before minimization')
    activate_window_menu(desk.control, desk.run, settings, send, operation='minimize')
    wait(lambda: window(settings)['minimized'], 'Settings keeps its filled layout while minimized')
    activate_window_menu(desk.control, desk.run, settings, send, operation='move_to_other_display')
    leave_dock(second)

    def saved_destination():
        base = helpers.read(placement_path).get('windows', {}).get('settings')
        placement = helpers.read(secondary_path).get('windows', {}).get('settings') or {}
        offset = placement.get('secondary_offset')
        if (offset is not None and placement.get('minimized')
                and {key: value for key, value in placement.items() if key != 'secondary_offset'} == base
                and state()['window_placement_storage']['status'] == 'saved'):
            return placement
        return None

    placement = wait(saved_destination, 'the minimized target display reaches durable window placements')
    assert placement['layout'] == {'base': 'maximized', 'fullscreen': False} and placement['workspace'] == 1
    assert not window(settings)['visible'] and window(second)['active']
    activate_window_menu(desk.control, desk.run, settings, send)
    shown = wait(lambda: row if (row := window(settings))['visible'] and row['maximized']
                 and not row['layout_pending'] and row['x'] == secondary['work_area']['x'] else None,
                 'the filled window restores into the other display work area')
    assert shown['active'] and shown['workspace'] == '1' and not shown['minimized']
    record('a minimized filled window saves the destination and restores its filled layout there', placement=placement)


def exercise_compact(desk, a11y, limit, record):
    resize_primary(desk, 640, 480, output_count=2)
    _, moved = (row['id'] for row in overview_helpers.launch_probe(desk, 'wayland'))
    desk.send('key', 'Super_L+F9')
    wait(lambda: (view := desk.state().get('overview')) and len(view['workspaces']) == limit,
         'the actual profile loads the full workspace strip')
    first = 'Current workspace 1'
    last = f'Switch to workspace {limit}'
    names = [first, *(f'Switch to workspace {index}' for index in range(2, limit+1))]

    def compact_caption():
        title = ((desk.state().get('overview') or {}).get('selection') or {}).get('name')
        nodes = a11y.snapshot()
        frame = next((node for node in nodes if node.get('name') == 'Luma Overview' and node.get('role') == 'frame'), None)
        close = next((node for node in nodes if node.get('name') == CLOSE_WINDOW and 'showing' in node['states']), None)
        caption = next((node for node in nodes if title and title in node.get('name', '')
                        and 'Window overview' in node.get('name', '')
                        and 'showing' in node['states']), None)
        if not (frame and close and caption):
            return None
        x, y, width, height = frame['rect']
        cx, cy, cw, ch = caption['rect']
        if cw >= width / 2 and x <= cx < cx + cw <= x + width and y <= cy < cy + ch <= close['rect'][1] <= y + height:
            return dict(frame=frame['rect'], caption=caption['rect'], close=close['rect'], title=title)
        return None

    caption_layout = wait(compact_caption, 'the selected title spans its own readable line above the controls')
    record('compact workspace overview gives the selected window title a separate line', layout=caption_layout)

    def grid(rows, labels=names, paged=False):
        nodes = a11y.snapshot()
        frame = next((node for node in nodes if node.get('name') == 'Luma Overview' and node.get('role') == 'frame'), None)
        buttons = {node['name']: node for node in nodes if node.get('role') == 'push button'
                   and {'showing', 'visible'}.issubset(node['states'])}
        workspace_buttons = {name for name in buttons if name.startswith(('Current workspace ', 'Switch to workspace '))}
        if not frame or workspace_buttons != set(labels):
            return None
        controls = [*labels, previous_page, next_page] if paged else labels
        if not all(name in buttons for name in controls):
            return None
        x, y, w, h = frame['rect']
        boxes = [buttons[name]['rect'] for name in controls]
        if (len({box[1] for box in boxes}) != rows
                or not all(x <= bx and bx+bw <= x+w and y <= by and by+bh <= y+h
                           and bw > 0 and bh > 0 for bx, by, bw, bh in boxes)):
            return None
        return dict(panel=frame['rect'], buttons=boxes,
                    enabled=[name for name in controls if 'enabled' in buttons[name]['states']])

    previous_page = 'Previous workspace page'
    next_page = 'Next workspace page'

    def press(name):
        if desk.remote:
            desk.send('mousemove', *overview_button_point(desk, a11y, name), 'click', 1)
        else:
            a11y.press(name, 'push button')

    wait(lambda: grid(2), '16 workspace buttons fit into two rows on the compact primary')
    control = a11y.node(CREATE, 'push button')
    assert 'enabled' not in control['states']
    at_capacity = desk.state()['overview']['revision']
    desk.send('key', 'Insert')
    desk.send('key', 'Shift_L+Insert')
    wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0, 'Insert releases at capacity')
    assert desk.state()['overview']['revision'] == at_capacity
    assert len(desk.state()['workspaces']['entries']) == limit
    record('the create control and Insert respect workspace capacity in the compact overview')
    resize_primary(desk, 1280, 800, output_count=2)
    wide = wait(lambda: grid(1), 'all buttons reflow into a single row while overview remains open')
    resize_primary(desk, 640, 480, output_count=2)
    compact = wait(lambda: grid(2), 'all buttons reflow back into two rows')
    assert first not in compact['enabled'] and last in compact['enabled']
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'compact-workspaces.png',
            desk.session['host_window'])
    press(last)
    wait(lambda: not desk.state().get('overview') and desk.state()['workspaces']['active'] == str(limit),
         'the final workspace control switches to the exact destination')
    record('the full workspace control grid wraps inside the compact panel and its last item is operable',
           narrow=compact, wide=wide)

    desk.send('key', 'Super_L+Right')
    wait(lambda: desk.state()['workspaces']['active'] == '1', 'the keyboard wraps to the first workspace')
    desk.send('key', 'Super_L+F9')
    resize_primary(desk, 640, 240, output_count=2)

    def page(index, active=1):
        page_size = 6
        labels = [f'Current workspace {number}' if number == active else f'Switch to workspace {number}'
                  for number in range(index*page_size+1, min((index+1)*page_size, limit)+1)]
        return grid(1, labels, paged=True)

    initial = wait(lambda: page(0), 'the short overview shows the first page of workspace controls')
    assert initial['panel'][3] == 96 and previous_page not in initial['enabled']
    short_caption = wait(compact_caption, 'the title remains above the controls in paged overview')
    def keyboard_workspace(index):
        return (desk.state().get('overview') or {}).get('keyboard_workspace') == str(index)

    focused = next(row['id'] for row in desk.state()['windows'] if row['active'])
    desk.send('key', 'Page_Down')
    wait(lambda: keyboard_workspace(2), 'Page Down selects another workspace without changing focus')
    desk.send('key', 'End')
    wait(lambda: keyboard_workspace(limit) and page(2), 'End selects the last workspace and reveals its page')
    wait(lambda: any(f'Desktop {limit}' in node.get('name', '') and 'Window overview' in node.get('name', '')
                     for node in a11y.snapshot()), 'the overview announces the selected desktop')
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'keyboard-workspace-page.png',
            desk.session['host_window'])
    assert desk.state()['workspaces']['active'] == '1'
    desk.send('key', 'Escape')
    wait(lambda: (view := desk.state().get('overview')) and not view.get('keyboard_workspace') and page(0),
         'the first Escape clears workspace selection and returns to the current desktop page')
    assert next(row['id'] for row in desk.state()['windows'] if row['active']) == focused
    record('keyboard navigation reaches the final workspace page and Escape preserves the source focus')
    if desk.remote:
        a11y.press(next_page, 'push button')
        assert page(0), 'unavailable native AT does not navigate the remote panel'
        press(next_page)
    else:
        actions = desk.run/'shell-state.json'
        before = helpers.read(actions)['preview_actions']['last']
        desk.send('mousemove', *overview_button_point(desk, a11y, names[1]), 'mousedown', 1)
        wait(lambda: helpers.read(actions).get('preview_actions', {}).get('pending') == 1,
             'the old workspace button has a pending press')
        press(next_page)
        wait(lambda: page(1), 'paging replaces the held workspace button')
        desk.send('mouseup', 1)
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0,
             'the compositor consumes the original release')
        assert helpers.read(actions)['preview_actions']['last'] == before
    wait(lambda: page(1), 'the next page shows desktops seven through twelve')
    assert desk.state()['workspaces']['active'] == '1'
    press(previous_page)
    wait(lambda: page(0), 'moving back restores the first workspace page')
    press(next_page)
    wait(lambda: page(1), 'the second workspace page is reachable again')
    press(next_page)
    final_page = wait(lambda: page(2), 'the last workspace page shows desktop 16')
    assert next_page not in final_page['enabled'] and last in final_page['enabled']

    def overview():
        return desk.control.request('metrics')['overview']

    primary = desk.state()['outputs'][0]
    assert (primary['width'], primary['height'], primary['scale']) == (320, 240, 1)
    view = wait(overview, 'the workspace overview remains open on the 320 by 240 primary')
    card = next(row for row in view['slots'] if row['window'] == moved)
    targets = [row for row in view['workspace_targets'] if row['output'] == primary['name']]
    (desk.run/'compact-workspace-targets.json').write_text(json.dumps(targets, indent=2)+'\n')
    assert card['output'] == primary['name']
    assert card['width'] >= 56 and card['height'] >= 32, card
    assert [row['workspace'] for row in targets] == list(range(1, limit+1))
    assert len({row['y'] for row in targets}) == 2, targets
    assert all(row['width'] >= 28 and row['height'] >= 22
               and 0 <= row['x'] < row['x']+row['width'] <= primary['width']
               and row['y']+row['height'] <= card['y'] for row in targets), targets
    for y in {row['y'] for row in targets}:
        tiles = [row for row in targets if row['y'] == y]
        assert all(left['x']+left['width'] < right['x'] for left, right in zip(tiles, tiles[1:]))

    def center(rect):
        return rect['x']+rect['width']//2, rect['y']+rect['height']//2

    target = targets[-1]
    screenshot = 'compact-workspace-drop.png'
    unit = min(3, (target['width']-8)//7)
    x = target['x'] + (target['width']-7*unit)//2
    y = target['y'] + (target['height']-5*unit)//2

    def label_pixels():
        panel = next((row for row in desk.state()['windows'] if row.get('shell_panel') == 'overview'
                      and row['mapped'] and row['visible']), None)
        if not panel or panel['y'] >= primary['height']:
            return None
        image = capture(desk.session['display'], desk.session['xauthority'], desk.run/screenshot,
                        desk.session['host_window'])
        if image.getpixel((panel['x']+8, panel['y']+panel['height']//2))[0] < 180:
            return None
        pixels = [image.getpixel(point)[:3] for point in ((x+unit, y), (x+4*unit, y))]
        return pixels if all(pixel[0] >= 210 for pixel in pixels) else None

    digits = wait(label_pixels, 'both digits of workspace 16 are visible in the drop grid')
    desk.send('mousemove', *center(card), 'mousedown', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1, 'the physical drag begins')
    desk.send('mousemove', *center(target))
    drag = wait(lambda: drag if (drag := overview()['drag']) and drag['window'] == moved
                and drag['target'] == limit else None, 'the dragged window acquires workspace 16')
    assert overview()['create_workspace_targets'] == []
    desk.send('mouseup', 1)
    wait(lambda: any(row['id'] == moved and row['workspace'] == str(limit)
                     for row in desk.state()['windows']), 'dropping moves the original window to workspace 16')
    assert desk.state()['workspaces']['active'] == '1'
    record('the compact drop grid wraps, displays both digits and accepts a real drop on workspace 16',
           targets=targets, drag=drag, card=card, digits=digits, screenshot=screenshot)
    wait(lambda: page(2), 'moving a window preserves the current workspace page')
    desk.send('key', 'Page_Down', 'key', 'End')
    wait(lambda: keyboard_workspace(limit), 'keyboard navigation selects the original window’s destination')
    desk.send('key', 'Return')
    wait(lambda: not desk.state().get('overview') and desk.state()['workspaces']['active'] == str(limit)
         and any(row['id'] == moved and row['visible'] for row in desk.state()['windows']),
         'keyboard confirmation activates desktop 16 with the original window visible')
    desk.send('key', 'Super_L+F9')
    reopened = wait(lambda: page(2, active=limit), 'reopening lands on the current desktop page')
    record('the short panel pages through workspaces and reopens on the active workspace page',
           first=initial, last=final_page, reopened=reopened, caption=short_caption)

    def exact_selection():
        scene = overview() or {}
        slot = scene.get('selected_slot')
        return slot is not None and scene['slots'][slot]['window'] == moved

    try:
        wait(exact_selection, 'the original window is selected on Desktop 16')
    except AssertionError as error:
        state = desk.state()
        error.add_note(str(dict(scene=overview(), overview=state.get('overview'),
                                moved=next(row for row in state['windows'] if row['id'] == moved))))
        raise
    def choose_first_workspace():
        desk.send('key', 'Page_Up')
        wait(lambda: keyboard_workspace(limit - 1), 'Page Up selects the previous workspace from Desktop 16')
        desk.send('key', 'Home')
        wait(lambda: keyboard_workspace(1) and page(0, active=limit), 'Home selects Desktop 1 and reveals its page')

    try:
        choose_first_workspace()
    except AssertionError as error:
        error.add_note(str(dict(scene=overview(), overview=desk.state().get('overview'),
                                keys=desk.control.request('metrics').get('system_keys'))))
        raise
    desk.send('keydown', 'Shift_L', 'keydown', 'Return')
    try:
        wait(lambda: any(row['id'] == moved and row['workspace'] == '1' and not row['visible']
                         for row in desk.state()['windows']), 'Shift+Enter moves the original window to Desktop 1')
    finally:
        desk.send('keyup', 'Return', 'keyup', 'Shift_L')
    wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0,
         'the move chord releases without an extra action')
    view = desk.state()['overview']
    assert view['keyboard_workspace'] is None and view['selection'] is None
    assert desk.state()['workspaces']['active'] == str(limit)
    choose_first_workspace()
    desk.send('key', 'Return')
    wait(lambda: not desk.state().get('overview') and desk.state()['workspaces']['active'] == '1'
         and any(row['id'] == moved and row['visible'] for row in desk.state()['windows']),
         'the exact moved window is visible on Desktop 1 after following it')
    record('Shift+Enter moves the original window to a distant workspace without leaving the source desktop')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    compact = parser.add_mutually_exclusive_group()
    compact.add_argument('--compact-workspaces', action='store_true')
    compact.add_argument('--compact-application', action='store_true')
    compact.add_argument('--workspace-close', action='store_true')
    compact.add_argument('--background-workspace-close', action='store_true')
    compact.add_argument('--keyboard-workspace-close', action='store_true')
    compact.add_argument('--close-window', action='store_true')
    compact.add_argument('--display-move', action='store_true')
    parser.add_argument('--xwayland', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.xwayland and not args.display_move:
        parser.error('--xwayland requires --display-move')
    base = ROOT/'.local/verification'/f'overview-actions-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), *[ROOT/'shell'/name for name in ('OverviewStatus.qml', 'Shell.qml', 'main.py',
                                                               'menu_label.py', 'switcher_actions.py')],
               *[ROOT/'scripts'/name for name in ('verify-overview-accessibility.py', 'verify-window-overview.py',
                 'verify-session-profile.py', 'verify-shell-accessibility.py', 'validation_remote.py')],
               ROOT/'tests/clients/atspi_probe.py', *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, checks=[], remote=args.remote_input, compact=args.compact_workspaces,
                  workspace_close=args.workspace_close,
                  background_workspace_close=args.background_workspace_close,
                  keyboard_workspace_close=args.keyboard_workspace_close,
                  close_window=args.close_window,
                  display_move=args.display_move, window_backend='x11' if args.xwayland else 'wayland',
                  compact_application=args.compact_application, source_sha256={
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in references]
    profile = base/'profile'
    try:
        product, bundle, launch = ROOT, None, helpers.launch
        if args.installed_bundle:
            product, bundle, launch = helpers.installed_launch(*args.installed_bundle)
            result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        flags = ('--profile', bundle['profile'] if bundle else args.profile)
        if args.display_move:
            flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.5')
        if args.xwayland:
            flags += ('--with-x11',)
        if args.compact_workspaces:
            limit = 16
            journal = profile/'state/workspaces.json'
            SessionProfile(profile).close()
            journal.write_text(json.dumps(dict(version=1, ids=list(range(1, limit+1)), active=1, next=limit+1)))
            journal.chmod(0o600)
            flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
        with launch(run, home, profile, remote=args.remote_input, extra_args=flags,
                    demo=not (args.compact_workspaces or args.display_move),
                    extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (process, session):
            if bundle:
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/bundle['profile']/'luma-compositor')
                assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                a11y = Accessibility(session, run)
                try:
                    wait(lambda: a11y.request('locate'), 'native Qt AT-SPI registration')
                    if args.display_move:
                        exercise_display_move(desk, a11y, result['window_backend'], record)
                    elif args.compact_workspaces:
                        exercise_compact(desk, a11y, limit, record)
                    elif args.workspace_close:
                        exercise_close_workspace(desk, a11y, record)
                    elif args.background_workspace_close or args.keyboard_workspace_close:
                        exercise_close_background_workspace(desk, a11y, record, keyboard=args.keyboard_workspace_close)
                    elif args.close_window:
                        exercise_close_window(desk, a11y, record)
                    else:
                        exercise(desk, a11y, record, compact_application=args.compact_application)
                finally:
                    a11y.close()
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in references] == original
        record('the private session exits with the reference display intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
