#!/usr/bin/env python3
"""Move fitted native and XWayland windows between real virtual outputs."""
import argparse
from contextlib import closing, nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import signal
import subprocess
import tempfile
import traceback

from capture import capture as capture_frame
from control_client import ControlClient
from releasectl import Releases
from validation import record_bundle_seal, source_digests, wait
from validation_dock import activate_window_menu, open_window_menu
from validation_remote import RemoteInput
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
RECT = ('x', 'y', 'width', 'height')
GTK_TRANSFER_MINIMUM = (432, 160)
# The other fixture starts 40 logical pixels to the right of Notes. End
# outside the alignment release distance even after crossing its left edge.
MODE_RESIZE_DISTANCE = 64


def exercise(desk, remote, result, *, oversized_rotation=False, transfer_position=False, dock_hotplug=False,
             hotplug_during_move=False, hotplug_during_resize=False, move_across_hotplug_seam=None,
             resize_across_hotplug_seam=None, canvas_during_resize=None,
             cancel_canvas_resize=None, resize_fitted_window=None, resize_mode_change=None,
             resize_preview_hotplug=None, switcher_window_gesture=False, cancel_floating_move=False):
    def output(height, width=1920, *, dual=True):
        if remote:
            log = desk.run/'remote-exporter-1.log'
            offset = log.stat().st_size
            reply = remote.configure_output(width, height, 1)
            assert reply['status'] == 'accepted', reply
            wait(lambda: desk.state()['outputs'][0]['presented_configuration_id'] == reply['configuration_id'],
                 'the remote canvas presents the requested size')
            def exporter_ready():
                with log.open() as stream:
                    stream.seek(offset)
                    return re.search(rf'rfbNewFramebuffer\([^,]+, [^,]+, {width}, {height},', stream.read())
            wait(exporter_ready, 'the RFB exporter updates its actual framebuffer')
        else:
            desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
        count = 2 if dual else 1
        return wait(lambda: outputs if len(outputs := desk.state()['outputs']) == count
                    and (outputs[0]['physical_width'], outputs[0]['physical_height']) == (width//count, height) else None,
                    'the requested outputs are ready')

    def window(app):
        return next((w for w in desk.state()['windows'] if w['app_id'] == app and w['visible'] and w['mapped']), None)

    def state_of(original):
        return next((w for w in desk.state()['windows'] if w['id'] == original['id'] and w['visible']), None)

    def hotplug(connected, *, await_frame=True):
        reply = (remote.set_secondary_connected(connected) if remote else
                 desk.control.request('set_virtual_secondary_connected', connected=connected))
        assert reply['status'] == 'accepted', reply
        field = 'presented_configuration_id' if await_frame else 'configuration_id'
        return wait(lambda: outputs if len(outputs := desk.state()['outputs']) == (2 if connected else 1)
                    and outputs[0][field] == reply['configuration_id'] else None, 'the connector topology changes')

    if oversized_rotation:
        exercise_oversized_rotation(desk, remote, result, output, state_of)
        return

    if dock_hotplug:
        notes = wait(lambda: window('org.luma.Probe'), 'the real Notes window')
        exercise_dock_hotplug(desk, result, notes, state_of, hotplug)
        return

    if switcher_window_gesture:
        primary, = wait(lambda: captured if len(captured := desk.state()['outputs']) == 1
                         and captured[0]['presented_configuration_id'] == captured[0]['configuration_id']
                         else None, 'the single output presents its current geometry')
        assert primary['scale'] == 1, primary
        notes = wait(lambda: window('org.luma.Probe'), 'the real Notes window')
        gtk = wait(lambda: window('Gtk_probe.py'), 'the real GTK XWayland window')
        exercise_switcher_window_gesture(desk, result, primary, (notes, gtk), state_of)
        return

    if cancel_floating_move:
        left, right = output(800)
        notes = wait(lambda: window('org.luma.Probe'), 'the real Notes window')
        gtk = wait(lambda: window('Gtk_probe.py'), 'the real GTK XWayland window')
        exercise_cancel_floating_move(desk, result, left, right, (notes, gtk), state_of, output, hotplug,
                                      cancel_floating_move)
        return

    def capture(label, original, target, size):
        area = target['work_area']
        def ready():
            w = state_of(original)
            if (w and not w['layout_pending'] and (w['width'], w['height']) == size
                    and area['x'] <= w['x'] <= area['x'] + area['width'] - size[0]
                    and area['y'] <= w['y'] <= area['y'] + area['height'] - size[1]):
                return w
            if w:
                result.setdefault('last_observed', {})[label] = {k: w[k] for k in RECT}
            return None
        w = wait(ready, label)
        assert (w['id'], w['pid'], w['x11_id']) == (original['id'], original['pid'], original['x11_id'])
        expected = size if w['backend'] == 'x11' else tuple(round(axis*target['scale']) for axis in size)
        wait(lambda: (current := state_of(original)) and
             (current['buffer']['width'], current['buffer']['height']) == expected, label+' physical buffer')
        if w['backend'] == 'x11':
            info = subprocess.check_output(['xwininfo', '-id', str(w['x11_id'])], text=True,
                                           env=dict(os.environ, DISPLAY=desk.session['xwayland_display'],
                                                    XAUTHORITY=desk.session['xwayland_authority']), timeout=5)
            fields = ('Absolute upper-left X', 'Absolute upper-left Y', 'Width', 'Height')
            assert [int(re.search(r'^\s*' + field + r':\s*(-?\d+)', info, re.M)[1]) for field in fields] == [
                w[key] for key in RECT]
        result.setdefault('windows', {})[label] = dict(rect=[w[k] for k in RECT], buffer=list(expected))
        return w

    if transfer_position:
        left, right = output(800)
        windows = (('notes', wait(lambda: window('org.luma.Probe'), 'the real Notes window')),
                   ('gtk', wait(lambda: window('Gtk_probe.py'), 'the real GTK window')))
        exercise_transfer_position(desk, result, left, right, windows, state_of, capture, output, hotplug)
        return

    if resize_preview_hotplug:
        left, right = output(800)
        windows = (('notes', wait(lambda: window('org.luma.Probe'), 'the real Notes window')),
                   ('gtk', wait(lambda: window('Gtk_probe.py'), 'the real GTK window')))
        exercise_resize_preview_hotplug(desk, result, left, right, windows, state_of, hotplug, capture,
                                       attach=resize_preview_hotplug == 'attach')
        return

    if resize_mode_change:
        windows = (('notes', wait(lambda: window('org.luma.Probe'), 'the real Notes window')),
                   ('gtk', wait(lambda: window('Gtk_probe.py'), 'the real GTK window')))
        standalone = resize_mode_change == 'standalone-scale'
        outputs = output(800, dual=not standalone)
        if resize_mode_change == 'single-scale':
            outputs = hotplug(False)
        exercise_resize_mode_change(desk, result, outputs, windows, state_of, capture, resize_mode_change)
        return

    if resize_fitted_window:
        _, right = output(800)
        app = {'notes': 'org.luma.Probe', 'gtk': 'Gtk_probe.py'}[resize_fitted_window]
        original = wait(lambda: window(app), 'the real window is mapped')
        exercise_resize_fitted_window(desk, result, original, right, output, state_of, capture)
        return

    if (hotplug_during_move or hotplug_during_resize or move_across_hotplug_seam or resize_across_hotplug_seam
            or canvas_during_resize or cancel_canvas_resize):
        left, right = output(800)
        windows = (('notes', wait(lambda: window('org.luma.Probe'), 'the real Notes window')),
                   ('gtk', wait(lambda: window('Gtk_probe.py'), 'the real GTK window')))
        if canvas_during_resize or cancel_canvas_resize:
            exercise_canvas_during_resize(desk, result, windows, state_of, output, capture, (left, right),
                                          secondary=(canvas_during_resize or cancel_canvas_resize) == 'secondary',
                                          cancel=bool(cancel_canvas_resize))
        elif hotplug_during_resize:
            exercise_hotplug_during_resize(desk, result, left, windows, state_of, hotplug)
        elif move_across_hotplug_seam:
            exercise_move_across_hotplug_seam(desk, result, left, right, windows, state_of, hotplug, capture,
                                              attach=move_across_hotplug_seam == 'attach')
        elif resize_across_hotplug_seam:
            exercise_resize_across_hotplug_seam(desk, result, left, right, windows, state_of, hotplug, capture,
                                                attach=resize_across_hotplug_seam == 'attach')
        else:
            exercise_hotplug_during_move(desk, result, left, right, windows, state_of, hotplug)
        return

    def drag(original, source, destination, dy):
        def point(output, x, y):
            # Both nested input paths take host pixels. The primary scale is 1.
            return (output['x']+round((x-output['x'])*output['scale']), round(y*output['scale']))

        activate_window_menu(desk.control, desk.run, original['id'], desk.send)
        w = state_of(original)
        x, y = w['x']+150, w['y']+(24 if w['backend']=='x11' else 15)
        desk.send('mousemove', *point(source, x-12, y), 'mousemove', *point(source, x, y), 'mousedown', 1)
        try:
            for dx in (16, 32, 52):
                desk.send('sleep', .08, 'mousemove', *point(source, x+dx, y))
            desk.send('mousemove', *point(destination, destination['x']+190, dy))
        finally:
            desk.send('mouseup', 1)
        moved = wait(lambda: w if (w := state_of(original))
                     and destination['x'] <= w['x'] < destination['x']+destination['width'] else None,
                     'the real title drag reaches the target output')
        result.setdefault('after_title_drag', {})[original['backend']] = [moved[key] for key in RECT]

    output(800)
    notes = wait(lambda: window('org.luma.Probe'), 'real Notes is visible')
    gtk = wait(lambda: window('Gtk_probe.py'), 'real GTK XWayland window is visible')
    sizes = {w['backend']: (w['width'], w['height']) for w in (notes, gtk)}
    for canvas_width, height, downward, roundtrip in ((1920, 520, 64, False), (1520, 680, 260, False),
                                                     (1920, 520, 64, True)):
        for label, original in (('notes', notes), ('gtk', gtk)):
            name = label+('_roundtrip' if roundtrip else str(height))
            activate_window_menu(desk.control, desk.run, original['id'], desk.send)
            start = state_of(original)
            x, y = start['x'] + 150, start['y'] + (24 if start['backend'] == 'x11' else 15)
            desk.send('mousemove', x-12, y, 'mousemove', x, y, 'mousedown', 1)
            try:
                for delta in (16, 36, 64):
                    desk.send('sleep', .08, 'mousemove', x+delta, y+round(delta*downward/64))
                held = wait(lambda: w if (w := state_of(original)) and
                            (w['x'], w['y']) == (start['x']+64, start['y']+downward) else None,
                            'actual title drag moves the window before resizing')
                assert desk.control.request('metrics')['pointer_move_window'] == original['id']
                left, _ = output(height, canvas_width)
                unchanged = state_of(original)
                evidence = result.setdefault('held_output_resize', {})[name] = {
                    'canvas': [canvas_width, height],
                    'before': [held[k] for k in RECT],
                    'after': [unchanged[k] for k in RECT],
                    'grabbed': desk.control.request('metrics')['pointer_grabbed'],
                }
                if roundtrip:
                    if label == 'notes':
                        unchanged = wait(lambda: w if (w := state_of(original))
                                         and w['height'] == left['work_area']['height'] else None,
                                         'Notes commits a smaller buffer while the title is still held')
                    evidence['at_smaller_size'] = [unchanged[k] for k in RECT]
                    left, _ = output(800)
                    expanded = state_of(original)
                    evidence['expanded_while_held'] = [expanded[k] for k in RECT]
                    assert (expanded['x'], expanded['y']) == (held['x'], held['y'])
                    assert desk.control.request('metrics')['pointer_move_window'] == original['id']
                desk.send('mousemove', x+76, y+downward)
                def continued():
                    current = state_of(original)
                    if current:
                        evidence['continued'] = [current[k] for k in RECT]
                        return (current['x'], current['y']) == (held['x']+12, held['y'])
                    return None
                wait(continued, 'the same held drag accepts further motion')
            finally:
                desk.send('mouseup', 1)
            width, preferred_height = sizes[original['backend']]
            fitted = (min(width, left['work_area']['width']), min(preferred_height, left['work_area']['height']))
            capture(name+'_after_drag_resize', original, left, fitted)
            if not roundtrip:
                left, _ = output(800)
                capture(name+'_after_drag_expansion', original, left, (width, preferred_height))
    assert all(row['before'][:2] == row['after'][:2] and row['grabbed']
               for row in result['held_output_resize'].values()), result['held_output_resize']
    result['checks'].append('output_resize_defers_geometry_for_the_active_move_and_refits_after_release')
    result['checks'].append('shrink_and_expansion_during_one_grab_preserves_the_original_size')

    activate_window_menu(desk.control, desk.run, notes['id'], desk.send, operation='maximize')
    wait(lambda: state_of(notes)['maximized'] and not state_of(notes)['layout_pending'], 'Notes is maximized')
    left, right = output(520)
    assert right['scale'] == 1.25
    activate_window_menu(desk.control, desk.run, notes['id'], desk.send, operation='unmaximize')
    for label, original, y in (('notes', notes, 45), ('gtk', gtk, 60)):
        width, height = sizes[original['backend']]
        assert left['work_area']['height'] < height <= right['work_area']['height']
        capture(label+'_primary', original, left, (width, left['work_area']['height']))
        drag(original, left, right, y)
        capture(label+'_secondary', original, right, (width, height))
    result['checks'].append('moving_to_the_larger_work_area_restores_the_original_sizes')

    primary, = hotplug(False)
    for label, original in (('notes', notes), ('gtk', gtk)):
        w = capture(label+'_unplugged', original, primary,
                    (sizes[original['backend']][0], primary['work_area']['height']))
        assert not w['can_move_to_other_display']
    result['checks'].append('unplug_migrates_and_refits_both_original_windows')
    left, right = hotplug(True)
    for label, original, y in (('notes', notes, 45), ('gtk', gtk, 60)):
        capture(label+'_reconnected_primary', original, left, (sizes[original['backend']][0], left['work_area']['height']))
        drag(original, left, right, y)
        capture(label+'_reconnected_secondary', original, right, sizes[original['backend']])
    result['checks'].append('moving_to_the_recreated_output_restores_size_again')
    for label, original, y in (('notes', notes, 45), ('gtk', gtk, 60)):
        drag(original, right, left, y)
        capture(label+'_moved_back', original, left, (sizes[original['backend']][0], left['work_area']['height']))
    result['checks'].append('moving_back_to_the_shorter_work_area_refits_both_windows')

    def action(original, operation, **kwargs):
        reply = activate_window_menu(desk.control, desk.run, original['id'], desk.send,
                                     operation=operation, **kwargs)
        assert reply['window_action']['action_state'] == 'submitted', reply

    for label, original in (('notes', notes), ('gtk', gtk)):
        normal = sizes[original['backend']]
        fitted = (normal[0], left['work_area']['height'])
        action(original, 'move_to_other_display', pointer=label == 'gtk')
        capture(label+'_menu_floating_secondary', original, right, normal)
        action(original, 'move_to_other_display')
        capture(label+'_menu_floating_primary', original, left, fitted)
        action(original, 'maximize')
        wait(lambda: state_of(original)['maximized'] and not state_of(original)['layout_pending'],
             label+' is filled on the primary')
        action(original, 'move_to_other_display')
        filled = capture(label+'_menu_filled_secondary', original, right,
                         (right['work_area']['width'], right['work_area']['height']))
        assert filled['maximized'] and not filled['fullscreen']
        action(original, 'unmaximize')
        capture(label+'_menu_restored_secondary', original, right, normal)
        action(original, 'move_to_other_display')
        capture(label+'_menu_refitted_primary', original, left, fitted)
    result['checks'].extend(('dock_moves_floating_wayland_and_x11_windows_in_both_directions',
                             'dock_preserves_fill_and_restores_the_preferred_floating_size'))

    primary_tile = left['work_area']['width']//2
    secondary_tile = right['work_area']['width']//2
    assert secondary_tile < GTK_TRANSFER_MINIMUM[0] <= primary_tile
    action(gtk, 'tile_left')
    tiled_gtk = capture('gtk_tile_before_fullscreen', gtk, left, (primary_tile, left['work_area']['height']))
    assert tiled_gtk['tile'] == 'left' and not tiled_gtk['can_move_to_other_display'], tiled_gtk
    action(gtk, 'fullscreen')
    wait(lambda: (w := state_of(gtk)) and w['fullscreen'] and not w['layout_pending'],
         'the tiled GTK window commits fullscreen on the primary')
    action(gtk, 'move_to_other_display')
    full_gtk = capture('gtk_tile_fullscreen_secondary', gtk, right, (right['width'], right['height']))
    assert full_gtk['fullscreen'] and full_gtk['tile'] is None, full_gtk
    action(gtk, 'unfullscreen')
    floated_gtk = capture('gtk_tile_fullscreen_fallback', gtk, right, sizes['x11'])
    assert not floated_gtk['fullscreen'] and floated_gtk['tile'] is None, floated_gtk
    result['checks'].append('a_fullscreen_former_x11_tile_moves_and_restores_floating_on_the_narrower_display')

    action(notes, 'fullscreen')
    wait(lambda: state_of(notes)['fullscreen'] and not state_of(notes)['layout_pending'], 'primary full screen')
    action(notes, 'move_to_other_display')
    full = capture('notes_menu_fullscreen_secondary', notes, right, (right['width'], right['height']))
    assert full['fullscreen']
    action(notes, 'unfullscreen')
    capture('notes_menu_after_fullscreen', notes, right, sizes['wayland'])
    result['checks'].append('dock_preserves_full_screen_on_the_new_display')

    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    activate_window_menu(desk.control, desk.run, notes['id'], desk.send)
    desk.send('keydown', 'Super_L', 'key', 'F2', 'keyup', 'Super_L')
    wait(lambda: shell()['top_panel']['desktop_focused'], 'top panel keyboard entry')
    desk.send('key', 'Right')
    wait(lambda: shell()['top_panel']['window_focused'], 'top Window header focus')
    desk.send('key', 'space')
    opened = wait(lambda: menu if (menu := shell()['top_panel']['menu'])['visible']
                  and menu['native_focused'] and menu['page'] == 'window' else None, 'top Window menu')
    assert opened['window'] == str(notes['id'])
    for _ in opened['actions']:
        current = shell()['top_panel']['menu']
        assert current['opening'] == opened['opening']
        if current['focused_action'] == 'Move to Other Display':
            desk.send('key', 'space')
            break
        desk.send('key', 'Tab')
        wait(lambda: shell()['top_panel']['menu']['focused_action'] != current['focused_action'],
             'top Window menu focus advances')
    else:
        raise AssertionError('Top Window menu did not reach Move to Other Display')
    capture('notes_top_menu_floating_primary', notes, left, (sizes['wayland'][0], left['work_area']['height']))
    popup, opening = opened['opening'].split(':')[0], opened['opening'].split(':')[-1]
    reply = wait(lambda: row if (row := shell()['window_actions']['last']) and
                 row.get('opening') == opening and row.get('event') == 'reply' else None, 'top menu transfer reply')
    assert (reply['popup'], reply['opening'], reply['operation'], reply['action_state'], reply['consumed']) == (
        popup, opening, 'move_to_other_display', 'submitted', True)
    result['checks'].append('the_top_window_menu_moves_the_same_selected_window')
    if not state_of(notes)['active']:
        wait(lambda: shell()['top_panel']['native_focused'], 'top panel reacquires focus')
        desk.send('key', 'Escape')
    wait(lambda: state_of(notes)['active'], 'top panel returns focus to the original Notes window')

    action(notes, 'tile_left')
    wait(lambda: state_of(notes)['tile'] == 'left' and not state_of(notes)['layout_pending'], 'Notes is tiled')
    action(notes, 'move_to_other_display')
    tiled = wait(lambda: w if (w := state_of(notes)) and w['x'] >= right['x'] and
                 w['tile'] == 'left' and not w['layout_pending'] else None, 'tile commits on the secondary')
    result['windows']['notes_menu_tiled_secondary'] = dict(rect=[tiled[k] for k in RECT])
    result['checks'].append('dock_preserves_the_tiled_side_after_moving')

    def fullscreen_on(target):
        def ready():
            w = state_of(notes)
            if w and w['fullscreen'] and not w['layout_pending'] and all(w[k] == target[k] for k in RECT):
                return w
            if w:
                result['last_fullscreen_state'] = {
                    k: w[k] for k in (*RECT, 'id', 'pid', 'fullscreen', 'layout_pending')
                }
            return None
        return wait(ready, 'the original Notes commits fullscreen on the expected output')

    def disconnect_during_transfer(label):
        before = state_of(notes)
        pidfd = os.pidfd_open(notes['pid'])
        try:
            signal.pidfd_send_signal(pidfd, signal.SIGSTOP)
            action(notes, 'move_to_other_display')
            pending = wait(lambda: w if (w := state_of(notes)) and w['layout_pending'] else None,
                           'the paused Notes still has a pending transfer')
            assert pending['fullscreen'] and all(pending[k] == before[k] for k in RECT)
            primary, = hotplug(False, await_frame=False)
        finally:
            try:
                signal.pidfd_send_signal(pidfd, signal.SIGCONT)
            finally:
                os.close(pidfd)
        after = fullscreen_on(primary)
        assert (after['id'], after['pid']) == (notes['id'], notes['pid'])
        wait(lambda: desk.state()['outputs'][0]['presented_configuration_id'] == primary['configuration_id'],
             'a frame of the surviving display is presented after the client resumes')
        result.setdefault('pending_transfers', {})[label] = {
            stage: [w[k] for k in RECT] for stage, w in (('before', before), ('pending', pending), ('after', after))
        }

    action(notes, 'fullscreen')
    fullscreen_on(right)
    disconnect_during_transfer('source_removed')
    result['checks'].append('disconnecting_the_source_preserves_the_explicit_transfer_and_full_screen')

    left, right = hotplug(True)
    fullscreen_on(left)
    disconnect_during_transfer('destination_removed')
    result['checks'].append('disconnecting_the_destination_keeps_the_window_full_screen_on_the_source')
    desk.send('mousemove', 300, 200, 'click', 1, 'type', '--clearmodifiers', '--', 'After display transfer')
    wait(lambda: SESSION['read'](desk.run/'qt-ime.json')['text'] == 'After display transfer',
         'the same fullscreen Notes accepts real input after the transfers')
    result['checks'].append('the_original_full_screen_window_accepts_keyboard_input_after_hotplug')

    wait(lambda: len(shell()['state']['outputs']) == 1 and not state_of(notes)['layout_pending'],
         'Shell has adopted the surviving display and Notes has settled')
    desk.send('mousemove', 100, 100)
    menu, _, _ = open_window_menu(desk.control, desk.run, notes['id'], desk.send)
    desk.send('key', 'Right')
    controls = wait(lambda: menu() and any(row['focused'] for row in menu()['state_controls'])
                    and menu()['state_controls'], 'single-display Dock actions')
    assert all(c['operation'] != 'move_to_other_display' or not c['visible'] for c in controls)
    result['checks'].append('the_single_display_menu_offers_no_transfer')


def exercise_cancel_floating_move(desk, result, left, right, windows, state_of, output, hotplug, trigger):
    def geometry(window):
        return [window[key] for key in RECT]

    def on_output(window, output):
        return output['x'] <= window['x'] < output['x'] + output['width']

    def metrics():
        return desk.control.request('metrics')

    test_seam_shift = trigger in ('seam-shift', 'seam-snap')

    def move(original, source, target, cancel, focus_target, *, widened_height=None):
        window = state_of(original)
        initial = geometry(window)
        expected = initial.copy()
        start_x = source['x'] + round((window['x'] - source['x'] + 146) * source['scale'])
        start_y = round((window['y'] + (24 if window['backend'] == 'x11' else 15)) * source['scale'])
        target_x = target['x'] + round(305 * target['scale'])
        target_y = round(185 * target['scale'])
        sample = dict(initial=initial, start_output=source['name'], target_output=target['name'])
        result['last_free_move'] = sample
        desk.send('mousemove', start_x - 12, start_y, 'mousemove', start_x, start_y, 'mousedown', 1)
        try:
            for offset in (18, 32, 48):
                desk.send('sleep', .08, 'mousemove', start_x + offset, start_y)
            desk.send('mousemove', target_x, target_y)

            def crossed():
                current = state_of(original)
                pointer = metrics()
                return current if (current and on_output(current, target) and not current['tile']
                                   and pointer['pointer_move_window'] == current['id']
                                   and pointer['pointer_buttons_pressed'] == 1
                                   and desk.state()['tile_preview'] is None) else None

            sample['held'] = geometry(wait(crossed, 'the floating title drag reaches the other output'))
            if cancel:
                old_area = source['work_area']
                if widened_height is not None:
                    _, source = output(widened_height, 3200)
                    assert source['name'] == sample['start_output'] and source['x'] > initial[0] + initial[2] / 2
                    assert metrics()['pointer_move_window'] == original['id']
                elif trigger == 'unplug':
                    source, = hotplug(False)
                if widened_height is not None or trigger == 'unplug':
                    area = source['work_area']
                    for index, (origin, size) in enumerate((('x', 'width'), ('y', 'height'))):
                        assert expected[index + 2] <= area[size]
                        translated = expected[index] + area[origin] - old_area[origin]
                        expected[index] = min(max(translated, area[origin]),
                                              area[origin] + area[size] - expected[index + 2])
                    sample.update(new_work_area=area, expected=expected)
                    if widened_height is not None:
                        sample['new_seam'] = source['x']
                        if trigger == 'seam-snap':
                            desk.send('mousemove', source['x'] - 2, target_y)
                            sample['armed_preview'] = wait(
                                lambda: preview if (preview := desk.state()['tile_preview'])
                                and preview['window'] == original['id'] and preview['tile'] == 'right'
                                and preview['refusal'] is None else None,
                                'the primary edge shows a valid tile preview after resizing the canvas')
                if focus_target is not None:
                    desk.send('windowfocus', '--sync', focus_target)
                    assert subprocess.check_output(['xdotool', 'getwindowfocus'], env=desk.env,
                                                   text=True, timeout=5).strip() == str(focus_target)
                elif trigger != 'unplug':
                    desk.send('key', 'Escape')

                def cancelled():
                    current = state_of(original)
                    pointer = metrics()
                    sample[trigger] = dict(rect=geometry(current), move=pointer['pointer_move_window'],
                                           buttons=pointer['pointer_buttons_pressed'])
                    return (geometry(current) == expected and pointer['pointer_move_window'] is None
                            and pointer['pointer_buttons_pressed'] == 1 and desk.state()['tile_preview'] is None)

                wait(cancelled, f'{trigger} restores the original rectangle while the physical button is still held')
                desk.send('mousemove', target_x + 34, target_y + 24)
        finally:
            desk.send('mouseup', 1)
            if cancel and focus_target is not None:
                desk.send('windowfocus', '--sync', desk.session['host_window'])
        wait(lambda: not (m := metrics())['pointer_grabbed'] and not m['pointer_buttons_pressed'],
             'the physical mouse release drains the old grab')
        target = source if cancel else target
        settled = wait(lambda: current if (current := state_of(original)) and current['active']
                       and on_output(current, target) and not current['layout_pending'] else None,
                       'the original window is still active on the expected output')
        assert (settled['id'], settled['pid'], settled['x11_id'], settled['tile']) == (
            original['id'], original['pid'], original['x11_id'], original['tile'])
        sample['released'] = geometry(settled)
        if cancel:
            assert sample['released'] == expected, sample
        return sample

    peer = (closing(X11Windows(desk.session['display'], desk.session['xauthority']))
            if trigger == 'host-focus' else nullcontext())
    with peer as host:
        focus_target = host.create('Luma isolated move focus target') if host else None
        if host:
            desk.send('windowmove', focus_target, 0, 590)
            host.map(focus_target)
        for original in windows:
            activate_window_menu(desk.control, desk.run, original['id'], desk.send)
            window = state_of(original)
            source, target = (left, right) if on_output(window, left) else (right, left)
            cancelled = move(original, source, target, True, focus_target)
            if trigger == 'unplug':
                source, target = hotplug(True)
            desk.send('sleep', .45)  # Keep a new title press out of the double-click interval.
            confirmed = move(original, source, target, False, focus_target)
            height = None
            if test_seam_shift:
                height = 600 if window['backend'] == 'x11' else 800
            reverse = move(original, target, source, True, focus_target, widened_height=height)
            result['checks'].append(dict(backend=window['backend'], initial_cancel=cancelled,
                                         fresh_drop=confirmed, reverse_cancel=reverse))
            if test_seam_shift:
                _, original_secondary = output(800)
                restored = wait(lambda: current if (current := state_of(original)) and on_output(current, original_secondary)
                                and geometry(current) == confirmed['released'] and not current['layout_pending'] else None,
                                'the restored window follows its output when the canvas returns to its original size')
                reverse['after_output_restore'] = geometry(restored)
            if trigger == 'unplug':
                left, right = hotplug(True)


def exercise_hotplug_during_move(desk, result, left, right, windows, state_of, hotplug):
    def identity(window):
        return tuple(window[key] for key in ('id', 'pid', 'window_generation', 'x11_id'))

    def title_point(window, output):
        x = window['x'] + 150
        y = window['y'] + (24 if window['backend'] == 'x11' else 15)
        return output['x'] + round((x - output['x']) * output['scale']), round(y * output['scale'])

    def at(original, x):
        return current if (current := state_of(original)) and current['x'] == x else None

    def settled(original):
        return wait(lambda: row if (row := state_of(original)) and row['active'] and not row['layout_pending']
                    and row['id'] in desk.control.request('metrics')['presented_windows'] else None,
                    'the same original window is presented and active')

    def press(x, y):
        desk.send('mousemove', x - 12, y, 'mousemove', x, y, 'mousedown', 1)

    def released():
        wait(lambda: not desk.control.request('metrics')['pointer_grabbed'], 'the physical title press has drained')

    def editor(label, window):
        if label == 'notes':
            entry, state_path = (105, 180), 'qt-ime.json'
        else:
            gx, gy, width, height = wait(lambda: SESSION['read'](desk.run/'x11-geometry.json').get('entry'),
                                         'the original GTK entry geometry')
            entry, state_path = (gx + width // 2, gy + height // 2), 'x11-state.json'
        desk.click(window, dict(x=entry[0], y=entry[1], width=0, height=0))
        return desk.run/state_path

    observations = result['hotplug_moves'] = {}
    primary, = hotplug(False)
    for label, original in windows:
        activate_window_menu(desk.control, desk.run, original['id'], desk.send)
        before = settled(original)
        assert before['width'] <= left['work_area']['width'] - 310, before
        draft = f'{label} draft before hotplug'
        state_path = editor(label, before)
        desk.send('key', 'ctrl+a', 'type', '--clearmodifiers', '--', draft)
        wait(lambda: SESSION['read'](state_path).get('text') == draft, 'the original editor displays its draft')
        x, y = title_point(before, primary)
        origin = before['x']
        sample = observations[label] = dict(before=[before[key] for key in RECT])
        press(x, y)
        try:
            for destination in (origin + 25, origin + 48, 450):
                desk.send('sleep', .08, 'mousemove', x + destination - origin, y)
            held = wait(lambda: row if (row := at(original, 450)) and
                        desk.control.request('metrics')['pointer_buttons_pressed'] == 1 else None,
                        'the actual title drag is held at the future primary edge')
            assert identity(held) == identity(original)
            sample['before_connect_while_held'] = [held[key] for key in RECT]
            left, right = hotplug(True)
            connected = state_of(original)
            sample['connected_while_held'] = [connected[key] for key in RECT]
            assert all(connected[k] == held[k] for k in RECT), sample
            assert desk.control.request('metrics')['pointer_move_window'] == original['id']
            desk.send('mousemove', x + 310 - origin, y)
            wait(lambda: at(original, 310), 'the same physical drag still moves after reconnecting')
            primary, = hotplug(False)
            assert at(original, 310), state_of(original)
            desk.send('mousemove', x + 275 - origin, y)
            wait(lambda: at(original, 275), 'the same physical drag still moves after disconnecting')
            desk.send('mousemove', x + 450 - origin, y)
            wait(lambda: at(original, 450), 'the real drag returns to the future primary edge')
            left, right = hotplug(True)
            assert at(original, 450) and desk.control.request('metrics')['pointer_move_window'] == original['id']
        finally:
            desk.send('mouseup', 1)
        released()
        fitted_x = left['work_area']['width'] - before['width']
        wait(lambda: at(original, fitted_x), 'release fits the original window to the surviving primary')
        restored = settled(original)
        assert identity(restored) == identity(original)
        assert (restored['x'], restored['y'], restored['width'], restored['height']) == (
            fitted_x, before['y'], before['width'], before['height'])
        assert SESSION['read'](state_path).get('text') == draft
        sample['after_release'] = [restored[key] for key in RECT]
        result['checks'].append(label+'_same_drag_survives_secondary_hotplug_from_the_primary')

        activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='move_to_other_display')
        moved = wait(lambda: row if (row := state_of(original)) and row['x'] >= right['x']
                     and not row['layout_pending'] else None, 'the original window commits on the secondary')
        x, y = title_point(moved, right)
        press(x, y)
        try:
            for distance in (25, 48, 72):
                desk.send('sleep', .08, 'mousemove', x + distance, y)
            wait(lambda: (row := state_of(original)) and row['x'] > moved['x'] + 20,
                 'the real title drag moves on the secondary')
            primary, = hotplug(False)
            migrated = settled(original)
            assert desk.control.request('metrics')['pointer_move_window'] is None
            desk.send('mousemove', 400, y + 80)
            wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1,
                 'the old press is still held after the target output vanishes')
        finally:
            desk.send('mouseup', 1)
        released()
        current = settled(original)
        assert identity(current) == identity(original)
        assert all(migrated[k] == current[k] for k in RECT), (migrated, current)
        assert 0 <= current['x'] < current['x'] + current['width'] <= primary['work_area']['width']
        sample['migrated'] = [current[key] for key in RECT]
        assert SESSION['read'](state_path).get('text') == draft
        editor(label, current)
        suffix = ' after unplug'
        desk.send('key', 'End', 'type', '--clearmodifiers', '--', suffix)
        wait(lambda: SESSION['read'](state_path).get('text') == draft + suffix,
             'new typing reaches the original editor after the cancelled secondary drag')
        result['checks'].append(label+'_removed_output_cancels_the_old_drag_and_original_editor_accepts_input')


def exercise_move_across_hotplug_seam(desk, result, left, right, windows, state_of, hotplug, capture, *, attach):
    def rect(window):
        return [window[key] for key in RECT]

    seam = left['physical_width']
    previous_scale, next_scale = (1, right['scale']) if attach else (right['scale'], 1)
    samples = result['move_across_hotplug_seam_samples'] = {}
    for label, original in windows:
        metrics = lambda: desk.control.request('metrics')
        hotplug(not attach)
        activate_window_menu(desk.control, desk.run, original['id'], desk.send)
        before = wait(lambda: w if (w := state_of(original)) and w['active']
                      and not w['layout_pending'] else None, 'the original primary window is active')
        title_offset = before['width'] // 2 + 75 if label == 'gtk' else before['width'] - 135
        x = before['x'] + title_offset
        y = before['y'] + (24 if label == 'gtk' else 15)
        across = 60 if label == 'gtk' else 100
        physical = (seam + across, 220)
        pointer_before = (seam + round(across / previous_scale), round(220 / previous_scale))
        pointer_after = (seam + round(across / next_scale), round(220 / next_scale))
        size = before['width'], before['height']
        held = [before['x'] + pointer_before[0] - x, before['y'] + pointer_before[1] - y, *size]
        sample = samples[label] = dict(before=rect(before), held_pointer=list(physical))

        def at(expected, reason):
            def matches():
                sample['last_observed'] = rect(state_of(original))
                return sample['last_observed'] == expected
            wait(matches, reason)
            return expected

        desk.send('mousemove', x - 12, y, 'mousemove', x, y, 'mousedown', 1)
        try:
            for step in (24, 48, 72):
                desk.send('sleep', .08, 'mousemove', x + step, y)
            active = metrics()
            sample['before_crossing'] = {
                key: active[key] for key in ('pointer_window', 'pointer_move_window', 'pointer_buttons_pressed')
            }
            assert active['pointer_move_window'] == original['id'], sample
            desk.send('mousemove', *physical)
            sample['held_before_hotplug'] = at(held, 'the actual title drag reaches across the seam')
            assert metrics()['pointer_move_window'] == original['id']
            primary = hotplug(attach)[0]
            sample['held_after_hotplug'] = rect(state_of(original))
            assert sample['held_after_hotplug'] == held, sample
            assert metrics()['pointer_move_window'] == original['id']
            desk.send('mousemove', physical[0] + 20, physical[1] + 35)
            after = [held[0] + round(20 / next_scale), held[1] + round(35 / next_scale), *size]
            sample['held_after_new_motion'] = at(after, 'the original title tracks the new motion without a jump')
            assert metrics()['pointer_buttons_pressed'] == 1
            desk.send('mousemove', 700, 230)
            committed = [held[0] + 700 - pointer_after[0], held[1] + 230 - pointer_after[1], *size]
            if label == 'gtk' and 'crates/luma-compositor/src/grabs/alignment.rs' in result['sources']:
                # Notes stayed on the primary. At the original return point the
                # two bottom edges are seven logical pixels apart, within the
                # eight-pixel snap radius. Check the snap and then leave it
                # without releasing the original press.
                nx, ny, nw, nh = samples['notes']['committed']
                x0, y0, width, height = committed
                delta = ny + nh - (y0 + height)
                assert x0 < nx + nw and x0 + width > nx
                assert abs(y0 - ny) > 8 and 0 < abs(delta) <= 8, (committed, samples['notes'])
                sample['unsnapped_return'] = committed
                sample['aligned_return'] = at([x0, y0 + delta, width, height],
                                              'the returning GTK bottom edge aligns with Notes')
                assert metrics()['pointer_move_window'] == original['id']
                desk.send('mousemove', 700, 190)
                committed = [x0, y0 - 40, width, height]
            at(committed, 'the same drag returns to its original display')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not metrics()['pointer_grabbed'], 'the original title drag releases')
        final = capture(label + '_committed_drag_after_hotplug', original, primary, size)
        assert rect(final) == committed and final['window_generation'] == original['window_generation'], final
        sample['committed'] = committed
        result['checks'].append(label + '_keeps_the_same_title_drag_after_the_pointer_is_remapped')


def resize_handle(desk, window, output, edge='left'):
    if window['backend'] == 'wayland':
        def visible_handle():
            frame = SESSION['read'](desk.run/'qt-ime.json').get('chrome', {}).get('resizeFrame', {})
            if frame.get('visible') and (frame['width'], frame['height']) == (window['width'], window['height']):
                return next(handle for handle in frame['handles'] if handle['name'] == edge)
        handle = wait(visible_handle, f'Notes presents its actual {edge} resize handle')
        x = window['x'] + handle['x'] + handle['w'] // 2
        y = window['y'] + handle['y'] + handle['h'] // 2
    elif edge == 'left':
        x, y = window['x'] + 3, window['y'] + window['height'] // 2
    else:
        x, y = window['x'] + window['width'] // 2, window['y'] + 3
    return (output['x'] + round((x - output['x']) * output['scale']),
            round(y * output['scale']))


def drag_left_edge(desk, state_of, window, point, scale, distance, sample):
    # Receiving the button is not enough. The client must also have started
    # the actual resize on this window before motion is meaningful.
    def grabbed():
        metrics = desk.control.request('metrics')
        sample['grab'] = {key: metrics.get(key) for key in
                          ('pointer_window', 'pointer_resize_window', 'pointer_grabbed', 'pointer_buttons_pressed')}
        return (metrics['pointer_buttons_pressed'] == 1 and metrics['pointer_grabbed']
                and metrics['pointer_resize_window'] == window['id'])

    wait(grabbed, 'the compositor accepts the resize on the original window')
    x, y = point
    for step in (1, 2, 3):
        desk.send('sleep', .08, 'mousemove', x + round(distance * scale * step / 3), y)
    expected = sample['requested'] = [window['x'] + distance, window['y'], window['width'] - distance, window['height']]
    observed = sample['observed'] = []

    def matches():
        current = state_of(window)
        if current:
            extent = [current[key] for key in RECT]
            if not observed or observed[-1] != extent:
                observed.append(extent)
                del observed[:-8]
            if extent == expected:
                return current

    return wait(matches, 'the held resize commits the exact requested extent')


def exercise_switcher_window_gesture(desk, result, output, windows, state_of):
    def metrics():
        return desk.control.request('metrics')

    def keys(count):
        wait(lambda: metrics()['system_keys']['physical_keys'] == count, 'Core observes the physical key state')

    def tap_tab():
        desk.send('keydown', 'Tab')
        try:
            keys(2)
        finally:
            desk.send('keyup', 'Tab')
        keys(1)

    def choose(other):
        for _ in range(8):
            previous = desk.state()['switcher']['selected']
            tap_tab()
            view = wait(lambda: state if (state := desk.state()['switcher'])['active']
                        and state['selected'] != previous else None, 'the switcher advances to a real candidate')
            selected = next(entry for entry in view['entries'] if entry['id'] == view['selected'])
            if selected['window'] == other['id']:
                return view
        raise AssertionError('the original other application is absent from the preview')

    def geometry(window):
        return [window[key] for key in RECT]

    def begin(window, gesture):
        if gesture == 'resize':
            point = resize_handle(desk, window, output)
        elif window['backend'] == 'wayland':
            title = wait(lambda: SESSION['read'](desk.run/'qt-ime.json').get('chrome', {}).get('chrome', {}).get('drag'),
                         'Notes exposes the actual title drag region')
            point = (window['x'] + title['x'] + title['width'] // 2,
                     window['y'] + title['y'] + title['height'] // 2)
        else:
            point = (window['x'] + 150, window['y'] + 24)
        desk.send('mousemove', point[0] - 12, point[1], 'mousemove', *point, 'mousedown', 1)
        return point

    def warm_grab(window, point, gesture):
        if gesture == 'move':
            # Qt's title DragHandler requests the move after crossing its
            # threshold. Wait for the actual grab before measuring movement.
            desk.send('sleep', .08, 'mousemove', point[0] + 13, point[1])
            wait(lambda: metrics()['pointer_move_window'] == window['id'], 'the original title grab starts')
        else:
            desk.send('sleep', .08)

    def move_at(original, before, gesture, point, distance):
        x, y, width, height = geometry(before)
        expected = [x + distance, y, width - distance if gesture == 'resize' else width, height]
        desk.send('mousemove', point[0] + distance, point[1])
        window = wait(lambda: row if (row := state_of(original)) and geometry(row) == expected else None,
                      f'the same window follows the held {gesture} by {distance} pixels')
        state = metrics()
        assert window['active'] and state['pointer_grabbed'] and state['pointer_buttons_pressed'] == 1
        if gesture == 'move':
            assert state['pointer_move_window'] == original['id']
        return expected

    def settle(original, expected):
        wait(lambda: (state := metrics())['pointer_buttons_pressed'] == state['pointer_internal_pressed_count'] == 0
             and not state['pointer_grabbed'], 'the original pointer sequence drains')
        row = wait(lambda: current if (current := state_of(original)) and geometry(current) == expected
                   and not current['layout_pending'] and current['id'] in metrics()['presented_windows']
                   else None, 'the original geometry is committed and presented')
        assert all(row[field] == original[field] for field in ('id', 'pid', 'window_generation', 'x11_id'))

    def preview_inactive():
        return not desk.state()['switcher']['active']

    def screenshot(name, generation, active):
        def synchronized_preview():
            ui = SESSION['read'](desk.run/'shell-state.json').get('switcher_ui', {})
            return ui.get('active') is active and ui.get('generation') == generation

        wait(synchronized_preview, 'the rendered Shell follows the current preview')
        path = desk.run/f'{name}.png'
        capture_frame(desk.session['display'], desk.session['xauthority'], path, desk.session['host_window'])
        return dict(file=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest())

    def tap_chord_after_grab(original, other, gesture, samples):
        activate_window_menu(desk.control, desk.run, original['id'], desk.send)
        before = state_of(original)
        samples['before'] = geometry(before)
        point = begin(before, gesture)
        button_held = True
        try:
            warm_grab(original, point, gesture)
            samples['held_initial'] = move_at(original, before, gesture, point, 16)
            desk.send('keydown', 'Super_L')
            try:
                tap_tab()
                samples['switcher_while_held'] = desk.state()['switcher']
                assert preview_inactive() and not state_of(other)['active']
                samples['held_after_tab'] = expected = move_at(original, before, gesture, point, 32)
                desk.send('mouseup', 1)
                button_held = False
                settle(original, expected)
                tap_tab()
                assert preview_inactive() and state_of(original)['active']
            finally:
                desk.send('keyup', 'Super_L')
            keys(0)
        finally:
            if button_held:
                desk.send('mouseup', 1)

    def take_grab_after_preview(original, other, gesture, samples):
        before = state_of(original)
        desk.send('keydown', 'Super_L')
        key_held = True
        button_held = False
        try:
            preview = samples['preview'] = choose(other)
            assert state_of(original)['active']
            take_screenshot = original['backend'] == 'wayland' and gesture == 'move'
            if take_screenshot:
                samples['preview_screenshot'] = screenshot('preview-before-title-drag', preview['generation'], True)
            point = begin(before, gesture)
            button_held = True
            wait(preview_inactive, 'the pointer press retires the original preview')
            warm_grab(original, point, gesture)
            move_at(original, before, gesture, point, 16)
            desk.send('keyup', 'Super_L')
            key_held = False
            keys(0)
            assert state_of(original)['active'] and not state_of(other)['active']
            samples['held_after_old_release'] = expected = move_at(original, before, gesture, point, 32)
            if take_screenshot:
                samples['held_screenshot'] = screenshot('title-drag-after-old-super-release', preview['generation'], False)
        finally:
            if key_held:
                desk.send('keyup', 'Super_L')
            if button_held:
                desk.send('mouseup', 1)
        settle(original, expected)
        samples['committed'] = expected

    observations = result['switcher_pointer_gestures'] = {}
    for original, other in (windows, windows[::-1]):
        backend = original['backend']
        observations[backend] = {}
        activate_window_menu(desk.control, desk.run, other['id'], desk.send)
        if other['backend'] == 'wayland':
            entry_x, entry_y, state_path = 105, 180, desk.run/'qt-ime.json'
        else:
            x, y, width, height = wait(lambda: SESSION['read'](desk.run/'x11-geometry.json').get('entry'),
                                       'GTK presents the original editor geometry')
            entry_x, entry_y, state_path = x + width // 2, y + height // 2, desk.run/'x11-state.json'
        desk.click(state_of(other), dict(x=entry_x, y=entry_y, width=0, height=0))
        draft = f'{backend} prior draft'
        desk.send('key', 'ctrl+a', 'type', '--clearmodifiers', '--', draft)
        wait(lambda: SESSION['read'](state_path).get('text') == draft, 'the other original editor accepts a draft')
        for gesture in ('move', 'resize'):
            observations[backend][gesture] = {}
            samples = observations[backend][gesture]
            tap_chord_after_grab(original, other, gesture, samples)
            result['checks'].append(f'{backend}_{gesture}_keeps_the_grab_while_switch_shortcut_is_held')
            take_grab_after_preview(original, other, gesture, samples)
            result['checks'].append(f'{backend}_{gesture}_retires_the_preview_without_confirming_on_old_release')

        desk.send('keydown', 'Super_L')
        try:
            fresh = choose(other)
        finally:
            desk.send('keyup', 'Super_L')
        wait(lambda: preview_inactive() and state_of(other)['active'], 'a fresh shortcut really focuses the other window')
        keys(0)
        assert SESSION['read'](state_path).get('text') == draft
        desk.send('key', 'End', 'type', '--clearmodifiers', '--', ' resumed')
        wait(lambda: SESSION['read'](state_path).get('text') == draft + ' resumed',
             'the fresh shortcut sends real input to the other original window')
        observations[backend]['fresh_confirmation'] = fresh
        result['checks'].append(f'{backend}_a_fresh_shortcut_switches_after_pointer_and_super_release')


def exercise_canvas_during_resize(desk, result, windows, state_of, output, capture, initial_outputs,
                                 *, secondary, cancel):
    def rect(window):
        return [window[key] for key in RECT]

    def metrics():
        return desk.control.request('metrics')

    def desktop_output(width):
        return output(800, width)[int(secondary)]

    observations = result['canvas_resizes'] = {}
    for index, (label, original) in enumerate(windows):
        source = desktop_output(1920) if index and not cancel else initial_outputs[int(secondary)]
        activate_window_menu(desk.control, desk.run, original['id'], desk.send,
                             operation='move_to_other_display' if secondary else 'activate')
        before = wait(lambda: w if (w := state_of(original)) and not w['layout_pending']
                      and w['x'] >= source['x'] else None, 'the original window is on the starting output')
        area = source['work_area']
        target = area['x'] + area['width'] - before['width'] - 40
        tx = source['x'] + round((before['x'] + 150 - source['x']) * source['scale'])
        ty = round((before['y'] + (24 if label == 'gtk' else 15)) * source['scale'])
        desk.send('mousemove', tx, ty, 'mousedown', 1)
        try:
            distance = (target - before['x']) * source['scale']
            for step in (1, 2, 3):
                desk.send('sleep', .08, 'mousemove', tx + round(distance * step / 3), ty)
            before = wait(lambda: w if (w := state_of(original)) and abs(w['x'] - target) <= 1 else None,
                          'the real title drag places the window near its output edge')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not metrics()['pointer_grabbed'], 'the title drag releases')
        pointer_x, pointer_y = resize_handle(desk, before, source)
        sample = observations[label] = dict(start=rect(before))

        def held(expected, description):
            actual = state_of(original)
            sample[description] = rect(actual)
            assert rect(actual) == expected and metrics()['pointer_buttons_pressed'] == 1, sample

        def preview(dx, target_output):
            return [before['x'] + target_output['x'] - source['x'] + dx, before['y'],
                    before['width'] - dx, before['height']]

        desk.send('mousemove', pointer_x, pointer_y, 'mousedown', 1)
        # Notes also sizes itself to the work area. Keep that separate from
        # the compositor's resize cancellation, which GTK tests below 550 px.
        canvas_width = 1280 if cancel and (not secondary or label == 'gtk') else 1520
        final_dx = 56 if cancel else 40
        try:
            for dx in (8, 16, 24):
                desk.send('sleep', .08, 'mousemove', pointer_x + round(dx * source['scale']), pointer_y)
            wait(lambda: rect(state_of(original)) == preview(24, source), 'the first resize frame is drawn')
            held(preview(24, source), 'before_shrink')
            narrow = desktop_output(canvas_width)
            held(preview(24, narrow), 'after_shrink')
            desk.send('mousemove', pointer_x + round(final_dx * source['scale']), pointer_y)
            wait(lambda: rect(state_of(original)) == preview(final_dx, narrow),
                 'the same resize follows additional physical motion without a jump')
            held(preview(final_dx, narrow), 'continued_at_narrow')
            if cancel:
                desk.send('key', 'Escape')
                area = narrow['work_area']
                size = (min(before['width'], area['width']), min(before['height'], area['height']))
                expected_x = min(preview(0, narrow)[0], area['x'] + area['width'] - size[0])
                expected = [expected_x, before['y'], *size]
                def cancelled():
                    current = state_of(original)
                    sample['after_escape'] = rect(current)
                    return rect(current) == expected and not current['layout_pending']
                wait(cancelled, 'cancel restores the original rectangle fitted to the current output')
                desk.send('mousemove', pointer_x + round((final_dx + 16) * source['scale']), pointer_y)
                held(expected, 'old_press_cannot_resize')
            else:
                expanded = desktop_output(1920)
                held(preview(final_dx, expanded), 'after_expansion')
                narrow = desktop_output(canvas_width)
                held(preview(final_dx, narrow), 'after_second_shrink')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: (state := metrics())['pointer_buttons_pressed'] == 0
             and not state['pointer_grabbed'], 'the resize releases')
        if cancel:
            restored = desktop_output(1920)
            final = capture(label+'_cancelled_resize_recovers_the_original_extent', original, restored,
                            (before['width'], before['height']))
            sample['after_expansion'] = rect(final)
            assert rect(final) == rect(before) and final['window_generation'] == original['window_generation'], sample
            result['checks'].append(label+'_cancelled_resize_keeps_the_original_rectangle_across_canvas_changes')
            continue
        final = capture(label+'_fits_the_resized_output_after_release', original, narrow,
                        (before['width'] - final_dx, before['height']))
        assert final['window_generation'] == original['window_generation']
        sample['after_release'] = rect(final)
        result['checks'].append(label+'_same_resize_survives_repeated_canvas_width_changes')


def exercise_resize_fitted_window(desk, result, original, wide, output, state_of, capture):
    def rect(window):
        return [window[key] for key in RECT]

    def metrics():
        return desk.control.request('metrics')

    activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='move_to_other_display')
    preferred = wait(lambda: w if (w := state_of(original)) and w['x'] >= wide['x']
                     and not w['layout_pending'] else None, 'the original window commits on the secondary')
    evidence = result['fitted_window_resize'] = {'preferred': rect(preferred)}
    size = (preferred['width'], preferred['height'])
    for action in ('escape', 'no_change', 'commit'):
        _, narrow = output(800, 1280)
        fitted_width = narrow['work_area']['width']
        assert fitted_width < size[0], (fitted_width, size)
        fitted = capture(action + '_fit_before_the_gesture', original, narrow, (fitted_width, size[1]))
        observation = evidence[action] = dict(fitted=rect(fitted))
        x, y = resize_handle(desk, fitted, narrow)
        distance = 48
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            for dx in (16, 32, distance):
                desk.send('sleep', .08, 'mousemove', x + round(dx * narrow['scale']), y)
            expected = [fitted['x'] + distance, fitted['y'], fitted_width - distance, fitted['height']]
            changed = wait(lambda: w if (w := state_of(original)) and rect(w) == expected else None,
                           'the real edge drag publishes a smaller rectangle')
            observation['before_finish'] = rect(changed)
            if action == 'no_change':
                desk.send('mousemove', x, y)
                wait(lambda: rect(state_of(original)) == rect(fitted), 'the real drag returns to its initial size')
            elif action == 'escape':
                desk.send('key', 'Escape')
                wait(lambda: rect(state_of(original)) == rect(fitted), 'Esc restores the displayed rectangle')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: (m := metrics())['pointer_buttons_pressed'] == 0 and not m['pointer_grabbed'],
             'the original press drains')
        desired_width = fitted_width - distance if action == 'commit' else size[0]
        desired_x = fitted['x'] + distance + wide['x'] - narrow['x'] if action == 'commit' else preferred['x']
        _, wide = output(800)
        desired = [desired_x, preferred['y'], desired_width, size[1]]
        def restored():
            current = state_of(original)
            observation['after_expansion'] = rect(current)
            return rect(current) == desired and not current['layout_pending']
        wait(restored, f'{action} restores the expected rectangle when the output grows')
        final = capture(action + '_fits_the_expanded_output', original, wide, (desired_width, size[1]))
        assert final['window_generation'] == original['window_generation']
        result['checks'].append(action + '_keeps_the_expected_preferred_rectangle')


def exercise_resize_mode_change(desk, result, outputs, windows, state_of, capture, mode):
    secondary = mode == 'rotation' or (mode == 'scale' and not desk.remote)
    initial = outputs[int(secondary)]

    def set_mode(change):
        scale = initial['scale']
        rotation = 90 if change and mode == 'rotation' else 0
        if change and mode != 'rotation':
            scale = 2 if secondary else 1.25
        if mode == 'rotation' and desk.remote:
            reply = desk.remote.set_secondary_rotation(rotation)
        elif desk.remote:
            reply = desk.remote.configure_output(round(1920 / scale), round(800 / scale), scale)
        elif mode == 'standalone-scale':
            reply = desk.control.request('set_scale', scale=scale)
        else:
            command = 'configure_virtual_output' if mode == 'rotation' else 'configure_virtual_output_scale'
            arguments = dict(output=initial['name'], scale=scale)
            if mode == 'rotation':
                arguments['rotation'] = rotation
            reply = desk.control.request(command, **arguments)
        assert reply['status'] == 'accepted', reply
        serial = reply.get('configuration_id')
        def updated():
            output = desk.state()['outputs'][int(secondary)]
            if (output['scale'], output['rotation']) == (scale, rotation) and (
                    serial is None or output['presented_configuration_id'] == serial):
                return output
        return wait(updated, 'the changed output mode is presented')

    def rect(window):
        return [window[key] for key in RECT]

    def metrics():
        return desk.control.request('metrics')

    samples = result['resize_mode_changes'] = {}
    for label, original in windows:
        activate_window_menu(desk.control, desk.run, original['id'], desk.send,
                             operation='move_to_other_display' if secondary else 'activate')
        before = wait(lambda: w if (w := state_of(original)) and w['x'] >= initial['x']
                      and not w['layout_pending'] else None, 'the original window is at its initial extent')
        if secondary:
            activate_window_menu(desk.control, desk.run, original['id'], desk.send)
        size = before['width'], before['height']
        x, y = resize_handle(desk, before, initial)
        sample = samples[label] = dict(before=rect(before))
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            sample['initial'] = {}
            held = drag_left_edge(desk, state_of, before, (x, y), initial['scale'], MODE_RESIZE_DISTANCE, sample['initial'])
            sample['preview'] = rect(held)
            changed = set_mode(True)
            area = changed['work_area']
            target = (min(size[0], area['width']), min(size[1], area['height']))
            expected = [
                min(before['x'] + changed['x'] - initial['x'], area['x'] + area['width'] - target[0]),
                min(before['y'], area['y'] + area['height'] - target[1]),
                *target,
            ]
            def restored():
                w = state_of(original)
                sample['after_mode_change'] = rect(w)
                return rect(w) == expected and not w['layout_pending']
            wait(restored, 'the incompatible mode cancels the resize to its original extent')
            capture(label + '_restored_after_the_mode_change', original, changed, target)
            desk.send('mousemove', x + 110, y + 100)
            assert metrics()['pointer_buttons_pressed'] == 1 and rect(state_of(original)) == expected
        finally:
            desk.send('mouseup', 1)
        wait(lambda: (m := metrics())['pointer_buttons_pressed'] == 0 and not m['pointer_grabbed'],
             'the old physical press drains')
        returned = set_mode(False)
        restored = capture(label + '_restored_after_returning_to_the_old_mode', original, returned, size)
        assert rect(restored) == rect(before) and restored['window_generation'] == original['window_generation']
        sample['returned'] = rect(restored)
        x, y = resize_handle(desk, restored, returned)
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            sample['fresh'] = {}
            drag_left_edge(desk, state_of, restored, (x, y), returned['scale'], 16, sample['fresh'])
        finally:
            desk.send('mouseup', 1)
        capture(label + '_fresh_resize_commits', original, returned, (size[0] - 16, size[1]))
        result['checks'].append(label + '_incompatible_mode_cancels_resize_and_accepts_a_fresh_gesture')


def exercise_resize_preview_hotplug(desk, result, left, right, windows, state_of, hotplug, capture, *, attach):
    def rect(window):
        return [window[key] for key in RECT]

    def metrics():
        return desk.control.request('metrics')

    def visible_trial():
        state = desk.state()
        current = state['outputs'][0]
        if current['scale'] == 1.25 and state['display_preview'] and state['display_preview']['presented']:
            return current

    observations = result['preview_hotplug_resizes'] = {}
    for label, original in windows:
        if attach:
            hotplug(False)
        arguments = dict(output=left['name'], scale=1.25) if attach else {
            'output': right['name'], 'scale': 1.5, 'rotation': 90, 'primary_scale': 1.25,
        }
        reply = desk.control.request('preview_virtual_output', **arguments)
        assert reply['status'] == 'accepted', reply
        trial = wait(visible_trial, 'the output presents the temporary primary scale')
        activate_window_menu(desk.control, desk.run, original['id'], desk.send)
        before = wait(lambda: w if (w := state_of(original)) and w['active']
                      and not w['layout_pending'] else None, 'the original window is active during the preview')
        size = before['width'], before['height']
        sample = observations[label] = dict(before=rect(before))
        x, y = resize_handle(desk, before, trial)
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            sample['initial'] = {}
            preview_window = drag_left_edge(desk, state_of, before, (x, y), trial['scale'],
                                            MODE_RESIZE_DISTANCE, sample['initial'])
            preview = rect(preview_window)
            sample['before_connector_change'] = preview
            if label == 'notes':
                pidfd = os.pidfd_open(original['pid'])
                try:
                    signal.pidfd_send_signal(pidfd, signal.SIGSTOP)
                    status = Path(f"/proc/{original['pid']}/status")
                    wait(lambda: '\nState:\tT' in status.read_text(), 'the isolated Notes client pauses')
                    outputs = hotplug(attach, await_frame=False)
                    still = state_of(original)
                    assert rect(still) == preview and still['buffer'] == preview_window['buffer'], still
                    sample['paused_after_connector_change'] = rect(still)
                finally:
                    try:
                        signal.pidfd_send_signal(pidfd, signal.SIGCONT)
                    finally:
                        os.close(pidfd)
            else:
                outputs = hotplug(attach, await_frame=False)
            primary = outputs[0]
            assert primary['scale'] == 1.0 and desk.state()['display_preview'] is None, outputs
            def restored():
                current = state_of(original)
                sample['after_connector_change'] = rect(current)
                return rect(current) == rect(before) and not current['layout_pending']
            wait(restored, 'the mode rollback restores the original primary resize anchor')
            capture(label + '_restored_after_preview_hotplug', original, primary, size)
            wait(lambda: desk.state()['outputs'][0]['presented_configuration_id'] == primary['configuration_id'],
                 'the reverted mode is presented after the original client resumes')
            desk.send('mousemove', x + 48, y + 60)
            assert rect(state_of(original)) == rect(before) and metrics()['pointer_buttons_pressed'] == 1
        finally:
            desk.send('mouseup', 1)
        wait(lambda: (m := metrics())['pointer_buttons_pressed'] == 0 and not m['pointer_grabbed'],
             'the original press drains')
        current = state_of(original)
        x, y = resize_handle(desk, current, primary)
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            sample['fresh'] = {}
            drag_left_edge(desk, state_of, current, (x, y), primary['scale'], 20, sample['fresh'])
        finally:
            desk.send('mouseup', 1)
        final = capture(label + '_fresh_resize_after_preview_hotplug', original, primary, (size[0]-20, size[1]))
        assert final['window_generation'] == original['window_generation']
        second = outputs[1] if attach else hotplug(True)[1]
        assert (second['scale'], second['rotation']) == (right['scale'], right['rotation'])
        result['checks'].append(label + '_rolls_back_a_held_resize_when_hotplug_reverts_the_primary_scale')


def exercise_resize_across_hotplug_seam(desk, result, left, right, windows, state_of, hotplug, capture, *, attach):
    def rect(window):
        return [window[key] for key in RECT]

    right_half_x = left['physical_width'] + 100
    previous_scale, next_scale = (1, right['scale']) if attach else (right['scale'], 1)
    samples = result['resize_across_hotplug_seam_samples'] = {}
    for label, original in windows:
        primary = hotplug(not attach)[0]
        activate_window_menu(desk.control, desk.run, original['id'], desk.send)
        before = wait(lambda: w if (w := state_of(original)) and w['active']
                      and not w['layout_pending'] else None, 'the initial primary window is active')
        x, y = resize_handle(desk, before, primary, 'top')
        # A multiple of four maps to whole host pixels at both 100% and 125%.
        logical_y = ((y + 23) // 4) * 4
        physical_y = round(logical_y * previous_scale)
        sample = samples[label] = dict(before=rect(before), pointer_before=[x, y],
                                       pointer_across_seam=[right_half_x, physical_y])

        def held_at(delta):
            expected = [before['x'], before['y'] + delta, before['width'], before['height'] - delta]

            def matches():
                current = rect(state_of(original))
                sample['last_observed'] = current
                return current == expected

            wait(matches, f'{label} top edge follows {delta} logical pixels of actual motion')
            return expected

        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            desk.send('sleep', .12, 'mousemove', right_half_x, physical_y)
            held = held_at(logical_y - y)
            sample['held_before_hotplug'] = held
            primary = hotplug(attach)[0]
            sample['held_after_hotplug'] = rect(state_of(original))
            assert sample['held_after_hotplug'] == held, sample
            metrics = desk.control.request('metrics')
            assert metrics['pointer_grabbed'] and metrics['pointer_buttons_pressed'] == 1, metrics
            desk.send('mousemove', right_half_x, physical_y + 35)
            final_rect = held_at(logical_y - y + round(35 / next_scale))
            sample['held_after_new_motion'] = final_rect
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not desk.control.request('metrics')['pointer_grabbed'], 'the original resize releases')
        final = capture(label + '_committed_after_hotplug', original, primary, tuple(final_rect[2:]))
        assert rect(final) == final_rect and final['window_generation'] == original['window_generation'], final
        result['checks'].append(label + '_resizes_the_same_primary_window_after_remapping_the_pointer')


def exercise_hotplug_during_resize(desk, result, left, windows, state_of, hotplug):
    def rect(window):
        return [window[key] for key in RECT]

    def metrics():
        return desk.control.request('metrics')

    def drag(x, y, dx):
        for step in (1, 2, 3):
            desk.send('sleep', .08, 'mousemove', x + round(dx * step / 3), y)

    primary_right = left['work_area']['x'] + left['work_area']['width']
    primary, = hotplug(False)
    observations = result['hotplug_resizes'] = {}
    for label, original in windows:
        activate_window_menu(desk.control, desk.run, original['id'], desk.send)
        start = wait(lambda: row if (row := state_of(original)) and row['active']
                     and not row['layout_pending'] else None, 'the original window is active')
        target_x = primary_right + 60 - start['width']
        x, y = start['x'] + 150, start['y'] + (24 if label == 'gtk' else 15)
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            drag(x, y, target_x - start['x'])
            wait(lambda: state_of(original)['x'] == target_x, 'title moves beyond the future primary edge')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not metrics()['pointer_grabbed'], 'title drag releases')
        before = state_of(original)
        x, y = resize_handle(desk, before, primary)
        sample = observations[label] = dict(before=rect(before), pointer=[x, y])
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            def held_at(dx):
                expected = [before['x'] + dx, before['y'], before['width'] - dx, before['height']]
                def at():
                    current = state_of(original)
                    sample['last_observed'] = rect(current)
                    return current if rect(current) == expected else None
                return wait(at, f'{label} left edge tracks the held pointer at {dx:+d}')

            drag(x, y, 28)
            held = held_at(28)
            sample['before_connect_while_held'] = rect(held)
            assert metrics()['pointer_buttons_pressed'] == 1
            hotplug(True)
            sample['connected_while_held'] = rect(state_of(original))
            assert sample['connected_while_held'] == rect(held), sample
            desk.send('mousemove', x + 42, y)
            held_at(42)
            hotplug(False)
            held_at(42)
            desk.send('mousemove', x + 18, y)
            held_at(18)
            _, right = hotplug(True)
            held_at(18)
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not metrics()['pointer_grabbed'], 'resize releases')
        width = before['width'] - 18
        fitted = [primary_right - width, before['y'], width, before['height']]
        after = wait(lambda: row if (row := state_of(original)) and rect(row) == fitted
                     and not row['layout_pending'] and row['id'] in metrics()['presented_windows'] else None,
                     f'{label} settles against the current primary edge after release')
        assert all(after[key] == original[key] for key in ('id', 'pid', 'window_generation', 'x11_id'))
        assert [after['buffer'][key] for key in ('width', 'height')] == fitted[2:], after['buffer']
        sample['after_release'] = rect(after)
        result['checks'].append(label+'_same_resize_survives_secondary_hotplug_from_the_primary')

        activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='move_to_other_display')
        moved = wait(lambda: row if (row := state_of(original)) and row['x'] >= right['x']
                     and not row['layout_pending'] else None, 'the original window commits on the secondary')
        x, y = resize_handle(desk, moved, right)
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            drag(x, y, 35)
            width = moved['width'] - round(35 / right['scale'])
            resizing = wait(lambda: row if (row := state_of(original)) and row['width'] == width
                            and metrics()['pointer_buttons_pressed'] == 1 else None,
                            f'{label} commits the held resize on the secondary')
            sample['secondary_while_held'] = rect(resizing)
            primary, = hotplug(False)
            migrated = wait(lambda: row if (row := state_of(original)) and row['x'] < right['x']
                            and row['width'] == width and row['height'] == resizing['height']
                            and not row['layout_pending'] and row['id'] in metrics()['presented_windows'] else None,
                            f'{label} commits on the surviving primary')
            desk.send('mousemove', 420, y + 72)
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not metrics()['pointer_grabbed'] and not metrics()['pointer_buttons_pressed'],
             'the old resize press drains')
        current = state_of(original)
        assert rect(current) == rect(migrated), (current, migrated)
        assert all(current[key] == original[key] for key in ('id', 'pid', 'window_generation', 'x11_id'))
        sample['migrated_after_release'] = rect(current)
        result['checks'].append(label+'_removed_output_drains_the_old_resize_press')


def exercise_dock_hotplug(desk, result, notes, state_of, hotplug):
    def wallpaper(name):
        return next((w for w in desk.state()['windows'] if w['shell_panel'] == 'wallpaper'
                     and w['title'] == 'Luma Desktop Background: '+name and w['mapped']), None)

    def input_metrics():
        return desk.control.request('metrics')['shell_input']

    for index in range(8):
        connected = index % 2 == 1
        activate_window_menu(desk.control, desk.run, notes['id'], desk.send, operation='minimize')
        wait(lambda: any(w['id'] == notes['id'] and w['minimized']
                         for w in desk.state()['windows']), 'the original Notes is minimized')
        desk.send('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
        wait(lambda: SESSION['read'](desk.run/'shell-state.json').get('dock_keyboard_focus'),
             'the Dock receives real keyboard focus')

        issued = input_metrics()['issued']
        desk.send('key', 'Right')

        def navigation_receipt():
            last = input_metrics()['last']
            return last if last and int(last['receipt']) > issued and last['code'] == 106 and last['state'] == 0 else None

        receipt = wait(navigation_receipt, 'the Dock receives an actual Right key release')
        previous = wallpaper('winit-right')
        assert bool(previous) != connected
        hotplug(connected)
        wait(lambda: bool(wallpaper('winit-right')) == connected, 'the secondary wallpaper follows the connector')
        after = input_metrics()
        result.setdefault('dock_hotplug_rounds', []).append(dict(
            connected=connected, receipt=receipt['receipt'], surviving=(after['last'] or {}).get('receipt')))
        assert after['last'] == receipt, 'wallpaper withdrawal invalidated the live Dock input'
        activate_window_menu(desk.control, desk.run, notes['id'], desk.send)
        wait(lambda: (w := state_of(notes)) and w['active'] and not w['minimized'],
             'the real Dock menu restores the original Notes on its first attempt')
        result['checks'].append(f'dock_restores_original_notes_after_hotplug_{index+1}')


def exercise_transfer_position(desk, result, left, right, windows, state_of, capture, output, hotplug):
    def title_drag(original, target, offset):
        activate_window_menu(desk.control, desk.run, original['id'], desk.send)
        w = state_of(original)
        area = target['work_area']
        expected = area['x']+offset[0], area['y']+offset[1]
        px, py = w['x']+150, w['y']+(24 if w['backend'] == 'x11' else 15)
        dx, dy = expected[0]-w['x'], expected[1]-w['y']

        def point(x, y):
            scale = target['scale']
            return target['x']+round((x-target['x'])*scale), round(y*scale)

        desk.send('mousemove', *point(px-12, py), 'mousemove', *point(px, py), 'mousedown', 1)
        try:
            for step in (0.25, 0.5, 0.75, 1.0):
                desk.send('sleep', .08, 'mousemove', *point(px+round(dx*step), py+round(dy*step)))
            wait(lambda: (w := state_of(original)) and
                 all(abs(w[axis]-value) <= 1 for axis, value in zip(('x', 'y'), expected)),
                 'the actual title bar reaches the requested position')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not desk.control.request('metrics')['pointer_grabbed'], 'the title bar is released')
        w = state_of(original)
        return w['x']-area['x'], w['y']-area['y']

    def transfer(original, target, label, offset):
        activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='move_to_other_display')
        w = capture(label, original, target, (original['width'], original['height']))
        area = target['work_area']
        assert (w['x']-area['x'], w['y']-area['y']) == offset, (label, w['x'], w['y'], offset)

    def minimize(original):
        activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='minimize')
        wait(lambda: any(w['id'] == original['id'] and w['minimized'] and not w['visible']
                         for w in desk.state()['windows']), 'the original window is minimized')

    def restore(original):
        activate_window_menu(desk.control, desk.run, original['id'], desk.send)

    def restore_after_hotplug(original):
        def switcher():
            return desk.state()['switcher']

        desk.send('keydown', 'Super_L', 'key', 'Tab')
        try:
            current = wait(lambda: (s := switcher())['active'] and s, 'the keyboard switcher opens')
            target = next(entry['id'] for entry in current['entries'] if entry['window'] == original['id'])
            for _ in range(len(current['entries'])):
                if current['selected'] == target:
                    break
                previous = current['selected']
                desk.send('key', 'Tab')
                current = wait(lambda: (s := switcher())['selected'] != previous and s,
                               'a real Tab advances the keyboard switcher')
            assert current['selected'] == target
        finally:
            desk.send('keyup', 'Super_L')
        wait(lambda: (w := state_of(original)) and w['active'], 'the switcher restores the original window')

    for label, original in windows:
        offset = (330, left['work_area']['height'] - original['height'] - 4)
        assert title_drag(original, left, offset) == offset
        size = (original['width'], original['height'])

        narrow, _ = output(520, 1280)
        fitted_size = (size[0], narrow['work_area']['height'])
        fitted = capture(f'{label}_clamped_by_canvas', original, narrow, fitted_size)
        assert (fitted['x'], fitted['y']) == (narrow['work_area']['width']-size[0], narrow['work_area']['y'])
        intermediate, _ = output(768)
        partial = capture(f'{label}_restored_after_partial_canvas_growth', original, intermediate, size)
        assert (partial['x'], partial['y']-intermediate['work_area']['y']) == (
            offset[0], intermediate['work_area']['height']-size[1])
        wide, _ = output(800)
        restored = capture(f'{label}_restored_after_canvas_growth', original, wide, size)
        assert (restored['x'], restored['y']-wide['work_area']['y']) == offset, (label, restored, offset)
        result['checks'].append(label+'_restores_the_original_position_and_size_after_canvas_growth')

        minimize(original)
        narrow, _ = output(520, 1280)
        restore(original)
        fitted = capture(f'{label}_unminimized_on_smaller_primary', original, narrow, fitted_size)
        assert (fitted['x'], fitted['y']) == (narrow['work_area']['width']-size[0], narrow['work_area']['y'])
        wide, _ = output(800)
        restored = capture(f'{label}_unminimized_then_grown', original, wide, size)
        assert (restored['x'], restored['y']-wide['work_area']['y']) == offset
        result['checks'].append(label+'_recovers_original_geometry_after_restoring_while_narrow')

        minimize(original)
        output(520, 1280)
        wide, _ = output(800)
        restore(original)
        restored = capture(f'{label}_unminimized_after_canvas_roundtrip', original, wide, size)
        assert (restored['x'], restored['y']-wide['work_area']['y']) == offset
        result['checks'].append(label+'_preserves_geometry_when_the_whole_resize_happens_while_minimized')

        narrow, _ = output(520, 1280)
        capture(f'{label}_fitted_before_manual_move', original, narrow, fitted_size)
        moved = title_drag(original, narrow, (20, 0))
        wide, _ = output(800)
        restored = capture(f'{label}_manual_position_after_canvas_growth', original, wide, size)
        assert (restored['x'], restored['y']-wide['work_area']['y']) == moved
        result['checks'].append(label+'_keeps_a_manual_position_after_canvas_growth')

        assert title_drag(original, left, offset) == offset
        clamped = (right['work_area']['width'] - original['width'],
                   right['work_area']['height'] - original['height'])
        assert all(0 < actual < preferred for actual, preferred in zip(clamped, offset))
        transfer(original, right, f'{label}_clamped_on_secondary', clamped)
        transfer(original, left, f'{label}_original_position_restored', offset)
        result['checks'].append(label+'_restores_the_original_offset_after_the_secondary_clamps_it')

        transfer(original, right, f'{label}_clamped_before_new_drag', clamped)
        changed = title_drag(original, right, (60, 110))
        result.setdefault('manual_offsets', {})[label] = list(changed)
        transfer(original, left, f'{label}_new_position_retained', changed)
        result['checks'].append(label+'_preserves_the_new_offset_chosen_by_the_user')

        transfer(original, right, f'{label}_before_minimizing_on_secondary', changed)
        minimize(original)
        _, small_right = output(520, 1280)
        restore(original)
        small_area = small_right['work_area']
        fitted_size = (min(size[0], small_area['width']), min(size[1], small_area['height']))
        fitted = capture(f'{label}_unminimized_on_smaller_secondary', original, small_right, fitted_size)
        assert (fitted['x'], fitted['y']) == (small_area['x'], small_area['height']-size[1])
        _, wide_right = output(800)
        restored = capture(f'{label}_unminimized_secondary_then_grown', original, wide_right, size)
        area = wide_right['work_area']
        assert (restored['x']-area['x'], restored['y']-area['y']) == changed
        result['checks'].append(label+'_keeps_its_secondary_position_across_minimize_restore_and_resize')

        for restore_narrow in (False, True):
            scenario = 'narrow_fullscreen_exit' if restore_narrow else 'fullscreen_resize_roundtrip'
            name = f'{label}_{scenario}'
            activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='fullscreen')
            full = capture(name+'_fullscreen', original, wide_right, (wide_right['width'], wide_right['height']))
            assert full['fullscreen']
            _, small_right = output(520, 1280)
            full = capture(name+'_small_fullscreen', original, small_right, (small_right['width'], small_right['height']))
            assert full['fullscreen']
            if not restore_narrow:
                _, wide_right = output(800)
                full = capture(name+'_wide_fullscreen', original, wide_right, (wide_right['width'], wide_right['height']))
                assert full['fullscreen']
            activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='unfullscreen')
            if restore_narrow:
                narrow_window = capture(name+'_fitted', original, small_right, fitted_size)
                assert not narrow_window['fullscreen']
                _, wide_right = output(800)
            restored = capture(name+'_restored', original, wide_right, size)
            area = wide_right['work_area']
            assert not restored['fullscreen'] and (restored['x']-area['x'], restored['y']-area['y']) == changed
            result['checks'].append(name)

        activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='fullscreen')
        full = capture(f'{label}_before_fullscreen_disconnect', original, wide_right,
                       (wide_right['width'], wide_right['height']))
        assert full['fullscreen']
        primary, = hotplug(False)
        restored = capture(f'{label}_fullscreen_disconnected', original, primary, size)
        assert not restored['fullscreen'] and (restored['x'], restored['y']-primary['work_area']['y']) == changed
        result['checks'].append(label+'_migrates_saved_floating_position_when_fullscreen_output_is_removed')
        left, right = hotplug(True)
        transfer(original, right, f'{label}_returned_after_fullscreen_disconnect', changed)

        minimize(original)
        primary, = hotplug(False)
        restore_after_hotplug(original)
        restored = capture(f'{label}_unminimized_after_secondary_disconnect', original, primary, size)
        assert (restored['x'], restored['y']-primary['work_area']['y']) == changed
        result['checks'].append(label+'_preserves_its_work_area_offset_when_the_secondary_disappears')

        preferred = (600, 100)
        assert title_drag(original, primary, preferred) == preferred
        minimize(original)
        left, right = hotplug(True)
        restore_after_hotplug(original)
        fitted = capture(f'{label}_unminimized_after_secondary_reconnect', original, left, size)
        assert (fitted['x'], fitted['y']-left['work_area']['y']) == (
            left['work_area']['width']-size[0], preferred[1])
        primary, = hotplug(False)
        restored = capture(f'{label}_expanded_after_restoring_post_reconnect', original, primary, size)
        assert (restored['x'], restored['y']-primary['work_area']['y']) == preferred
        result['checks'].append(label+'_recovers_its_primary_offset_after_reconnecting_then_restoring')

        minimize(original)
        hotplug(True)
        primary, = hotplug(False)
        restore_after_hotplug(original)
        restored = capture(f'{label}_unminimized_after_hotplug_roundtrip', original, primary, size)
        assert (restored['x'], restored['y']-primary['work_area']['y']) == preferred
        result['checks'].append(label+'_preserves_its_primary_offset_through_hotplug_while_minimized')

        left, _ = hotplug(True)
        fitted = capture(f'{label}_visible_after_secondary_reconnect', original, left, size)
        assert (fitted['x'], fitted['y']-left['work_area']['y']) == (
            left['work_area']['width']-size[0], preferred[1])
        primary, = hotplug(False)
        restored = capture(f'{label}_visible_after_hotplug_roundtrip', original, primary, size)
        assert (restored['x'], restored['y']-primary['work_area']['y']) == preferred
        result['checks'].append(label+'_preserves_its_primary_offset_through_hotplug_while_visible')

        activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='maximize')
        area = primary['work_area']
        filled = capture(f'{label}_filled_before_reconnect', original, primary, (area['width'], area['height']))
        assert filled['maximized']
        minimize(original)
        left, _ = hotplug(True)
        restore_after_hotplug(original)
        area = left['work_area']
        filled = capture(f'{label}_unminimized_fill_after_reconnect', original, left, (area['width'], area['height']))
        assert filled['maximized']
        activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='unmaximize')
        narrow_window = capture(f'{label}_unfilled_after_reconnect', original, left, size)
        assert not narrow_window['maximized'] and narrow_window['x'] == area['width']-size[0]
        primary, = hotplug(False)
        restored = capture(f'{label}_expanded_after_reconnect_fill_exit', original, primary, size)
        assert (restored['x'], restored['y']-primary['work_area']['y']) == preferred
        result['checks'].append(label+'_keeps_saved_origin_when_reconnect_narrows_a_minimized_filled_window')
        left, right = hotplug(True)

        assert title_drag(original, left, offset) == offset
        activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='maximize')
        full_area = left['work_area']
        filled = capture(f'{label}_primary_filled', original, left, (full_area['width'], full_area['height']))
        assert filled['maximized']
        narrow, _ = output(520, 1280)
        small_area = narrow['work_area']
        filled = capture(f'{label}_primary_small_fill', original, narrow, (small_area['width'], small_area['height']))
        assert filled['maximized']
        activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='unmaximize')
        fitted = capture(f'{label}_primary_narrow_fill_exit', original, narrow, (size[0], small_area['height']))
        assert not fitted['maximized']
        left, right = output(800)
        restored = capture(f'{label}_primary_fill_restore', original, left, size)
        assert (restored['x'], restored['y']-left['work_area']['y']) == offset
        result['checks'].append(label+'_keeps_its_primary_position_after_narrow_fill_exit')


def exercise_oversized_rotation(desk, remote, result, output, state_of):
    left, _ = output(960, 3000)
    original = wait(lambda: next((w for w in desk.state()['windows'] if w['title'] == 'Luma X11 Probe'
                                 and w['backend'] == 'x11' and w['visible']), None), 'the real GTK window')
    activate_window_menu(desk.control, desk.run, original['id'], desk.send)
    x11 = dict(os.environ, DISPLAY=desk.session['xwayland_display'], XAUTHORITY=desk.session['xwayland_authority'])
    xid = str(original['x11_id'])
    subprocess.run(['xdotool', 'windowsize', xid, '1456', '272'], env=x11, check=True, timeout=5)
    w = wait(lambda: w if (w := state_of(original)) and (w['width'], w['height']) == (1456, 272)
             else None, 'GTK commits its preferred geometry')
    work = left['work_area']
    x, y = w['x']+150, w['y']+24
    desk.send('mousemove', x-12, y, 'mousemove', x, y, 'mousedown', 1)
    try:
        for step in (0.25, 0.5, 0.75, 1.0):
            px = x + round((work['x']+150-x)*step)
            py = y + round((work['y']+24-y)*step)
            desk.send('sleep', .08, 'mousemove', px, py)
        def at_origin():
            w = state_of(original)
            if w:
                result['last_positioning_rect'] = [w[k] for k in RECT]
                return (w['x'], w['y']) == (work['x'], work['y'])
            return False
        wait(at_origin, 'the real title bar moves to the primary work-area origin')
    finally:
        desk.send('mouseup', 1)
    hints = runpy.run_path(str(ROOT/'scripts/verify-x11-window-tiling.py'))['SET_HINTS']
    subprocess.run(['/usr/bin/python3', '-c', hints, xid,
                    json.dumps(dict(minimum=[1291, 180], base=[0, 0], increments=[16, 4]))],
                   env=x11, check=True, timeout=5)
    left, right = output(960, 1280)
    result['canvas'] = [1280, 960]

    def fit_on(label, target):
        area = target['work_area']
        def settled():
            w = state_of(original)
            if w:
                result.setdefault('observed', {})[label] = {k: w[k] for k in RECT}
                if (not w['layout_pending'] and (w['width'], w['height']) == (1296, 272)
                        and (w['x'], w['y']) == (area['x'], area['y'])):
                    return w
            return None
        w = wait(settled, label)
        assert all(w[key] == original[key] for key in ('id', 'pid', 'x11_id'))
        assert (w['buffer']['width'], w['buffer']['height']) == (1296, 272)
        return w

    before = fit_on('projected_on_primary_before_rotation', left)

    def rotate(degrees):
        reply = (remote.set_secondary_rotation(degrees) if remote else desk.control.request(
            'configure_virtual_output', output=right['name'], scale=right['scale'], rotation=degrees))
        assert reply['status'] == 'accepted', reply
        return wait(lambda: outputs if (outputs := desk.state()['outputs'])[1]['rotation'] == degrees
                    and outputs[1]['presented_configuration_id'] == reply['configuration_id'] else None,
                    'the rotated secondary presents a frame')

    left, right = rotate(90)
    assert (right['x'], right['width'], right['height']) == (640, 768, 512)
    # Compare the original logical buffer's intersections against the new outputs.
    def overlap(target):
        width = min(before['x']+before['width'], target['x']+target['width']) - max(before['x'], target['x'])
        height = min(before['y']+before['height'], target['y']+target['height']) - max(before['y'], target['y'])
        return max(0, width)*max(0, height)
    result['raw_overlaps'] = [overlap(target) for target in (left, right)]
    assert result['raw_overlaps'][1] > result['raw_overlaps'][0]
    primary = fit_on('same_projected_window_remains_on_primary_after_rotation', left)
    result['checks'].append('rotation_of_a_neighbor_cannot_move_the_fitted_window')

    def type_in(w, target, text):
        x, y, _, h = SESSION['read'](desk.run/'x11-geometry.json')['entry']
        area = target['work_area']
        scale = target['scale'] * min(area['width']/w['width'], area['height']/w['height'])
        px = (w['x']-target['x'])*target['scale'] + (x+20-w['geometry_offset']['x'])*scale
        py = (w['y']-target['y'])*target['scale'] + (y+h/2-w['geometry_offset']['y'])*scale
        if target['rotation'] == 90:
            px, py = target['physical_width']-py, px
        desk.send('mousemove', target['x']+round(px), round(py), 'click', 1, 'key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', text)
        wait(lambda: SESSION['read'](desk.run/'x11-state.json')['text'] == text,
             'the original GTK input receives actual clicks on its assigned display')

    type_in(primary, left, 'Primary after rotation')
    activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='move_to_other_display')
    secondary = fit_on('explicitly_transferred_to_rotated_secondary', right)
    type_in(secondary, right, 'Rotated secondary')
    result['checks'].append('an_explicit_transfer_moves_the_same_window_and_its_input_to_the_rotated_output')

    activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='move_to_other_display')
    fit_on('returned_from_rotated_secondary', left)
    assert SESSION['read'](desk.run/'x11-state.json')['text'] == 'Rotated secondary'
    result['checks'].append('returning_to_the_original_output_preserves_the_window_geometry_and_text')

    activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='minimize')
    wait(lambda: any(w['id'] == original['id'] and w['minimized'] for w in desk.state()['windows']),
         'the fitted window is minimized before the next rotation')
    rotate(0)
    left, _ = rotate(90)
    desk.send('mousemove', 100, 100)
    activate_window_menu(desk.control, desk.run, original['id'], desk.send)
    fit_on('minimized_and_restored_after_rotation', left)
    assert SESSION['read'](desk.run/'x11-state.json')['text'] == 'Rotated secondary'
    result['checks'].append('the minimized window stays on its display across rotation and restore')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--oversized-rotation', action='store_true', help='test a fitted GTK window beside a rotated output')
    modes.add_argument('--transfer-position', action='store_true', help='check position recovery after a temporary cross-display clamp')
    modes.add_argument('--dock-hotplug', action='store_true', help='check Dock input during secondary wallpaper replacement')
    modes.add_argument('--hotplug-during-move', action='store_true', help='change output topology while holding the original title drag')
    modes.add_argument('--move-across-hotplug-seam', choices=('attach', 'detach'),
                       help='keep dragging the title of a primary window with the pointer on the secondary half')
    modes.add_argument('--hotplug-during-resize', action='store_true', help='change output topology while holding a window edge')
    modes.add_argument('--resize-across-hotplug-seam', choices=('attach', 'detach'),
                       help='keep resizing a primary window while the held pointer is over the secondary half')
    modes.add_argument('--canvas-during-resize', choices=('primary', 'secondary'),
                       help='change the dual-output canvas width while holding a window edge')
    modes.add_argument('--cancel-canvas-resize', choices=('primary', 'secondary'),
                       help='cancel a held edge resize after narrowing the dual-output canvas')
    modes.add_argument('--resize-fitted-window', choices=('notes', 'gtk'),
                       help='resize a temporarily fitted window and verify its preferred geometry')
    modes.add_argument('--resize-mode-change', choices=('rotation', 'scale', 'single-scale', 'standalone-scale'),
                       help='cancel a held resize when the active output changes its coordinate system')
    modes.add_argument('--resize-preview-hotplug', choices=('attach', 'detach'),
                       help='roll back a held primary resize when connector changes revert a display trial')
    modes.add_argument('--switcher-window-gesture', action='store_true',
                       help='combine the application switcher with real title drags and edge resizes')
    modes.add_argument('--cancel-floating-move', action='store_const', const='escape',
                       help='cancel a real floating title drag across the output seam with Escape')
    modes.add_argument('--blur-host-during-move', dest='cancel_floating_move', action='store_const', const='host-focus',
                       help='cancel a native floating title drag by focusing another host window')
    modes.add_argument('--cancel-move-after-seam-shift', dest='cancel_floating_move', action='store_const',
                       const='seam-shift', help='restore the original display after shifting the seam mid-drag')
    modes.add_argument('--cancel-tile-preview-after-seam-shift', dest='cancel_floating_move', action='store_const',
                       const='seam-snap', help='restore the original display when cancelling a tile preview after resizing')
    modes.add_argument('--cancel-move-on-unplug', dest='cancel_floating_move', action='store_const',
                       const='unplug', help='cancel a cross-screen title drag when the secondary disconnects')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.resize_preview_hotplug and args.remote_input:
        parser.error('--resize-preview-hotplug requires a native display trial')
    if args.cancel_floating_move == 'host-focus' and args.remote_input:
        parser.error('--blur-host-during-move requires native input')
    report = Path(tempfile.mkdtemp(prefix='floating-cross-output-', dir=ROOT/'.local/verification'))
    print(report, flush=True)
    drivers = ('scripts/verify-floating-cross-output.py', 'scripts/verify-session-profile.py', 'scripts/x11_test_client.py',
               'scripts/capture.py', 'scripts/validation.py', 'scripts/validation_dock.py', 'scripts/validation_remote.py')
    paths = ('tests/clients/gtk_probe.py',
             'shell/Shell.qml', 'shell/WindowMenuContent.qml', 'shell/window_actions.py',
             'crates/luma-compositor/src/control.rs', 'crates/luma-compositor/src/shell_actions.rs',
             'crates/luma-compositor/src/x11_layout.rs', 'crates/luma-compositor/src/window_state.rs',
             'crates/luma-compositor/src/state.rs', 'crates/luma-compositor/src/window_placement.rs',
             'crates/luma-compositor/src/backend.rs', 'crates/luma-compositor/src/output.rs', 'crates/luma-compositor/src/focus.rs',
             'crates/luma-compositor/src/grabs/move_grab.rs', 'crates/luma-compositor/src/grabs/resize_grab.rs',
             'crates/luma-compositor/src/window_layout.rs',
             'crates/luma-compositor/src/handlers/scaling.rs', 'crates/luma-compositor/src/handlers/xdg_shell.rs',
             'crates/luma-compositor/src/input.rs', 'crates/luma-compositor/src/switcher.rs',
             'crates/luma-compositor/src/switcher_input.rs',
             'crates/luma-compositor/src/xwayland.rs',
             'crates/luma-compositor/src/output/virtual_secondary.rs')
    result = dict(passed=False, remote=args.remote_input, oversized_rotation=args.oversized_rotation,
                  dock_hotplug=args.dock_hotplug, hotplug_during_move=args.hotplug_during_move,
                  move_across_hotplug_seam=args.move_across_hotplug_seam,
                  hotplug_during_resize=args.hotplug_during_resize,
                  resize_across_hotplug_seam=args.resize_across_hotplug_seam,
                  canvas_during_resize=args.canvas_during_resize,
                  cancel_canvas_resize=args.cancel_canvas_resize,
                  resize_fitted_window=args.resize_fitted_window,
                  resize_mode_change=args.resize_mode_change,
                  resize_preview_hotplug=args.resize_preview_hotplug,
                  switcher_window_gesture=args.switcher_window_gesture,
                  cancel_floating_move=bool(args.cancel_floating_move), move_cancel_trigger=args.cancel_floating_move,
                  transfer_position=args.transfer_position, checks=[])
    flags = ('--profile', 'release', '--with-x11')
    if not args.switcher_window_gesture and args.resize_mode_change != 'standalone-scale':
        flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
    if not args.remote_input:
        flags += ('--max-output-size', '3200x2400')
    environment = None
    if not (args.oversized_rotation or args.transfer_position or args.dock_hotplug
            or args.hotplug_during_move or args.hotplug_during_resize or args.move_across_hotplug_seam
            or args.resize_across_hotplug_seam or args.canvas_during_resize
            or args.cancel_canvas_resize or args.resize_fitted_window or args.resize_mode_change
            or args.resize_preview_hotplug or args.switcher_window_gesture or args.cancel_floating_move):
        environment = {'LUMA_GTK_MIN_SIZE': 'x'.join(map(str, GTK_TRANSFER_MINIMUM))}
    try:
        product, launcher, bundle = ROOT, None, None
        if args.installed_bundle:
            store, name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle = releases.validate(name)
            launcher = ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                        'launch', '--bundle', name, '--']
            checks = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
            result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
            drivers += ('scripts/verify-release-bundle.py', 'scripts/releasectl.py')
        # Older releases predate the separate window store and alignment module.
        paths += tuple(path for path in ('crates/luma-compositor/src/window_state/store.rs',
                                         'crates/luma-compositor/src/grabs/alignment.rs')
                       if (product/path).is_file())
        result['sources'] = source_digests(ROOT, product, drivers=drivers, runtime=paths)
        with tempfile.TemporaryDirectory(prefix='luma-cross-output-home-') as directory:
            run = report/'session'
            with SESSION['launch'](run, Path(directory), None, remote=args.remote_input, extra_args=flags,
                                   session_root=product, launcher=launcher, extra_env=environment) as (process, session):
                result['core'] = session['compositor_build']
                if bundle:
                    checks['verify_compositor'](session, product, bundle)
                    checks['verify_qt'](session['shell_pid'], product, 'shell/main.py')
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        exercise(SESSION['Desktop'](run, session, control, remote), remote, result,
                                 oversized_rotation=args.oversized_rotation, transfer_position=args.transfer_position,
                                 dock_hotplug=args.dock_hotplug, hotplug_during_move=args.hotplug_during_move,
                                 move_across_hotplug_seam=args.move_across_hotplug_seam,
                                 hotplug_during_resize=args.hotplug_during_resize,
                                 resize_across_hotplug_seam=args.resize_across_hotplug_seam,
                                 canvas_during_resize=args.canvas_during_resize,
                                 cancel_canvas_resize=args.cancel_canvas_resize,
                                 resize_fitted_window=args.resize_fitted_window, resize_mode_change=args.resize_mode_change,
                                 resize_preview_hotplug=args.resize_preview_hotplug,
                                 switcher_window_gesture=args.switcher_window_gesture,
                                 cancel_floating_move=args.cancel_floating_move)
                    finally:
                        if remote:
                            remote.close(control)
            assert process.returncode == 0
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        if 'installed_bundle' in result:
            record_bundle_seal(result, store, name, product, bundle)
            result['installed_bundle']['sealed_after_run'] = result['sealed_after_run']
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
