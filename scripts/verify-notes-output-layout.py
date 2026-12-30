#!/usr/bin/env python3
"""Verify Notes fits both its initial and a changed output work area."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import tempfile
import traceback

from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))
SESSION, APP, DESKTOP = NOTES['helpers'], NOTES['APP'], NOTES['DESKTOP']


def delay_work_area(report):
    hold = report/'hold-output'
    (report/'sitecustomize.py').write_text(f'''
import builtins
from pathlib import Path
import sys

hold = Path({str(hold)!r})
if sys.argv[0].endswith('shell/main.py') and '--demo' in sys.argv and hold.exists():
    original_import = builtins.__import__

    def imported(name, *args, **kwargs):
        module = original_import(name, *args, **kwargs)
        if name == 'output_observer' and hasattr(module, 'OutputObserver'):
            builtins.__import__ = original_import
            observer = module.OutputObserver
            original_connect, original_update = observer.connect, observer.update_areas

            def connect(self):
                if hold.exists():
                    hold.with_suffix('.observed').touch()
                    self.retry.start(10)
                    return
                self.retry.setInterval(1000)
                original_connect(self)

            def update(self, outputs):
                original_update(self, outputs)
                if self.workAreas:
                    hold.with_suffix('.ready').touch()

            observer.connect, observer.update_areas = connect, update
        return module

    builtins.__import__ = imported
''')
    return hold


def exercise(desk, remote, managed, hold, result, *, rapid_drag=False):
    def configure(width, height):
        reply = (remote.configure_output(width, height, 1.5) if remote else
                 desk.control.request('configure_output', width=width, height=height, scale=1.5))
        assert reply['status'] == 'accepted', reply
        return wait(lambda: output if (output := desk.state()['outputs'][0])['presented_configuration_id']
                    == reply['configuration_id'] else None, 'the requested output is presented')['work_area']

    def observe(window, label):
        state = desk.window(APP)
        if not state or state['id'] != window['id']:
            return None
        if state['id'] not in desk.control.request('metrics')['presented_windows']:
            return None
        result[label] = {key: state[key] for key in ('id', 'pid', 'x', 'y', 'width', 'height', 'buffer')}
        return state

    def fits(window, area, size=(600, 400)):
        width, height = size
        return (window['width'] == min(width, area['width']) and window['height'] == min(height, area['height'])
                and area['x'] <= window['x'] <= area['x'] + area['width'] - window['width']
                and area['y'] <= window['y'] <= area['y'] + area['height'] - window['height'])

    def open_note(label, area, size=(600, 400)):
        window = desk.open_app('Luma Notes', APP, desktop_id=DESKTOP)
        state = wait(lambda: observe(window, label), 'the first Notes buffer is presented')
        assert fits(state, area, size), result[label]
        result['checks'].append(label)
        return state

    def close(window, *, discard=False):
        def button():
            _, state = NOTES['diagnostic'](desk.run, window)
            return state.get('chrome', {}).get('chrome', {}).get('close')
        desk.click(window, wait(button, 'Notes title-bar Close'))
        if discard:
            NOTES['click_button'](desk, window, 'discardNote')
        wait(lambda: not desk.window(APP), 'real Close withdraws Notes')
        wait(lambda: any(row.get('pid') == window['pid'] and row.get('exit_code') == 0
                         for row in NOTES['application'].service(desk.run).get('launches', [])),
             'the Notes worker exits normally')

    narrow = result['narrow_work_area'] = configure(640, 480)
    close(open_note('narrow_first_frame', narrow))
    result['checks'].append('close_in_narrow_window')
    hold.touch()
    compact = open_note('compact_without_work_area', narrow, (360, 240))
    assert hold.with_suffix('.observed').exists() and not hold.with_suffix('.ready').exists()
    hold.unlink()
    wait(hold.with_suffix('.ready').exists, 'the original Notes observer receives the work area')

    def recovered_notes():
        window = observe(compact, 'after_late_work_area')
        if window and fits(window, narrow) and not window['layout_pending']:
            return window

    recovered = wait(recovered_notes, 'the original Notes fits its delayed work area')
    assert recovered['pid'] == compact['pid'] and NOTES['diagnostic'](desk.run, recovered)[1].get('focused')
    close(recovered)
    result['checks'].append('compact_window_reconnects_at_fitted_size_with_editor_focus_and_closes')
    wide = result['wide_work_area'] = configure(960, 720)
    original = open_note('wide_first_frame', wide)

    def enter(text):
        desk.send('type', '--clearmodifiers', '--', text)

    def check_editor(text):
        NOTES['note_state'](desk.run, original, text, dirty=True)

    wait(lambda: NOTES['diagnostic'](desk.run, original)[1].get('focused'), 'Notes editor has keyboard focus')
    enter('Before')
    check_editor('Before')
    assert configure(640, 480) == narrow
    resized = wait(lambda: state if (state := observe(original, 'after_shrink')) and fits(state, narrow) else None,
                   'the original Notes window fits the new work area')
    assert resized['pid'] == original['pid']
    check_editor('Before')
    enter(' after')
    check_editor('Before after')
    result['checks'].append('live_resize_keeps_window_and_editable_text')

    move_area = configure(800, 480)
    resized = wait(lambda: s if (s := observe(original, 'before_move')) and fits(s, move_area) else None,
                   'Notes fits the shorter output before moving')
    _, diagnostic = NOTES['diagnostic'](desk.run, original)
    title = diagnostic['chrome']['chrome']['drag']
    # Keep the two title presses close enough for Qt to classify them as
    # a double click, despite the intervening move and work area change.
    drag = NOTES['application'].placement.drag
    # Each local xdotool step also includes process startup and exit.
    step = .06
    if rapid_drag:
        step = .015 if remote else .005
    first_press = drag(desk, title, -30 if resized['x'] >= 45 else 45, 0, window=resized, step_delay=step)
    moved = wait(lambda: s if (s := observe(original, 'narrow_after_move'))
                 and abs(s['x'] - resized['x']) >= 25 else None, 'original Notes title bar moves the window')
    assert fits(moved, move_area)
    if managed:
        profile = desk.run.parent/'profile/state/window-placements.json'
        def saved_move():
            placement = SESSION.read(profile).get('windows', {}).get('notes', {})
            return placement if placement.get('x') == moved['x'] and placement.get('y') == moved['y'] else None
        result['saved_move'] = wait(saved_move, 'the new position is checkpointed')
        assert (result['saved_move']['width'], result['saved_move']['height']) == (600, 400), result['saved_move']
    assert configure(960, 720) == wide
    enlarged = wait(lambda: s if (s := observe(original, 'expanded_after_move')) and fits(s, wide) else None,
                    'Notes expands at its new position')
    assert enlarged['x'] == moved['x'] and enlarged['y'] == moved['y']
    check_editor('Before after')
    result['checks'].append('moving_the_fitted_window_keeps_its_original_size_and_new_position')
    if managed:
        _, diagnostic = NOTES['diagnostic'](desk.run, enlarged)
        title = diagnostic['chrome']['chrome']['drag']
        second_press = drag(desk, title, 200-enlarged['x'], 150-enlarged['y'], window=enlarged, step_delay=step)
        if rapid_drag:
            result['press_interval_ms'] = round((second_press - first_press) * 1000, 2)
            assert enlarged['height'] > resized['height']
            assert 0 < result['press_interval_ms'] < 400, 'The rapid drag pair exceeded the test interval'
        preferred = wait(lambda: s if (s := observe(original, 'preferred_before_reopen'))
                         and abs(s['x']-200) <= 1 and abs(s['y']-150) <= 1 else None,
                         'the original title drag chooses a position outside the narrow bounds')
        expected = [preferred[k] for k in ('x', 'y', 'width', 'height')]
        if rapid_drag:
            assert not preferred['maximized'] and expected[2:] == [600, 400], preferred
            result['checks'].append('two_rapid_drags_across_a_resize_do_not_maximize_the_window')
        def saved_origin():
            value = SESSION.read(profile).get('windows', {}).get('notes')
            return value and [value[k] for k in ('x', 'y', 'width', 'height')] == expected
        wait(saved_origin, 'the profile records the full wide rectangle')
        assert configure(640, 480) == narrow
        previous = wait(lambda: s if (s := observe(original, 'narrow_before_close')) and fits(s, narrow) else None,
                        'Notes fits the current output before closing')
        close(previous, discard=True)
        original = open_note('reopened_narrow', narrow)
        assert (original['id'], original['pid']) != (previous['id'], previous['pid'])
        assert (original['x'], original['y']) != tuple(expected[:2]) and saved_origin()

        def checkpoint(label, layout):
            value = wait(lambda: row if (row := SESSION.read(profile).get('windows', {}).get('notes'))
                         and row.get('layout') == layout
                         and desk.state()['window_placement_storage']['status'] == 'saved' else None,
                         'the committed Notes layout is written')
            result.setdefault('narrow_layout_checkpoints', {})[label] = value
            assert [value[k] for k in ('x', 'y', 'width', 'height')] == expected, value

        activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='maximize')
        checkpoint('fill', {'base': 'maximized', 'fullscreen': False})
        activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='unmaximize')
        checkpoint('floating_after_fill', None)

        activate_window_menu(desk.control, desk.run, original['id'], desk.send)
        wait(lambda: (s := desk.window(APP)) and s['active'], 'the original Notes has keyboard focus')
        desk.send('key', 'F11')
        checkpoint('fullscreen', {'base': 'floating', 'fullscreen': True})
        desk.send('key', 'F11')
        checkpoint('floating_after_fullscreen', None)
        result['checks'].append('committing_a_narrow_layout_keeps_the_original_rectangle_in_the_profile')

        previous = wait(lambda: s if (s := observe(original, 'narrow_after_layout_changes')) and fits(s, narrow)
                        else None, 'Notes is floating again before the second reopen')
        close(previous)
        original = open_note('reopened_after_layout_changes', narrow)
        assert (original['id'], original['pid']) != (previous['id'], previous['pid']) and saved_origin()
        assert configure(960, 720) == wide
        observe(original, 'first_after_reopen_expansion')
        recovered = wait(lambda: s if (s := observe(original, 'reopened_expanded')) and fits(s, wide) else None,
                         'the reopened Notes window recovers its saved size')
        assert (recovered['id'], recovered['pid']) == (original['id'], original['pid'])
        assert [recovered[k] for k in ('x', 'y', 'width', 'height')] == expected
        assert saved_origin()
        result['checks'].append('reopening_on_a_short_output_keeps_the_saved_rectangle_for_expansion')
        enter('Before after')
        check_editor('Before after')
    assert configure(640, 480) == narrow
    resized = wait(lambda: s if (s := observe(original, 'before_manual_resize')) and fits(s, narrow) else None,
                   'Notes fits again before manual resizing')

    def resize_handle():
        state = NOTES['diagnostic'](desk.run, original)[1]
        handles = state.get('chrome', {}).get('resizeFrame', {}).get('handles', [])
        handle = next((value for value in handles if value['name'] == 'bottomRight'), None)
        if handle:
            return dict(x=handle['x'], y=handle['y'], width=handle['w'], height=handle['h'])

    handle = wait(resize_handle, 'the fitted window has a real bottom-right resize handle')
    dx, dy = -60, -32
    NOTES['application'].placement.drag(desk, handle, dx, dy, window=resized)

    def manually_resized():
        state = observe(original, 'manual_resize')
        if (state and abs(state['width'] - (resized['width'] + dx)) <= 1
                and abs(state['height'] - (resized['height'] + dy)) <= 1):
            return state['width'], state['height']

    chosen = wait(manually_resized, 'user resize commits a new floating size')
    assert configure(960, 720) == wide
    wait(lambda: (state := observe(original, 'after_expand')) and fits(state, wide, chosen),
         'wider output preserves the user-selected size')
    check_editor('Before after')
    result['checks'].append('manual_resize_takes_precedence_over_the_pre_fit_size')


def rect(window):
    return [window[key] for key in ('x', 'y', 'width', 'height')]


def fit_rect(preferred, area):
    x, y, width, height = preferred
    width, height = min(width, area['width']), min(height, area['height'])
    return [max(area['x'], min(x, area['x'] + area['width'] - width)),
            max(area['y'], min(y, area['y'] + area['height'] - height)), width, height]


def configure_secondary_canvas(desk, remote, height, width=1920):
    if remote:
        reply = remote.configure_output(width, height, 1)
        assert reply['status'] == 'accepted', reply
    else:
        desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
    return wait(lambda: outputs if len(outputs := desk.state()['outputs']) == 2
                and outputs[0]['physical_width'] == width//2 and outputs[0]['physical_height'] == height
                and (not remote or outputs[0]['presented_configuration_id'] == reply['configuration_id'])
                else None, 'the mixed-scale virtual outputs are presented')


def exercise_secondary_reopen(desk, remote, result, *, reconnect=False):

    def close(window, target):
        button = wait(lambda: NOTES['diagnostic'](desk.run, window)[1].get('chrome', {}).get('chrome', {}).get('close'),
                      'the actual Notes Close button')
        scale = target['scale']
        desk.send('mousemove', target['x'] + round((window['x']-target['x']+button['x']+button['width']/2)*scale),
                  round((window['y']+button['y']+button['height']/2)*scale), 'click', 1)
        wait(lambda: not desk.window(APP) and any(row.get('pid') == window['pid'] and row.get('exit_code') == 0
             for row in NOTES['application'].service(desk.run).get('launches', [])), 'the original Notes exits normally')

    def capture(label, window, *, first=False):
        def ready():
            w = desk.window(APP)
            if not w or (w['id'], w['pid']) != (window['id'], window['pid']) or w['layout_pending']:
                return None
            return w if w['id'] in desk.control.request('metrics')['presented_windows'] else None
        w = wait(ready, label) if not first else window
        result[label] = {key: w[key] for key in ('id', 'pid', 'x', 'y', 'width', 'height', 'buffer', 'maximized')}
        return w

    placement = desk.run.parent/'profile/state/window-placements.json'
    left, right = configure_secondary_canvas(desk, remote, 800)
    original = desk.open_app('Luma Notes', APP, desktop_id=DESKTOP)
    initial = capture('primary_initial', original)
    # The profile keeps the requested work-area offset even when the smaller
    # display temporarily clamps the visible window to its right edge.
    saved = [initial[axis] + right['work_area'][axis] - left['work_area'][axis] for axis in ('x', 'y')]
    saved.extend(rect(initial)[2:])
    result['secondary_preferred'] = saved.copy()
    activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='move_to_other_display')
    wait(lambda: (w := desk.window(APP)) and w['x'] >= right['x'] and not w['layout_pending'], 'Notes moves to secondary')
    moved = capture('secondary_fitted', original)
    fitted = rect(moved)
    assert fitted == fit_rect(saved, right['work_area']), (saved, fitted)
    assert fitted[0] < saved[0], 'the narrower display must exercise temporary clamping'

    def checkpoint(layout):
        return wait(lambda: value if (value := SESSION.read(placement).get('windows', {}).get('notes'))
                    and value.get('layout') == layout and rect(value) == saved else None,
                    'the profile stores the original secondary rectangle and layout')

    checkpoint(None)
    close(moved, right)
    if reconnect:
        def original_shell():
            session = SESSION.read(desk.run/'session.json')
            return (session['shell_pid'] == desk.session['shell_pid']
                    and session['shell_restarts'] == 0 and not session.get('shell_last_exit'))

        def hotplug(connected):
            reply = (remote.set_secondary_connected(connected) if remote else
                     desk.control.request('set_virtual_secondary_connected', connected=connected))
            assert reply['status'] == 'accepted', reply
            outputs = wait(lambda: items if len(items := desk.state()['outputs']) == (2 if connected else 1)
                           and items[0]['presented_configuration_id'] == reply['configuration_id'] else None,
                           'the display connector change is presented')
            assert original_shell(), 'the original Shell must survive output changes'
            return outputs

        primary, = hotplug(False)
        reopened = desk.open_app('Luma Notes', APP, desktop_id=DESKTOP)
        first = capture('reopened_without_secondary', reopened)
        assert 0 <= first['x'] < primary['width']
        assert [first['buffer'][axis] for axis in ('width', 'height')] == rect(first)[2:]
        checkpoint(None)
        _, target = hotplug(True)
        expected = fit_rect([saved[0]+target['x']-right['x'], *saved[1:]], target['work_area'])
        result['expected_after_reconnect'] = expected

        def settled():
            window = desk.window(APP)
            if not window:
                return None
            result['last_after_reconnect'] = {key: window[key] for key in ('x','y','width','height','buffer')}
            if rect(window) == expected and not window['layout_pending'] and [
                window['buffer'][axis] for axis in ('width','height')
            ] == [round(axis*target['scale']) for axis in expected[2:]]:
                return window

        returned = wait(settled, 'the same Notes window returns to the present secondary and updates its buffer', 8)
        capture('returned_after_reconnect', returned)
        assert (returned['id'], returned['pid']) == (first['id'], first['pid'])
        result['checks'].append('a_window_reopened_on_primary_returns_to_its_saved_output_when_it_reconnects')

        close(returned, target)
        hotplug(False)
        reopened = desk.open_app('Luma Notes', APP, desktop_id=DESKTOP)
        activate_window_menu(desk.control, desk.run, reopened['id'], desk.send, operation='minimize')
        def minimized():
            return any(w['id'] == reopened['id'] and w['minimized'] and not w['visible']
                       for w in desk.state()['windows'])
        wait(minimized, 'the reopened Notes is minimized while the secondary is absent')
        _, target = hotplug(True)
        assert minimized()
        activate_window_menu(desk.control, desk.run, reopened['id'], desk.send)
        restored = wait(settled, 'restoring a minimized Notes uses the reconnected secondary', 8)
        capture('restored_after_reconnect', restored)
        assert (restored['id'], restored['pid']) == (reopened['id'], reopened['pid'])
        result['checks'].append('a_minimized_window_stays_hidden_and_returns_to_its_display_when_restored')

        close(restored, target)
        hotplug(False)
        reopened = desk.open_app('Luma Notes', APP, desktop_id=DESKTOP)
        title = wait(lambda: NOTES['diagnostic'](desk.run, reopened)[1].get('chrome', {}).get('chrome', {}).get('drag'),
                     'the reopened Notes title bar')
        NOTES['application'].placement.drag(desk, title, 100-reopened['x'], 110-reopened['y'], window=reopened)
        new_position = wait(lambda: w if (w := desk.window(APP)) and rect(w)[:2] == [100,110] else None,
                            'the user moves Notes within the temporary primary')
        saved[:] = rect(new_position)
        checkpoint(None)
        left, _ = hotplug(True)
        assert saved[0]+saved[2] <= left['work_area']['width']
        retained = capture('manually_moved_after_reconnect', new_position)
        assert rect(retained) == saved and [retained['buffer'][axis] for axis in ('width', 'height')] == saved[2:]
        result['checks'].append('a_real_primary_title_drag_supersedes_the_deferred_display_restore')
        assert original_shell(), 'a Shell restart must not hide an output teardown failure'
        result['checks'].append('the_original_shell_survives_all_three_display_reconnections')
        return
    _, wide = configure_secondary_canvas(desk, remote, 800, width=3000)
    assert saved[0] + saved[2]/2 < wide['x'], (saved, wide)
    reopened = desk.open_app('Luma Notes', APP, desktop_id=DESKTOP)
    shifted = [saved[0]+wide['x']-right['x'], *saved[1:]]
    first = capture('secondary_first_with_moved_seam', reopened, first=True)
    result['secondary_moved_seam_expected'] = shifted
    assert rect(first) == shifted, result['secondary_first_with_moved_seam']
    assert [first['buffer'][key] for key in ('width', 'height')] == [
        round(axis*wide['scale']) for axis in shifted[2:]]
    result['checks'].append('reopening_after_the_seam_moves_preserves_the_secondary_and_relative_position')
    close(first, wide)
    _, small = configure_secondary_canvas(desk, remote, 480)
    fitted_rect = fit_rect(saved, small['work_area'])
    reopened = desk.open_app('Luma Notes', APP, desktop_id=DESKTOP)
    assert reopened['pid'] != original['pid']
    first = capture('secondary_first_floating', reopened, first=True)
    assert rect(first) == fitted_rect, result['secondary_first_floating']
    assert [first['buffer'][key] for key in ('width', 'height')] == [round(axis*small['scale']) for axis in fitted_rect[2:]]
    result['checks'].append('first_floating_buffer_uses_the_saved_display_work_area_and_scale')

    _, right = configure_secondary_canvas(desk, remote, 800)
    wait(lambda: rect(desk.window(APP)) == fitted, 'the fitted secondary position and size return')
    expanded = capture('secondary_expanded', reopened)
    _, smaller = configure_secondary_canvas(desk, remote, 800, width=1280)
    area = smaller['work_area']
    wait(lambda: rect(desk.window(APP)) == [area['x'], saved[1], area['width'], saved[3]],
         'the restarted session size temporarily narrows the floating window')
    saved[0] += smaller['x']-right['x']
    activate_window_menu(desk.control, desk.run, expanded['id'], desk.send, operation='maximize')
    checkpoint({'base': 'maximized', 'fullscreen': False})
    filled = capture('secondary_filled_before_close', expanded)
    assert filled['maximized'] and rect(filled) == rect(area)
    result['secondary_saved_fill'] = saved


def exercise_secondary_recovery(desk, remote, result):
    _, right = wait(lambda: outputs if len(outputs := desk.state()['outputs']) == 2 else None,
                    'the restored session has both outputs')
    area = right['work_area']
    first_fill = wait(lambda: desk.window(APP), 'session recovery presents the original saved Notes layout')
    result['secondary_first_filled'] = first_fill
    assert first_fill['pid'] != result['secondary_filled_before_close']['pid']
    assert first_fill['maximized'] and rect(first_fill) == rect(area), first_fill
    assert [first_fill['buffer'][key] for key in ('width', 'height')] == [right['physical_width'], right['physical_height']]
    result['checks'].append('first_filled_buffer_uses_the_saved_display_work_area_and_scale')
    saved = result['secondary_saved_fill']
    activate_window_menu(desk.control, desk.run, first_fill['id'], desk.send, operation='unmaximize')
    wait(lambda: (w := desk.window(APP)) and not w['maximized']
         and rect(w) == [area['x'], saved[1], area['width'], saved[3]],
         'exiting fill restores the fitted floating window on the saved display')
    _, expanded = configure_secondary_canvas(desk, remote, 800)
    expected = fit_rect([saved[0]+expanded['x']-right['x'], *saved[1:]], expanded['work_area'])
    restored = wait(lambda: w if (w := desk.window(APP)) and rect(w) == expected
                    and not w['layout_pending'] else None, 'the same application recovers its complete secondary rectangle')
    assert (restored['id'], restored['pid']) == (first_fill['id'], first_fill['pid'])
    result['secondary_expanded_after_fill'] = restored
    result['checks'].append('leaving_fill_on_the_smaller_display_preserves_the_fitted_rectangle')
    # Make room for the full offset again after restoring the saved session.
    configure_secondary_canvas(desk, remote, 800, width=3000)
    wide = wait(lambda: w if (w := desk.window(APP)) and not w['layout_pending']
                and rect(w) == result['secondary_moved_seam_expected'] else None,
                'the original offset returns on a wide display')
    assert (wide['id'], wide['pid']) == (restored['id'], restored['pid'])
    result['secondary_preferred_after_fill'] = wide
    result['checks'].append('the_original_offset_survives_fill_restart_and_repeated_output_changes')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--managed', action='store_true')
    parser.add_argument('--rapid-drag', action='store_true',
                        help='repeat the title drag immediately after a live output resize')
    parser.add_argument('--secondary-reopen', action='store_true', help='restore managed Notes on a mixed-scale secondary output')
    parser.add_argument('--secondary-reconnect', action='store_true',
                        help='reopen while the secondary is disconnected and verify the return to it')
    args = parser.parse_args()
    if args.rapid_drag and (not args.managed or args.secondary_reopen):
        parser.error('--rapid-drag requires --managed on a single output')
    if args.secondary_reconnect and not args.secondary_reopen:
        parser.error('--secondary-reconnect requires --secondary-reopen')
    report = Path(tempfile.mkdtemp(prefix='notes-output-layout-', dir=ROOT/'.local/verification'))
    print(report, flush=True)
    run, home, profile = report/'live', report/'home', report/'profile'
    home.mkdir()
    hold = delay_work_area(report)
    pythonpath = os.pathsep.join(filter(None, (str(report), os.environ.get('PYTHONPATH'))))
    paths = ('shell/main.py', 'shell/Probe.qml', 'shell/notes_windows.py', 'scripts/output_observer.py',
             'crates/luma-compositor/src/window_layout.rs', 'crates/luma-compositor/src/handlers/xdg_shell.rs',
             'crates/luma-compositor/src/focus.rs',
             'crates/luma-compositor/src/window_placement.rs', 'crates/luma-compositor/src/grabs/move_grab.rs',
             'ui/Luma/WindowTitleBar.qml', 'shell/WallpaperWindow.qml',
             'scripts/verify-window-placement.py', 'scripts/verify-notes-output-layout.py')
    result = dict(passed=False, remote=args.remote_input, managed=args.managed or args.secondary_reopen,
                  secondary_reopen=args.secondary_reopen, checks=[],
                  sources={path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in paths})
    flags = ('--profile', 'release') if args.remote_input else ('--profile', 'release', '--max-output-size', '3200x2400')
    if args.secondary_reopen:
        flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
    try:
        with SESSION.launch(run, home, profile if result['managed'] else None, remote=args.remote_input, demo=False,
                            extra_args=flags, extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1',
                                                         'PYTHONPATH': pythonpath}) as (process, session):
            result['core'] = session['compositor_build']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = SESSION.Desktop(run, session, control, remote)
                    if args.secondary_reopen:
                        exercise_secondary_reopen(desk, remote, result, reconnect=args.secondary_reconnect)
                    else:
                        exercise(desk, remote, args.managed, hold, result, rapid_drag=args.rapid_drag)
                finally:
                    if remote:
                        remote.close(control)
            if args.secondary_reopen and not args.secondary_reconnect:
                NOTES['application'].stop_core(process, session)
        if args.secondary_reopen and not args.secondary_reconnect:
            restored = report/'restored'
            with SESSION.launch(restored, home, profile, remote=args.remote_input, demo=False,
                                restore_apps=True, extra_args=flags) as (_, session):
                assert session['compositor_build'] == result['core']
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, restored, control) if args.remote_input else None
                    try:
                        exercise_secondary_recovery(SESSION.Desktop(restored, session, control, remote), remote, result)
                    finally:
                        if remote:
                            remote.close(control)
        else:
            assert process.returncode == 0
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
