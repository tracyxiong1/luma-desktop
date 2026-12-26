#!/usr/bin/env python3
"""Exercise reviewed desktop plans through the real Launcher input path."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import shlex
import signal
import tempfile
import time

from capture import capture
from control_client import ControlClient
from profile_record import read_private_json, write_private_json
from session_profile import SessionProfile
from validation import path_identity, verification_root, wait
from validation_remote import RemoteInput
from validation_shell_supervision import presented_shell, send_owned


ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def exercise(desk, record, short_output=None, history_path=None, notification_preference=None,
             lock_commands=None, *, desktop_steps=False, named_desktop_steps=False):
    send = desk.send

    def shell():
        return HELPERS['read'](desk.run/'shell-state.json')

    def state():
        return desk.state()['workspaces']

    def ui():
        return shell().get('switcher_ui', {}).get('catalog_actions', {})

    def panel(name):
        return next((window for window in desk.state()['windows']
                     if window.get('shell_panel') == name and window['visible']), None)

    def open_launcher():
        if not shell().get('catalog_popup_visible'):
            box = wait(lambda: shell().get('switcher_ui', {}).get('buttons', {}).get('launcher'),
                       'real Launcher button')
            desk.click(wait(lambda: panel('dock'), 'real Dock'), box)

        def search_ready():
            # A replacement Shell can publish visibility before the Launcher
            # delegates exist. Require both focus signals in the same snapshot.
            snapshot = shell()
            switcher = snapshot.get('switcher_ui', {})
            return (snapshot.get('catalog_popup_visible')
                    and switcher.get('catalog_actions', {}).get('search_focused')
                    and switcher.get('catalog_popup_native_focused'))

        wait(search_ready, 'Launcher search focus')

    def plan(status, steps, applied=0):
        def matching():
            view = shell().get('automation', {})
            return view if (view.get('status') == status and view['applied'] == applied
                            and [step['status'] for step in view['steps']] == steps) else None

        return wait(matching, f'plan {status}, {steps}, {applied} applied')

    def edit(text):
        open_launcher()
        send('key', 'ctrl+a', 'BackSpace')
        send('type', '--clearmodifiers', '--', '>> ' + text)
        wait(lambda: shell()['catalog_query'] == '>>', 'automation entry mode')

    def draft(*names):
        return wait(lambda: (view if (view := shell()['automation'])['status'] == 'draft'
                             and [row['name'] for row in view['steps']] == list(names) else None),
                    f'exact draft {names}')

    def launcher_click(name):
        # Changing the plan can resize the popup before the next press.
        def target():
            box = ui().get(name)
            return box if box and box.get('visible') and box.get('enabled') else None

        desk.click_panel_control('dock', target, f'Launcher {name} control', popup=True)

    def screenshot(name):
        time.sleep(.25)
        capture(desk.session['display'], desk.session['xauthority'], desk.run/(name+'.png'),
                desk.session['host_window'])

    def review(*statuses):
        send('key', 'Tab')
        wait(lambda: ui().get('review_focused'), 'native Review plan button focus')
        send('key', 'space')
        plan('ready', list(statuses))

    def step(operation, destination='', *, click=False):
        open_launcher()
        wait(lambda: ui().get('result', {}).get('visible') if ui().get('result') else False,
             'visible next step')
        previous = (shell()['system_actions']['last'] or {}).get('action_id')
        if click:
            launcher_click('result')
        else:
            send('key', 'Return')

        def accepted():
            reply = shell()['system_actions']['last'] or {}
            return (reply if reply.get('event') == 'reply' and reply.get('action_id') != previous
                    and reply.get('consumed') is True and reply.get('action_state') == 'applied'
                    and reply['action']['operation'] == operation
                    and reply['action'].get('workspace', '') == destination else None)

        return wait(accepted, f'actual accepted gesture for {operation}')

    def choose_desktop_action(label):
        wait(lambda: not desk.control.request('metrics')['shell_popup_geometry'],
             'the compositor has retired the previous Launcher popup')
        desk.click_panel_control('menu_bar', lambda: shell().get('top_panel', {}).get('desktop_button'),
                                 'real Desktops button')

        def positioned_action():
            menu = shell()['top_panel']['menu']
            if menu['native_focused'] and menu['page'] == 'desktops':
                return next((row['geometry'] for row in menu['actions'] if row['name'] == label
                             and row['visible'] and row['enabled']), None)

        desk.click_panel_control('menu_bar', positioned_action,
                                 f'{label} inside the presented menu bar popup', popup=True)

    notes = wait(lambda: desk.window('org.luma.Probe'), 'existing Notes window')
    if named_desktop_steps:
        workspace_names = runpy.run_path(str(ROOT/'scripts/verify-workspace-names.py'))
        edit('show desktop then switch to desktop "Spare"')
        ambiguous = wait(lambda: (view := shell()['automation'])['summary'].endswith('7, 8.') and view,
                         'duplicate names are reported with desktop numbers')
        assert not ambiguous['canReview'] and not shell()['filtered_catalog'] and state()['active'] == '1'
        edit('show desktop then switch to desktop "Unknown"')
        missing = wait(lambda: (view := shell()['automation'])['summary'] == 'Step 2 names an unavailable desktop.' and view,
                       'an unknown name makes the draft unavailable')
        assert not missing['canReview'] and not state()['desktop_shown']
        record('missing and duplicate desktop names cannot authorize any step')

        label = 'Review; then research'
        edit('switch to workspace "review; then research" then switch to desktop 1')
        draft(f'Switch to {label} (Desktop 4)', 'Switch to Desktop 1')
        review('Next', 'Pending')
        step('switch', '4', click=not desk.remote)
        plan('ready', ['Applied', 'Next'], 1)
        wait(lambda: state()['active'] == '4' and not shell()['catalog_popup_visible'], 'the named workspace is active')
        step('switch', '1')
        plan('completed', ['Applied', 'Applied'], 2)
        wait(lambda: state()['active'] == '1' and not shell()['catalog_popup_visible'], 'the numeric follow-up returns')
        assert desk.window('org.luma.Probe')['id'] == notes['id']
        record('one quoted desktop name containing separators composes with a numeric step')

        edit(f'switch to desktop 4 then switch to desktop "{label}"')
        draft('Switch to Desktop 4', f'Switch to {label} (Desktop 4)')
        review('Next', 'Pending')
        step('switch', '4')
        plan('ready', ['Applied', 'Next'], 1)
        wait(lambda: not shell()['catalog_popup_visible'], 'the first step closes its real Launcher popup')
        workspace_names['rename'](desk, 'Future review', 'Future review')
        rejected = plan('failed', ['Applied', 'Failed'], 1)
        assert 'reviewed desktop was renamed' in rejected['summary']
        workspace_names['choose'](desk, 'Switch to Spare')
        assert state()['active'] == '7'
        workspace_names['rename'](desk, label, label)
        workspace_names['choose'](desk, 'Switch to Home')
        assert state()['active'] == '1'
        open_launcher()
        before = shell()['system_actions']['last']
        send('key', 'Return')
        assert shell()['system_actions']['last'] == before and not shell()['filtered_catalog']
        assert state()['active'] == '1'
        record('renaming a reviewed target and reusing its former name cannot redirect the retained step')

        edit(f'switch to desktop "{label}"')
        draft(f'Switch to {label} (Desktop 7)')
        review('Next')
        step('switch', '7')
        plan('completed', ['Applied'], 1)
        assert state()['active'] == '7'
        record('editing and reviewing a fresh plan resolves the current holder of the desktop name')
        return

    if short_output is not None:
        output_size = (640, 480) if desk.remote else (320, 240)
        short_output['output'] = list(output_size)

        def resize(size):
            width, height = size
            if desk.remote:
                desk.remote.configure_output(width, height, 1)
            else:
                send('windowsize', '--sync', desk.session['host_window'], width, height)

            def presented():
                output, = desk.state()['outputs']
                return ((output['width'], output['height']) == size
                        and output['configuration_id'] == output['presented_configuration_id']
                        and shell().get('top_panel', {}).get('width') == width)

            wait(presented, f'the private output presents {size}')

        def in_popup(name, label, opening):
            def current():
                view = ui()
                box = view.get(name)
                popup = desk.control.request('metrics')['shell_popup_geometry']
                tray = panel('dock')
                if not (popup and tray and box and box['visible'] and box['enabled']
                        and view.get('opening') == opening):
                    return None
                x, y = tray['x'] + box['x'], tray['y'] + box['y']
                width = desk.state()['outputs'][0]['width']
                short_output[label] = dict(control=box, popup=popup, absolute=dict(x=x, y=y))
                if (popup['height'] == min(484, tray['y'] - 36)
                        and 0 <= popup['x'] < popup['x'] + popup['width'] <= width
                        and 28 <= popup['y'] < popup['y'] + popup['height'] <= tray['y']
                        and popup['x'] <= x < x + box['width'] <= popup['x'] + popup['width']
                        and popup['y'] <= y < y + box['height'] <= popup['y'] + popup['height']
                        and (name != 'result' or view['result_in_view'])):
                    return box

            return wait(current, f'{name} is fully visible inside the same plan popup')

        def preview_contains(index, label):
            def current():
                preview = ui().get('plan_preview')
                if preview and index in preview['visible_steps']:
                    short_output[label] = preview
                    return preview

            return wait(current, f'preview row {index + 1} is fully visible')

        resize((1280, 800))
        edit('switch to desktop 4 then switch to desktop 1 then show desktop then restore windows'
             ' then switch to desktop 7 then switch to desktop 1')
        draft('Switch to Desktop 4', 'Switch to Desktop 1', 'Show Desktop',
              'Restore Windows', 'Switch to Desktop 7', 'Switch to Desktop 1')
        opening = ui()['opening']
        in_popup('review', 'review_wide', opening)
        resize(output_size)
        in_popup('review', 'review_short', opening)
        review('Next', *(['Pending'] * 5))
        in_popup('result', 'first_action', opening)
        in_popup('cancel_plan', 'first_cancel', opening)
        record('a six-step plan keeps Review, Run step and Cancel inside the resized popup')

        preview_contains(0, 'preview_start')
        send('key', *(['Page_Down'] * 6))
        preview_contains(5, 'preview_end')
        send('key', *(['Page_Up'] * 6))
        preview_contains(0, 'preview_return')
        assert ui()['search_focused'] and ui()['opening'] == opening and state()['active'] == '1'
        record('paging the preview from the search field reaches the last and first steps without running them')
        if not desk.remote:
            screenshot('short-reviewed-plan')

        step('switch', '4', click=True)
        plan('ready', ['Applied', 'Next'] + ['Pending'] * 4, 1)
        wait(lambda: state()['active'] == '4' and not shell()['catalog_popup_visible'],
             'resized plan executes only its first individually confirmed step')
        open_launcher()
        opening = ui()['opening']
        preview_contains(1, 'preview_next')
        in_popup('result', 'next_action', opening)
        resize((1280, 800))
        resize(output_size)
        in_popup('result', 'next_action_after_resize', opening)
        preview_contains(1, 'preview_after_resize')
        in_popup('cancel_plan', 'next_cancel', opening)
        launcher_click('cancel_plan')
        plan('canceled', ['Applied'] + ['Canceled'] * 5, 1)
        preview_contains(0, 'preview_canceled_applied')
        send('key', 'Return')
        assert state()['active'] == '4' and not shell()['filtered_catalog']
        if not desk.remote:
            screenshot('short-canceled-plan')
        record('resizing preserves the next step and cancel leaves the applied workspace switch intact')
        return

    if desktop_steps:
        original_ids = [item['id'] for item in state()['entries']]
        assert state()['limit'] - len(original_ids) == 2
        edit('create a new desktop then switch to desktop 1')
        draft('Create Desktop', 'Switch to Desktop 1')
        review('Next', 'Pending')
        assert len(state()['entries']) == len(original_ids) and state()['active'] == '1'
        step('create', click=True)
        plan('ready', ['Applied', 'Next'], 1)
        wait(lambda: state()['active'] == '20' and not shell()['catalog_popup_visible'],
             'actual create action opens the next available desktop')
        assert [entry['id'] for entry in state()['entries']] == [*original_ids, '20']
        step('switch', '1')
        plan('completed', ['Applied', 'Applied'], 2)
        wait(lambda: state()['active'] == '1' and not shell()['catalog_popup_visible'],
             'fresh confirmation returns to the original desktop')
        assert desk.window('org.luma.Probe')['id'] == notes['id']
        record('creating and leaving a new desktop require independent confirmations and preserve the original window')

        edit('create desktop then create workspace')
        view = draft('Create Desktop', 'Create Desktop')
        assert not view['canReview'] and view['summary'] == 'The desktop limit would be exceeded.'
        previous = shell()['system_actions']['last']
        send('key', 'Return')
        assert shell()['system_actions']['last'] == previous and len(state()['entries']) == 15
        record('review checks the total number of requested creations against the remaining capacity')

        edit('switch to desktop 4 then new workspace then switch to desktop 1')
        draft('Switch to Desktop 4', 'Create Desktop', 'Switch to Desktop 1')
        review('Next', 'Pending', 'Pending')
        step('switch', '4')
        plan('ready', ['Applied', 'Next', 'Pending'], 1)
        wait(lambda: state()['active'] == '4' and not shell()['catalog_popup_visible'],
             'the original plan applies just the workspace switch')
        choose_desktop_action('New Desktop')
        wait(lambda: state()['active'] == '21' and len(state()['entries']) == state()['limit'],
             'an independent menu action takes the final available desktop')
        view = plan('failed', ['Applied', 'Failed', 'Not run'], 1)
        assert 'The desktop limit would be exceeded.' in view['summary']
        open_launcher()
        previous = shell()['system_actions']['last']
        send('key', 'Return')
        assert shell()['system_actions']['last'] == previous and state()['active'] == '21'
        assert not shell()['filtered_catalog']
        record('when a separate input fills capacity the planned creation fails and later steps remain unexecuted')
        return

    if lock_commands is not None:
        assert desk.state()['session_lock_available']
        edit('switch to desktop 4 then lock screen then switch to desktop 1')
        draft('Switch to Desktop 4', 'Lock Screen', 'Switch to Desktop 1')
        send('key', 'Return')
        assert not shell()['system_actions']['last'] and state()['active'] == '1'
        review('Next', 'Pending', 'Pending')
        assert desk.control.request('metrics')['session_lock'] == 'unlocked'

        step('switch', '4', click=True)
        wait(lambda: state()['active'] == '4' and not shell()['catalog_popup_visible'], 'separate workspace confirmation')
        plan('ready', ['Applied', 'Next', 'Pending'], 1)
        assert not (lock_commands/'locked').exists()
        record('review and the first workspace confirmation leave the session unlocked')

        open_launcher()
        if desk.remote:
            send('key', 'Return')
        else:
            Accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
            actor = Accessibility(desk.session, desk.run)
            try:
                actor.press('Lock Screen', 'list item')
            finally:
                actor.close()

        def locked_by_plan():
            reply = shell()['system_actions']['last'] or {}
            if (reply.get('action') == {'type': 'lock_session', 'source': 'launcher'}
                    and reply.get('action_state') == 'applied' and reply.get('consumed') is True
                    and not shell()['catalog_popup_visible']):
                return reply

        reply = wait(locked_by_plan, 'authenticated lock action closes the original Launcher')
        assert reply['actor'] == ('input' if desk.remote else 'native_accessibility')

        def protected():
            metrics = desk.control.request('metrics')
            return metrics['session_lock'] == 'locked' and not metrics['presented_windows']

        wait(protected, 'real lock protects the desktop presentation')
        session = desk.session
        black = ((0, 0),) * 3
        wait(lambda: capture(session['display'], session['xauthority'], desk.run/'plan-protected.png',
                             session['host_window']).getextrema() == black, 'actual protected output is black')
        (lock_commands/'draw').touch()
        wait(lambda: (lock_commands/'painted').exists() and (lock_commands/'keyboard').exists(),
             'lock surface is drawn and receives keyboard input')
        send('key', 'z', 'Return')
        wait(lambda: (lock_commands/'rejected').exists(), 'incorrect fixture input cannot unlock')
        assert protected() and state()['active'] == '4'
        plan('ready', ['Applied', 'Applied', 'Next'], 2)
        assert shell()['system_actions']['last'] == reply
        record('the lock step protects output and a rejected unlock leaves the later workspace step pending')

        send('key', 'a', 'Return')
        wait(lambda: desk.control.request('metrics')['session_lock'] == 'unlocked', 'fixture unlock restores the desktop')
        assert state()['active'] == '4' and shell()['system_actions']['last'] == reply
        open_launcher()
        plan('ready', ['Applied', 'Applied', 'Next'], 2)
        step('switch', '1')
        plan('completed', ['Applied', 'Applied', 'Applied'], 3)
        wait(lambda: state()['active'] == '1' and not shell()['catalog_popup_visible'], 'fresh confirmation resumes the plan')
        assert desk.window('org.luma.Probe')['id'] == notes['id']
        record('unlock restores the reviewed plan and only a fresh confirmation switches to the original editor')
        return

    if notification_preference is not None:
        def quiet_enabled():
            return shell()['top_panel']['notification_center']['quiet']

        def confirm_quiet(value, expected='applied', *, click=False):
            open_launcher()
            action = shell()['system_actions']['last'] or {}
            if click:
                launcher_click('result')
            else:
                send('key', 'Return')

            def acknowledged():
                reply = shell()['system_actions']['last'] or {}
                return (reply.get('action_id') != action.get('action_id')
                        and reply.get('notification_status') == expected
                        and quiet_enabled() is value and reply)

            reply = wait(acknowledged, f'notification service returns {expected} for Quiet={value}')
            assert reply['consumed'] and reply['actor'] == 'input'
            assert reply['action_state'] == 'submitted'
            assert reply['action'] == {'type': 'notification_quiet', 'enabled': value}

        edit('turn on do not disturb then switch to desktop 4 then turn off do not disturb')
        draft('Turn On Do Not Disturb', 'Switch to Desktop 4', 'Turn Off Do Not Disturb')
        review('Next', 'Pending', 'Pending')
        assert quiet_enabled() is False and not notification_preference.exists() and state()['active'] == '1'
        record('review lists explicit notification settings and leaves the preference and workspace untouched')

        confirm_quiet(True)
        plan('ready', ['Applied', 'Next', 'Pending'], 1)
        assert notification_preference.read_bytes() == b'1\n' and state()['active'] == '1'
        step('switch', '4', click=True)
        wait(lambda: not shell()['catalog_popup_visible'] and state()['active'] == '4', 'separate workspace confirmation')
        plan('ready', ['Applied', 'Applied', 'Next'], 2)
        assert quiet_enabled() is True
        confirm_quiet(False, click=True)
        plan('completed', ['Applied', 'Applied', 'Applied'], 3)
        assert notification_preference.read_bytes() == b'0\n' and state()['active'] == '4'
        record('two notification acknowledgments and a separate workspace receipt complete the mixed plan')

        launcher_click('search')
        edit('disable do not disturb')
        draft('Turn Off Do Not Disturb')
        review('Next')
        inode = notification_preference.stat().st_ino
        confirm_quiet(False, 'unchanged')
        plan('completed', ['Applied'], 1)
        assert notification_preference.stat().st_ino == inode
        record('confirming an existing setting completes the step without rewriting the saved value')

        # Obstruct only the private test profile, so the broker can apply a
        # session change while reporting that the preference could not be saved.
        notification_preference.unlink()
        notification_preference.mkdir()
        try:
            edit('enable do not disturb then switch to desktop 1')
            draft('Turn On Do Not Disturb', 'Switch to Desktop 1')
            review('Next', 'Pending')
            confirm_quiet(True, 'save_failed')
            view = plan('failed', ['Failed', 'Not run'])
            assert 'Could not save the preference' in view['summary']
            before = shell()['system_actions']['last']
            send('key', 'Return')
            assert state()['active'] == '4' and not shell()['filtered_catalog']
            assert shell()['system_actions']['last'] == before
        finally:
            notification_preference.rmdir()
        record('a notification save failure reports the actual outcome and blocks the later workspace step')
        return

    prev = shell()['system_actions']['last']
    edit('show desktop then run an unknown command')
    wait(lambda: shell()['automation']['summary'] == 'Step 2 could not be interpreted.', 'invalid draft feedback')
    send('key', 'Return')
    assert not shell()['filtered_catalog'] and shell()['system_actions']['last'] == prev
    assert not state()['desktop_shown']
    record('an unsupported instruction invalidates the whole draft and submits nothing')

    if not desk.state()['session_lock_available']:
        edit('show desktop then lock screen')
        view = draft('Show Desktop', 'Lock Screen')
        assert not view['canReview'] and view['summary'] == 'Lock Screen is unavailable.'
        send('key', 'Return')
        assert not state()['desktop_shown'] and shell()['system_actions']['last'] == prev
        record('without a configured locker the reviewed plan cannot start or apply an earlier step')

    edit('show desktop then switch to desktop 99')
    view = draft('Show Desktop', 'Switch to Desktop 99')
    assert not view['canReview'] and 'Desktop 99 is unavailable' in view['summary']
    edit('show desktop, then restore windows')
    draft('Show Desktop', 'Restore Windows')
    send('key', 'Return')
    assert shell()['system_actions']['last'] == prev and not state()['desktop_shown']
    record('fixing the draft updates both reviewed steps and preview alone cannot change the desktop')

    review('Next', 'Pending')
    assert not state()['desktop_shown']
    send('keydown', 'Return')
    try:
        wait(lambda: shell()['system_actions']['pending'] == 1, 'original real key press')
        edit('switch to desktop 4 then switch to desktop 1')
        draft('Switch to Desktop 4', 'Switch to Desktop 1')
        wait(lambda: shell()['system_actions']['pending'] == 0, 'draft edit invalidates the original press')
    finally:
        send('keyup', 'Return')
    assert not state()['desktop_shown'] and state()['active'] == '1'
    record('editing while confirmation is held invalidates its original gesture and review')

    screenshot('editable-draft')
    launcher_click('review')
    plan('ready', ['Next', 'Pending'])
    screenshot('reviewed-plan')
    step('switch', '4', click=True)
    plan('ready', ['Applied', 'Next'], 1)
    wait(lambda: state()['active'] == '4' and not shell()['catalog_popup_visible'],
         'first confirmation switches only to its selected workspace')
    step('switch', '1')
    plan('completed', ['Applied', 'Applied'], 2)
    wait(lambda: state()['active'] == '1' and not shell()['catalog_popup_visible'],
         'fresh confirmation applies the second step')
    assert desk.window('org.luma.Probe')['id'] == notes['id']
    record('two pointer and keyboard confirmations apply exactly two independently authorized workspace switches')

    edit('show desktop then restore windows')
    draft('Show Desktop', 'Restore Windows')
    review('Next', 'Pending')
    step('show_desktop')
    plan('ready', ['Applied', 'Next'], 1)
    wait(lambda: state()['desktop_shown'] and not shell()['catalog_popup_visible'], 'original desktop gets shown')
    open_launcher()
    launcher_click('cancel_plan')
    plan('canceled', ['Applied', 'Canceled'], 1)
    send('key', 'Return')
    assert state()['desktop_shown'] and not shell()['filtered_catalog']
    send('key', 'Escape', 'Super_L+d')
    wait(lambda: not state()['desktop_shown'] and not shell()['catalog_popup_visible']
         and not desk.control.request('metrics')['shell_popup_geometry'],
         'normal Show Desktop shortcut restores windows and the previous Launcher closes')
    record('canceling the remaining work preserves the applied step and removes execution controls')

    edit('switch to desktop 4 then switch to desktop 7 then restore windows')
    draft('Switch to Desktop 4', 'Switch to Desktop 7', 'Restore Windows')
    review('Next', 'Pending', 'Pending')
    step('switch', '4')
    plan('ready', ['Applied', 'Next', 'Pending'], 1)
    wait(lambda: state()['active'] == '4' and not shell()['catalog_popup_visible'], 'first desktop switch applies')

    choose_desktop_action('Switch to Desktop 7')
    wait(lambda: state()['active'] == '7', 'third workspace becomes active')
    workspace_names = runpy.run_path(str(ROOT/'scripts/verify-workspace-names.py'))
    workspace_names['choose'](desk, 'Close current Desktop')
    wait(lambda: all(row['id'] != '7' for row in state()['entries']), 'desktop 7 has been closed')
    view = plan('failed', ['Applied', 'Failed', 'Not run'], 1)
    assert 'Desktop 7 was closed.' in view['summary']
    open_launcher()
    prev = shell()['system_actions']['last']
    send('key', 'Return')
    assert shell()['system_actions']['last'] == prev and not shell()['filtered_catalog']
    record('closing the next target marks the partly completed plan failed and leaves later work unexecuted')

    if history_path is None:
        return
    destination = '4' if state()['active'] == '1' else '1'
    edit(f'switch to desktop {destination} then show desktop then restore windows')
    draft(f'Switch to Desktop {destination}', 'Show Desktop', 'Restore Windows')
    review('Next', 'Pending', 'Pending')
    step('switch', destination)
    plan('ready', ['Applied', 'Next', 'Pending'], 1)
    wait(lambda: state()['active'] == destination and not shell()['catalog_popup_visible'],
         'the switch is applied before Shell interruption')
    snapshot = read_private_json(history_path, 128 * 1024)
    assert [entry['status'] for entry in snapshot['entries']] == [
        'ready', 'failed', 'canceled', 'completed', 'canceled']
    assert [entry['applied'] for entry in snapshot['entries']] == [1, 1, 1, 2, 0]
    assert all(set(entry) == {'status', 'applied', 'steps', 'time', 'error'} for entry in snapshot['entries'])
    original, _, _, generation = wait(lambda: presented_shell(desk.control, desk.run), 'current Shell is presented')
    old_pid, epoch = original['shell_pid'], desk.control.epoch
    send_owned(old_pid, signal.SIGKILL)
    current, _, _, new_generation = wait(lambda: presented_shell(desk.control, desk.run, previous=old_pid),
                                         'supervisor presents a new Shell without replacing the compositor')
    assert new_generation > generation and desk.control.epoch == epoch
    assert current['shell_last_exit']['pid'] == old_pid
    assert current['shell_last_exit']['exit_code'] == -signal.SIGKILL
    assert desk.window('org.luma.Probe')['id'] == notes['id']
    record('applied outcomes are committed before an actual Shell kill and the original app survives replacement')

    def history(status, index, *statuses):
        view = plan('history', list(statuses), statuses.count('Applied'))
        assert (view['historyStatus'], view['historyIndex'], view['historyCount']) == (status, index, 5)
        return view

    edit('')
    history('interrupted', 0, 'Applied', 'Interrupted', 'Not run')
    prev = shell()['system_actions']['last']
    send('key', 'Return')
    assert shell()['system_actions']['last'] == prev and not shell()['filtered_catalog']
    assert state()['active'] == destination and not state()['desktop_shown']
    record('history recovers partial progress after a kill and Enter does not resubmit any step')

    width, height = (640, 480) if desk.remote else (320, 240)
    if desk.remote:
        desk.remote.configure_output(width, height, 1)
    else:
        send('windowsize', '--sync', desk.session['host_window'], width, height)

    def narrow_history():
        output, = desk.state()['outputs']
        tray = panel('dock')
        popup = desk.control.request('metrics')['shell_popup_geometry']
        button = ui().get('older_plan')
        if not (tray and popup and button and button['visible'] and button['enabled']):
            return False
        x, y = tray['x'] + button['x'], tray['y'] + button['y']
        return ((output['width'], output['height']) == (width, height)
                and output['configuration_id'] == output['presented_configuration_id']
                and popup['x'] <= x < x + button['width'] <= popup['x'] + popup['width']
                and popup['y'] <= y < y + button['height'] <= popup['y'] + popup['height'])

    try:
        wait(narrow_history, 'the history navigation stays within the short Launcher popup')
    except AssertionError:
        tray = panel('dock') or {}
        evidence = dict(output=desk.state()['outputs'], popup=desk.control.request('metrics')['shell_popup_geometry'],
                        dock={k: tray.get(k) for k in ('x', 'y', 'width', 'height', 'geometry_offset')},
                        button=ui().get('older_plan'), visible=shell().get('catalog_popup_visible'))
        (desk.run/'history-layout.json').write_text(json.dumps(evidence, indent=2)+'\n')
        screenshot('history-layout')
        raise
    send('key', 'Tab')
    wait(lambda: ui().get('older_plan_focused'), 'Tab focuses Older plan')
    send('key', 'space')
    view = history('failed', 1, 'Applied', 'Failed', 'Not run')
    assert 'Desktop 7 was closed.' in view['summary']
    launcher_click('older_plan')
    history('canceled', 2, 'Applied', 'Canceled')
    launcher_click('older_plan')
    history('completed', 3, 'Applied', 'Applied')
    launcher_click('newer_plan')
    history('canceled', 2, 'Applied', 'Canceled')
    assert shell()['system_actions']['last'] == prev and not shell()['filtered_catalog']
    record('keyboard and pointer browse saved failures, cancellations and completions in the short popup')

    launcher_click('search')
    edit('restore windows')
    view = draft('Restore Windows')
    assert view['canReview'] and read_private_json(history_path, 128 * 1024) == snapshot
    record('entering a new draft after browsing leaves the saved history intact')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--short-output', action='store_true')
    modes.add_argument('--history', action='store_true', help='verify persisted history after replacing the real Shell')
    modes.add_argument('--notification-steps', action='store_true', help='verify plans that set Do Not Disturb')
    modes.add_argument('--lock-steps', action='store_true', help='verify a mixed plan through actual lock and unlock')
    modes.add_argument('--desktop-steps', action='store_true', help='verify creation and changed workspace capacity')
    modes.add_argument('--named-desktop-steps', action='store_true', help='verify quoted names and reviewed workspace identity')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='automation-', dir=verification_root(ROOT)))
    home, run, profile = base/'home', base/'session', base/'profile'
    home.mkdir(mode=0o700)
    storage = SessionProfile(profile)
    ids = [1, 4, 7]
    if args.desktop_steps:
        ids.extend(range(8, 19))
    if args.named_desktop_steps:
        ids.append(8)
        write_private_json(profile/'state/workspace-names.json',
                           dict(version=1, names={'1': 'Home', '4': 'Review; then research', '7': 'Spare', '8': 'Spare'}))
    next_id = ids[-1] + 1 if not args.desktop_steps else 20
    (profile/'state/workspaces.json').write_text(json.dumps({'version': 1, 'ids': ids, 'active': 1, 'next': next_id}))
    storage.close()
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    drivers = [str(Path(__file__).resolve().relative_to(ROOT)), 'scripts/verify-session-profile.py',
               'scripts/validation.py', 'scripts/validation_shell_supervision.py', 'scripts/validation_remote.py']
    runtime = ['shell/' + name for name in (
        'automation.py', 'system_actions.py', 'main.py', 'Shell.qml', 'workspace_actions.py',
        'launch_owners.py', 'switcher_actions.py', 'catalog_search.py', 'notifications.py')]
    runtime.extend(('scripts/notification_service.py', 'scripts/profile_record.py',
                    'crates/luma-compositor/src/shell_actions.rs', 'crates/luma-compositor/src/workspaces.rs'))
    if args.lock_steps:
        drivers.extend(('scripts/verify-session-lock.py', 'tests/clients/session-lock.c',
                        'scripts/verify-shell-accessibility.py', 'tests/clients/atspi_probe.py'))
        runtime.extend(('scripts/run-session.py', 'crates/luma-compositor/src/session_lock.rs'))
    result = dict(passed=False, remote=args.remote_input, checks=[], short_output={} if args.short_output else None)

    def record(check):
        result['checks'].append(check)
        print(check, flush=True)

    try:
        product, bundle, launch = ROOT, None, HELPERS['launch']
        if args.installed_bundle:
            product, bundle, launch = HELPERS['installed_launch'](*args.installed_bundle)
            result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        # When testing a sealed release, only the verification drivers come from this checkout.
        result['source_sha256'] = {name: hashlib.sha256((base_dir/name).read_bytes()).hexdigest()
                                   for base_dir, files in ((ROOT, drivers), (product, runtime)) for name in files}
        flags = ['--profile', bundle['profile'] if bundle else args.profile]
        lock_commands = None
        if args.lock_steps:
            fixture = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
            binary, _ = fixture['build_fixture'](base)
            lock_commands = base/'lock-commands'
            lock_commands.mkdir(mode=0o700)
            wrapper = base/'locker'
            wrapper.write_text('#!/bin/sh\nexec ' + shlex.join([str(binary), str(lock_commands)]) + '\n')
            wrapper.chmod(0o700)
            flags.extend(['--session-locker', str(wrapper)])
        environment = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'} if args.lock_steps and not args.remote_input else None
        with launch(run, home, profile, remote=args.remote_input, extra_args=flags, extra_env=environment) as (process, session):
            if bundle:
                assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/bundle['profile']/'luma-compositor')
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    if remote and args.named_desktop_steps:
                        configured = remote.configure_output(960, 720, 1.5)
                        wait(lambda: (output := control.state()['state']['outputs'][0])['scale'] == 1.5
                             and output['presented_configuration_id'] == configured['configuration_id'],
                             'the authenticated Launcher is presented at 1.5×')
                    history = profile/'state/automation-history.json' if args.history else None
                    preference = profile/'config/luma/notification-quiet' if args.notification_steps else None
                    exercise(HELPERS['Desktop'](run, session, control, remote),
                             record, result['short_output'], history, preference, lock_commands,
                             desktop_steps=args.desktop_steps, named_desktop_steps=args.named_desktop_steps)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in refs] == before
        record('the real isolated session retires with the reference display untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
