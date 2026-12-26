#!/usr/bin/env python3
"""Verify group modality through actual XWayland window properties and input."""
import argparse
from contextlib import contextmanager, nullcontext
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile
import threading
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from validation_shell_supervision import presented_shell, send_owned
from x11_test_client import Event

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
STARTUP = runpy.run_path(str(ROOT/'tests/clients/x11_startup_probe.py'))


class ModalWindows(STARTUP['StartupWindows']):
    def __init__(self, display, authority):
        super().__init__(display, authority)
        self.x.XResizeWindow.argtypes = [C.c_void_p, C.c_ulong, C.c_uint, C.c_uint]
        self.x.XUnmapWindow.argtypes = [C.c_void_p, C.c_ulong]
        self.x.XSetTransientForHint.argtypes = [C.c_void_p, C.c_ulong, C.c_ulong]
        self.x.XDeleteProperty.argtypes = [C.c_void_p, C.c_ulong, C.c_ulong]
        self.state = self.x.XInternAtom(self.display, b'_NET_WM_STATE', 0)
        self.modal = self.x.XInternAtom(self.display, b'_NET_WM_STATE_MODAL', 0)
        self.atom = self.x.XInternAtom(self.display, b'ATOM', 0)
        self.transient = self.x.XInternAtom(self.display, b'WM_TRANSIENT_FOR', 0)

    def set_transient(self, window, parent):
        if parent is None:
            self.x.XDeleteProperty(self.display, window, self.transient)
        else:
            self.x.XSetTransientForHint(self.display, window, parent)
        self.x.XSync(self.display, 0)

    def set_modal(self, window, enabled):
        message = STARTUP['ClientMessage'](
            type=33, display=self.display, window=window, message_type=self.state,
            format=32, data=(C.c_long * 5)(int(enabled), self.modal, 0, 1, 0),
        )
        assert self.x.XSendEvent(self.display, self.root, 0, (1 << 19) | (1 << 20),
                                 C.cast(C.byref(message), C.POINTER(Event)))
        self.x.XSync(self.display, 0)

    def set_initial_modal(self, window):
        values = (C.c_ulong * 1)(self.modal)
        self.x.XChangeProperty(self.display, window, self.state, self.atom, 32, 0,
                               C.cast(values, C.c_char_p), len(values))
        self.x.XSync(self.display, 0)

    def unmap(self, window):
        self.x.XUnmapWindow(self.display, window)
        self.x.XSync(self.display, 0)

    def resize(self, window, width, height):
        self.x.XResizeWindow(self.display, window, width, height)
        self.x.XSync(self.display, 0)


def exercise(desk, client, result, record):
    leader = client.input_only()
    other_leader = client.input_only()

    def window(xid):
        return next((w for w in desk.state()['windows']
                     if w.get('x11_id') == xid and w['mapped'] and w['visible']
                     and w['buffer'] and w['x11_owner']), None)

    def mapped(title, group, *, connection=client, parent=None):
        xid = connection.create(title)
        connection.set_class(xid, 'modal-group-test', 'LumaModalGroupTest')
        connection.set_group(xid, group)
        if parent is not None:
            connection.set_transient(xid, parent)
        connection.map(xid)
        wait(lambda: window(xid), title+' mapped with its XRes owner')
        connection.resize(xid, 46, 38)
        wait(lambda: (w := window(xid)) and (w['width'], w['height']) == (46, 38), title+' resized')
        return xid

    first = mapped('First group member', leader)
    second = mapped('Second group member', leader)
    unrelated = mapped('Second window group', other_leader)
    dialog = mapped('Group modal dialog', leader)

    def blocked(xid, by):
        entry = window(xid)
        return bool(entry and entry['blocked_by'] == (window(by)['id'] if by else None))

    def blocked_as(*pairs):
        wait(lambda: all(blocked(xid, by) for xid, by in pairs), 'expected group modal route')

    def activate(xid, target):
        activate_window_menu(desk.control, desk.run, window(xid)['id'], desk.send,
                             expected_window_id=window(target)['id'])
        wait(lambda: window(target)['active'], 'activated actual target')

    def key_arrives(xid, character, *, connection=client):
        connection.keys(xid, character)
        desk.send('key', character)
        wait(lambda: connection.keys(xid, character), 'real X11 key reaches intended window')

    tool = mapped('Non-modal X11 tool', leader, parent=first)
    sibling = mapped('Independent X11 tool', leader, parent=first)
    tool_id, first_id = window(tool)['id'], window(first)['id']
    sibling_id = window(sibling)['id']
    activate(tool, tool)
    activate(sibling, sibling)

    def switcher():
        return desk.state()['switcher']

    def preview_tool(origin):
        desk.send('key', 'grave')
        preview = wait(lambda: model if (model := switcher())['active'] else None, 'real X11 window switcher')
        assert preview['mode'] == 'windows' and preview['selected'] == tool_id and window(origin)['active'], preview
        assert {row['window']: row['name'] for row in preview['entries']}[tool_id] == 'Non-modal X11 tool'
        return preview

    def close_selected(preview, xid, origin):
        selected = next(row for row in preview['entries'] if row['id'] == preview['selected'])
        assert selected['window'] == window(xid)['id'] and len(preview['entries']) >= 3
        client.destroy(xid)
        wait(lambda: not window(xid), 'the chosen X11 window disappears')
        evidence = dict(before=preview, retired=switcher(), origin=window(origin)['id'], xid=xid)
        result.setdefault('closed_selections', {})[preview['mode']] = evidence
        return evidence

    def check_released_selection(origin, evidence):
        wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0,
             'the original Super release reached the compositor')
        evidence['active_after_release'] = [row['id'] for row in desk.state()['windows'] if row['active']]
        assert evidence['active_after_release'] == [evidence['origin']] and not switcher()['active'], evidence
        key_arrives(origin, 'q')

    desk.send('keydown', 'Super_L')
    try:
        preview = preview_tool(sibling)
        client.set_modal(tool, True)
        blocked_as((first, tool))
        refreshed = wait(lambda: model if (model := switcher())['active']
                         and {entry['window'] for entry in model['entries']} == {first_id, sibling_id} else None,
                         'a newly modal X11 tool is removed from the open preview')
        assert refreshed['generation'] == preview['generation'] and refreshed['selected'] == first_id, refreshed
        assert window(sibling)['active']
    finally:
        desk.send('keyup', 'Super_L')
    wait(lambda: window(tool)['active'], 'confirmation follows the new parent modal route')
    key_arrives(tool, 'v')
    record('a live X11 modality change removes the independent entry and preserves the actual modal route')

    client.set_modal(tool, False)
    blocked_as((first, None))
    activate(first, first)
    desk.send('keydown', 'Super_L')
    try:
        preview_tool(first)
    finally:
        desk.send('keyup', 'Super_L')
    wait(lambda: window(tool)['active'], 'Super release activates the independent X11 tool')
    key_arrives(tool, 'z')
    activate(sibling, sibling)
    desk.send('keydown', 'Super_L')
    try:
        closed = close_selected(preview_tool(sibling), tool, sibling)
    finally:
        desk.send('keyup', 'Super_L')
    check_released_selection(sibling, closed)
    record('closing the selected X11 tool cannot use the original Super release to focus another window')
    client.destroy(sibling)
    record('the same X11 tool reappears as a selectable window after becoming non-modal')

    client.set_modal(dialog, True)
    wait(lambda: window(dialog)['modal_hint'], 'live group dialog modal state')
    blocked_as((first, dialog), (second, dialog), (unrelated, None))
    record('a parentless dialog blocks both members of its own window group')

    activate(first, dialog)
    point = window(second)
    desk.send('mousemove', point['x']+point['width']//2, point['y']+point['height']//2, 'click', 1)
    key_arrives(dialog, 'a')
    assert window(dialog)['active']
    activate(unrelated, unrelated)
    key_arrives(unrelated, 'b')
    record('blocked members cannot take keyboard focus and another group receives real input')

    activate(first, dialog)
    client.unmap(dialog)
    wait(lambda: not any(w.get('x11_id') == dialog for w in desk.state()['windows']),
         'the dialog withdraws after redirecting focus from the intended group member')
    active = [w['title'] for w in desk.state()['windows'] if w['active']]
    assert active == ['First group member'], active
    key_arrives(first, 'p')
    record('closing a parentless group dialog returns to the selected member even when another group was on top')
    client.set_initial_modal(dialog)
    client.map(dialog)
    wait(lambda: (w := window(dialog)) and w['active'], 'the group dialog remaps and receives focus again')

    other = ModalWindows(desk.session['xwayland_display'], desk.session['xwayland_authority'])
    try:
        separate = mapped('Separate X11 connection', other.input_only(), connection=other)
        owner, sibling = window(separate)['x11_owner'], window(first)['x11_owner']
        assert owner['pid'] == sibling['pid'] and owner['client_resource_base'] != sibling['client_resource_base']
        blocked_as((first, dialog), (separate, None))
        activate(separate, separate)
        key_arrives(separate, 'i', connection=other)
        record('an independent connection with the same PID and class keeps its input')
    finally:
        other.close()

    client.set_transient(dialog, first)
    blocked_as((first, dialog), (second, None), (unrelated, None))
    activate(second, second)
    key_arrives(second, 'd')
    record('an explicit transient parent limits modality to that parent')

    client.set_transient(dialog, client.root)
    blocked_as((first, dialog), (second, dialog), (unrelated, None))
    activate(first, dialog)
    key_arrives(dialog, 'c')
    record('the root-window transient form blocks the same verified group')

    nested = mapped('Explicit nested modal', leader, parent=dialog)
    client.set_modal(nested, True)
    blocked_as((first, nested), (second, nested), (dialog, nested), (nested, None))
    activate(first, nested)
    key_arrives(nested, 'j')
    client.destroy(nested)
    blocked_as((first, dialog), (second, dialog))
    record('an explicit modal child of the group dialog receives focus without a cycle')

    client.set_transient(dialog, None)
    blocked_as((first, dialog), (second, dialog))
    client.set_group(second, other_leader)
    blocked_as((first, dialog), (second, None))
    activate(second, second)
    key_arrives(second, 'e')
    client.set_group(second, leader)
    blocked_as((first, dialog), (second, dialog))
    wait(lambda: window(dialog)['active'], 'joining the blocked group retargets current focus')
    record('live WM_HINTS changes remove and restore blocking and retarget active members')

    client.set_modal(dialog, False)
    blocked_as((first, None), (second, None))
    activate(first, first)
    key_arrives(first, 'f')
    client.set_modal(dialog, True)
    blocked_as((first, dialog), (second, dialog))
    wait(lambda: window(dialog)['active'], 're-enabled modal acquires the already active group')
    record('removing the modal state releases all members and re-adding it restores blocking')

    activate(unrelated, unrelated)
    activate(first, dialog)
    activate(second, dialog)
    client.set_group(second, other_leader)
    blocked_as((first, dialog), (second, None))
    client.unmap(dialog)
    wait(lambda: not any(w.get('x11_id') == dialog for w in desk.state()['windows']),
         'the original dialog withdraws')
    blocked_as((first, None), (second, None))
    active = [w['title'] for w in desk.state()['windows'] if w['active']]
    assert active == ['Second window group'], active
    key_arrives(unrelated, 'l')
    record('moving the last selected member out of the group discards the old return target')
    client.set_group(second, leader)
    activate(first, first)
    key_arrives(first, 'k')
    client.set_initial_modal(dialog)
    client.map(dialog)
    wait(lambda: (w := window(dialog)) and w['modal_hint'], 'the remapped dialog starts modal')
    blocked_as((first, dialog), (second, dialog))
    wait(lambda: window(dialog)['active'], 'modal reacquires the active group on remap')
    record('a withdrawn dialog releases input and a remapped dialog reads its initial modal property')

    client.destroy(leader)
    blocked_as((first, None), (second, None))
    activate(second, second)
    key_arrives(second, 'g')
    record('destroying the unmapped InputOnly leader retires its group membership')

    client.set_group(first, other_leader)
    client.set_group(dialog, other_leader)
    blocked_as((first, dialog), (second, None), (unrelated, dialog))
    activate(second, second)
    activate(first, dialog)
    activate(unrelated, dialog)
    client.destroy(dialog)
    blocked_as((first, None), (unrelated, None))
    active = [w['title'] for w in desk.state()['windows'] if w['active']]
    assert active == ['Second window group'], active
    key_arrives(unrelated, 'h')
    record('destroying a group dialog restores the last selected member over an unrelated top window')

    origin = window(first)['id']
    target = window(unrelated)
    activate(first, first)
    desk.send('keydown', 'Super_L')
    try:
        desk.send('key', 'Tab')
        preview = wait(lambda: model if (model := switcher())['active'] else None, 'X11 application preview')
        entry = next(row for row in preview['entries'] if row['id'] == preview['selected'])
        assert (entry['application'], entry['window'], entry['name']) == (
            target['application'], target['id'], 'Second window group'), preview
        title = 'Live X11 title ' + '改' * 270
        subprocess.run(['xprop', '-id', str(unrelated), '-f', '_NET_WM_NAME', '8u', '-set', '_NET_WM_NAME', title],
                       env=dict(os.environ, DISPLAY=desk.session['xwayland_display'],
                                XAUTHORITY=desk.session['xwayland_authority']), capture_output=True, check=True, timeout=5)
        wait(lambda: window(unrelated)['title'] == title, 'the same X11 window publishes its new title')
        expected = title.encode()[:256].decode(errors='ignore')
        updated = wait(lambda: model if (model := switcher())['active']
                       and any(row['id'] == entry['id'] and row['name'] == expected for row in model['entries']) else None,
                       'the fallback application shows the bounded current title')
        assert updated['generation'] == preview['generation'] and updated['selected'] == entry['id']
        assert [row['id'] for row in updated['entries']] == [row['id'] for row in preview['entries']]
        assert window(first)['id'] == origin and window(first)['active']
        desk.send('key', 'Escape')
    finally:
        desk.send('keyup', 'Super_L')
    assert window(first)['active'] and window(unrelated)['id'] == target['id']
    record('a standalone XWayland application updates its fallback label and respects the UTF-8 byte limit')

    activate(second, second)
    activate(unrelated, unrelated)
    activate(first, first)
    desk.send('keydown', 'Super_L')
    try:
        desk.send('key', 'Tab')
        preview = wait(lambda: model if (model := switcher())['active'] else None, 'application preview before closing')
        closed = close_selected(preview, unrelated, first)
    finally:
        desk.send('keyup', 'Super_L')
    check_released_selection(first, closed)
    record('closing the selected X11 application cannot redirect the old release to a different application')


@contextmanager
def pause_xwayland(pid):
    fd = os.pidfd_open(pid)

    def resume():
        signal.pidfd_send_signal(fd, signal.SIGCONT)

    def stopped():
        return Path('/proc', str(pid), 'stat').read_text().rsplit(') ', 1)[1].split()[0] == 'T'

    # Resume even if an unexpected round trip blocks the test.
    watchdog = threading.Timer(12, resume)
    try:
        signal.pidfd_send_signal(fd, signal.SIGSTOP)
        watchdog.start()
        try:
            wait(stopped, 'the private XWayland server stops', 2)
            yield
            assert stopped(), 'XWayland resumed before the delayed checks finished'
        finally:
            resume()
            watchdog.cancel()
            watchdog.join()
    finally:
        os.close(fd)


def exercise_workspace_focus(desk, client, result, record, *, delayed=False, shell_recovery=False):
    create_workspace = runpy.run_path(str(ROOT/'scripts/verify-window-overview.py'))['create_workspace']
    leader = client.input_only()

    def window(xid):
        return next((row for row in desk.state()['windows'] if row.get('x11_id') == xid and row['mapped']), None)

    def create(title, parent=None):
        xid = client.create(title)
        client.set_group(xid, leader)
        if parent is not None:
            client.set_transient(xid, parent)
            client.set_initial_modal(xid)
        client.x.XSelectInput(client.display, xid, (1 << 21) | (1 << 17) | 1)
        client.map(xid)
        wait(lambda: (row := window(xid)) and row['visible'] and row['buffer'] and row['x11_owner'],
             title+' presents its original X11 window')
        return xid

    def active(xid, workspace):
        return desk.state()['workspaces']['active'] == workspace and (row := window(xid)) and row['active']

    def activate(xid, target=None):
        activate_window_menu(desk.control, desk.run, window(xid)['id'], desk.send,
                             expected_window_id=window(target or xid)['id'])
        wait(lambda: active(target or xid, '1'), 'the original X11 window takes focus')

    def observe():
        client.x.XSync(client.display, 0)
        kinds = {9: 'focus', 19: 'map', 2: 'key'}
        # The selected events share XAnyEvent's window header. For MapNotify
        # the event window is the mapped client itself (StructureNotifyMask).
        return [(kinds[event.type], event.key.window) for event in client.events()
                if event.type in kinds and not event.key.send_event]

    target = create('Restored X11 root')
    dialog = create('Restored X11 modal', target)
    nested = create('Restored X11 nested modal', dialog) if delayed or shell_recovery else None
    group = (target, dialog, nested) if nested else (target, dialog)
    focused_dialog = group[-1]
    saved = create('Saved focus on Desktop 1')
    origin = create('Origin on Desktop 2')
    activate(target, focused_dialog)
    activate(saved)
    activate(origin)
    create_workspace(desk, after_activation=window(origin)['id'])
    desk.send('key', 'Super_L+Left')
    wait(lambda: active(origin, '1'), 'the origin regains focus on its first desktop')
    desk.send('key', 'Super_L+Shift_L+Right')
    wait(lambda: active(saved, '1') and window(origin)['workspace'] == '2', 'moving the origin restores saved focus')
    client.x.XIconifyWindow.argtypes = [C.c_void_p, C.c_ulong, C.c_int]

    def minimize_group():
        assert client.x.XIconifyWindow(client.display, target, 0)
        client.x.XSync(client.display, 0)
        wait(lambda: all(window(xid)['minimized'] for xid in group) and active(saved, '1'),
             'the real ICCCM request minimizes the original modal tree and preserves saved focus')

    def send_to_original_desktop():
        desk.send('key', 'Super_L+Right')
        wait(lambda: active(origin, '2'), 'Desktop 2 focuses the original source')

    minimize_group()
    group_ids = {xid: window(xid)['id'] for xid in group}
    application = window(target)['application']
    send_to_original_desktop()
    observe()

    def choose():
        for _ in range(8):
            selected = desk.state()['switcher']['selected']
            desk.send('key', 'Tab')
            model = wait(lambda: value if (value := desk.state()['switcher'])['active']
                         and value['selected'] != selected else None, 'real application preview advances')
            entry = next(row for row in model['entries'] if row['id'] == model['selected'])
            if entry['application'] == application:
                assert entry['window'] in group_ids.values() and entry['minimized'], entry
                return model
        raise AssertionError('the minimized X11 group is absent from application cycling')

    def replace_shell(label, preview=None):
        def original_ready():
            current = presented_shell(desk.control, desk.run)
            if current is None or preview is None:
                return current
            view = current[2]['switcher_ui']
            return current if all(view[field] == preview[field]
                                  for field in ('active', 'generation', 'selected')) else None

        original, panels, _, old_generation = wait(original_ready, 'current Shell renders the expected view')
        old_pid = original['shell_pid']
        epoch = desk.control.epoch
        send_owned(old_pid, signal.SIGKILL)
        new, new_panels, ui, generation = wait(
            lambda: presented_shell(desk.control, desk.run, previous=old_pid),
            'replacement Shell presents its own Dock and menu bar', 8)
        assert new['shell_last_exit']['pid'] == old_pid and new['shell_last_exit']['exit_code'] == -signal.SIGKILL
        assert generation != old_generation and not ui['switcher_ui']['active']
        assert all(panels[role]['id'] != new_panels[role]['id'] for role in ('dock', 'menu_bar'))
        assert desk.control.epoch == epoch and new['compositor_pid'] == original['compositor_pid']
        assert new['xwayland_pid'] == original['xwayland_pid']
        observations = dict(old_pid=old_pid, new_pid=new['shell_pid'], old_generation=old_generation,
                            new_generation=generation, compositor_pid=new['compositor_pid'],
                            xwayland_pid=new['xwayland_pid'], epoch=epoch)
        result.setdefault('shell_replacements', {})[label] = observations
        return observations

    desk.send('keydown', 'Super_L')
    try:
        preview = choose()
        assert active(origin, '2') and all(window(xid)['minimized'] for xid in group)
        if shell_recovery:
            held_preview = replace_shell('unconfirmed_preview', preview)
            snapshot = desk.state()
            assert not snapshot['switcher']['active'] and snapshot['switcher']['generation'] == preview['generation']
            assert desk.control.request('metrics')['system_keys']['physical_keys'] == 1
            held_preview['retired_preview_generation'] = preview['generation']
        else:
            desk.send('key', 'Escape')
    finally:
        desk.send('keyup', 'Super_L')
    if shell_recovery:
        wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0,
             'the original Super release is drained')
    assert active(origin, '2') and not desk.state()['switcher']['active']
    assert not [event for event in observe() if event[0] in ('map', 'focus')]
    assert all(window(xid)['minimized'] for xid in group)
    if shell_recovery:
        desk.send('key', 'w')
        held_preview['key_events'] = wait(observe, 'fresh input reaches the original X11 window')
        assert held_preview['key_events'] == [('key', origin)], held_preview
        record('Shell replacement cancels an unconfirmed preview; the old release keeps the original focus')
    else:
        record('escaping the cross-desktop XWayland preview leaves the minimized modal group hidden and focus intact')

    events, phases = [], []
    details = dict(events=events, phases=phases, target_xid=target, dialog_xid=dialog, saved_xid=saved,
                   origin_xid=origin, target_window=group_ids[target], dialog_window=group_ids[dialog],
                   group_ids=group_ids, focused_dialog_xid=focused_dialog)
    result['cross_workspace_focus'] = details

    def pending():
        snapshot = desk.state()
        relevant = [row for row in snapshot['windows'] if row.get('x11_id') in group]
        if (snapshot['workspaces']['active'] == '1' and not snapshot['switcher']['active']
                and {row['id'] for row in relevant} == set(group_ids.values())
                and all(row['restoring'] and not row['visible'] and not row['active'] for row in relevant)):
            return dict(restoring=sorted(row['id'] for row in relevant),
                        active=[row['id'] for row in snapshot['windows'] if row['active']])

    def confirm_choice(previous, during_pause=None):
        desk.send('keydown', 'Super_L')
        held = True
        try:
            confirmed = choose()
            assert confirmed['generation'] > previous and active(origin, '2')
            pause = pause_xwayland(desk.session['xwayland_pid']) if during_pause else nullcontext()
            with pause:
                desk.send('keyup', 'Super_L')
                held = False
                if during_pause:
                    during_pause()
            return confirmed['generation']
        finally:
            if held:
                desk.send('keyup', 'Super_L')

    def type_while_pending():
        details['pending_before_key'] = wait(pending, 'the original X11 window group waits for remapping', 3)
        if shell_recovery:
            replace_shell('confirmed_restore')
            details['pending_after_shell_replacement'] = pending()
            assert details['pending_after_shell_replacement'] == details['pending_before_key'], details
        began = time.monotonic()
        desk.send('keydown', 'q')
        try:
            wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 1,
                 'Core observes the ordinary key while XWayland is still stopped', 2)
            if not shell_recovery:
                time.sleep(2)
        finally:
            desk.send('keyup', 'q')
        wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 0,
             'Core drains the key release before XWayland resumes', 2)
        details['pending_after_key'] = pending()
        details['pending_seconds'] = round(time.monotonic() - began, 3)
        assert details['pending_after_key'] and not details['pending_before_key']['active'] \
            and not details['pending_after_key']['active'], details

    generation = confirm_choice(preview['generation'], type_while_pending if delayed or shell_recovery else None)

    def restored():
        events.extend(observe())
        snapshot = desk.state()
        relevant = [row for row in snapshot['windows'] if row.get('x11_id') in group]
        phase = [dict(id=row['id'], restoring=row['restoring'], visible=row['visible'], active=row['active'])
                 for row in sorted(relevant, key=lambda row: row['id'])]
        if not phases or phase != phases[-1]:
            phases.append(phase)
        return (snapshot['workspaces']['active'] == '1'
                and {row['id'] for row in relevant} == set(group_ids.values())
                and all(row['buffer'] and row['visible'] and not row['minimized'] and not row['restoring'] for row in relevant)
                and any(row['id'] == group_ids[focused_dialog] and row['active'] for row in relevant)
                and ('focus', focused_dialog) in events)

    try:
        wait(restored, 'the original modal group appears and the dialog receives actual X11 focus', 6)
    except AssertionError:
        details['active_on_timeout'] = [row['id'] for row in desk.state()['windows'] if row['active']]
        raise
    assert [xid for kind, xid in events if kind == 'focus'] == [focused_dialog], details
    assert max(events.index(('map', xid)) for xid in group) < events.index(('focus', focused_dialog)), details
    if delayed or shell_recovery:
        assert not [event for event in events if event[0] == 'key'], details
        record('while the private XWayland server is stopped, the pending desktop does not accept stale typing')
    desk.send('key', 'q')
    keys = []

    def delivered():
        keys.extend(xid for kind, xid in observe() if kind == 'key')
        return keys

    assert wait(delivered, 'fresh input reaches the restored X11 dialog') == [focused_dialog], keys
    details['key_windows'] = keys
    record('confirming across desktops remaps the original XWayland modal group and focuses only its live dialog')
    if shell_recovery:
        record('a confirmed cross-desktop activation survives Shell replacement while XWayland waits for its buffer')
        activate(saved)
        minimize_group()
        observe()
        cancelled_action = dict(events=[])
        result['cancelled_dock_activation'] = cancelled_action
        with pause_xwayland(desk.session['xwayland_pid']):
            reply = activate_window_menu(desk.control, desk.run, group_ids[target], desk.send,
                                         wait_for_focus=False)
            assert reply['window_action']['action_state'] == 'deferred', reply
            cancelled_action['operation'] = reply['window_action']
            cancelled_action['pending'] = wait(pending, 'the old Shell action is pending during the stall', 3)
            replace_shell('deferred_dock_action')

        def remapped_without_dock_focus():
            cancelled_action['events'].extend(observe())
            return (all(('map', xid) in cancelled_action['events'] for xid in group)
                    and all((row := window(xid)) and row['id'] == group_ids[xid] and row['visible']
                            and row['buffer'] and not row['restoring'] and not row['active'] for xid in group))

        wait(remapped_without_dock_focus, 'the old Shell activation ends while the windows finish remapping')
        assert not any(kind == 'focus' and xid in group for kind, xid in cancelled_action['events']), cancelled_action
        activate(target, focused_dialog)
        record('an unfinished Dock action from the old Shell cannot activate the group after replacement')

    if delayed:
        activate(saved)
        minimize_group()
        send_to_original_desktop()
        observe()
        cancelled = {}
        result['superseded_restore'] = cancelled

        def change_desktop_while_pending():
            cancelled['pending'] = wait(pending, 'the original X11 window group starts its second restore', 3)
            send_to_original_desktop()
            cancelled['chosen_workspace'] = desk.state()['workspaces']['active']

        confirm_choice(generation, change_desktop_while_pending)
        cancelled['events'] = []

        def remapped_in_background():
            cancelled['events'].extend(observe())
            return (active(origin, '2')
                    and all((row := window(xid)) and row['workspace'] == '1' and not row['active']
                            and row['buffer'] and not row['minimized'] and not row['restoring']
                            for xid in group)
                    and all(('map', xid) in cancelled['events'] for xid in group)
                    and ('focus', origin) in cancelled['events'])

        wait(remapped_in_background, 'the same windows remap on Desktop 1 without taking focus from Desktop 2')
        desk.send('key', 'w')

        def chosen_input():
            cancelled['events'].extend(observe())
            return [xid for kind, xid in cancelled['events'] if kind == 'key']

        assert wait(chosen_input, 'fresh input reaches the window chosen during the stall') == [origin], cancelled
        assert [xid for kind, xid in cancelled['events'] if kind == 'focus'] == [origin], cancelled
        assert {xid: window(xid)['id'] for xid in group} == group_ids
        record('choosing the original desktop during the stall prevents a late restore from stealing focus')

        desk.send('key', 'Super_L+Left')
        wait(lambda: desk.state()['workspaces']['active'] == '1', 'return to the minimized group desktop')
        activate(saved)
        minimize_group()
        observe()
        destroyed = {}
        result['destroyed_restore'] = destroyed
        # Queue destruction while XWayland is stopped. Core still sees
        # the original roles and accepts only a deferred restore. XFlush
        # sends the requests without waiting for the stopped server.
        client.x.XFlush.argtypes = [C.c_void_p]
        with pause_xwayland(desk.session['xwayland_pid']):
            for xid in reversed(group):
                client.x.XDestroyWindow(client.display, xid)
            client.x.XFlush(client.display)
            reply = activate_window_menu(desk.control, desk.run, group_ids[target], desk.send,
                                         wait_for_focus=False)
            assert reply['window_action']['action_state'] == 'deferred', reply
            destroyed['pending'] = wait(pending, 'the original X11 group waits for a fresh buffer', 3)

        def retired():
            rows = desk.state()['windows']
            return all(row['id'] not in group_ids.values() and row.get('x11_id') not in group for row in rows)

        wait(retired, 'the destroyed group leaves the snapshot while restoring')
        destroyed['events'] = observe()
        # An X11 MapNotify alone does not establish a fresh Wayland buffer.
        assert not any(kind == 'focus' and xid in group for kind, xid in destroyed['events'])
        replacement = create('Restored X11 root')
        row = window(replacement)
        assert row['id'] not in group_ids.values() and not row['restoring'] and row['parent'] is None
        destroyed['replacement_id'] = row['id']
        activate(saved)
        observe()
        desk.send('key', 'e')
        assert wait(observe, 'fresh input after an interrupted X11 restore') == [('key', saved)]
        assert retired()
        record('destroying a restoring X11 group retires its pending activation and all original IDs')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--cross-workspace', action='store_true')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--delayed-restore', action='store_true',
                       help='pause the private XWayland server during cross-workspace confirmation')
    modes.add_argument('--shell-recovery', action='store_true',
                       help='replace the private Shell before and after cross-workspace confirmation')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'VERSION'))
    args = parser.parse_args()
    if args.delayed_restore and not args.cross_workspace:
        parser.error('--delayed-restore requires --cross-workspace')
    if args.shell_recovery and not args.cross_workspace:
        parser.error('--shell-recovery requires --cross-workspace')
    product_root = ROOT
    launch_options = {'extra_args': ('--with-x11', '--profile', args.profile)}
    bundle = None
    if args.installed_bundle:
        from releasectl import Releases

        store, version = args.installed_bundle
        releases = Releases(Path(store))
        product_root, bundle = releases.validate(version)
        launch_options = {
            'launcher': [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                         'launch', '--bundle', version, '--'],
            'extra_args': ('--with-x11',),
        }
        release_checks = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
    base = Path(tempfile.mkdtemp(prefix='x11-group-modal-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'live'
    home.mkdir(mode=0o700)
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    sources = ['scripts/verify-x11-group-modal.py', 'scripts/x11_test_client.py',
               'tests/clients/x11_startup_probe.py', 'dependencies/smithay/source.json',
               'dependencies/smithay/0030-x11-window-group-modality.patch',
               'crates/luma-compositor/src/modal.rs', 'crates/luma-compositor/src/xwayland.rs',
               'crates/luma-compositor/src/window_owners.rs', 'crates/luma-compositor/src/control.rs',
               'crates/luma-compositor/src/focus.rs', 'crates/luma-compositor/src/state.rs',
               'crates/luma-compositor/src/switcher.rs']
    if args.cross_workspace:
        sources += ['scripts/verify-window-overview.py', 'scripts/verify-session-profile.py',
                    'crates/luma-compositor/src/workspaces.rs', 'crates/luma-compositor/src/window_state.rs']
    if args.shell_recovery:
        sources.append('scripts/validation_shell_supervision.py')
    result = dict(passed=False, remote=args.remote_input, delayed_restore=args.delayed_restore,
                  shell_recovery=args.shell_recovery, checks=[], source_sha256={
        path: hashlib.sha256((product_root/path).read_bytes()).hexdigest() for path in sources})
    if bundle:
        result['installed_bundle'] = dict(name=version, commit=bundle['commit'], profile=bundle['profile'])
        result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        with SESSION['launch'](run, home, base/'profile', remote=args.remote_input, **launch_options) as (process, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            if bundle:
                release_checks['verify_compositor'](session, product_root, bundle)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                client = ModalWindows(session['xwayland_display'], session['xwayland_authority'])
                try:
                    desk = SESSION['Desktop'](run, session, control, remote)
                    if args.cross_workspace:
                        exercise_workspace_focus(desk, client, result, record, delayed=args.delayed_restore,
                                                 shell_recovery=args.shell_recovery)
                    else:
                        exercise(desk, client, result, record)
                finally:
                    client.close()
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in refs] == before
        record('isolated desktop exits with the reference display intact')
        if bundle:
            assert releases.validate(version) == (product_root, bundle)
            result['installed_bundle']['sealed_after_run'] = True
            record('the actual compositor came from the sealed archive and the installation passed revalidation')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
