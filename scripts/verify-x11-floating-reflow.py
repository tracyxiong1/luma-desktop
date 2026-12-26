#!/usr/bin/env python3
"""Verify output reflow for real GTK and xterm windows on private XWayland."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import traceback

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from validation import record_bundle_seal, verification_root, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
SET_HINTS = runpy.run_path(str(ROOT/'scripts/verify-x11-window-tiling.py'))['SET_HINTS']
GTK, XTERM = 'Luma X11 Probe', 'Luma Xterm Reflow'
APP_ID = 'LumaXtermReflow'
DESKTOP_ID = 'org.luma.XtermReflow.desktop'


def fitted_size(area, preferred, *, base=(0, 0), increments=(1, 1), minimum=(1, 1), aspect=None):
    """Predict these fixtures from the published work area and original ICCCM hints."""
    limits = (area['width'], area['height'])
    steps = [(min(limit, wanted) - start) // step
             for limit, wanted, start, step in zip(limits, preferred, base, increments)]
    if aspect:
        # This fixture's grid cell has exactly the requested fixed aspect.
        x, y, upper_x, upper_y = aspect
        assert (x, y) == (upper_x, upper_y) and x * increments[1] == y * increments[0]
        steps = [min(steps)] * 2
    result = []
    for start, step, count, low in zip(base, increments, steps, minimum):
        # An unavoidable overflow on one axis uses the first legal grid point.
        first = max(0, (low - start + step - 1) // step)
        result.append(start + max(first, count) * step)
    assert all(size <= wanted for size, wanted in zip(result, preferred))
    assert sum(size > limit for size, limit in zip(result, limits)) <= 1
    if aspect:
        assert (result[0] - base[0]) * y == (result[1] - base[1]) * x
    return tuple(result)


def exercise(desk, remote, home, xterm, result):
    x11 = dict(os.environ, DISPLAY=desk.session['xwayland_display'], XAUTHORITY=desk.session['xwayland_authority'])
    scale = 1.5 if remote else 1

    def output(width, height):
        reply = (remote.configure_output(width, height, scale) if remote else
                 desk.control.request('configure_output', width=width, height=height, scale=scale))
        assert reply['status'] == 'accepted', reply
        current = wait(lambda: o if (o := desk.state()['outputs'][0])['presented_configuration_id']
                       == reply['configuration_id'] else None, 'the requested output is presented')
        assert (current['width'], current['height'], current['scale']) == (width, height, scale)
        area = current['work_area']
        assert current['x'] <= area['x'] < area['x'] + area['width'] <= current['x'] + width
        assert current['y'] < area['y'] < area['y'] + area['height'] <= current['y'] + height
        result.setdefault('work_areas', {})[str(reply['configuration_id'])] = area
        return area

    def window(title):
        return next((w for w in desk.state()['windows']
                     if w['title'] == title and w['backend'] == 'x11' and w['visible']), None)

    def query(*args):
        return subprocess.check_output(args, env=x11, text=True, timeout=5)

    def server_rect(window):
        fields = ('Absolute upper-left X', 'Absolute upper-left Y', 'Width', 'Height')
        info = query('xwininfo', '-id', str(window['x11_id']))
        return [int(re.search(r'^\s*' + field + r':\s*(-?\d+)', info, re.M)[1]) for field in fields]

    def observed(title, original, size, area):
        w = window(title)
        if (not w or w['layout_pending'] or w['maximized_horizontal']
                or w['maximized_vertical'] or w['fullscreen']):
            return None
        assert all(w[key] == original[key] for key in ('id', 'pid', 'x11_id'))
        if (w['width'], w['height']) != size or (w['buffer']['width'], w['buffer']['height']) != size:
            return None
        if (not area['x'] <= w['x'] <= area['x'] + max(0, area['width'] - size[0])
                or not area['y'] <= w['y'] <= area['y'] + max(0, area['height'] - size[1])):
            return None
        return w if server_rect(w) == [w['x'], w['y'], *size] else None

    def snapshot(label, title, original, size, area):
        win = wait(lambda: observed(title, original, size, area), f'{title} server and buffer are {size}')
        fields = ('id', 'pid', 'x11_id', 'x', 'y', 'width', 'height', 'active', 'buffer')
        result.setdefault(label, {})[title] = {name: win[name] for name in fields}
        return win

    gtk_initial = (920, 688)
    gtk_preferred = (896, 672)
    wide = output(1280, 900)
    gtk = wait(lambda: window(GTK), 'the initial GTK X11 window is visible')
    query('xdotool', 'windowsize', str(gtk['x11_id']), *map(str, gtk_initial))
    snapshot('wide', GTK, gtk, gtk_initial, wide)
    install_fixture_entry(desk.run/'data', DESKTOP_ID, XTERM,
                          ['/usr/bin/env', 'DISPLAY='+x11['DISPLAY'], 'XAUTHORITY='+x11['XAUTHORITY'],
                           xterm, '-class', APP_ID, '-T', XTERM, '-geometry', '145x46', '-e', '/bin/bash'],
                          visible=True, app_ids=[APP_ID])
    terminal = desk.open_app(XTERM, APP_ID, desktop_id=DESKTOP_ID)
    activate_window_menu(desk.control, desk.run, terminal['id'], desk.send)
    hints = query('xprop', '-id', str(terminal['x11_id']), 'WM_NORMAL_HINTS')
    base = tuple(map(int, re.search(r'base size: (\d+) by (\d+)', hints).groups()))
    increments = tuple(map(int, re.search(r'resize increment: (\d+) by (\d+)', hints).groups()))
    result['xterm_hints'] = {'base': base, 'increments': increments}
    initial = tuple(start+count*step for start, step, count in zip(base, increments, (145, 46)))
    snapshot('wide', XTERM, terminal, initial, wide)

    def grid_size(area):
        return fitted_size(area, initial, base=base, increments=increments)

    narrow = output(640, 480)
    snapshot('narrow', GTK, gtk, fitted_size(narrow, gtk_initial), narrow)
    tmp_size = grid_size(narrow)
    focused = snapshot('narrow', XTERM, terminal, tmp_size, narrow)
    assert focused['active'] and not window(GTK)['active']
    result['checks'].append('gtk_and_xterm_reflow_without_replacing_windows_or_focus')
    desk.send('type', '--clearmodifiers', '--', 'stty size > xterm-grid.txt')
    desk.send('key', 'Return')
    grid = home/'xterm-grid.txt'
    actual = wait(lambda: grid.read_text().strip() if grid.is_file() else None, 'original xterm PTY reports its grid')
    cols, rows = ((size-start)//step for size, start, step in zip(tmp_size, base, increments))
    assert actual == f'{rows} {cols}', actual
    result['grid'] = actual
    result['checks'].append('xterm_obeys_its_grid_hints_and_retains_pty_input')

    intermediate = output(900, 652)
    snapshot('intermediate', GTK, gtk, fitted_size(intermediate, gtk_initial), intermediate)
    snapshot('intermediate', XTERM, terminal, grid_size(intermediate), intermediate)
    assert output(1280, 900) == wide
    snapshot('expanded', GTK, gtk, gtk_initial, wide)
    snapshot('expanded', XTERM, terminal, initial, wide)
    result['checks'].append('the_original_sizes_return_when_space_is_available')

    xid = str(gtk['x11_id'])
    short = output(1280, 480)
    short_size = fitted_size(short, gtk_initial)
    before_move = snapshot('before_narrow_move', GTK, gtk, short_size, short)
    activate_window_menu(desk.control, desk.run, gtk['id'], desk.send)
    px, py = before_move['x'] + 150, before_move['y'] + 24
    def move(x, y):
        desk.send('mousemove', round(x*scale), round(y*scale))
    move(px - 16, py)
    move(px, py)
    desk.send('mousedown', 1)
    try:
        for dx in (16, 32, 52, 72):
            desk.send('sleep', .08)
            move(px + dx, py)
        wait(lambda: (w := window(GTK)) and w['x'] == before_move['x'] + 72,
             'the compositor receives the last real drag motion')
    finally:
        desk.send('mouseup', 1)
    def moved_window():
        w = observed(GTK, gtk, short_size, short)
        return w if (w and w['x'] == before_move['x'] + 72
                     and not desk.control.request('metrics')['pointer_grabbed']) else None
    moved = wait(moved_window, 'the same GTK window moves by its real title bar')
    query('xdotool', 'windowsize', xid, *map(str, short_size))
    assert snapshot('after_narrow_move', GTK, gtk, short_size, short)['x'] == moved['x']
    assert output(1280, 900) == wide
    after = window(GTK)
    result['first_after_move_expansion'] = sample_size = [after['width'], after['height']]
    enlarged = snapshot('expanded_after_narrow_move', GTK, gtk, gtk_initial, wide)
    assert (enlarged['x'], enlarged['y']) == (moved['x'], moved['y']), (sample_size, enlarged)
    result['checks'].append('moving_fitted_gtk_preserves_its_original_size_and_new_position')

    def set_hints(**limits):
        subprocess.run(['/usr/bin/python3', '-c', SET_HINTS, xid, json.dumps(limits)],
                       env=x11, check=True, timeout=5)

    aspect_hints = dict(minimum=[360, 270], base=[0, 0], increments=[16, 12], aspect=[4, 3, 4, 3])
    query('xdotool', 'windowsize', xid, *map(str, gtk_preferred))
    snapshot('aspect_wide', GTK, gtk, gtk_preferred, wide)
    set_hints(**aspect_hints)
    activate_window_menu(desk.control, desk.run, terminal['id'], desk.send, operation='minimize')
    wait(lambda: any(w['id'] == terminal['id'] and w['minimized'] for w in desk.state()['windows']),
         'the original xterm is minimized')
    assert output(640, 480) == narrow
    aspect_size = fitted_size(narrow, gtk_preferred, **aspect_hints)
    snapshot('aspect_narrow', GTK, gtk, aspect_size, narrow)
    activate_window_menu(desk.control, desk.run, terminal['id'], desk.send)
    snapshot('aspect_narrow', XTERM, terminal, tmp_size, narrow)
    result['checks'].append('aspect_ratio_and_increments_fit_together')
    result['checks'].append('minimized_xterm_fits_the_current_output_when_restored')
    chosen = tuple(start+count*step for start, step, count in zip(base, increments, (96, 20)))
    query('xdotool', 'windowsize', str(terminal['x11_id']), *map(str, chosen))
    snapshot('manual', XTERM, terminal, chosen, narrow)
    assert output(1280, 900) == wide
    snapshot('manual_expanded', XTERM, terminal, chosen, wide)
    snapshot('manual_expanded', GTK, gtk, gtk_preferred, wide)
    result['checks'].append('an_explicit_x11_resize_is_preserved_on_output_growth')

    set_hints(minimum=[800, 600])
    assert output(640, 480) == narrow
    # The app's minimum is larger than the work area. Verify the actual
    # unscaled buffer and server geometry while the reachable origin is retained.
    w = snapshot('cannot_fit', GTK, gtk, gtk_preferred, narrow)
    assert (w['x'], w['y']) == (narrow['x'], narrow['y'])
    result['checks'].append('a_minimum_larger_than_the_output_keeps_the_existing_size')

    assert output(1280, 900) == wide
    width_hints = dict(minimum=[803, 180], base=[0, 0], increments=[16, 4])
    set_hints(**width_hints)
    assert output(640, 480) == narrow
    width_size = fitted_size(narrow, gtk_preferred, **width_hints)
    w = snapshot('width_minimum', GTK, gtk, width_size, narrow)
    assert (w['x'], w['y']) == (narrow['x'], narrow['y'])
    result['checks'].append('an_unavoidable_width_still_fits_the_height_and_rounds_the_minimum_to_the_x11_grid')

    activate_window_menu(desk.control, desk.run, gtk['id'], desk.send)
    geometry = SESSION['read'](desk.run/'x11-geometry.json')
    fit = narrow['width'] / width_size[0]
    output_scale = desk.state()['outputs'][0]['scale']

    def display_point(x, y):
        return tuple(round((w[axis] + (point-w[axis])*fit)*output_scale)
                     for axis, point in (('x', x), ('y', y)))

    for name in ('entry', 'combo'):
        x, y, _, h = geometry[name]
        point = (w['x']-w['geometry_offset']['x']+x+18, w['y']-w['geometry_offset']['y']+y+h/2)
        desk.send('mousemove', *display_point(*point), 'click', 1)
        if name == 'entry':
            desk.send('type', '--clearmodifiers', '--', 'Width limited')
            wait(lambda: SESSION['read'](desk.run/'x11-state.json')['text'] == 'Width limited',
                 'the original GTK entry accepts input at the fitted height')
        else:
            popup = wait(lambda: next((row for row in desk.state()['windows']
                                       if row['backend'] == 'x11' and row['role'] == 'popup'
                                       and row['parent'] == gtk['id'] and row['mapped'] and row['visible']), None),
                         'the GTK combo opens a real popup associated with its original X11 window')
            popup_point = display_point(popup['x']+popup['width']/3, popup['y']+popup['height']/2)
            desk.send('mousemove', *popup_point)
            wait(lambda: desk.control.request('metrics')['pointer_window'] == popup['id'],
                 'the projected popup receives the actual pointer')
            screenshot = desk.run/'fitted-x11-popup.png'
            capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
            result['fitted_popup'] = dict(screenshot=str(screenshot.relative_to(ROOT)), pointer=list(popup_point),
                                          geometry={k: popup[k] for k in ('x', 'y', 'width', 'height', 'parent')})
            desk.send('click', 1)
            wait(lambda: SESSION['read'](desk.run/'x11-state.json')['selection'] == 'Second',
                 'the original GTK combo accepts actual pointer selection in the projected popup')
    result['checks'].append('the_height_fitted_gtk_keeps_its_entry_and_menu_available')
    state = SESSION['read'](desk.run/'x11-state.json')
    result['width_limited_input'] = {name: state[name] for name in ('text', 'selection')}

    title_point = display_point(w['x']+150, w['y']+24)
    desk.send('mousemove', *title_point, 'mousedown', 1)
    try:
        for dy in (12, 20, 24):
            desk.send('sleep', .08, 'mousemove', title_point[0], title_point[1]+round(dy*output_scale))
        moved = wait(lambda: current if (current := window(GTK)) and current['y'] == w['y']+24
                     and current['x'] == w['x'] else None, 'the scaled X11 title bar moves by the displayed distance')
    finally:
        desk.send('mouseup', 1)
    assert moved['id'] == w['id']
    assert output(1280, 900) == wide
    expanded = snapshot('expanded_after_width_minimum', GTK, gtk, gtk_preferred, wide)
    assert expanded['y'] == moved['y']
    result['checks'].append('the fitted X11 window keeps its new position and original size after a real title drag')

    height_hints = dict(minimum=[180, 603], base=[0, 0], increments=[16, 8])
    set_hints(**height_hints)
    assert output(640, 480) == narrow
    w = snapshot('height_minimum', GTK, gtk, fitted_size(narrow, gtk_preferred, **height_hints), narrow)
    assert (w['x'], w['y']) == (narrow['x'], narrow['y'])
    assert output(1280, 900) == wide
    snapshot('expanded_after_height_minimum', GTK, gtk, gtk_preferred, wide)
    result['checks'].append('an_unavoidable_height_still_fits_the_width_and_the_original_size_returns')

    def request_state(original, action, state, *extra):
        query(sys.executable, str(ROOT/'scripts/x11-modal-state.py'), str(original['x11_id']),
              action, '--state', state, *extra)

    def mode(title, state, size):
        def committed():
            w = window(title)
            if (w and not w['layout_pending'] and w[state] and (w['width'], w['height']) == size
                    and (w['buffer']['width'], w['buffer']['height']) == size):
                return w
            return None
        return wait(committed, f'{title} is {state} at {size}')

    set_hints(**aspect_hints)
    assert output(1280, 900) == wide
    activate_window_menu(desk.control, desk.run, gtk['id'], desk.send)
    w = window(GTK)
    px, py = w['x'] + 150, w['y'] + 24
    dx, dy = 260 - w['x'], 100 - w['y']
    move(px - 16, py)
    move(px, py)
    desk.send('mousedown', 1)
    try:
        for fraction in (0.25, 0.5, 0.75, 1):
            desk.send('sleep', .08)
            move(px + round(dx*fraction), py + round(dy*fraction))
    finally:
        desk.send('mouseup', 1)
    initial_gtk = wait(lambda: w if (w := window(GTK)) and abs(w['x']-260) <= 1 and abs(w['y']-100) <= 1 else None,
                       'the real title drag sets the saved GTK window position')
    snapshot('before_layout_restore', GTK, gtk, gtk_preferred, wide)
    query('xdotool', 'windowsize', str(terminal['x11_id']), *map(str, initial))
    snapshot('before_layout_restore', XTERM, terminal, initial, wide)
    request_state(terminal, 'add', 'horizontal', '--second', 'vertical')
    mode(XTERM, 'maximized', (wide['width'], wide['height']))
    activate_window_menu(desk.control, desk.run, gtk['id'], desk.send)
    request_state(gtk, 'add', 'fullscreen')
    mode(GTK, 'fullscreen', (1280, 900))
    assert output(640, 480) == narrow
    mode(GTK, 'fullscreen', (640, 480))
    # GTK republishes its own hints as it enters fullscreen.
    set_hints(**aspect_hints)
    result['gtk_hints_at_restore'] = query('xprop', '-id', xid, 'WM_NORMAL_HINTS')
    request_state(gtk, 'remove', 'fullscreen')
    result['gtk_first_restored'] = wait(
        lambda: w if (w := window(GTK)) and not w['layout_pending'] and not w['fullscreen'] else None,
        'GTK exits fullscreen')
    snapshot('narrow_layout_restore', GTK, gtk, aspect_size, narrow)
    assert '_NET_WM_STATE_FULLSCREEN' not in query('xprop', '-id', xid, '_NET_WM_STATE')
    mode(XTERM, 'maximized', (narrow['width'], narrow['height']))
    request_state(terminal, 'remove', 'horizontal', '--second', 'vertical')
    snapshot('narrow_layout_restore', XTERM, terminal, tmp_size, narrow)
    assert '_NET_WM_STATE_MAXIMIZED_' not in query('xprop', '-id', str(terminal['x11_id']), '_NET_WM_STATE')
    result['checks'].append('ewmh_restore_fits_aspect_and_terminal_grid_to_the_current_work_area')

    activate_window_menu(desk.control, desk.run, terminal['id'], desk.send)
    desk.send('type', '--clearmodifiers', '--', 'stty size > restore-grid.txt')
    desk.send('key', 'Return')
    restored_grid = home/'restore-grid.txt'
    result['restored_grid'] = wait(lambda: restored_grid.read_text().strip() if restored_grid.is_file() else None,
                                   'the restored xterm accepts input')
    assert result['restored_grid'] == result['grid']

    activate_window_menu(desk.control, desk.run, gtk['id'], desk.send)
    request_state(gtk, 'add', 'fullscreen')
    mode(GTK, 'fullscreen', (640, 480))
    set_hints(**aspect_hints)
    request_state(gtk, 'remove', 'fullscreen')
    snapshot('second_narrow_layout_restore', GTK, gtk, aspect_size, narrow)
    request_state(terminal, 'add', 'horizontal', '--second', 'vertical')
    mode(XTERM, 'maximized', (narrow['width'], narrow['height']))
    request_state(terminal, 'remove', 'horizontal', '--second', 'vertical')
    snapshot('second_narrow_layout_restore', XTERM, terminal, tmp_size, narrow)
    assert output(1280, 900) == wide
    expanded_gtk = snapshot('expanded_after_layout_restore', GTK, gtk, gtk_preferred, wide)
    snapshot('expanded_after_layout_restore', XTERM, terminal, initial, wide)
    assert (expanded_gtk['x'], expanded_gtk['y']) == (initial_gtk['x'], initial_gtk['y'])
    result['checks'].append('the_same_x11_windows_recover_their_original_size_after_nested_layout_changes')

    request_state(gtk, 'add', 'fullscreen')
    mode(GTK, 'fullscreen', (1280, 900))
    assert output(640, 480) == narrow
    mode(GTK, 'fullscreen', (640, 480))
    set_hints(minimum=[800, 600])
    request_state(gtk, 'remove', 'fullscreen')
    w = snapshot('restore_minimum_exceeds_output', GTK, gtk, gtk_preferred, narrow)
    assert (w['x'], w['y']) == (narrow['x'], narrow['y'])
    result['checks'].append('a_minimum_larger_than_the_output_preserves_size_and_reachable_origin_on_restore')

    assert output(1280, 900) == wide
    request_state(gtk, 'add', 'fullscreen')
    mode(GTK, 'fullscreen', (1280, 900))
    assert output(640, 480) == narrow
    mode(GTK, 'fullscreen', (640, 480))
    set_hints(**width_hints)
    request_state(gtk, 'remove', 'fullscreen')
    snapshot('one_axis_fits_on_restore', GTK, gtk, width_size, narrow)
    assert output(1280, 900) == wide
    snapshot('expanded_after_one_axis_restore', GTK, gtk, gtk_preferred, wide)
    result['checks'].append('leaving_fullscreen_refits_the_axis_that_can_fit_and_keeps_the_original_size')

    set_hints(minimum=[180, 120])
    activate_window_menu(desk.control, desk.run, gtk['id'], desk.send)
    results = result['one_axis_fullscreen_restore'] = {}
    for axis, dock_side in (('horizontal', 'bottom'), ('vertical', 'right')):
        if dock_side == 'right':
            appearance = desk.run/'config/luma/appearance.json'
            appearance.parent.mkdir(parents=True, exist_ok=True)
            write_private_json(appearance, dict(version=1, scheme='light', dock_position=dock_side))
            wait(lambda: desk.state()['dock_position'] == dock_side
                 and desk.state()['outputs'][0]['work_area']['width'] < 1280,
                 'the live right Dock reserves its work area')
        original_area = desk.state()['outputs'][0]['work_area']
        floating = snapshot('axis_start_'+axis, GTK, gtk, gtk_preferred, original_area)
        state = 'maximized_'+axis

        def axis_size(area):
            width, height = (area['width'], area['height'])
            if axis == 'horizontal':
                return width, min(gtk_preferred[1], height)
            return min(gtk_preferred[0], width), height

        request_state(gtk, 'add', axis)
        wide_max = server_rect(mode(GTK, state, axis_size(original_area)))
        request_state(gtk, 'add', 'fullscreen')
        mode(GTK, 'fullscreen', (1280, 900))
        compact = output(640, 480)
        mode(GTK, 'fullscreen', (640, 480))
        request_state(gtk, 'remove', 'fullscreen')
        restored = mode(GTK, state, axis_size(compact))
        expected = [compact[k] for k in ('x', 'y', 'width', 'height')]
        restored_rect = server_rect(restored)
        assert restored_rect == [restored[k] for k in ('x', 'y', 'width', 'height')]
        results[axis] = dict(expected=expected, observed=restored_rect, passed=restored_rect == expected)

        if restored_rect == expected:
            x, y, _, height = SESSION['read'](desk.run/'x11-geometry.json')['entry']
            offset = restored['geometry_offset']
            move(restored['x']-offset['x']+x+18, restored['y']-offset['y']+y+height/2)
            desk.send('click', 1, 'key', 'ctrl+a', 'type', '--clearmodifiers', '--', axis)
            wait(lambda: SESSION['read'](desk.run/'x11-state.json')['text'] == axis,
                 'the restored GTK window receives pointer and keyboard input')

        assert output(1280, 900) == original_area
        expanded = mode(GTK, state, axis_size(original_area))
        assert server_rect(expanded) == wide_max
        assert [expanded[k] for k in ('x', 'y', 'width', 'height')] == wide_max
        request_state(gtk, 'remove', axis)
        final = snapshot('axis_floating_'+axis, GTK, gtk, gtk_preferred, original_area)
        assert (final['x'], final['y']) == (floating['x'], floating['y'])
        if results[axis]['passed']:
            result['checks'].append(f'{axis}_maximization_refits_inside_the_dock_after_fullscreen_and_recovers_on_growth')
    assert all(case['passed'] for case in results.values()), results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, bundle, launch = ROOT, None, SESSION['launch']
    if args.installed_bundle:
        product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
    report = Path(tempfile.mkdtemp(prefix='x11-floating-reflow-', dir=verification_root(ROOT)))
    print(report, flush=True)
    paths = ('scripts/verify-x11-floating-reflow.py', 'scripts/verify-x11-window-tiling.py', 'scripts/capture.py',
             'scripts/x11-modal-state.py', 'scripts/validation.py', 'tests/clients/gtk_probe.py',
             'crates/luma-compositor/src/window_layout.rs', 'crates/luma-compositor/src/window_state.rs',
             'crates/luma-compositor/src/window_placement.rs',
             'crates/luma-compositor/src/grabs/move_grab.rs',
             'crates/luma-compositor/src/x11_layout.rs', 'crates/luma-compositor/src/xwayland.rs',
             'crates/luma-compositor/src/window_owners.rs')
    result = dict(passed=False, remote=args.remote_input, checks=[], sources={
        path: hashlib.sha256(((ROOT if path.startswith('scripts/') else product)/path).read_bytes()).hexdigest()
        for path in paths})
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'payload')}
    flags = ('--profile', bundle['profile'] if bundle else 'release', '--with-x11')
    if not args.remote_input:
        flags += ('--max-output-size', '3200x2400')
    try:
        xterm = shutil.which('xterm')
        assert xterm, 'Install xterm for the private XWayland test'
        with tempfile.TemporaryDirectory(prefix='luma-x11-floating-reflow-') as directory:
            home = Path(directory)
            (home/'.bashrc').write_text("PS1='luma$ '\n")
            run = report/'session'
            with launch(run, home, None, demo=False, remote=args.remote_input, extra_args=flags) as (process, session):
                if bundle:
                    core = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
                    assert core == product/'target'/bundle['profile']/'luma-compositor'
                result['core'] = session['compositor_build']
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        exercise(SESSION['Desktop'](run, session, control, remote), remote, home, xterm, result)
                    finally:
                        if remote:
                            remote.close(control)
            assert process.returncode == 0
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        if bundle:
            record_bundle_seal(result, *args.installed_bundle, product, bundle)
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
