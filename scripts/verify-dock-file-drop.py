#!/usr/bin/env python3
"""Drop real Wayland or XWayland file drags onto the Dock."""
import argparse
from contextlib import ExitStack, closing
import importlib.util
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import signal
import subprocess
import sys
import time
from urllib.parse import unquote

from PIL import Image, ImageChops

from application_content import FOLDER_HANDLER
from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from profile_record import read_private_json, write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, trash_monitor_sources, verification_root, wait
from validation_dock import activate_window_menu, dock_drop_timeout
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('document_validation', ROOT/'scripts/verify-document-recovery.py')
documents = importlib.util.module_from_spec(spec)
spec.loader.exec_module(documents)
application, helpers = documents.recovery, documents.helpers
THUMBNAIL_APP = 'org.luma.DockThumbnailProbe'
NO_FILE_MIME = 'org.luma.DockNoFileMime.desktop'
NO_FILE_ARGUMENT = 'org.luma.DockNoFileArgument.desktop'
TRASH = 'trash'


def crossing_observation(log, enter_atom):
    """Report what the XWM saw. A message alone does not prove a valid offer."""
    retired = re.findall(r'retired XDND import id=(\d+) released=(\w+) dropped=(\w+) delivered=(\w+)', log)
    evidence = dict(retired_targets=len(retired), enter_observed=None, validated_enter_observed=None)
    if len(retired) != 1:
        return evidence
    target, released, dropped, delivered = retired[0]
    messages = re.findall(rf'received XDND client message id={target} operation=(\d+) entered=(\w+)', log)
    evidence.update(target=int(target), released=released == 'true', dropped=dropped == 'true',
                    delivered=delivered == 'true', operations=[int(op) for op, _ in messages],
                    accepted_status=f'sending XdndStatus id={target} accept=true' in log)
    if enter_atom:
        evidence['enter_observed'] = enter_atom in evidence['operations']
    if any(entered == 'true' for _, entered in messages) or f'Wayland XDND offer negotiated id={target} ' in log:
        evidence['validated_enter_observed'] = True
    return evidence


def check_unread_refusal(log, generation, control):
    offer = crossing_observation(log, None)
    assert all(offer.get(k) for k in ('accepted_status', 'released', 'dropped')), offer
    assert not offer['delivered'], offer
    target = offer['target']
    reads = re.findall(r'Wayland destination requested XDND data id=(\d+)', log)
    assert not reads, reads
    # Even the exact marker cannot authorize an ordinary control connection.
    reply = control.request('dock_x11_reject', action_id=f'{int(generation):016x}{target:016x}')
    assert reply['status'] == 'rejected' and reply['reason'] == 'shell_not_registered', reply
    return dict(target=target, data_requests=len(reads), control_rejection=reply['reason'])


def start_dock_client(desk, resources):
    """Open one unregistered Wayland fixture, without a launcher click or animation."""
    run, session = desk.run, desk.session
    home = run/'dock-client-home'
    home.mkdir(mode=0o700)
    env = dict(HOME=str(home), PATH=os.defpath, LANG='C.UTF-8', XDG_RUNTIME_DIR=session['runtime'],
               WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
               QT_QPA_PLATFORM='wayland', QT_QUICK_BACKEND='software', QT_IM_MODULE='none',
               LUMA_FRAME_FIXTURE_SIZE='420x260', LUMA_FRAME_FIXTURE_LOG=str(run/'dock-client.json'))
    with (run/'dock-client.log').open('wb') as log:
        client = subprocess.Popen([ROOT/'.local/venv/bin/python', '-B', ROOT/'tests/clients/frame_probe.py'],
                                  env=env, stdin=subprocess.PIPE, stdout=log, stderr=log)

    def cleanup():
        if client.poll() is None:
            client.kill()
            client.wait(timeout=5)
        client.stdin.close()

    resources.callback(cleanup)
    return client


def check_dock_reflow(desk, files_id, existing, evidence, *, independent=False):
    """Observe a stationary edge hover through real Dock growth and shrinkage."""
    def pointer():
        if desk.remote:
            return list(desk.remote.position)
        text = subprocess.check_output(['xdotool', 'getmouselocation', '--shell'], env=desk.env,
                                       text=True, timeout=3)
        point = dict(line.split('=', 1) for line in text.splitlines() if '=' in line)
        return [int(point['X']), int(point['Y'])]

    with ControlClient(desk.session['runtime']) as observer, ExitStack() as resources:
        assert observer.request('subscribe')['status'] == 'accepted'
        frame = observer.snapshot
        state = frame['state']
        dock = next(w for w in state['windows'] if w.get('shell_panel') == 'dock' and w['buffer'])
        output = state['outputs'][0]
        evidence.update(pointer_source='RFB requested' if desk.remote else 'XTEST host', before=pointer(),
                        dock=dock['id'], samples=[], expanded=False, restored=False)
        x, y = (coordinate/output['scale'] for coordinate in evidence['before'])
        bottom = output['y'] + output['height']
        assert dock['visible'] and dock['x'] <= x < dock['x'] + dock['width'] and bottom - 4 <= y < bottom, evidence

        if independent:
            assert not any(w['app_id'] == 'org.luma.FrameProbe' for w in state['windows'])
            client = start_dock_client(desk, resources)
            evidence['pid'] = client.pid
        else:
            desk.send('key', 'ctrl+n')
        deadline = time.monotonic()+15
        previous = None
        while True:
            assert frame and frame['event'] == 'snapshot' and frame['epoch'] == observer.epoch
            windows = {w['id']: w for w in frame['state']['windows']}
            panel = windows[dock['id']]
            sample = dict(width=panel['width'], visible=panel['visible'], pending=panel['layout_pending'],
                          items=frame['state']['dock_items'])
            original = (sample['width'] == dock['width'] and sample['items'] == state['dock_items']
                        and not sample['pending'])
            if independent:
                window = next((w for w in windows.values() if w['pid'] == client.pid
                               and w['app_id'] == 'org.luma.FrameProbe'), None)
                sample['client'] = window['id'] if window else None
                if (not evidence['expanded'] and window and window['mapped'] and window['buffer']
                        and sample['items'] == state['dock_items'] + 1 and not sample['pending']
                        and sample['width'] > dock['width']):
                    evidence.update(expanded=True, during=pointer(), window=window['id'])
                    client.stdin.write(b'quit\n')
                    client.stdin.flush()
                    evidence['exit_code'] = client.wait(timeout=5)
                    assert evidence['exit_code'] == 0
                if evidence['expanded'] and window is None and original and windows[files_id]['active']:
                    evidence['restored'] = True
            else:
                sibling = next((w for w in windows.values() if w['app_id'] == application.FILES
                                and w['id'] not in existing and w['mapped']), None)
                sample['grouped'] = bool(sibling and sibling['application']
                                         and sibling['application'] == windows[files_id]['application'])
                if sibling and sample['width'] > dock['width']:
                    evidence['expanded'] = True
                if evidence['expanded'] and sample['grouped'] and original:
                    evidence.update(restored=True, sibling=sibling['id'])
            if sample != previous:
                evidence['samples'].append(dict(revision=frame['revision'], **sample))
                previous = sample
            if evidence['restored']:
                break
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                break
            observer.socket.settimeout(remaining)
            try:
                frame = observer.frames.read(observer.socket.recv)
            except TimeoutError:
                break

    evidence['after'] = pointer()
    assert evidence['before'] == evidence['after'] == evidence.get('during', evidence['before']), 'Pointer moved'
    assert evidence['expanded'], 'Not covered: no wider Dock observed while opening the window'
    assert all(s['visible'] for s in evidence['samples']), 'Dock hid during stationary edge hover'
    assert evidence['restored'], 'Window change did not restore the original Dock layout'


def check_clean_seat(metrics):
    pressed = {k: metrics[k] for k in ('pointer_grabbed', 'pointer_buttons_pressed', 'pointer_internal_pressed_count',
                                        'keyboard_pressed_count', 'keyboard_forwarded_pressed_count')}
    assert not any(pressed.values()), pressed
    modifiers = metrics['keyboard_modifiers']['serialized']
    assert not any(modifiers.values()), modifiers


def cancel_button_crossing(remote, destination):
    """Send the final move and viewer.js sendInputCleanup(true, release) together."""
    from validation_remote import _transport as rfb

    assert remote.buttons == 1
    remote.send(rfb.pointer(1, *destination) + rfb.key(0xffd3, True) + rfb.key(0xffd3, False)
                + rfb.key(0xffd5, True) + rfb.pointer(0, *destination) + rfb.key(0xffd5, False),
                'RFB motion, pointer cancel and bracketed left release')
    remote.position, remote.buttons = destination, 0


def check_drag_shortcuts(desk, source_id):
    """Hold both edges until the real seat confirms ordinary key delivery."""
    generation = desk.state()['switcher']['generation']

    def forwarded(count, logo):
        state = desk.control.request('metrics')
        assert state['session_lock'] == 'unlocked', 'an unrelated shortcut locked the drag'
        keys = state['system_keys']
        return (keys['physical_keys'] == state['keyboard_pressed_count']
                == state['keyboard_forwarded_pressed_count'] == count
                and state['keyboard_modifiers']['logo'] == logo
                and not (keys['pending_prefix'] or keys['consumed_keys'] or keys['gesture']))

    for key, release_super_first in (('Tab', True), ('l', False)):
        desk.send('keydown', 'Super_L', 'keydown', key)
        wait(lambda: forwarded(2, True), f'Super+{key} passes through during the drag')
        first, last = ('Super_L', key) if release_super_first else (key, 'Super_L')
        desk.send('keyup', first)
        wait(lambda: forwarded(1, not release_super_first), f'only {last} is still down')
        desk.send('keyup', last)
        wait(lambda: forwarded(0, False), 'the chord finishes without a held modifier')
        state = desk.state()
        assert not state['switcher']['active'] and state['switcher']['generation'] == generation
        assert not state.get('overview') and any(w['id'] == source_id and w['active'] for w in state['windows'])
        metrics = desk.control.request('metrics')
        assert metrics['pointer_grabbed'] and metrics['pointer_buttons_pressed'] == 1


def exercise(base, home, desk, record, x11_payload=None, *, xdnd_order=None, pinned=False, auto_hide=False,
             retire_on_crossing=False, release_on_crossing=False, background=None, ordinary_button=False,
             lock_commands=None, custom_drag_lock=False,
             fullscreen_source=False, scroll_overflow=False, minimized_tail=False,
             card_file_feedback=False, unsupported_targets=False, capability_change=False, multiple_folders=False,
             trash_drop=False, trash_presence=False, a11y=None, position='bottom', check_badge=False,
             dock_reflow=None, dock_client_reflow=None, refusal=None):
    run, control = desk.run, desk.control
    axis, extent = ('x', 'width') if position == 'bottom' else ('y', 'height')

    def shell():
        return helpers.read(run/'shell-state.json')

    def review():
        return shell().get('content_open', {})

    def launches():
        return int(desk.state()['launch_intents']['total_accepted'])

    def copied_doc():
        return next((w for w in desk.state()['windows']
                     if w['app_id'] == documents.APP and w['title'] == 'Dropped text one / Dropped text two'
                     and w['mapped'] and w['buffer']), None)

    def dock_surface():
        return next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock' and w['buffer']), {})

    def move_to_edge():
        output = desk.state()['outputs'][0]
        scale = output['scale']
        if position == 'bottom':
            x = round((output['x'] + output['width']/2)*scale)
            y = round((output['y'] + output['height'])*scale) - 2
        else:
            x = round(output['x']*scale) + 2 if position == 'left' else round((output['x'] + output['width'])*scale) - 2
            y = round((output['y'] + (output['height'] + 28)/2)*scale)
        desk.send('mousemove', x, y)

    def reveal_dock(*, fullscreen=False):
        if (auto_hide or fullscreen) and not dock_surface().get('visible'):
            move_to_edge()
        return wait(lambda: dock if (dock := dock_surface()).get('visible') else None, 'presented Dock surface')

    def window_menu(window_id, **options):
        if auto_hide and not fullscreen_source:
            reveal_dock()
        return activate_window_menu(control, run, window_id, desk.send, **options)

    entry = documents.install_reader(base, base/'profile', 'wayland')
    entry.write_text(entry.read_text().replace('NoDisplay=true', 'NoDisplay=false'))
    if auto_hide:
        wait(lambda: desk.state()['dock_auto_hide'], 'the recorded preference is active')
        reveal_dock()
    if minimized_tail:
        fixture = ROOT/'tests/clients/dock_thumbnail_probe.py'
        install_fixture_entry(base/'profile/data', THUMBNAIL_APP+'.desktop', 'Thumbnail Probe',
                              [ROOT/'.local/venv/bin/python', fixture], app_ids=[THUMBNAIL_APP], visible=True)
        desk.open_app('Thumbnail Probe', THUMBNAIL_APP)

        def thumbnail_windows():
            windows = [w for w in desk.state()['windows']
                       if w['app_id'] == THUMBNAIL_APP and w['mapped'] and w['buffer']]
            return windows if len(windows) == 2 else None

        previews = wait(thumbnail_windows, 'two real windows can supply minimized thumbnails')
        for w in previews:
            window_menu(w['id'], operation='minimize')
        keys = {f"minimized:{w['id']}" for w in previews}
        wait(lambda: keys <= {item['key'] for item in shell()['switcher_ui']['dock_controls']},
             'two separate minimized entries follow the final application')
    reader = None if trash_drop else desk.open_app('Document Reader', documents.APP, desktop_id=documents.DESKTOP)
    if auto_hide:
        reveal_dock()
    source = desk.open_app('Files', application.FILES)
    application.expect_tabs(run, [home], 0)
    files_id = source['id']
    original_count = launches()

    def x11_state():
        return helpers.read(run/'x11-state.json')

    def tile(window_id, slot):
        window_menu(window_id, operation='tile_'+slot)
        wait(lambda: any(w['id'] == window_id and w.get('tile') == slot and not w['layout_pending']
                         for w in desk.state()['windows']), 'window occupies the '+slot+' tile')

    if x11_payload is not None:
        x11_window = wait(lambda: next((w for w in desk.state()['windows']
                                        if w['backend'] == 'x11' and w['title'] == 'Luma X11 Probe'
                                        and w['visible'] and w['buffer']), None), 'actual XWayland source')
        assert x11_window['pid'] == desk.session['x11_pid']
        x11_id = x11_window['id']
        tile(files_id, 'left')
        tile(x11_id, 'right')
        x11_box = wait(lambda: (helpers.read(run/'x11-geometry.json') or {}).get('file_drag_source'),
                       'actual XWayland drag widget')

    def check_x11_source(source):
        # A retired drag icon must not withdraw the still-mapped source.
        binding = source.get('x11_owner')
        assert (binding and binding == x11_window['x11_owner'] and source['visible']
                and source['mapped'] and source['buffer']), dict(
                    window=x11_id, visible=source.get('visible'), mapped=source.get('mapped'),
                    initial=x11_window['x11_owner']['binding'], current=(binding or {}).get('binding'))

    def activate_source():
        window_menu(files_id)
        return wait(lambda: next((w for w in application.windows(control, application.FILES)
                                  if w['id'] == files_id), None), 'original Files window')

    def reconnect_pointer(*, check_reset=False):
        desk.remote = RemoteInput(desk.session, run, control)
        if check_reset:
            check_clean_seat(control.request('metrics'))
        if x11_payload is not None:
            window_menu(x11_id)
            wait(lambda: any(w['id'] == x11_id and w['active'] for w in desk.state()['windows']),
                 'the new controller has reactivated the original XWayland source')
            dock = reveal_dock()
            for _ in range(12):
                ui = shell()['switcher_ui']
                position = ui['dock_scroll']['position']
                if position <= 0:
                    break
                desk.send('mousemove', *point(dock, ui['dock_area']), 'click', 4)
                wait(lambda: shell()['switcher_ui']['dock_scroll']['position'] < position,
                     'a real wheel step brings the pinned section back into view')
            else:
                raise AssertionError('The pinned section did not scroll into view after reactivation')

    def navigate(folder):
        activate_source()
        application.navigate(desk, folder)
        application.expect_tabs(run, [folder], 0)

    def point(window, box):
        offset = window['geometry_offset']
        scale = desk.state()['outputs'][0]['scale']
        return (round((window['x']-offset['x']+box['x']+box['width']/2)*scale),
                round((window['y']-offset['y']+box['y']+box['height']/2)*scale))

    def drop_box(row):
        if pinned and row.get('desktop_id') == documents.DESKTOP:
            return row['pin_grip']
        return row['geometry']

    def dock_button(desktop_id, *, active=False):
        ui = shell().get('switcher_ui', {})
        if desktop_id == TRASH:
            if active and not ui.get('trash_drop_active'):
                return None
            return next((row for row in ui.get('dock_controls', ()) if row['key'] == TRASH and row['in_view']), None)
        area = ui.get('dock_area', {})
        for row in ui.get('dock_buttons', []):
            if row['desktop_id'] != desktop_id or not row['geometry']['visible']:
                continue
            if active and not row['drop_active']:
                continue
            box = drop_box(row)
            center = box[axis] + box[extent]/2
            if box['visible'] and area[axis] <= center < area[axis] + area[extent]:
                return row

    def reveal_drop_target(dock, desktop_id):
        if desktop_id == TRASH:
            return wait(lambda: dock_button(TRASH), 'the dedicated Trash tile is visible')

        def current():
            ui = shell()['switcher_ui']
            row = next((row for row in ui['dock_buttons'] if row['desktop_id'] == desktop_id), None)
            return (ui, row) if row and ui.get('dock_area') else None

        for _ in range(12):
            if button := dock_button(desktop_id):
                return button
            ui, row = wait(current, 'the original Dock entry appears')
            area = ui['dock_area']
            box = drop_box(row)
            center = box[axis] + box[extent]/2
            if area[axis] <= center < area[axis] + area[extent]:
                return wait(lambda: dock_button(desktop_id), 'the original Dock entry becomes visible')
            direction = 4 if center < area[axis] else 5
            before = ui['dock_scroll']['position']
            desk.send('mousemove', *point(dock, area), 'click', direction)
            wait(lambda: shell()['switcher_ui']['dock_scroll']['position'] != before,
                 'a real wheel step moves the requested Dock entry toward the viewport')
        raise AssertionError('Could not reveal the original Dock entry: '+desktop_id)

    def scroll_drag(dock, direction):
        ui = shell()['switcher_ui']
        scroll = ui['dock_scroll']
        before = scroll['position']
        limit = (scroll['content_'+extent] - scroll['viewport_'+extent]) if direction > 0 else 0
        if direction > 0 and minimized_tail:
            last = ui['dock_buttons'][-1]['geometry']
            area = ui['dock_area']
            application_end = max(0, before + last[axis] + last[extent] - area[axis] - area[extent])
            assert limit > application_end + 24, 'minimized entries extend the ordinary scroll range'
            limit = application_end
        assert (limit - before) * direction > 24
        zone = dict(ui['dock_area'])
        inset = min(zone[extent] / 8, 6)
        zone[axis] += inset if direction < 0 else zone[extent] - inset
        zone[extent] = 0
        desk.send('mousemove', *point(dock, zone))
        wait(lambda: (shell()['switcher_ui']['dock_scroll']['position'] - before) * direction > 24,
             'stationary file drag scrolls the Dock')
        arrived = None

        def reached_limit():
            nonlocal arrived
            if abs(shell()['switcher_ui']['dock_scroll']['position'] - limit) >= 1:
                arrived = None
                return False
            if not minimized_tail:
                return True
            now = time.monotonic()
            if arrived is None:
                arrived = now
            # An overshooting scroll can pass the expected position briefly.
            return now - arrived >= .20

        try:
            wait(reached_limit, 'the stationary drag settles at the application scroll limit')
        except AssertionError as error:
            observed = shell()['switcher_ui']['dock_scroll']
            raise AssertionError(f'file drag expected offset {limit}, observed {observed}') from error
        assert control.request('metrics')['pointer_internal_pressed_count'] == 1
        assert shell()['switcher_ui']['dock_scroll'].get('file_direction') == direction
        assert not any(row['drop_active'] for row in shell()['switcher_ui']['dock_buttons'])
        if direction > 0 and minimized_tail:
            assert dock_button(documents.DESKTOP), 'the original file receiver stays visible'

    def drag(paths, desktop_id, *, fullscreen=False, edge_only=False, start_at_edge=False,
             scroll=0, scroll_only=False, card=None, rejected=False, stop_at_crossing=False, crossing_point=None):
        if x11_payload is None:
            if fullscreen:
                origin = wait(lambda: fullscreen_window(files_id), 'the original Files window stays fullscreen')
            elif scroll or card:
                origin = wait(lambda: next((window for window in desk.state()['windows']
                                             if window['id'] == files_id and window['active']), None),
                              'Files keeps focus without scrolling its Dock entry into view')
            else:
                origin = activate_source()
            row = wait(lambda: next((x for x in application.files_state(run)['ui']['visibleRows']
                                     if x['name'] == paths[0].name), None), 'visible source file row')
            source_box = row['geometry']
            previous = None
        else:
            x11_payload.write_text(''.join(path.as_uri()+'\r\n' for path in paths), encoding='ascii', newline='')
            origin = next(w for w in desk.state()['windows'] if w['id'] == x11_id)
            if capability_change:
                check_x11_source(origin)
            if fullscreen_source:
                def source_geometry():
                    value = helpers.read(run/'x11-geometry.json') or {}
                    # The probe publishes only after GTK lays out its drag widget.
                    # Before fullscreen, CSD and the compositor can report different sizes.
                    if fullscreen and value.get('window_size') != [origin['width'], origin['height']]:
                        return None
                    return value.get('file_drag_source')
                box = wait(source_geometry, 'GTK publishes the original source widget in its current layout')
            else:
                box = x11_box
            source_box = dict(zip(('x','y','width','height'), box))
            previous = x11_state()
        sx, sy = point(origin, source_box)
        button = dock_button(desktop_id) if fullscreen and not scroll else None
        if fullscreen and (button is not None or scroll):
            dock = dock_surface()
        else:
            if fullscreen:
                # The window menu can scroll the target out of view. Use the
                # real Dock wheel before starting the drag, then leave its edge.
                desk.send('mousemove', sx, sy)
            dock = reveal_dock(fullscreen=fullscreen)
            if not scroll and not card:
                button = reveal_drop_target(dock, desktop_id)
        trace = xdnd_order and xdnd_order.display and not (edge_only or scroll_only or card or rejected or stop_at_crossing)
        if trace:
            xdnd_order.start()
        desk.send('mousemove', sx, sy)
        if auto_hide or fullscreen:
            wait(lambda: dock_surface().get('visible') is False, 'moving to the drag source hides the Dock')
        if previous is not None:
            # A newly connected RFB pointer can have an older motion queued.
            # Confirm the original X11 window owns the point before pressing.
            try:
                wait(lambda: control.request('metrics')['pointer_window'] == x11_id,
                     'the actual pointer reaches the original XWayland source')
            except AssertionError:
                (base/'dock-source-timeout.json').write_text(json.dumps(dict(
                    requested=(sx, sy), source=origin, observed=control.request('metrics'),
                ), indent=2)+'\n')
                raise
        desk.send('mousedown', 1)
        if previous is None:
            if start_at_edge:
                wait(lambda: control.request('metrics')['pointer_internal_pressed_count'] == 1,
                     'the source has the press before the only drag motion')
                assert not application.files_state(run)['ui']['fileDragActive']
            else:
                desk.send('sleep', .08, 'mousemove', sx+24, sy)
                wait(lambda: application.files_state(run)['ui']['fileDragActive'],
                     'the original Files drag is active before reaching the Dock')
        else:
            wait(lambda: control.request('metrics')['pointer_internal_pressed_count'] == 1,
                 'the compositor has routed the physical press')
            for delta in (8, 16, 24, 32):
                desk.send('sleep', .06, 'mousemove', sx+delta, sy)
                if x11_state()['file_drags_started'] > previous['file_drags_started']:
                    break
            wait(lambda: x11_state()['file_drags_started'] > previous['file_drags_started'],
                 'the XWayland source starts before crossing to the Dock')
        if fullscreen:
            move_to_edge()
            if edge_only:
                return previous
            started = time.monotonic()
            wait(lambda: dock_surface().get('visible') is True, 'the file drag reveals the fullscreen Dock')
            assert time.monotonic() - started >= .30
        elif auto_hide:
            assert reveal_dock()['id'] == dock['id']
        if scroll:
            scroll_drag(dock, scroll)
            if scroll_only:
                return previous
            button = wait(lambda: dock_button(desktop_id), 'the original clipped application is now reachable')
        target = card['geometry'] if card else drop_box(button)
        assert target['visible']
        tx, ty = crossing_point or point(dock, target)
        desk.send('sleep', .10, 'mousemove', tx, ty)
        if stop_at_crossing:
            return previous, dock['id'], (tx, ty)
        if previous is None:
            desk.send('sleep', .08, 'mousemove', tx+2, ty)
        if card or rejected:
            return previous
        accepted = False
        try:
            wait(lambda: dock_button(desktop_id, active=True)
                 and (previous is None or x11_state()['file_drag_accepted']), 'the exact Dock target accepts the offered files')
            accepted = True
        except AssertionError as error:
            try:
                details = dock_drop_timeout(desk, desktop_id, dock['id'], (tx+2 if previous is None else tx, ty),
                                            dock_button, previous, x11_state)
                if previous is not None:
                    details['x11'].update(origin=(sx, sy), last_source_motion=(sx+delta, sy))
                (base/'dock-hover-timeout.json').write_text(json.dumps(details, indent=2)+'\n')
            except Exception as diagnostic_error:
                error.add_note(f'Could not capture Dock drag state: {type(diagnostic_error).__name__}')
            raise
        finally:
            if trace:
                try:
                    order = xdnd_order.snapshot()
                    order.update(origin=(sx, sy), last_source_motion=(sx+delta, sy), requested=(tx, ty),
                                 desktop_id=desktop_id, accepted=accepted)
                    (base/'xdnd-order.json').write_text(json.dumps(order, indent=2)+'\n')
                except Exception as diagnostic_error:
                    print(f'Could not capture X11 order: {type(diagnostic_error).__name__}', file=sys.stderr)
                finally:
                    xdnd_order.close()
        return previous

    def check_source(previous, delivered):
        if previous is not None:
            wait(lambda: x11_state()['file_drags_finished'] == previous['file_drags_finished']+1,
                 'the original XWayland source ends its drag')
            observed = x11_state()
            reads = observed['file_drag_reads'] - previous['file_drag_reads']
            assert reads == int(delivered), dict(expected_reads=int(delivered), reads=reads,
                                                  started=observed['file_drags_started'],
                                                  finished=observed['file_drags_finished'])

    def visible_review(desktop_id, enabled):
        def ready():
            value = review()
            view = value.get('ui', {})
            if ((value.get('dock_drop') or {}).get('desktop_id') == desktop_id and value.get('request')
                    and view.get('request') == value['request'] and view.get('visible') and not value.get('busy')
                    and view.get('open', {}).get('enabled') is enabled):
                window = next((w for w in desk.state()['windows']
                               if w.get('shell_panel') == 'content_dialog' and w['visible'] and w['buffer']), None)
                if window:
                    return window, value
        return wait(ready, 'visible confirmation for the original Dock target')

    def click_review(window, value, action):
        request, window_id = value['request'], window['id']
        moved_to = None
        stable_after = 0

        def presented():
            nonlocal moved_to, stable_after
            current = review()
            ui = current.get('ui', {})
            if current.get('request') != request or ui.get('request') != request or not ui.get('visible'):
                return False
            surface = next((w for w in desk.state()['windows']
                            if w['id'] == window_id and w['mapped'] and w['visible'] and w['buffer']), None)
            if surface is None:
                return False
            box, offset = ui[action], surface['geometry_offset']
            if action == 'open':
                if (current.get('busy') or not box['enabled'] or current['selected'] != value['selected']
                        or not any(row['index'] == current['selected'] and row['in_view']
                                   for row in ui['handlers'])):
                    return False
            # Qt can still be publishing the button bounds from the preceding configure.
            x, y = box['x'] - offset['x'], box['y'] - offset['y']
            if not (0 <= x < x + box['width'] <= surface['width']
                    and 0 <= y < y + box['height'] <= surface['height']):
                return False
            position = point(surface, box)
            if position != moved_to:
                desk.send('mousemove', *position)
                moved_to = position
                # Open can enable before Qt lays out the new handler row.
                # ContentOpenWindow publishes button geometry every 100 ms.
                stable_after = time.monotonic() + .1 if action == 'open' else 0
                return False
            if time.monotonic() < stable_after:
                return False
            metrics = control.request('metrics')
            return window_id in metrics['presented_windows'] and metrics['pointer_window'] == window_id

        wait(presented, 'the pointer reaches '+action+' in the presented content review')
        desk.send('click', 1)

    def close_review(window, value):
        click_review(window, value, 'cancel')
        wait(lambda: not review().get('request'), 'request closed through actual Cancel')

    folder = home/'Incoming'
    first = folder/'01-文档.txt'
    second = folder/'02-file.txt'
    if trash_drop:
        trash = base/'profile/data/Trash'

        def presence(expected):
            return wait(lambda: (value := shell()['dock_trash']).get('contents') == expected and value,
                        'Dock detects the real Trash is '+expected)

        def rest_pointer():
            if auto_hide:
                # Keep the Dock presented without hovering the basket.
                move_to_edge()
                reveal_dock()
            else:
                desk.send('mousemove', 60, 160)

        def trash_glyph(snapshot=None, check_paper=False):
            dock = dock_surface()
            control = wait(lambda: dock_button(TRASH), 'Trash icon is in view')
            x, y = point(dock, drop_box(control))
            scale = desk.state()['outputs'][0]['scale']
            size = round(4*scale)
            image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            if check_paper:
                # A transient Files hint can obscure the rim after the drag.
                # Require both the yellow note and warm scrap in the same frame.
                def crop(left, top, right, bottom):
                    return image.crop((x+round(left*scale), y+round(top*scale),
                                       x+round(right*scale), y+round(bottom*scale))).convert('RGB')
                rim = crop(3, -24, 15, -13)
                body = crop(-15, -3, 15, 16)
                paper = sum(n for n, (r, g, b) in rim.getcolors(rim.width*rim.height)
                            if r-b > 30 and g-b > 15)
                warm = sum(n for n, (r, g, b) in body.getcolors(body.width*body.height)
                           if r-b > 40 and g-b > 15)
                if paper < 8*scale*scale or warm < 20*scale*scale:
                    return None
            if snapshot:
                radius = round(28*scale)
                image.crop((x-radius, y-radius, x+radius, y+radius)).save(base/snapshot)
            return image.crop((x-size, y+1, x+size+1, y+2*size))

        def filled_glyph():
            glyph = trash_glyph()
            change = ImageChops.difference(empty_glyph, glyph).getbbox()
            if change and change[2]-change[0] >= 4:
                return glyph

        directory = folder/'03-folder'
        link = folder/'04-link'
        original = home/'Outside.txt'
        original.write_text('Link target stays in its original location')
        directory.mkdir()
        (directory/'Contents.txt').write_text('Nested payload')
        link.symlink_to(original)
        paths = [first, second, directory, link]
        inodes = {path: path.lstat().st_ino for path in paths}
        if x11_payload is None:
            navigate(folder)
            desk.send('key', 'ctrl+a')
            wait(lambda: len(application.files_state(run)['selected_rows']) == len(paths), 'all four local items are selected')
        else:
            activate_source()
            desk.send('key', 'ctrl+q')
            wait(lambda: not application.windows(control, application.FILES), 'Files is stopped before the XDND offer')
            window_menu(x11_id)

        if trash_presence:
            observe = presence('empty')
            assert not trash.exists() and observe['monitor_pid'] > 0
            rest_pointer()
            empty_glyph = trash_glyph('trash-empty-tile.png')
            empty_glyph.save(base/'trash-empty.png')
            record('the uncreated Trash is detected as empty without creating any directories')
            if x11_payload is not None:
                stored = trash/'files'
                metadata = trash/'info'
                trash.mkdir(mode=0o700)
                stored.mkdir(mode=0o700)
                metadata.mkdir(mode=0o700)
                (metadata/'fixture.trashinfo').write_text('[Trash Info]\nPath=/tmp/fixture\nDeletionDate=2026-12-09T21:00:00\n')
                item = stored/'fixture'
                item.write_text('Added outside Luma Files')
                observer = presence('full')['monitor_pid']
                glyph = wait(filled_glyph, 'the actual icon fills after an external Trash change')
                glyph.save(base/'trash-full.png')

                command = Path(f'/proc/{observer}/cmdline').read_bytes().split(b'\0')
                parent = next(line.split()[1] for line in Path(f'/proc/{observer}/status').read_text().splitlines()
                              if line.startswith('PPid:'))
                assert command[1].endswith(b'/files/trash_monitor.py') and int(parent) == desk.session['shell_pid']
                os.kill(observer, signal.SIGKILL)
                wait(lambda: (value := shell()['dock_trash']).get('contents') == 'full'
                     and value['monitor_pid'] > 0 and value['monitor_pid'] != observer,
                     'the replacement Trash observer rediscovers the existing item')
                parked = trash/'kept-files'
                stored.rename(parked)
                stored.symlink_to(parked, target_is_directory=True)
                presence('empty')
                assert (parked/'fixture').read_text() == 'Added outside Luma Files'
                stored.unlink()
                parked.rename(stored)
                presence('full')
                item.unlink()
                presence('empty')
                wait(lambda: not ImageChops.difference(empty_glyph, trash_glyph()).getbbox(),
                     'orphan metadata leaves the actual Trash icon empty')
                assert (metadata/'fixture.trashinfo').is_file() and not application.windows(control, application.FILES)
                (metadata/'fixture.trashinfo').unlink()
                record('with Files closed, external writes and replacement of the files directory update the pixels; '
                       'the restarted observer recovers, and metadata or a directory symlink does not count as an item')

        reply = control.request('dock_trash_accept', action_id='f'*32)
        assert reply['status'] == 'rejected' and reply['reason'] == 'shell_not_registered'
        record('an ordinary control peer cannot consume a Dock Trash drop')

        previous = drag(paths, TRASH)
        desk.send('key', 'Escape', 'mouseup', 1)
        wait(lambda: not dock_button(TRASH, active=True), 'Escape retires the Trash target')
        check_source(previous, False)
        assert all(os.path.lexists(path) for path in paths) and not shell()['dock_trash'].get('state')
        record('Escape leaves every source in place and never starts a Trash task')

        if desk.remote and x11_payload is not None:
            previous = drag(paths, TRASH)
            desk.remote.close(control)
            wait(lambda: not dock_button(TRASH, active=True), 'retiring the remote input lease clears the Trash target')
            check_source(previous, False)
            assert all(os.path.lexists(path) for path in paths) and not shell()['dock_trash'].get('state')
            reconnect_pointer()
            record('retiring an authenticated held drag leaves the files and queue alone')

        if x11_payload is None:
            previous = drag(paths, TRASH)
            parked = home/'Original.txt'
            first.rename(parked)
            first.write_text('Replacement')
            desk.send('mouseup', 1)
            rejected = wait(lambda: (value := shell()['dock_trash']).get('state') == 'failed' and value,
                            'the worker refuses a replaced drag source before queue admission')
            check_source(previous, True)
            assert 'changed' in rejected['message'] and first.read_text() == 'Replacement'
            assert all(os.path.lexists(path) for path in paths) and parked.lstat().st_ino == inodes[first]
            parked.replace(first)
            generation = application.files_state(run)['generation']
            desk.send('key', 'ctrl+r')
            wait(lambda: (state := application.files_state(run))['generation'] > generation and not state['busy'],
                 'Files rescans the restored source identity')
            desk.send('key', 'ctrl+a')
            wait(lambda: len(application.files_state(run)['selected_rows']) == len(paths), 'the fresh selection includes every source')
            record('a same-name replacement invalidates the captured Files drag and leaves the whole batch in place')

        count = launches()
        previous = drag(paths, TRASH)
        desk.send('mouseup', 1)
        check_source(previous, True)
        result = wait(lambda: (value := shell()['dock_trash']).get('state') == 'completed' and value,
                      'the actual Dock drop completes a Files Trash batch')
        assert result['moved'] == result['total'] == len(paths) and launches() == count
        if x11_payload is not None:
            assert not application.windows(control, application.FILES)
        assert all(not os.path.lexists(path) for path in paths) and original.is_file()
        moved = {}
        for info in (trash/'info').glob('*.trashinfo'):
            original_path = next(unquote(line[5:]) for line in info.read_text().splitlines() if line.startswith('Path='))
            moved[Path(original_path)] = trash/'files'/info.stem
        assert set(moved) == set(paths)
        assert {path: moved[path].lstat().st_ino for path in paths} == inodes
        assert moved[link].is_symlink() and (moved[directory]/'Contents.txt').read_text() == 'Nested payload'
        record('the real drop moves the mixed selection to Trash with original paths, inodes and link target preserved')
        if trash_presence:
            rest_pointer()
            presence('full')
            if check_badge:
                def result_hint():
                    hint = shell()['switcher_ui'].get('dock_name_hint', {})
                    return hint if hint.get('source') == 'trash-result' and 'Undo' in hint['text'] else None
                hint = wait(result_hint, 'the completed drop offers the Files undo path outside the Dock')
                dock = dock_surface()
                assert not hint['truncated'], hint
                if position == 'bottom':
                    assert hint['y'] + hint['height'] <= 0, hint
                elif position == 'left':
                    assert hint['x'] >= dock['width'], hint
                else:
                    assert hint['x'] + hint['width'] <= 0, hint
                capture(desk.session['display'], desk.session['xauthority'], base/'trash-result.png',
                        desk.session['host_window'])
                record('the Trash result hint clears the Dock and preserves the undo path')
            glyph = wait(filled_glyph, 'the actual glyph changes after the Dock drop')
            glyph.save(base/'trash-full.png')
            wait(lambda: trash_glyph('trash-full-tile.png', check_paper=check_badge and position == 'bottom'),
                 'paper above and behind the mesh is visible without an overlapping hint')
            record('a successful real Dock drop switches the painted icon to full')
            if auto_hide and check_badge:
                output = desk.state()["outputs"][0]
                scale = output["scale"]
                desk.send("mousemove", round(output["width"]*scale/2), round(output["height"]*scale/2))
                wait(lambda: dock_surface().get('visible') is False, 'leaving hides the Dock after a drop')
                wait(lambda: not shell()['switcher_ui'].get('dock_name_hint'),
                     'the result bubble disappears with the hidden Dock')
                assert shell()['dock_trash']['message'], 'the result timed out before the Dock hid'
                record('auto-hide removes the result bubble before the message expires')
                dock = reveal_dock()
                x, y = point(dock, drop_box(dock_button(TRASH)))
                desk.send('mousemove', x-4, y, 'mousemove', x, y)
                def fresh_hint():
                    hint = shell()['switcher_ui'].get('dock_name_hint', {})
                    return hint if hint.get('source') in ('pointer', 'trash-result') else None
                hint = wait(fresh_hint, 'hovering Trash after revealing the Dock displays its name')
                assert hint['source'] == 'pointer' and hint['text'] == 'Trash contains items', hint
                assert shell()['dock_trash']['message'], 'the result expired before the new hover'
                record('a fresh reveal shows the Trash contents without replaying the previous result')

        undo_target, undo_paths = result['batch'], paths
        if a11y is not None:
            def notification_action(title, label, *, after_close=None):
                def banner_controls(nodes):
                    # Read all three controls from one accessibility snapshot.
                    visible = {(node.get('name'), node.get('role')): node for node in nodes
                               if not node.get('error') and {'showing', 'visible'} <= set(node['states'])}
                    frame = visible.get(('Luma Notification', 'frame'))
                    action = visible.get((label, 'push button'))
                    if frame and action and (title, 'label') in visible:
                        return frame, action, visible[title, 'label']

                controls = after_close and banner_controls(after_close)
                frame, action, heading = controls or wait(lambda: banner_controls(a11y.snapshot()),
                                                        'the requested banner and action are visible together')
                banner = wait(lambda: next((w for w in desk.state()['windows']
                                           if w.get('shell_panel') == 'notification' and w['visible']), None),
                              'the actual Trash banner is visible')
                assert not banner['active']
                x, y, width, height = action['rect']
                fx, fy, *_ = frame['rect']
                scale = desk.state()['outputs'][0]['scale']
                if check_badge and label == 'Undo':
                    def files_badge():
                        image = capture(desk.session['display'], desk.session['xauthority'], None,
                                        desk.session['host_window'])
                        left, top = banner['x']+12, banner['y']+12
                        box = tuple(round(v*scale) for v in (left, top, left+38, top+38))
                        colors = image.crop(box).convert('RGB').get_flattened_data()
                        blue = sum(b-r > 150 and g > 90 for r, g, b in colors)
                        white = sum(min(pixel) >= 235 for pixel in colors)
                        return image if min(blue, white) >= 100*scale*scale else None
                    wait(files_badge, 'the Dock Files icon appears on its Undo banner').save(base/'files-notice.png')
                desk.send('mousemove', round((banner['x']+x-fx+width/2)*scale),
                          round((banner['y']+y-fy+height/2)*scale))
                # A second full tree traversal can outlive the banner. Resolve
                # the exact original controls again after moving the pointer.
                def current_control(original):
                    live = a11y.request('node', path=original['path'])
                    assert (not live.get('error') and {'showing', 'visible'} <= set(live['states'])
                            and all(live[key] == original[key] for key in ('service', 'path', 'name', 'role', 'parent'))), \
                        'the original notification expired or changed before the click'
                    return live

                if controls:
                    assert current_control(frame)['rect'][:2] == frame['rect'][:2], 'notification frame moved'
                current_control(heading)
                button = current_control(action)
                assert button['rect'] == action['rect'] and 'enabled' in button['states'], 'notification action moved or disabled'
                desk.send('click', 1)

            def dismiss_notification(*titles):
                after_close = None
                for title in titles:
                    notification_action(title, 'Dismiss notification', after_close=after_close)
                    wait(lambda: not a11y.find(title, 'label'), 'the actual notification closes')
                    # The same full snapshot can already contain the next banner.
                    # Only reuse it for consecutive dismissals. Recheck live nodes before clicking.
                    after_close = a11y.last

            if x11_payload is None:
                later = folder/'Later.txt'
                later.write_text('A distinct second drop')
                inodes[later] = later.lstat().st_ino
                generation = application.files_state(run)['generation']
                desk.send('key', 'ctrl+r')
                wait(lambda: (snapshot := application.files_state(run))['generation'] > generation
                     and not snapshot['busy'] and [row['name'] for row in snapshot['rows']] == [later.name],
                     'the second drop starts from the refreshed one-file listing')
                drag([later], TRASH)
                desk.send('mouseup', 1)
                second_drop = wait(lambda: (value := shell()['dock_trash']).get('state') == 'completed'
                                   and value['batch'] != result['batch'] and value,
                                   'the newer Dock drop settles while the original banner is shown')
                assert second_drop['moved'] == 1 and not later.exists()
                notification_action('Items moved to Trash', 'Undo')
                wait(lambda: (value := shell()['dock_trash']).get('state') == 'undone'
                     and value['batch'] == result['batch'], 'the original notification undoes the original batch')
                assert all(os.path.lexists(path) for path in paths) and not later.exists()
                assert len(list((trash/'info').iterdir())) == 1
                assert any(w['id'] == files_id and w['active'] for w in desk.state()['windows'])
                record('the first real Undo button restores only its batch after a newer drop and preserves focus',
                       restored=result['batch'], remaining=second_drop['batch'])
                dismiss_notification('Item moved to Trash', 'Items restored from Trash')
                undo_target, undo_paths = second_drop['batch'], [later]
                paths.append(later)
            else:
                link.write_text('An unrelated file at the original path')
                notification_action('Items moved to Trash', 'Undo')
                wait(lambda: (value := shell()['dock_trash']).get('state') == 'undo_incomplete'
                     and value['batch'] == result['batch'], 'notification Undo reports the collision')
                a11y.node('Trash undo incomplete', 'label')
                assert link.read_text() == 'An unrelated file at the original path' and not link.is_symlink()
                assert all(not os.path.lexists(path) for path in paths[:-1])
                assert all(os.path.lexists(path) for path in moved.values())
                assert not application.windows(control, application.FILES) and launches() == count
                assert any(w['id'] == x11_id and w['active'] for w in desk.state()['windows'])
                link.unlink()
                record('RFB notification Undo reports an occupied path, preserves both items and leaves Files closed',
                       batch=result['batch'])
                dismiss_notification('Trash undo incomplete')
                later = folder/'Later.txt'
                later.write_text('A separate XWayland drop')
                inode = later.lstat().st_ino
                previous = drag([later], TRASH)
                desk.send('mouseup', 1)
                check_source(previous, True)
                second_drop = wait(lambda: (value := shell()['dock_trash']).get('state') == 'completed' and value,
                                   'a new XWayland drag completes after the collision')
                assert second_drop['batch'] != result['batch'] and not later.exists()
                notification_action('Item moved to Trash', 'Undo')
                wait(lambda: (value := shell()['dock_trash']).get('state') == 'undone'
                     and value['batch'] == second_drop['batch'], 'RFB notification Undo restores the new XWayland drop')
                assert later.lstat().st_ino == inode and all(os.path.lexists(path) for path in moved.values())
                assert not application.windows(control, application.FILES) and launches() == count
                record('RFB Undo restores the new XWayland drop with Files still closed and the older batch in Trash',
                       restored=second_drop['batch'], remaining=result['batch'])
                dismiss_notification('Items restored from Trash')

        files = activate_source() if x11_payload is None else desk.open_app('Files', application.FILES)
        files_id = files['id']
        moved_to = None

        def queue_presented():
            nonlocal moved_to
            window = next((w for w in desk.state()['windows'] if w['id'] == files_id and w['active']
                           and w['buffer'] and not w['layout_pending']), None)
            ui = application.files_state(run).get('ui', {})
            box = ui.get('queueButton', {})
            if not (window and ui.get('nativeFocused') and box.get('enabled') and box.get('width', 0) > 0):
                return None
            position = point(window, box)
            if position != moved_to:
                desk.send('mousemove', *position)
                moved_to = position
                return None
            metrics = control.request('metrics')
            return window if metrics['pointer_window'] == files_id and files_id in metrics['presented_windows'] else None

        files = wait(queue_presented, 'Files presents Queue beneath the actual pointer')
        desk.send('mousedown', 1)
        wait(lambda: control.request('metrics')['pointer_internal_pressed_count'] == 1,
             'the Queue button receives its press before release')
        desk.send('mouseup', 1)
        undo = wait(lambda: next((row['geometry'] for row in application.files_state(run).get('ui', {}).get('batchButtons', ())
                                  if row['name'] == 'undo-batch-'+undo_target), None),
                    'Files Queue offers Undo completed for the Dock batch')
        desk.click(files, undo)
        wait(lambda: all(os.path.lexists(path) for path in undo_paths) and any(
            row['id'] == undo_target and row['state'] == 'undone' for row in application.files_state(run)['batches']),
            'the actual Files Undo returns the whole batch')
        assert {path: path.lstat().st_ino for path in paths} == inodes and not list((trash/'info').iterdir())
        assert link.is_symlink() and original.read_text() == 'Link target stays in its original location'
        record('Undo completed restores the entire Dock batch to its original paths and retires Trash metadata')
        if trash_presence:
            rest_pointer()
            presence('empty')
            try:
                wait(lambda: not ImageChops.difference(empty_glyph, trash_glyph()).getbbox(),
                     'the restored Trash icon renders the original empty glyph')
            finally:
                trash_glyph('trash-restored-tile.png')
            record('undoing the last batch returns the painted icon to empty')
            if dock_button(TRASH).get('tool_scale') and shell()['switcher_ui'].get('dock_magnification') and not auto_hide and position == 'bottom':
                def scale_now():
                    return dock_button(TRASH)['tool_scale']
                wait(lambda: scale_now() == 1, 'Trash rests after the pointer leaves')
                x, y = point(dock_surface(), drop_box(dock_button(TRASH)))
                desk.send('mousemove', x-6, y, 'mousemove', x, y)
                wait(lambda: scale_now() > 1, 'fresh pointer motion magnifies Trash again')
                desk.send('mousemove', 60, 160)
                wait(lambda: scale_now() == 1, 'Trash returns to rest after re-entry')
                record('Trash magnification resumes with real pointer motion after a drop')
        return

    navigate(folder)
    desk.send('key', 'ctrl+a')
    wait(lambda: len(application.files_state(run)['selected_rows']) == 2, 'both source files selected')
    if unsupported_targets:
        targets = {NO_FILE_MIME, NO_FILE_ARGUMENT}
        wait(lambda: {row['desktop_id'] for row in shell().get('application_catalog', [])
                      if row['desktop_id'] in targets and row.get('entry_fingerprint')
                      and not row.get('launch_blocked')} == targets,
             'both unsuitable apps are registered and can be launched normally')

        def rejection():
            hint = shell()['switcher_ui'].get('dock_name_hint', {})
            return hint if hint.get('source') == 'file-rejected' else None

        def full_guidance():
            hint = rejection()
            return hint if hint and hint['text'] == 'Choose an app that opens files' and not hint['truncated'] else None

        for target in (NO_FILE_MIME, NO_FILE_ARGUMENT):
            original = launches()
            previous = drag([first, second], target, rejected=True)
            hint = wait(full_guidance, 'an application without a file interface shows guidance while the drag is held')
            assert not dock_button(target, active=True)
            if previous is not None:
                assert not x11_state()['file_drag_accepted']
            panel = dock_surface()
            scale = desk.state()['outputs'][0]['scale']
            x, y = panel['x']+hint['x'], panel['y']+hint['y']
            region = tuple(round(edge*scale) for edge in (x, y, x+hint['width'], y+hint['height']))
            pointer = point(panel, drop_box(dock_button(target)))
            desk.send('mousemove', *point(panel, shell()['switcher_ui']['buttons']['launcher']))
            wait(lambda: not rejection(), 'leaving the application clears the guidance without ending the drag')
            before = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            desk.send('mousemove', *pointer)
            wait(full_guidance, 'returning to the original application shows its guidance again')

            def painted():
                image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
                delta = ImageChops.difference(before.crop(region), image.crop(region)).getbbox()
                return delta if delta and delta[2] - delta[0] >= (region[2]-region[0])/2 else None

            delta = wait(painted, 'the actual rejection hint is painted')
            capture(desk.session['display'], desk.session['xauthority'], base/f'{target}.png', desk.session['host_window'])
            if target == NO_FILE_ARGUMENT:
                reader_button = wait(lambda: dock_button(documents.DESKTOP), 'the adjacent file handler is visible')
                desk.send('mousemove', *point(panel, drop_box(reader_button)))
                wait(lambda: not rejection() and dock_button(documents.DESKTOP, active=True)
                     and (previous is None or x11_state()['file_drag_accepted']),
                     'the same held drag can move to a supported app')
                desk.send('mousemove', *pointer)
                wait(lambda: full_guidance() and not dock_button(documents.DESKTOP, active=True)
                     and (previous is None or not x11_state()['file_drag_accepted']),
                     'returning withdraws the eligible target before the original release')
            desk.send('mouseup', 1)
            wait(lambda: not rejection(), 'releasing the file drag clears the rejected indicator')
            check_source(previous, False)
            assert not review().get('request') and launches() == original
            record('a Dock app without a file interface shows guidance and never receives the offered files',
                   target=target, hint=hint, crop=region, painted_delta=delta)
    fullscreen_id = x11_id if x11_payload is not None else files_id

    def fullscreen_window(window_id, desired=True):
        return next((w for w in desk.state()['windows'] if w['id'] == window_id
                     and w['fullscreen'] is desired and not w['layout_pending'] and w['active']), None)

    def set_fullscreen(desired):
        window_menu(fullscreen_id)
        window_menu(fullscreen_id, operation='fullscreen' if desired else 'unfullscreen')
        if desk.state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
        wait(lambda: fullscreen_window(fullscreen_id, desired), 'the original drag source commits its layout')
        if desired:
            wait(lambda: dock_surface().get('visible') is False, 'fullscreen starts with the Dock hidden')

    if scroll_overflow:
        if fullscreen_source:
            set_fullscreen(True)
            area = reveal_dock(fullscreen=True)
        else:
            area = reveal_dock()
        tray = shell()['switcher_ui']['dock_area']
        for _ in range(24):
            before = shell()['switcher_ui']['dock_scroll']['position']
            if before <= 0:
                break
            desk.send('mousemove', *point(area, tray), 'click', 4)
            wait(lambda: shell()['switcher_ui']['dock_scroll']['position'] < before, 'the tray moves toward its start')
        initial = shell()['switcher_ui']
        scroll = initial['dock_scroll']
        target = next(row for row in initial['dock_buttons'] if row['desktop_id'] == documents.DESKTOP)
        clipping = dict(content=scroll['content_'+extent], viewport=scroll['viewport_'+extent],
                        receiver=target['geometry'], area=initial['dock_area'])
        assert scroll['position'] == 0 and clipping['content'] > clipping['viewport'], clipping
        assert not dock_button(documents.DESKTOP), clipping

        previous = drag([first, second], documents.DESKTOP, fullscreen=fullscreen_source,
                        scroll=1, scroll_only=True)
        desk.send('mouseup', 1)
        check_source(previous, False)
        wait(lambda: not shell()['switcher_ui']['dock_scroll']['file_direction'], 'release clears the scroll region')
        assert not review().get('request') and launches() == original_count
        record('a held file drag scrolls forward and releasing in the scroll area never dispatches files',
               initial_clipping=clipping)

        if minimized_tail:
            for _ in range(12):
                ui = shell()['switcher_ui']
                scroll = ui['dock_scroll']
                last = scroll['content_'+extent] - scroll['viewport_'+extent]
                if abs(scroll['position'] - last) < 1:
                    break
                desk.send('mousemove', *point(area, ui['dock_area']), 'click', 5)
                wait(lambda: shell()['switcher_ui']['dock_scroll']['position'] > scroll['position'],
                     'ordinary scrolling still reaches the minimized thumbnails')
            else:
                raise AssertionError('could not scroll to the minimized section')
            wait(lambda: desk.state()['minimized_dock_previews'],
                 'the compositor still paints the real minimized previews past the file drag limit')
            record('ordinary scrolling still reaches the minimized thumbnails beyond the last drop target')

        if card_file_feedback:
            def in_view_card():
                return next((item for item in reversed(shell()['switcher_ui']['dock_controls'])
                             if item['key'].startswith('minimized:') and item['in_view']), None)

            def guidance():
                view = shell()['switcher_ui'].get('dock_name_hint', {})
                return view if view.get('source') == 'file-drop' else None

            def pixels():
                return capture(desk.session['display'], desk.session['xauthority'],
                               None, desk.session['host_window'])

            card = wait(in_view_card, 'the original minimized tile is fully visible')
            target_key = card['key']
            previous = drag([first, second], documents.DESKTOP, fullscreen=fullscreen_source, card=card)
            hint = wait(guidance, 'the minimized tile gives guidance for the original held file drag')
            assert hint['text'] == 'Drop files on an application icon' and not hint['truncated']
            assert not any(row['drop_active'] for row in shell()['switcher_ui']['dock_buttons'])
            if previous is not None:
                assert not x11_state()['file_drag_accepted']
            scale = desk.state()['outputs'][0]['scale']
            panel = dock_surface()
            x, y = panel['x'] + hint['x'], panel['y'] + hint['y']
            region = tuple(round(edge*scale) for edge in (x, y, x+hint['width'], y+hint['height']))

            tray = shell()['switcher_ui']['buttons']
            desk.send('mousemove', *point(panel, tray['launcher']))
            wait(lambda: not guidance(), 'moving to a Dock utility clears the file-drop hint')
            assert control.request('metrics')['pointer_internal_pressed_count'] == 1
            before = pixels().crop(region)
            desk.send('mousemove', *point(panel, card['geometry']))
            wait(guidance, 'the same held drag shows the hint again over the card')

            def painted():
                frame = pixels().crop(region)
                delta = ImageChops.difference(before, frame).getbbox()
                if delta and delta[2] - delta[0] > frame.width / 2 and delta[3] - delta[1] >= 12:
                    return delta

            changed = wait(painted, 'the actual Dock hint pixels are presented')
            if previous is not None:
                assert not x11_state()['file_drag_accepted']
            record('the rejected file drag displays and retires painted guidance on the original tile',
                   target=target_key, hint=hint, crop=region, painted_delta=changed)
            desk.send('mouseup', 1)
            wait(lambda: not guidance(), 'releasing on the card retires the hint')
            check_source(previous, False)
            original = next(w for w in desk.state()['windows'] if f"minimized:{w['id']}" == target_key)
            assert original['minimized'] and not original['visible']
            assert not review().get('request') and launches() == original_count
            record('releasing on the guided tile leaves the original window minimized and sends no files',
                   target=target_key)

        previous = drag([first, second], documents.DESKTOP, fullscreen=fullscreen_source,
                        scroll=-1, scroll_only=True)
        desk.send('key', 'Escape', 'mouseup', 1)
        check_source(previous, False)
        wait(lambda: not shell()['switcher_ui']['dock_scroll']['file_direction'], 'Escape clears the scroll region')
        assert shell()['switcher_ui']['dock_scroll']['position'] == 0 and not review().get('request')
        record('a held file drag scrolls backward and Escape withdraws the offer')

        previous = drag([first, second], documents.DESKTOP, fullscreen=fullscreen_source, scroll=1)
        desk.send('mouseup', 1)
        window, value = visible_review(documents.DESKTOP, True)
        check_source(previous, True)
        assert value['files'].splitlines() == [str(first), str(second)]
        assert [row['desktop_id'] for row in value['handlers']] == [documents.DESKTOP]
        click_review(window, value, 'open')
        opened = wait(copied_doc, 'the previously clipped application opens both real files')
        assert opened['pid'] != reader['pid'] and launches() == original_count+1
        assert not shell()['switcher_ui']['dock_scroll']['file_direction']
        record('the same held drag leaves the scroll region and delivers both files only to the original clipped target')
        return

    if fullscreen_source:
        set_fullscreen(True)
        previous = drag([first, second], documents.DESKTOP, fullscreen=True, edge_only=True)
        desk.send('key', 'Escape', 'mouseup', 1)
        check_source(previous, False)
        time.sleep(.55)
        assert dock_surface().get('visible') is False and not review().get('request')
        record('canceling a drag in the fullscreen edge strip prevents the delayed reveal')

        previous = drag([first, second], documents.DESKTOP, fullscreen=True,
                        start_at_edge=x11_payload is None)
        assert fullscreen_window(fullscreen_id) and not desk.state()['dock_keyboard']['active']
        desk.send('key', 'Escape', 'mouseup', 1)
        check_source(previous, False)
        wait(lambda: dock_surface().get('visible') is False, 'Escape dismisses the drag-revealed Dock')
        assert not review().get('request') and launches() == original_count
        record('Escape withdraws the accepted fullscreen drag and keeps the original window')
        if x11_payload is None:
            record('a single motion starts the file drag at the edge and reveals the Dock')

        if desk.remote:
            previous = drag([first, second], documents.DESKTOP, fullscreen=True)
            desk.remote.close(control)
            check_source(previous, False)
            wait(lambda: dock_surface().get('visible') is False, 'retiring RFB hides the fullscreen Dock')
            assert not review().get('request') and launches() == original_count
            desk.remote = RemoteInput(desk.session, run, control)
            window_menu(fullscreen_id)
            wait(lambda: fullscreen_window(fullscreen_id), 'the original fullscreen source is usable after reconnect')
            record('disconnect in the fullscreen Dock withdraws the offer without delivery')
        set_fullscreen(False)

    def cancel_two_file_review(previous):
        window, value = visible_review(documents.DESKTOP, True)
        check_source(previous, True)
        assert launches() == original_count and copied_doc() is None
        assert [row['desktop_id'] for row in value['handlers']] == [documents.DESKTOP]
        assert value['files'].splitlines() == [str(first), str(second)]
        assert not value['ui']['defaults']['enabled']
        close_review(window, value)
        assert launches() == original_count and copied_doc() is None

    if lock_commands is not None:
        source_id = x11_id if x11_payload is not None else files_id
        trigger = 'F4' if custom_drag_lock else 'l'
        shortcuts = desk.state()['shortcuts']
        assert shortcuts['bindings']['lock_session'] == 'l'
        if custom_drag_lock:
            bindings = dict(shortcuts['bindings'], lock_session=trigger)
            response = control.request('set_shortcuts', revision=shortcuts['revision'], bindings=bindings)
            assert response['status'] == 'accepted' and desk.state()['shortcuts']['bindings'] == bindings
        with ExitStack() as resources:
            if x11_payload is not None:
                from xdnd_order import XdndOrder
                observer = resources.enter_context(closing(XdndOrder(desk.session)))
            previous, dock_id, requested = drag([first, second], documents.DESKTOP, stop_at_crossing=True)
            # Keep the default immediate lock independent of XdndStatus.
            if custom_drag_lock:
                check_drag_shortcuts(desk, source_id)
                if previous is None:
                    assert application.files_state(run)['ui']['fileDragActive']
                else:
                    assert x11_state()['file_drags_finished'] == previous['file_drags_finished']
                record('Super+Tab and the former Super+L pass through in both release orders without switching')
                desk.send('keydown', 'Super_L', 'mousemove', requested[0]+1, requested[1],
                          'key', trigger, 'keyup', 'Super_L')
            else:
                desk.send('keydown', 'Super_L', 'key', trigger, 'keyup', 'Super_L')
            wait(lambda: (lock_commands/'locked').exists()
                 and control.request('metrics')['session_lock'] == 'locked', 'the test locker has taken over')
            released = None
            if previous is None:
                wait(lambda: not application.files_state(run)['ui']['fileDragActive'],
                     'the Wayland Files drag ends before the host mouseup')
            else:
                check_source(previous, False)
                released = wait(lambda: p if (p := observer.pointer()) and not p['mask'] & 0x1f00 else None,
                                'the X11 device releases its buttons before the host mouseup')
                assert not x11_state()['file_drag_accepted']
            state = control.request('metrics')
            assert not state['presented_windows']
            check_clean_seat(state)
            desk.send('mouseup', 1)
            (lock_commands/'draw').touch()
            wait(lambda: (lock_commands/'painted').exists() and (lock_commands/'keyboard').exists(),
                 'the lock fixture has drawn and received keyboard focus')
            for marker in ('enter-keys', 'depressed-modifiers'):
                assert (lock_commands/marker).read_text().strip() == '0', marker
            desk.send('key', 'z', 'Return')
            wait(lambda: (lock_commands/'rejected').exists(), 'the fixture rejects an invalid response')
            state = control.request('metrics')
            assert state['session_lock'] == 'locked' and not state['presented_windows']
            desk.send('key', 'a', 'Return')
            wait(lambda: control.request('metrics')['session_lock'] == 'unlocked' and any(
                w['id'] == source_id and w['active'] for w in desk.state()['windows']), 'original source regains focus')
            check_clean_seat(control.request('metrics'))
            check_source(previous, False)
            wait(lambda: not dock_button(documents.DESKTOP, active=True), 'unlock leaves the Dock target idle')
            assert not review().get('request') and launches() == original_count and copied_doc() is None
            record('locking during the crossing retires the drag before host release and restores its source',
                   trigger=trigger, source_id=source_id, requested=requested, dock_id=dock_id,
                   pointer_before_host_release=released)

        if custom_drag_lock and x11_payload is None:
            drag([first, second], documents.DESKTOP)
            desk.send('keydown', 'Super_L', 'key', 'Escape')
            wait(lambda: not application.files_state(run)['ui']['fileDragActive'], 'Escape interrupts a Wayland drag')
            desk.send('keydown', trigger)

            def ordinary_keys():
                metrics = control.request('metrics')
                assert metrics['session_lock'] == 'unlocked', 'Escape left a stale Super chord armed'
                return (metrics['keyboard_forwarded_pressed_count'] == 2
                        and metrics['keyboard_modifiers']['logo'] and not metrics['system_keys']['pending_prefix'])

            wait(ordinary_keys, 'the interrupted chord belongs to the application')
            desk.send('keyup', trigger, 'keyup', 'Super_L', 'mouseup', 1)
            wait(lambda: not control.request('metrics')['pointer_buttons_pressed'], 'the host release arrives')
            check_clean_seat(control.request('metrics'))
            assert not review().get('request') and launches() == original_count and copied_doc() is None
            record('Escape breaks the pending drag lock chord without locking or delivering files')

    if retire_on_crossing or release_on_crossing:
        from xdnd_order import XdndOrder

        previous_remote = desk.remote
        log = run/'compositor.log'
        evidence = {}
        diagnostic = base/('xdnd-retire.json' if retire_on_crossing else 'xdnd-release.json')
        with closing(XdndOrder(desk.session)) as observer:
            if background:
                dock = reveal_dock()
                button = reveal_drop_target(dock, documents.DESKTOP)
                background.start(observer, point(dock, drop_box(button)))
            enter_atom = observer.x.XInternAtom(observer.display, b'XdndEnter', 1)
            offset = log.stat().st_size
            previous, dock_id, requested = drag([first, second], documents.DESKTOP, stop_at_crossing=True)
            try:
                # No acceptance, status or log read between the crossing motion and the terminal input.
                if retire_on_crossing:
                    retired = previous_remote.close(control)
                    evidence.update(lease_generation=previous_remote.active['lease_generation'],
                                    terminal_count=retired['terminal_count'])
                else:
                    desk.send('mouseup', 1)
                    wait(lambda: x11_state()['file_drags_finished'] == previous['file_drags_finished'] + 1,
                         'the real X11 source ends after a quick release')
                metrics = control.request('metrics')
                evidence.update(requested=requested, dock_id=dock_id, pointer_window=metrics['pointer_window'])
                assert evidence['pointer_window'] == dock_id, 'the crossing motion did not reach the Dock'
                check_clean_seat(metrics)
                if retire_on_crossing:
                    check_source(previous, False)
                wait(lambda: not dock_button(documents.DESKTOP, active=True), 'no highlighted Dock receiver')
                wait(lambda: (p := observer.pointer()) and not p['mask'] & 0x1f00, 'X11 buttons 1–5 released')
            finally:
                with log.open('rb') as stream:
                    stream.seek(offset)
                    evidence.update(crossing_observation(stream.read().decode(errors='replace'), enter_atom))
                evidence['pointer'] = observer.pointer()
                state = x11_state()
                evidence['state'] = {k: state.get(k) for k in (
                    'file_drags_started', 'file_drags_finished', 'file_drag_reads', 'file_drag_accepted')}
                if background:
                    evidence['background'] = {k: v for k, v in background.read().items() if k != 'data'}
                diagnostic.write_text(json.dumps(evidence, indent=2)+'\n')
            if background:
                from validation_x11_receiver import root_child
                assert requested == background.center, 'the Dock target shifted outside the measured point'
                wait(lambda: root_child(observer, requested) == evidence['background']['xid'],
                     'the same X11 receiver remains under the target after the drag icon leaves')
                background.check_empty()
        assert evidence['pointer'] and not evidence['pointer']['mask'] & 0x1f00, evidence  # X buttons 1–5
        assert evidence['state']['file_drags_started'] == previous['file_drags_started'] + 1
        assert not evidence['state']['file_drag_accepted']

    if release_on_crossing:
        # A quick but genuinely negotiated drop still requires the normal, exact confirmation.
        if state['file_drag_reads'] != previous['file_drag_reads']:
            assert all(evidence.get(k) for k in ('accepted_status', 'released', 'dropped', 'delivered')), evidence
            cancel_two_file_review(previous)
        else:
            assert not evidence.get('dropped') and not evidence.get('delivered'), evidence
            check_source(previous, False)
        assert not review().get('request') and launches() == original_count and copied_doc() is None
        record('quick X11 release never opens files without confirmation', **evidence)

    if retire_on_crossing:
        assert not any(evidence.get(k) for k in ('released', 'dropped', 'delivered')), evidence
        assert not review().get('request') and launches() == original_count and copied_doc() is None
        reconnect_pointer(check_reset=True)
        assert desk.remote.lease != previous_remote.lease and not desk.remote.buttons
        assert desk.remote.active['lease_generation'] > evidence['lease_generation']
        assert desk.remote.active['terminal_count'] == retired['terminal_count'] == previous_remote.active['expected_terminal']
        assert any(w['id'] == x11_id and w['pid'] == desk.session['x11_pid'] and w['active']
                   for w in desk.state()['windows'])
        check_source(previous, False)
        assert not review().get('request') and launches() == original_count and copied_doc() is None
        record('RFB retirement immediately after crossing leaves the original X11 source usable without delivery',
               new_generation=desk.remote.active['lease_generation'], **evidence)

    if ordinary_button:
        origin = next(w for w in desk.state()['windows'] if w['id'] == x11_id)
        widgets = helpers.read(run/'x11-geometry.json')

        def widget_point(name):
            return point(origin, dict(zip(('x', 'y', 'width', 'height'), widgets[name])))

        initial = x11_state()
        assert not initial['dialog_open']
        dock = reveal_dock()
        destination = point(dock, drop_box(reveal_drop_target(dock, documents.DESKTOP)))
        start = widget_point('dialog_button')

        def hold_button(observer):
            desk.send('mousemove', *start)
            wait(lambda: control.request('metrics')['pointer_window'] == x11_id, 'original X11 GTK button')
            desk.send('mousedown', 1)
            wait(lambda: (p := observer.pointer()) and p['mask'] & 0x100, 'X11 receives the ordinary button press')

        with closing(XdndOrder(desk.session)) as observer:
            hold_button(observer)
            desk.send('mousemove', *destination)
            if retire_on_crossing:
                old = desk.remote
                old.close(control)
            else:
                desk.send('mouseup', 1)
            wait(lambda: (p := observer.pointer()) and not p['mask'] & 0x1f00, 'ordinary X11 button released')
            metrics = control.request('metrics')
            check_clean_seat(metrics)
            assert metrics['pointer_window'] == dock['id'], 'ordinary crossing never reached the Dock'
            released = observer.pointer()
            assert released and not released['mask'] & 0x1f00
            assert not x11_state()['dialog_open'], 'the retiring release activated the original GTK button'
        if retire_on_crossing:
            desk.remote = RemoteInput(desk.session, run, control)
            assert desk.remote.active['lease_generation'] > old.active['lease_generation']
            check_clean_seat(control.request('metrics'))
        if desk.remote:
            with closing(XdndOrder(desk.session)) as observer:
                hold_button(observer)
                cancel_button_crossing(desk.remote, destination)
                wait(lambda: (p := observer.pointer()) and not p['mask'] & 0x1f00, 'X11 receives the cancelled up')
                metrics = control.request('metrics')
                cancelled = dict(start=start, requested=destination, pointer=observer.pointer(),
                                 pointer_window=metrics['pointer_window'], dialog_open=x11_state()['dialog_open'])
                (base/'xdnd-button-cancel.json').write_text(json.dumps(cancelled, indent=2)+'\n')
                check_clean_seat(metrics)
                assert cancelled['pointer_window'] == dock['id'] and not cancelled['dialog_open'], cancelled
                if desk.state()['outputs'][0]['scale'] == 1:
                    assert cancelled['pointer']['xy'] == list(destination), cancelled
        # A subsequent edit in the same client orders the negative check after GTK processed the release.
        desk.send('mousemove', *widget_point('entry'))
        wait(lambda: control.request('metrics')['pointer_window'] == x11_id, 'same X11 client receives new input')
        desk.send('click', 1, 'key', 'End', 'x')
        wait(lambda: x11_state()['text'] == initial['text'] + 'x', 'ordinary drag-out did not open a modal dialog')
        state = x11_state()
        assert not state['dialog_open'] and state['file_drags_started'] == initial['file_drags_started']
        assert not review().get('request') and launches() == original_count and copied_doc() is None
        if desk.remote:
            record('RFB pointer cancellation delivers the final motion before its cleanup release', **cancelled)
        desk.send('mousemove', *start, 'click', 1)
        wait(lambda: x11_state()['dialog_open'] and any(w['title'] == 'Luma X11 Probe Dialog'
             and w['parent'] == x11_id and w['active'] for w in desk.state()['windows']),
             'only a fresh click on the same GTK button opens its modal child')
        desk.send('key', 'Escape')
        wait(lambda: not x11_state()['dialog_open'] and any(w['id'] == x11_id and w['active']
             for w in desk.state()['windows']), 'Escape restores the original X11 client')
        record('ordinary GTK button drag-out never activates the button or leaves X11 pressed',
               start=start, requested=destination, pointer=released)

    if background:
        # A half-covered real target is useful only if it accepts a genuine X11 drag.
        background.check_empty()
        wait(lambda: not background.read()['active'], 'the background receiver is idle')
        previous, _, _ = drag([first], documents.DESKTOP, stop_at_crossing=True, crossing_point=background.exposed)
        wait(lambda: control.request('metrics')['pointer_window'] == background.window_id
             and background.read()['active'] and x11_state()['file_drag_accepted'],
             'the exposed part of the same X11 target accepts a file')
        background.check_empty()
        desk.send('mouseup', 1)
        check_source(previous, True)
        received = wait(lambda: data if (data := background.read())['drops'] else None,
                        'the actual X11 receiver gets the file')
        assert received['drops'] == 1 and received['data'].splitlines() == [first.as_uri()]
        assert not review().get('request') and launches() == original_count and copied_doc() is None
        background.close()
        record('the X11 destination behind the Dock received only its own explicit drop',
               exposed=background.exposed, explicit_drops=received['drops'])

    previous = drag([first, second], documents.DESKTOP)
    assert not review().get('request') and launches() == original_count
    desk.send('key', 'Escape')
    wait(lambda: not dock_button(documents.DESKTOP, active=True), 'Escape clears the Dock highlighting')
    desk.send('mouseup', 1)
    check_source(previous, False)
    assert not review().get('request') and launches() == original_count
    record('Escape while the Dock accepts the drag leaves no request or launch')

    if desk.remote:
        previous = drag([first, second], documents.DESKTOP)
        desk.remote.close(control)
        wait(lambda: not dock_button(documents.DESKTOP, active=True), 'retiring RFB lease clears the Dock target')
        if auto_hide:
            wait(lambda: dock_surface().get('visible') is False, 'retiring RFB hides the pointer-revealed Dock')
        assert not review().get('request') and launches() == original_count
        check_source(previous, False)
        reconnect_pointer()
        record('disconnect while held withdraws the Dock offer without a review or launch')

    if fullscreen_source:
        set_fullscreen(True)
    previous = drag([first, second], documents.DESKTOP, fullscreen=fullscreen_source)
    desk.send('mouseup', 1)
    cancel_two_file_review(previous)
    record('multi-file drop selects only the targeted application and Cancel opens nothing')
    if fullscreen_source:
        wait(lambda: fullscreen_window(fullscreen_id), 'Cancel returns to the exact fullscreen drag source')
        assert dock_surface().get('visible') is False
        record('canceling the full-screen drop review restores the full-screen source and hides the Dock')
        set_fullscreen(False)

    navigate(home/'Pictures')
    previous = drag([home/'Pictures/example.png'], documents.DESKTOP)
    desk.send('mouseup', 1)
    window, value = visible_review(documents.DESKTOP, False)
    check_source(previous, True)
    assert 'does not open image/png' in value['message']
    assert not value['handlers'] and launches() == original_count
    close_review(window, value)
    record('the targeted application receives clear feedback for an undeclared concrete file type')

    navigate(folder)
    previous = drag([first], documents.DESKTOP)
    desk.send('mouseup', 1)
    window, value = visible_review(documents.DESKTOP, True)
    check_source(previous, True)
    previous_entry = entry.read_bytes()
    fingerprint = value['dock_drop']['entry_fingerprint']
    entry.write_bytes(previous_entry.replace(b'Name=Document Reader', b'Name=Replacement Reader'))
    click_review(window, value, 'open')
    window, value = visible_review(documents.DESKTOP, False)
    assert 'application changed' in value['message'] and launches() == original_count
    assert not value['handlers'] and copied_doc() is None
    close_review(window, value)
    entry.write_bytes(previous_entry)
    dock = reveal_dock()
    launcher = shell()['switcher_ui']['buttons']['launcher']
    desk.click(dock, launcher)
    wait(lambda: shell().get('catalog_popup_visible') and any(
        row['desktop_id'] == documents.DESKTOP and row['entry_fingerprint'] == fingerprint
        for row in shell().get('application_catalog', [])), 'Launcher refreshes the original desktop entry')
    desk.send('key', 'Escape')
    wait(lambda: not shell().get('catalog_popup_visible'), 'Launcher closes normally')
    record('changing the targeted desktop entry withdraws its open action without switching to the replacement')

    if capability_change:
        incompatible_entry = previous_entry.replace(b'MimeType=text/plain;', b'MimeType=image/png;')
        assert incompatible_entry != previous_entry

        def catalog_reader():
            return next((row for row in shell()['application_catalog'] if row['desktop_id'] == documents.DESKTOP), {})

        capability = catalog_reader().get('file_drop_capability')

        def declaration(expected):
            row = catalog_reader()
            return (row.get('entry_fingerprint') == fingerprint
                    and bool(row.get('file_drop_capability'))
                    and (row['file_drop_capability'] == capability) == expected)

        previous = drag([first], documents.DESKTOP)
        desk.send('mouseup', 1)
        window, value = visible_review(documents.DESKTOP, True)
        check_source(previous, True)
        entry.write_bytes(incompatible_entry)
        click_review(window, value, 'open')
        window, value = visible_review(documents.DESKTOP, False)
        assert 'application changed' in value['message'] and launches() == original_count and copied_doc() is None
        assert value['dock_drop']['entry_fingerprint'] == fingerprint
        wait(lambda: declaration(False), 'only the file capability in the registered application changed')
        close_review(window, value)
        entry.write_bytes(previous_entry)
        wait(lambda: declaration(True), 'the original MIME declaration is available again')
        record('a MIME-only edit invalidates the original review before launch without changing its app identity',
               fingerprint=fingerprint, capability=capability)

        if refusal is not None:
            trace = run/'compositor.log'
            offset = trace.stat().st_size
        previous = drag([first], documents.DESKTOP)
        entry.write_bytes(incompatible_entry)
        wait(lambda: declaration(False), 'the file capability changes while the original drag remains held')
        assert control.request('metrics')['pointer_internal_pressed_count'] == 1
        released_ns = time.monotonic_ns() if previous is not None else None
        desk.send('mouseup', 1)
        wait(lambda: not dock_button(documents.DESKTOP, active=True), 'releasing the old drop clears its highlight')
        check_source(previous, False)
        if previous is not None:
            completed = time.monotonic_ns()
            state = desk.state()
            original = next((w for w in state['windows'] if w['id'] == x11_id), {})
            (base/'dock-capability-source.json').write_text(json.dumps(dict(
                release_to_finished_ms=(completed-released_ns)/1e6, window=x11_id,
                mapped=original.get('mapped'), visible=original.get('visible'),
                initial=x11_window['x11_owner']['binding'],
                current=(original.get('x11_owner') or {}).get('binding'),
                owners=state['window_owners'],
            ), indent=2)+'\n')
            check_x11_source(original)
            if refusal is not None:
                with trace.open('rb') as stream:
                    stream.seek(offset)
                    events = stream.read().decode(errors='replace')
                refusal.update(check_unread_refusal(events, original['xwayland_generation'], control))
        assert not review().get('request') and launches() == original_count
        entry.write_bytes(previous_entry)
        wait(lambda: declaration(True), 'the next drag can use the restored application capability')
        record('a capability change under a held pointer withdraws the drop before requesting the file offer')

    navigate(folder)
    desk.send('key', 'ctrl+a')
    wait(lambda: len(application.files_state(run)['selected_rows']) == 2, 'both source items selected again')
    if fullscreen_source:
        set_fullscreen(True)
    previous = drag([first, second], documents.DESKTOP, fullscreen=fullscreen_source)
    desk.send('mouseup', 1)
    window, value = visible_review(documents.DESKTOP, True)
    check_source(previous, True)
    click_review(window, value, 'open')
    opened = wait(copied_doc, 'new managed reader opened both actual documents')
    assert opened['pid'] != reader['pid'] and launches() == original_count+1
    wait(lambda: not review().get('request'), 'Dock content review settles when reader maps')
    assert first.read_text() == 'Dropped text one' and second.read_text() == 'Dropped text two'
    record('actual Open sends both files to the bound managed reader which reads their contents')
    if fullscreen_source:
        record('the fullscreen drag opens both actual files in the selected application')
        set_fullscreen(False)
    if auto_hide:
        record('dragging to the bottom edge reveals the original hidden Dock and delivers the offered files')
    if pinned:
        assert read_private_json(base/'profile/config/luma/dock-pins.json', 4096) == dict(
            version=1, entries=[documents.DESKTOP, FOLDER_HANDLER])
        assert not shell()['switcher_ui']['dock_pin_drag']['active']
        record('offering actual files over a visible grip reaches the application and keeps the pin order')

    navigate(home/'Folders')
    initial_windows = {window['id'] for window in application.windows(control, application.FILES)}
    if dock_client_reflow is not None:
        check_dock_reflow(desk, files_id, initial_windows, dock_client_reflow, independent=True)
        record('the hovered Dock stays visible while one independent Wayland window opens and closes')
    if dock_reflow is not None:
        check_dock_reflow(desk, files_id, initial_windows, dock_reflow)
    else:
        desk.send('key', 'ctrl+n')
    sibling = wait(lambda: next((window for window in application.windows(control, application.FILES)
                                 if window['id'] not in initial_windows), None), 'second window of the same Files instance')
    assert sibling['pid'] == source['pid']
    application.expect_tabs(run, [home/'Folders'], 0, slot=2)
    if dock_reflow is not None:
        assert sibling['id'] == dock_reflow['sibling']
        record('the hovered Dock stays visible while a new Files window widens it and then rejoins the original group')
    if x11_payload is not None:
        tile(sibling['id'], 'left')
    activate_source()
    reply = control.request('dock_folder_reserve', action_id='f'*32,
                            application=str(activate_source()['application']))
    assert reply['status'] == 'rejected' and reply['reason'] == 'shell_not_registered'
    record('an ordinary control peer cannot reserve a direct Files drop')

    previous = drag([home/'Folders/Open me'], FOLDER_HANDLER)
    desk.send('key', 'Escape')
    wait(lambda: not dock_button(FOLDER_HANDLER, active=True), 'Escape clears the Files Dock offer')
    desk.send('mouseup', 1)
    check_source(previous, False)
    assert not desk.state().get('dock_folder_drop') and not review().get('request')
    application.expect_tabs(run, [home/'Folders'], 0)
    record('Escape cancels a folder drop before changing either existing Files window')

    if desk.remote:
        previous = drag([home/'Folders/Open me'], FOLDER_HANDLER)
        desk.remote.close(control)
        wait(lambda: not dock_button(FOLDER_HANDLER, active=True), 'retiring the RFB lease clears the Files Dock offer')
        assert not desk.state().get('dock_folder_drop') and not review().get('request')
        application.expect_tabs(run, [home/'Folders'], 0)
        check_source(previous, False)
        reconnect_pointer()
        record('retiring a live RFB drag cannot open a folder in the existing Files window')

    previous = drag([home/'Folders/Open me'], FOLDER_HANDLER)
    desk.send('mouseup', 1)
    def opened_folder(previous_action=None):
        state = desk.state()
        assert not any(window['shell_panel'] == 'content_dialog' and window['visible']
                       for window in state['windows'])
        status = state.get('dock_folder_drop') or {}
        if status.get('status') == 'opened' and status.get('action_id') != previous_action:
            return status
    assert wait(opened_folder, 'original Files window acknowledges the physical Dock drop')['window'] == files_id
    check_source(previous, True)
    application.expect_tabs(run, [home/'Folders', home/'Folders/Open me'], 1)
    application.expect_tabs(run, [home/'Folders'], 0, slot=2)
    assert len(application.windows(control, application.FILES)) == 2 and launches() == original_count+1
    wait(lambda: not review().get('request'), 'direct folder drop closes without a confirmation')
    record('releasing over the Files Dock entry opens a tab in the exact existing window without launching')

    application.navigate(desk, home/'Pictures')
    application.expect_tabs(run, [home/'Folders', home/'Pictures'], 1)
    folder_receipt = opened_folder()
    previous = drag([home/'Pictures/example.png'], FOLDER_HANDLER)
    desk.send('mouseup', 1)
    window, value = visible_review(FOLDER_HANDLER, False)
    check_source(previous, True)
    assert 'does not open image/png' in value['message'] and not value['handlers']
    assert desk.state()['dock_folder_drop']['action_id'] != folder_receipt['action_id']
    close_review(window, value)
    application.expect_tabs(run, [home/'Folders', home/'Pictures'], 1)
    assert launches() == original_count+1
    record('dropping an unsupported file into the existing Files target reports the type without opening a tab')

    if multiple_folders:
        folders = [home/'Folders/Open me', home/'Folders/Open too']
        activate_source()
        desk.send('key', 'ctrl+shift+Tab')
        application.expect_tabs(run, [home/'Folders', home/'Pictures'], 0)
        if x11_payload is None:
            desk.send('key', 'ctrl+a')
            wait(lambda: len(application.files_state(run)['selected_rows']) == 2, 'both source folders selected')
        previous_action = desk.state()['dock_folder_drop']['action_id']
        previous = drag(folders, FOLDER_HANDLER)
        desk.send('mouseup', 1)
        receipt = wait(lambda: opened_folder(previous_action), 'Files acknowledges both dropped folders')
        assert receipt['window'] == files_id
        check_source(previous, True)
        application.expect_tabs(run, [home/'Folders', home/'Pictures', *folders], 3)
        application.expect_tabs(run, [home/'Folders'], 0, slot=2)
        assert {w['id'] for w in application.windows(control, application.FILES)} == {files_id, sibling['id']}
        assert launches() == original_count+1
        wait(lambda: not review().get('request'), 'both folders open without a confirmation')
        record('a single drop opens both folders in the original Files window and preserves both existing tab lists')

        if x11_payload is not None and pinned:
            from application_content import ContentIntent, MAX_FILES_TABS

            too_many = [home/'Capacity'/str(number) for number in range(MAX_FILES_TABS-3)]
            for path in too_many:
                path.mkdir(parents=True)
            previous = drag(too_many, FOLDER_HANDLER)
            desk.send('mouseup', 1)
            window, value = visible_review(FOLDER_HANDLER, False)
            check_source(previous, True)
            assert 'could not open the selection' in value['message']
            rejected = desk.state()['dock_folder_drop']
            assert rejected['status'] == 'rejected' and rejected['window'] == files_id
            application.expect_tabs(run, [home/'Folders', home/'Pictures', *folders], 3)
            application.expect_tabs(run, [home/'Folders'], 0, slot=2)
            assert launches() == original_count+1
            close_review(window, value)
            record('an oversized drop leaves the original window unchanged when there are too few free tab slots')

            at_capacity = too_many[:-1]
            content = ContentIntent.parse(dict(version=2, sources=[folder_source(path) for path in at_capacity],
                                               dock_drop_capability='a'*64))
            wire_bytes = len(content.encoded())
            assert 4096 < wire_bytes <= 6144
            previous = drag(at_capacity, FOLDER_HANDLER)
            desk.send('mouseup', 1)
            receipt = wait(lambda: opened_folder(rejected['action_id']), 'Files acknowledges an intent beyond 4 KiB')
            assert receipt['window'] == files_id
            check_source(previous, True)
            application.expect_tabs(run, [home/'Folders', home/'Pictures', *folders, *at_capacity], MAX_FILES_TABS-1)
            application.expect_tabs(run, [home/'Folders'], 0, slot=2)
            assert launches() == original_count+1
            record('a long intent fills the remaining slots in the same Files window via a descriptor', wire_bytes=wire_bytes)

            activate_source()
            desk.send('key', 'ctrl+q')
            wait(lambda: not application.windows(control, application.FILES), 'both windows of the original Files app close')
            window_menu(x11_id)
            previous = drag(folders, FOLDER_HANDLER)
            desk.send('mouseup', 1)
            window, value = visible_review(FOLDER_HANDLER, True)
            check_source(previous, True)
            assert value['files'].splitlines() == list(map(str, folders))
            assert launches() == original_count+1
            click_review(window, value, 'open')
            def new_window():
                opened = application.windows(control, application.FILES)
                return opened[0] if len(opened) == 1 else None
            fresh = wait(new_window, 'the reviewed batch launches one Files window')
            assert fresh['id'] not in (files_id, sibling['id']) and launches() == original_count+2
            application.expect_tabs(run, folders, 1)
            record('the pinned Files entry with no window opens both reviewed folders in one new window')


def folder_source(path):
    from application_content import FIELDS, current_identity

    identity = dict(zip(FIELDS, current_identity(path.stat())))
    return dict(uri=path.as_uri(), identity=identity, target_identity=identity)


def check_folder_identity(home, record, product, *, multiple_folders):
    folder = home/'Replaceable folder'
    folder.mkdir()
    intent = dict(version=2, sources=[folder_source(folder)])
    command = [sys.executable, str(product/'scripts/content_open_worker.py'), '--validate-folder']

    def validate():
        result = subprocess.run(command, input=json.dumps(intent)+'\n', capture_output=True,
                                text=True, check=True, timeout=5)
        return json.loads(result.stdout)

    assert validate()['path'] == str(folder)
    folder.rename(home/'Previous folder')
    folder.mkdir()
    result = validate()
    assert result['status'] == 'error' and 'changed' in result['message']
    record('the receiving Files worker rejects a replacement directory with the same path')
    if multiple_folders:
        stable = home/'Stable folder'
        stable.mkdir()
        intent.update(sources=[folder_source(stable), folder_source(folder)], dock_drop_capability='a'*64)
        assert validate()['paths'] == [str(stable), str(folder)]
        folder.rename(home/'Removed folder')
        folder.mkdir()
        result = validate()
        assert result['status'] == 'error' and 'changed' in result['message'] and 'paths' not in result
        record('a stale directory in the batch prevents even the unchanged directory from being handed to Files')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--xwayland-source', action='store_true')
    parser.add_argument('--trace-xdnd-order', action='store_true',
                        help='observe X11 server events during the first Dock acceptance check')
    crossing = parser.add_mutually_exclusive_group()
    crossing.add_argument('--retire-on-crossing', action='store_true',
                          help='disconnect RFB on the first normal X11 crossing without waiting for acceptance')
    crossing.add_argument('--release-on-crossing', action='store_true',
                          help='release the button on the first normal X11 crossing without waiting for acceptance')
    crossing.add_argument('--lock-on-crossing', action='store_true',
                          help='lock during a Files or X11 crossing with the host mouse button still down')
    parser.add_argument('--custom-drag-lock', action='store_true',
                        help='rebind Lock to Super+F4 and check Super+Tab and the previous binding during the drag')
    parser.add_argument('--x11-behind', action='store_true',
                        help='check a real X11 URI destination behind the bottom Dock plus its exposed positive control')
    parser.add_argument('--ordinary-button', action='store_true',
                        help='also cross from a real X11 GtkButton with no file drag')
    parser.add_argument('--pinned', action='store_true', help='offer the files over a visible reorder grip')
    parser.add_argument('--auto-hide', action='store_true', help='reveal the hidden Dock while dragging')
    parser.add_argument('--check-dock-reflow', action='store_true',
                        help='require observed Dock growth and shrinkage under stationary edge hover')
    parser.add_argument('--check-dock-client-reflow', action='store_true',
                        help='open and close a separate Wayland fixture before the regular Ctrl+n check')
    parser.add_argument('--fullscreen-source', action='store_true', help='offer files from the fullscreen source')
    parser.add_argument('--scroll-overflow', action='store_true', help='expose a clipped target during an actual file drag')
    parser.add_argument('--minimized-tail', action='store_true', help='add minimized thumbnails beyond the last application')
    parser.add_argument('--card-file-feedback', action='store_true',
                        help='check file drag guidance and rejection on an independent minimized tile')
    parser.add_argument('--unsupported-targets', action='store_true',
                        help='check rejection for apps without declared file types or file arguments')
    parser.add_argument('--capability-change', action='store_true',
                        help='change MIME declarations during a drag and again during review')
    parser.add_argument('--expect-prompt-refusal', action='store_true',
                        help='require the unread X11 offer to finish before the two-second Dock receipt expires')
    parser.add_argument('--multiple-folders', action='store_true', help='offer several folders in one Dock drag')
    parser.add_argument('--trash-drop', action='store_true', help='move local files to Trash from the dedicated Dock tile and undo the batch')
    parser.add_argument('--trash-notification-undo', action='store_true', help='use a real Trash notification action after the drop')
    parser.add_argument('--trash-presence', action='store_true', help='check the painted empty and full Trash icon')
    parser.add_argument('--dock-position', choices=('bottom', 'left', 'right'), default='bottom')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    check_reflow = args.check_dock_reflow or args.check_dock_client_reflow
    if check_reflow and (not args.auto_hide or not args.xwayland_source or args.dock_position != 'bottom'
                         or args.fullscreen_source or args.scroll_overflow or args.trash_drop):
        parser.error('Dock reflow checks require --auto-hide --xwayland-source on the bottom Dock '
                     'without fullscreen, scroll overflow or Trash')
    if args.capability_change and (args.trash_drop or args.scroll_overflow):
        parser.error('--capability-change needs the application drop path, which Trash and overflow skip')
    if args.expect_prompt_refusal and not (args.xwayland_source and args.capability_change):
        parser.error('--expect-prompt-refusal requires --xwayland-source and --capability-change')
    if args.trace_xdnd_order and not args.xwayland_source:
        parser.error('--trace-xdnd-order requires --xwayland-source')
    if args.retire_on_crossing and not args.remote_input:
        parser.error('--retire-on-crossing requires --remote-input')
    if args.ordinary_button and not (args.retire_on_crossing or args.release_on_crossing):
        parser.error('--ordinary-button requires a crossing check')
    if args.x11_behind and not (args.retire_on_crossing or args.release_on_crossing):
        parser.error('--x11-behind requires --retire-on-crossing or --release-on-crossing')
    if args.x11_behind and args.dock_position != 'bottom':
        parser.error('--x11-behind requires the bottom Dock')
    if args.custom_drag_lock and not args.lock_on_crossing:
        parser.error('--custom-drag-lock requires --lock-on-crossing')
    if (args.retire_on_crossing or args.release_on_crossing) and not args.xwayland_source:
        parser.error('X11 release and disconnect checks require --xwayland-source')
    if args.retire_on_crossing or args.release_on_crossing or args.lock_on_crossing:
        if args.auto_hide or args.scroll_overflow or args.trash_drop:
            parser.error('crossing checks require the normal visible Dock application target')
    if args.minimized_tail and not args.scroll_overflow:
        parser.error('--minimized-tail requires --scroll-overflow')
    if args.card_file_feedback and not args.minimized_tail:
        parser.error('--card-file-feedback requires --minimized-tail')
    if args.trash_notification_undo and not args.trash_drop:
        parser.error('--trash-notification-undo requires --trash-drop')
    if args.trash_presence and not args.trash_drop:
        parser.error('--trash-presence requires --trash-drop')
    base = verification_root(ROOT)/f'dock-file-drop-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    if args.pinned or args.auto_hide or args.scroll_overflow or args.unsupported_targets or args.dock_position != 'bottom':
        SessionProfile(base/'profile').close()
        config = base/'profile/config/luma'
        config.mkdir(parents=True, exist_ok=True, mode=0o700)
        if args.scroll_overflow:
            # Compact bottom icons can fit the former 12 fillers and the receiver at 1280 px.
            count = 20 if args.dock_position == 'bottom' else 12
            fillers = [f'org.luma.DockScrollFixture{i}.desktop' for i in range(count)]
            for i, entry in enumerate(fillers):
                install_fixture_entry(base/'profile/data', entry, f'Scroll Fixture {i}', ['/usr/bin/true'])
            write_private_json(config/'dock-pins.json',
                               dict(version=1, entries=[FOLDER_HANDLER, *fillers,
                                   *([THUMBNAIL_APP+'.desktop'] if args.minimized_tail else []), documents.DESKTOP]))
        elif args.pinned:
            write_private_json(config/'dock-pins.json', dict(version=1, entries=[documents.DESKTOP, FOLDER_HANDLER]))
        if args.unsupported_targets:
            install_fixture_entry(base/'profile/data', NO_FILE_MIME, 'No File Types', ['/usr/bin/true'],
                                  visible=True, file_argument=True)
            install_fixture_entry(base/'profile/data', NO_FILE_ARGUMENT, 'No File Arguments', ['/usr/bin/true'],
                                  visible=True, mime_types=['text/plain'])
            pins = read_private_json(config/'dock-pins.json', 4096) if (config/'dock-pins.json').exists() else dict(version=1, entries=[])
            pins['entries'][:0] = [NO_FILE_MIME, NO_FILE_ARGUMENT]
            write_private_json(config/'dock-pins.json', pins)
        if args.auto_hide or args.dock_position != 'bottom' or args.minimized_tail:
            appearance = dict(version=1, scheme='light',
                              dock_auto_hide=args.auto_hide, dock_position=args.dock_position)
            if args.minimized_tail:
                appearance['dock_separate_minimized'] = True
            write_private_json(config/'appearance.json', appearance)
    x11_payload = base/'xdnd-uri-list' if args.xwayland_source else None
    (home/'Incoming').mkdir()
    (home/'Incoming/01-文档.txt').write_text('Dropped text one')
    (home/'Incoming/02-file.txt').write_text('Dropped text two')
    (home/'Folders/Open me').mkdir(parents=True)
    if args.multiple_folders:
        (home/'Folders/Open too').mkdir()
    (home/'Pictures').mkdir()
    Image.new('RGB',(16,16),'blue').save(home/'Pictures/example.png')
    paths = ('shell/Shell.qml','shell/main.py','shell/ContentOpenWindow.qml','shell/content_open.py','scripts/application_model.py',
             'files/folder_drop.py','files/window_placement_client.c','protocols/luma-folder-open-v1.xml','scripts/build.sh',
             'scripts/content_open_worker.py','scripts/content_handlers.py','scripts/desktop_catalog.py','scripts/application_content.py',
             'shell/dock_trash.py', 'files/file_queue.py', 'files/trash_monitor.py', 'files/trash_entries.py',
             'shell/NotificationBanner.qml', 'shell/NotificationBadge.qml', 'shell/DockArtwork.qml', 'shell/notifications.py',
             'scripts/notification_service.py', 'tests/clients/gtk_probe.py', 'dependencies/smithay/source.json',
             'dependencies/smithay/0016-xwayland-file-drag-import.patch',
             'dependencies/smithay/0017-xwm-retired-window-errors.patch')
    result = dict(passed=False,checks=[], xwayland_source=args.xwayland_source, pinned=args.pinned,
                  lock_on_crossing=args.lock_on_crossing, custom_drag_lock=args.custom_drag_lock,
                  retire_on_crossing=args.retire_on_crossing, release_on_crossing=args.release_on_crossing,
                  x11_behind=args.x11_behind, ordinary_button=args.ordinary_button,
                  auto_hide=args.auto_hide, fullscreen_source=args.fullscreen_source,
                  scroll_overflow=args.scroll_overflow, dock_position=args.dock_position,
                  minimized_tail=args.minimized_tail, card_file_feedback=args.card_file_feedback,
                  unsupported_targets=args.unsupported_targets, capability_change=args.capability_change,
                  multiple_folders=args.multiple_folders, trash_drop=args.trash_drop,
                  trash_notification_undo=args.trash_notification_undo, trash_presence=args.trash_presence,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST')
    launcher, product = None, ROOT
    if args.installed_bundle:
        store, name = args.installed_bundle
        release = Releases(Path(store))
        product, manifest = release.validate(name)
        assert manifest['profile'] == args.profile
        launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(release.store),
                    'launch', '--bundle', name, '--']
        result['bundle'] = manifest
    if args.check_dock_reflow:
        result['dock_reflow'] = {}
    if args.check_dock_client_reflow:
        result['dock_client_reflow'] = {}
    driver_files = (
        *(('scripts/control_client.py', 'scripts/control_frames.py') if check_reflow else ()),
        *(('tests/clients/frame_probe.py', 'tests/clients/RenderProbe.qml', 'tests/clients/qt_bootstrap.py',
           'scripts/qt_runtime.py') if args.check_dock_client_reflow else ()),
        'scripts/verify-shell-accessibility.py', 'tests/clients/atspi_probe.py', 'scripts/verify-document-recovery.py',
        *(('scripts/xdnd_order.py', 'scripts/x11_test_client.py')
          if args.trace_xdnd_order or args.retire_on_crossing or args.release_on_crossing
          or (args.lock_on_crossing and args.xwayland_source) else ()),
        *(('scripts/validation_x11_receiver.py',) if args.x11_behind else ()),
        *(('scripts/verify-session-lock.py', 'tests/clients/session-lock.c') if args.lock_on_crossing else ()),
        'scripts/validation_dock.py', str(Path(__file__).relative_to(ROOT)))
    paths += trash_monitor_sources(product)
    result['source_sha256'] = application.sources(product, product_files=paths, checks=driver_files)

    def record(name, **details):
        result['checks'].append(dict(name=name,passed=True,**details))
        print(name,flush=True)

    references = [Path('/tmp/.X11-unix/X1'),Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    try:
        check_folder_identity(home, record, product, multiple_folders=args.multiple_folders)
        flags = ['--profile', args.profile]
        env = {}
        lock_commands = None
        if args.lock_on_crossing:
            lock = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
            binary, protocol = lock['build_fixture'](base)
            lock_commands = base/'lock-commands'
            lock_commands.mkdir(mode=0o700)
            locker = base/'locker'
            locker.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(lock_commands)])+'\n')
            locker.chmod(0o700)
            flags.extend(['--session-locker', str(locker)])
            result['locker_sha256'] = {p.name: lock['digest'](p) for p in (binary, protocol, locker)}
        if x11_payload is not None:
            flags.append('--with-x11')
            env['LUMA_GTK_FILE_DRAG_PATH'] = str(x11_payload)
            env['LUMA_COMPOSITOR_LOG'] = os.environ.get(
                'LUMA_COMPOSITOR_LOG', 'info,smithay::xwayland::xwm::xdnd_import=debug')
        if args.trash_notification_undo:
            env['QT_LINUX_ACCESSIBILITY_ALWAYS_ON'] = '1'
        with helpers.launch(run, home, base/'profile', remote=args.remote_input, demo=False,
                            extra_args=flags, launcher=launcher, session_root=product,
                            extra_env=env) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            if args.installed_bundle:
                core = Path('/proc', str(session['compositor_pid']), 'exe').resolve()
                assert core.is_relative_to(product), core
            with ControlClient(session['runtime']) as control, ExitStack() as resources:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                try:
                    a11y = None
                    if args.trash_notification_undo:
                        spec = importlib.util.spec_from_file_location('trash_accessibility', ROOT/'scripts/verify-shell-accessibility.py')
                        accessibility = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(accessibility)
                        a11y = accessibility.Accessibility(session, run)
                        resources.callback(a11y.close)
                    xdnd_order = None
                    if args.trace_xdnd_order:
                        from xdnd_order import XdndOrder
                        xdnd_order = XdndOrder(session)
                        resources.callback(xdnd_order.close)
                    background = None
                    if args.x11_behind:
                        from validation_x11_receiver import BackgroundReceiver
                        background = BackgroundReceiver(resources, desk, home, product)
                    exercise(base, home, desk, record, x11_payload, xdnd_order=xdnd_order, pinned=args.pinned,
                             lock_commands=lock_commands, custom_drag_lock=args.custom_drag_lock,
                             background=background, ordinary_button=args.ordinary_button,
                             retire_on_crossing=args.retire_on_crossing, release_on_crossing=args.release_on_crossing,
                             auto_hide=args.auto_hide, fullscreen_source=args.fullscreen_source,
                             scroll_overflow=args.scroll_overflow, minimized_tail=args.minimized_tail,
                             card_file_feedback=args.card_file_feedback,
                             unsupported_targets=args.unsupported_targets, capability_change=args.capability_change,
                             multiple_folders=args.multiple_folders, trash_drop=args.trash_drop,
                             trash_presence=args.trash_presence, a11y=a11y, position=args.dock_position, check_badge=not args.installed_bundle,
                             refusal=result.setdefault('x11_refusal', {}) if args.expect_prompt_refusal else None,
                             dock_reflow=result.get('dock_reflow'), dock_client_reflow=result.get('dock_client_reflow'))
                finally:
                    if desk.remote:
                        desk.remote.close(control)
        assert [path_identity(path) for path in references] == before
        if args.installed_bundle:
            assert release.validate(name) == (product, manifest)
            result['sealed_after_run'] = True
        result['sources_unchanged'] = result['source_sha256'] == application.sources(
            product, product_files=paths, checks=driver_files)
        assert result['sources_unchanged'], 'Dock driver or product changed during verification'
        record('isolated session stops and leaves the reference display intact')
        if args.capability_change and args.xwayland_source:
            timing = json.loads((base/'dock-capability-source.json').read_text())
            elapsed = result['release_to_finished_ms'] = timing['release_to_finished_ms']
            if args.expect_prompt_refusal:
                assert elapsed < 2000, f'unread Dock drop took {elapsed:.1f} ms to finish'
                record('a revoked X11 offer finishes inside the Dock receipt lifetime without a read')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result,indent=2)+'\n')
        print(base,flush=True)


if __name__=='__main__':
    main()
