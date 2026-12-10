#!/usr/bin/env python3
"""Exercise startup fitting with real native Wayland terminal and browser windows."""
import argparse
import hashlib
import json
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
from desktop_catalog import read_entry
from releasectl import Releases
from terminal_session import APP_ID as TERMINAL
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
CHROME, CHROME_DESKTOP = 'google-chrome', 'org.luma.ChromeFitProbe.desktop'


def install_chrome(desk, home, browser, page):
    install_fixture_entry(desk.run/'data', CHROME_DESKTOP, 'Google Chrome', [
        '/usr/bin/env', 'WAYLAND_DEBUG=client', browser, '--ozone-platform=wayland', '--disable-gpu',
        '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
        '--disable-component-update', f'--user-data-dir={home/"chrome"}', '--window-size=1100,760', page,
    ], visible=True, app_ids=[CHROME])


def exercise_default_chrome(desk, remote, home, browser, result):
    assert remote.http('/session')[2]['follow_window']
    sizes = [(1280, 800), (1280, 560), (820, 868), (640, 480), (1280, 800)]

    def resize(width, height):
        reply = remote.configure_output(width, height, 1)

        def presented():
            output = desk.state()['outputs'][0]
            if (output['width'], output['height'], output['presented_configuration_id']) == (
                    width, height, reply['configuration_id']):
                return output['work_area']

        return wait(presented, f'default output presents {width}x{height}')

    page = home/'chrome-size.html'
    page.write_text('''<!doctype html><meta charset="utf-8">
<script>
function report() { document.title = 'Chrome size ' + innerWidth + 'x' + innerHeight; }
addEventListener('load', report);
addEventListener('resize', report);
</script><p>Chrome resize check</p>
''')
    area = resize(*sizes[0])
    install_chrome(desk, home, browser, page.as_uri())
    original = desk.open_app('Google Chrome', CHROME, desktop_id=CHROME_DESKTOP)
    executable = Path('/proc', str(original['pid']), 'exe')
    browser_binary = Path(browser).resolve(strict=True).with_name('chrome').resolve(strict=True)
    assert executable.samefile(browser_binary), f'Chrome launched {executable.readlink()} instead of {browser_binary}'
    with executable.open('rb') as stream:
        result['browser_executable'] = {
            'path': str(browser_binary),
            'sha256': hashlib.file_digest(stream, 'sha256').hexdigest(),
        }
    activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='maximize')
    toolbar_height = None
    result['samples'] = []
    for index, (width, height) in enumerate(sizes):
        if index:
            area = resize(width, height)

        def filled():
            window = desk.window(CHROME)
            if not window or (window['id'], window['pid']) != (original['id'], original['pid']):
                return None
            if not window['maximized'] or window['layout_pending']:
                return None
            if any(window[key] != area[key] for key in ('x', 'y', 'width', 'height')):
                return None
            size = re.match(r'Chrome size (\d+)x(\d+) - ', window['title'])
            if not size:
                return None
            viewport = list(map(int, size.groups()))
            if viewport[0] != width or (toolbar_height is not None and viewport[1] != area['height'] - toolbar_height):
                return None
            if window['id'] in desk.control.request('metrics')['presented_windows']:
                return window, viewport

        window, viewport = wait(filled, f'the same Chrome window presents the {width}x{height} work area and viewport')
        if toolbar_height is None:
            toolbar_height = area['height'] - viewport[1]
            assert 0 < toolbar_height < 200
        fields = ('id', 'pid', 'title', 'x', 'y', 'width', 'height', 'buffer')
        result['samples'].append(dict(output=[width, height], work_area=area, viewport=viewport,
                                      chrome_window={key: window[key] for key in fields}))
        result['checks'].append(f'the same Chrome window fits the {width}x{height} default output')


def exercise(desk, remote, home, browser, live_output, result):
    def configure(width, height):
        reply = (remote.configure_output(width, height, 1.5) if remote else
                 desk.control.request('configure_output', width=width, height=height, scale=1.5))
        assert reply['status'] == 'accepted', reply
        return wait(lambda: output if (output := desk.state()['outputs'][0])['presented_configuration_id']
                    == reply['configuration_id'] else None, 'the requested output is presented')

    output = configure(1280, 900) if live_output else configure(640, 480)
    area = result['work_area'] = output['work_area']
    data = desk.run/'data'
    terminal_desktop = TERMINAL+'.desktop'
    if not live_output:
        # Only the startup check needs the client's Wayland trace. The live
        # resize check launches the session's ordinary Terminal entry.
        def terminal_fingerprint():
            shell = SESSION['read'](desk.run/'shell-state.json')
            return next((row['entry_fingerprint'] for row in shell.get('application_catalog', [])
                         if row['desktop_id'] == terminal_desktop and not row['launch_blocked']), None)

        original = wait(terminal_fingerprint, 'the actual Launcher sees the ordinary Terminal entry')
        argv = read_entry(terminal_desktop, data/'applications'/terminal_desktop, {}).argv({})
        install_fixture_entry(data, terminal_desktop, 'Luma Terminal',
                              [argv[0], 'WAYLAND_DEBUG=client', *argv[1:]], visible=True, app_ids=[TERMINAL])
        traced = wait(lambda: fingerprint if (fingerprint := terminal_fingerprint()) and fingerprint != original else None,
                      'the actual Launcher sees the trace-enabled entry before selection')
        result['terminal_entry_fingerprints'] = dict(original=original, traced=traced)
    install_chrome(desk, home, browser, 'about:blank')

    def matches(window, rect, *, fullscreen=False):
        if (window['maximized'] or window['fullscreen'] != fullscreen
                or any(window[name] != value for name, value in rect.items())):
            return False
        buffer = window['buffer']
        scale = max(buffer['scale'], output['scale'])
        # Window geometry may change before the old buffer is replaced. Allow
        # client-side decoration and shadow extents when checking buffer size.
        return all(abs(buffer[axis] / scale - rect[axis]) <= 64 for axis in ('width', 'height'))

    def observe(app, original, rect, *, fullscreen=False):
        window = desk.window(app)
        if not window or (window['id'], window['pid']) != (original['id'], original['pid']):
            return None
        if not matches(window, rect, fullscreen=fullscreen):
            return None
        if window['id'] not in desk.control.request('metrics')['presented_windows']:
            return None
        return {name: window[name] for name in ('id', 'pid', 'x', 'y', 'width', 'height', 'buffer')}

    def open_fitted(title, app, desktop):
        window = desk.open_app(title, app, desktop_id=desktop)
        result['first_mapped'][app] = {name: window[name] for name in ('id', 'width', 'height', 'buffer')}
        assert matches(window, area), result['first_mapped'][app]
        result['windows'][app] = wait(lambda: observe(app, window, area), 'original floating '+title+' fits')
        launches = desk.run/'application-service-state.json'
        launch = wait(lambda: next((row for row in SESSION['read'](launches).get('launches', [])
                                    if row['pid'] == window['pid'] and row['desktop_id'] == desktop), None),
                      'application service owns the original launch')
        log = desk.run/'applications'/launch['instance']/'output.log'
        wire = log.read_text()
        bindings = re.findall(r'\.bind\(\d+, "xdg_wm_base", (\d+),', wire)
        assert bindings, 'The client must bind xdg_wm_base'
        version = max(map(int, bindings))
        result.setdefault('xdg_shell_versions', {})[app] = version
        if version >= 4:
            assert f".configure_bounds({area['width']}, {area['height']})" in wire
        assert f".configure({area['width']}, {area['height']}," in wire
        result['checks'].append(app+'_original_floating_window_fits')
        return window

    if live_output:
        terminal = desk.open_app('Luma Terminal', TERMINAL, desktop_id=terminal_desktop)
        chrome = desk.open_app('Google Chrome', CHROME, desktop_id=CHROME_DESKTOP)
        wait(lambda: desk.window(CHROME)['active'], 'Chrome owns focus before resizing')
        original = {TERMINAL: terminal, CHROME: chrome}
        fields = ('id', 'pid', 'x', 'y', 'width', 'height', 'buffer', 'active',
                  'maximized', 'fullscreen', 'layout_pending')
        result['before_change'] = {app: {name: desk.window(app)[name] for name in fields} for app in original}

        def fitted_windows(work_area, snapshots):
            for app, window in original.items():
                width, height = (min(window[axis], work_area[axis]) for axis in ('width', 'height'))

                def settled():
                    current = desk.window(app)
                    if not current:
                        return None
                    snapshots[app] = {name: current[name] for name in fields}
                    x, y = current['x'], current['y']
                    if not (work_area['x'] <= x <= work_area['x'] + work_area['width'] - width
                            and work_area['y'] <= y <= work_area['y'] + work_area['height'] - height):
                        return None
                    return observe(app, window, dict(x=x, y=y, width=width, height=height))

                wait(settled, 'existing '+app+' fits the new work area', 5)

        output = configure(640, 480)
        area = result['work_area'] = output['work_area']
        assert all(window['width'] > area['width'] and window['height'] > area['height'] for window in original.values())
        fitted_windows(area, result['after_change'])
        result['checks'].append('both_original_floating_windows_fit_after_output_change')
        output = configure(900, 652)
        fitted_windows(output['work_area'], result.setdefault('intermediate', {}))
        result['checks'].append('each_axis_fits_the_intermediate_work_area')
        output = configure(1280, 900)
        fitted_windows(output['work_area'], result.setdefault('reexpanded', {}))
        result['checks'].append('original_window_sizes_return_when_space_is_available')
        assert desk.window(CHROME)['active'] and not desk.window(TERMINAL)['active']
        result['checks'].append('output_change_preserves_the_foreground_app')
        activate_window_menu(desk.control, desk.run, terminal['id'], desk.send, operation='minimize')
        wait(lambda: any(w['id'] == terminal['id'] and w['minimized'] for w in desk.state()['windows']),
             'the real Terminal is minimized before the output changes')
        output = configure(640, 480)
        terminal_again = desk.open_app('Luma Terminal', TERMINAL, desktop_id=terminal_desktop)
        assert terminal_again['id'] == terminal['id'] and terminal_again['pid'] == terminal['pid']
        wait(lambda: desk.window(TERMINAL)['active'], 'Terminal receives focus after reselection')
        fitted_windows(area, result['windows'])
        result['checks'].append('restoring_the_minimized_terminal_fits_the_current_output')
    else:
        open_fitted('Luma Terminal', TERMINAL, terminal_desktop)

    wait((home/'terminal-ready').exists, 'the interactive PTY is ready')
    desk.send('type', '--clearmodifiers', '--', 'stty size > grid.txt')
    desk.send('key', 'Return')
    grid = home/'grid.txt'
    result['pty_grid'] = wait(lambda: grid.read_text().strip() if grid.exists() else None, 'the live PTY reports its size')
    rows, columns = map(int, result['pty_grid'].split())
    assert 0 < rows < 26 and 0 < columns < 88
    result['checks'].append('keyboard_and_pty_grid_follow_the_smaller_terminal')

    if live_output:
        current = desk.open_app('Google Chrome', CHROME, desktop_id=CHROME_DESKTOP)
        assert current['id'] == chrome['id'] and current['pid'] == chrome['pid']
        wait(lambda: desk.window(CHROME)['active'], 'Chrome receives focus after reselection')
    else:
        chrome = open_fitted('Google Chrome', CHROME, CHROME_DESKTOP)
    if live_output:
        output = configure(1280, 900)
        fitted_windows(output['work_area'], result.setdefault('before_layout_switch', {}))
        activate_window_menu(desk.control, desk.run, terminal['id'], desk.send, operation='maximize')
        wait(lambda: desk.window(TERMINAL)['maximized'], 'Terminal is maximized on the wide output')
        activate_window_menu(desk.control, desk.run, chrome['id'], desk.send)
        desk.send('key', 'F11')
        full = {name: output[name] for name in ('x', 'y', 'width', 'height')}
        wait(lambda: observe(CHROME, chrome, full, fullscreen=True), 'Chrome is fullscreen on the wide output')
        output = configure(640, 480)
        full = {name: output[name] for name in ('x', 'y', 'width', 'height')}
        wait(lambda: observe(CHROME, chrome, full, fullscreen=True), 'Chrome follows the narrow fullscreen output')
        desk.send('key', 'F11')
        result['chrome_unfullscreen_first'] = wait(
            lambda: w if (w := desk.window(CHROME)) and not w['fullscreen'] else None, 'Chrome exits fullscreen')
        result['chrome_unfullscreen_narrow'] = wait(lambda: observe(CHROME, chrome, area),
                                                    'Chrome exits fullscreen into the narrow work area', 4)
        activate_window_menu(desk.control, desk.run, terminal['id'], desk.send, operation='unmaximize')
        fitted_windows(area, result.setdefault('after_layout_restore', {}))
        result['checks'].append('leaving_fullscreen_and_maximize_restores_floating_windows_within_the_work_area')

        output = configure(1280, 900)
        fitted_windows(output['work_area'], result.setdefault('after_layout_restore_expanded', {}))
        result['checks'].append('both_restored_windows_recover_their_original_size_after_expansion')
        output = configure(640, 480)
        fitted_windows(area, result.setdefault('before_narrow_fullscreen', {}))
        activate_window_menu(desk.control, desk.run, chrome['id'], desk.send)

    desk.send('key', 'F11')
    full = {name: output[name] for name in ('x', 'y', 'width', 'height')}
    result['chrome_fullscreen'] = wait(lambda: observe(CHROME, chrome, full, fullscreen=True), 'Chrome enters full output')
    desk.send('key', 'F11')
    result['chrome_restored'] = wait(lambda: observe(CHROME, chrome, area), 'Chrome returns to the same floating geometry')
    result['checks'].append('chrome_f11_restores_the_fitted_floating_window')

    if live_output:
        output = configure(1280, 900)
        fitted_windows(output['work_area'], result.setdefault('expanded_after_narrow_fullscreen', {}))
        result['checks'].append('fullscreen_while_already_fitted_keeps_the_original_size')


def exercise_compact_minimum(desk, home, browser, result, fill_work_area=False):
    def resize(width, height):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                       env=desk.env, check=True, timeout=5)
        return wait(lambda: outputs[0] if len(outputs := desk.state()['outputs']) == 2
                    and (outputs[0]['width'], outputs[0]['height']) == (width // 2, height) else None,
                    'the private host presents the requested primary output')

    def observe(label, area, size, *, require_active=True):
        def ready():
            window = desk.window(CHROME)
            if window is None:
                return None
            assert (window['id'], window['pid']) == (original['id'], original['pid']) and window['backend'] == 'wayland'
            result['observed'][label] = {name: window[name] for name in
                                        ('id', 'pid', 'x', 'y', 'width', 'height', 'buffer', 'title', 'active')}
            if ((window['width'], window['height']) != size or window['layout_pending']
                    or (require_active and not window['active'])
                    or window['maximized'] or window['fullscreen']):
                return None
            if any(not area[axis] <= window[axis] <= area[axis]+max(0, area[extent]-window[extent])
                   for axis, extent in (('x', 'width'), ('y', 'height'))):
                return None
            if any(not window[axis] <= window['buffer'][axis] <= window[axis]+64
                   for axis in ('width', 'height')):
                return None
            if window['id'] in desk.control.request('metrics')['presented_windows']:
                return window

        return wait(ready, label, 5)

    wide = resize(2560, 900)
    page = home/'fit-probe.html'
    page.write_text('''<!doctype html>
<title>Luma Chrome fit</title>
<style>
textarea { position: fixed; inset: 12px; font-size: 20px; }
button { display: none; position: fixed; top: 120px; width: 72px; height: 44px; border: 0; }
#left { left: 12px; background: rgb(192, 52, 48); }
#right { right: 12px; background: rgb(42, 174, 92); }
@media (min-height: 400px) {
    textarea { background: rgb(240,168,36); }
    button { display: block; }
}
</style>
<textarea aria-label="Resize input" placeholder="Resize input"></textarea>
<button id="left">Left</button><button id="right">Right</button>
<script>
const field = document.querySelector('textarea');
const hits = { left: 0, right: 0 };
let start = 0;
let drag = 0;
function report() {
    document.title = `Luma Chrome fit ${innerWidth}x${innerHeight} edges=${hits.left},${hits.right} drag=${drag} fragment=${location.hash.slice(1)} ${field.value}`;
}
for (const button of document.querySelectorAll('button')) {
    button.addEventListener('pointerdown', event => {
        hits[button.id]++;
        start = event.clientX;
        button.setPointerCapture(event.pointerId);
        report();
    });
    button.addEventListener('pointermove', event => {
        if (event.buttons && button.id === 'right') {
            drag = start - event.clientX;
            report();
        }
    });
}
window.addEventListener('resize', report);
window.addEventListener('hashchange', report);
field.addEventListener('pointerdown', () => { field.value = 'pointer '; report(); });
field.addEventListener('input', report);
report();
</script>
''')
    install_chrome(desk, home, browser, page.as_uri())
    original = desk.open_app('Google Chrome', CHROME, desktop_id=CHROME_DESKTOP)
    launch = wait(lambda: next((row for row in SESSION['read'](desk.run/'application-service-state.json').get('launches', [])
                                if row['pid'] == original['pid'] and row['desktop_id'] == CHROME_DESKTOP), None),
                  'the service owns the original Chrome launch')
    log = desk.run/'applications'/launch['instance']/'output.log'
    hint = wait(lambda: re.search(r'xdg_toplevel[#@]\d+\.set_min_size\((\d+), (\d+)\)', log.read_text()),
                'Chrome advertises its native minimum size')
    minimum = result['chrome_minimum'] = tuple(map(int, hint.groups()))
    start = (original['width'], original['height'])
    assert start[0] > minimum[0] > 320 and start[1] > 332 > minimum[1]
    wide_area = wide['work_area']
    wait(lambda: desk.window(CHROME)['title'].startswith('Luma Chrome fit'), 'Chrome paints the local fixture')
    before = observe('wide', wide_area, start)

    compact_output = resize(640, 480)
    area = result['compact_work_area'] = compact_output['work_area']
    compact_size = (minimum[0], area['height'])
    window = observe('compact', area, compact_size)
    result['checks'].append('Chrome follows both axes as far as its actual minimum allows')

    ratio = min(area['width']/window['width'], area['height']/window['height'])
    def floating_point(x, y):
        return round(window['x']+x*ratio), round(window['y']+y*ratio)

    desk.send('mousemove', *floating_point(window['width']-23, 64), 'click', 1)
    wait(lambda: desk.window(CHROME)['popup_count'] > 0, 'the fitted floating browser menu opens on the primary')
    desk.send('key', 'Escape')
    wait(lambda: desk.window(CHROME)['popup_count'] == 0, 'the floating browser menu closes without changing the window')
    result['checks'].append('the right edge of the original floating browser is clickable on the narrow primary')
    desk.send('mousemove', *floating_point(100, 132), 'click', 1,
              'type', '--clearmodifiers', '--', 'narrow')
    narrow_title = wait(lambda: title if (title := desk.window(CHROME)['title']).endswith('pointer narrow - Google Chrome')
                        else None, 'the same Chrome content accepts real pointer and keyboard input')
    viewport = r'Luma Chrome fit (\d+)x(\d+)'
    assert all(int(narrow) < int(wide) for narrow, wide in
               zip(re.match(viewport, narrow_title).groups(), re.match(viewport, before['title']).groups()))
    result['chrome_viewport_title'] = narrow_title
    result['checks'].append('the resized Chrome page receives real input')

    secondary = desk.state()['outputs'][1]
    overflow_point = (secondary['x']+60, 220)
    desk.send('mousemove', *overflow_point)
    wait(lambda: desk.control.request('metrics')['pointer_window'] != original['id'],
         'the adjacent display does not hit the oversized floating browser')
    result['checks'].append('the floating browser reserves pixels and input only on its assigned display')
    screenshot = desk.run/'compact-chrome.png'
    capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
    result['compact_screenshot'] = str(screenshot.relative_to(ROOT))

    title_point = floating_point(313, 16)
    desk.send('mousemove', *title_point, 'mousedown', 1)
    try:
        desk.send('mousemove', title_point[0]+16, title_point[1]+6)
        wait(lambda: desk.control.request('metrics')['pointer_move_window'] == original['id'],
             'dragging the fitted native title bar starts a real move')
        desk.send('mousemove', secondary['x']-7, title_point[1]+24)
        wait(lambda: (w := desk.window(CHROME)) and w['y'] >= window['y']+20 and w['x'] == window['x'],
             'the fitted title bar follows vertical motion and stays on the primary before the pointer crosses')
        desk.send('mousemove', secondary['x']+200, 160)
    finally:
        desk.send('mouseup', 1)
    moved = wait(lambda: w if (w := desk.window(CHROME)) and w['x'] >= secondary['x']
                 and w['height'] == secondary['work_area']['height'] and not w['layout_pending'] else None,
                 'the original floating window drops and refits on the secondary')
    assert (moved['id'], moved['pid']) == (original['id'], original['pid'])
    desk.send('mousemove', secondary['x']+200, 190)
    wait(lambda: desk.control.request('metrics')['pointer_window'] == original['id'],
         'pointer input follows the fitted browser onto its new display')
    activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='move_to_other_display')
    activate_window_menu(desk.control, desk.run, original['id'], desk.send)
    window = observe('floating_returned_to_primary', area, compact_size)
    assert window['title'].endswith('pointer narrow - Google Chrome')
    result['checks'].append('the same fitted floating browser can be dragged across displays and moved back')

    if fill_work_area:
        activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='maximize')

        def maximized(bounds, width_limit=None):
            def presented():
                w = desk.window(CHROME)
                if (w and w['maximized'] and not w['fullscreen'] and not w['layout_pending']
                        and w['width'] >= bounds['width'] and w['height'] >= bounds['height']
                        and (width_limit is None or w['width'] <= width_limit)
                        and w['title'].startswith(f"Luma Chrome fit {w['width']}x")):
                    return w
            return wait(presented, 'Chrome presents the actual filled work-area window and matching viewport')

        filled = maximized(area)
        assert (filled['id'], filled['pid']) == (original['id'], original['pid'])
        result['compact_maximized'] = {name: filled[name] for name in ('x', 'y', 'width', 'height', 'title', 'buffer')}
        desk.send('mousemove', *overflow_point, 'sleep', .2)
        result['maximized_secondary_target'] = desk.control.request('metrics')['pointer_window']
        shot = desk.run/'compact-chrome-fill.png'
        capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
        result['fill_screenshot'] = str(shot.relative_to(ROOT))
        assert result['maximized_secondary_target'] != original['id'], result['compact_maximized']
        result['checks'].append('filling the compact primary keeps the pointer target off the secondary')

        def placement(w):
            ratio = min(area['width']/w['width'], area['height']/w['height'])
            return (ratio, area['x'] + (area['width']-w['width']*ratio)/2,
                    area['y'] + (area['height']-w['height']*ratio)/2)

        def placed(w, x, y):
            ratio, left, top = placement(w)
            return round(left+x*ratio), round(top+y*ratio)

        def paint_edges(w):
            image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            points = []
            for x, color in ((24, (192, 52, 48)), (w['width']-24, (42, 174, 92))):
                x = placed(w, x, 0)[0]
                rows = [y for y in range(area['y'], area['y']+area['height']) if image.getpixel((x, y)) == color]
                if not rows:
                    return None
                points.append((x, rows[len(rows)//2]))
            return image, points

        image, points = wait(lambda: paint_edges(filled), 'both page edges are drawn inside the filled primary')
        image.save(shot)
        result['fill_rendered_size'] = [round(filled[key]*placement(filled)[0]) for key in ('width', 'height')]
        result['fill_edge_points'] = points
        assert filled['width'] > area['width'] and all(0 <= x < area['width'] for x, _ in points)
        assert any(w['shell_panel'] == 'dock' and w['visible'] for w in desk.state()['windows'])
        for point, hits in zip(points, ('1,0', '1,1')):
            desk.send('mousemove', *point, 'click', 1)
            wait(lambda: f'edges={hits} ' in desk.window(CHROME)['title'], 'the fitted edge receives the real click')
        result['checks'].append('the primary contains both painted edges, their pointer targets and the visible Dock')

        active = maximized(area)
        desk.send('mousemove', *placed(active, 235, 64), 'click', 1, 'key', 'ctrl+a',
                  'type', '--clearmodifiers', '--', page.as_uri()+'#address')
        desk.send('key', 'Return')
        wait(lambda: 'edges=1,1 drag=0 fragment=address pointer narrow' in desk.window(CHROME)['title'],
             'the actual fitted Chrome address bar navigates a local fragment')
        result['checks'].append('the real address bar uses corrected pointer coordinates and retains the page contents')

        expanded_area = resize(2560, 900)['work_area']
        expanded = maximized(expanded_area)
        assert all(expanded[key] == expanded_area[key] for key in ('x', 'y', 'width', 'height'))
        assert expanded['id'] == original['id'] and 'fragment=address' in expanded['title']
        resize(640, 480)
        fitted_again = maximized(area, expanded['width']-1)
        assert fitted_again['id'] == original['id'] and 'fragment=address' in fitted_again['title']
        refreshed, _ = wait(lambda: paint_edges(fitted_again), 'both edges repaint after the maximized output shrinks again')
        refreshed.save(shot)
        result['refitted_maximized'] = {key: fitted_again[key] for key in ('x', 'y', 'width', 'height', 'title')}
        result['refitted_rendered_size'] = [round(fitted_again[key]*placement(fitted_again)[0]) for key in ('width', 'height')]
        result['checks'].append('the maximized browser follows both live output sizes in the same window')

        desk.send('mousemove', *placed(fitted_again, fitted_again['width']-23, 64), 'click', 1)
        wait(lambda: desk.window(CHROME)['popup_count'] > 0, 'the visible right-hand Chrome menu actually opens')
        desk.send('key', 'Escape')
        wait(lambda: desk.window(CHROME)['popup_count'] == 0, 'the original Chrome menu closes')
        result['checks'].append('the visible right-hand Chrome browser menu opens and closes in the fitted window')

        activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation='unmaximize')
        floating = observe('after_fill', area, compact_size, require_active=False)
        desk.send('mousemove', floating['x']+120, floating['y']+20, 'click', 1)
        restored = observe('after_fill', area, compact_size)
        assert restored['title'].endswith('fragment=address pointer narrow - Google Chrome')
        resize(2560, 900)
        observe('expanded_after_fill', wide_area, start)
        result['checks'].append('the original window and page survive leaving the filled layout')

        def chrome_action(operation):
            activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation=operation)

        right = desk.state()['outputs'][1]
        right_area = right['work_area']
        chrome_action('maximize')
        maximized(wide_area)
        chrome_action('move_to_other_display')
        moved = maximized(right_area)
        assert all(moved[k] == right_area[k] for k in ('x', 'y', 'width', 'height'))
        assert (moved['id'], moved['pid']) == (original['id'], original['pid'])
        assert 'fragment=address pointer narrow' in moved['title']
        result['checks'].append('the original filled Chrome window adopts the 125 percent secondary work area')
        screenshot = desk.run/'chrome-filled-on-secondary.png'
        capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
        result['secondary_fill_screenshot'] = str(screenshot.relative_to(ROOT))
        chrome_action('unmaximize')
        fitted_size = tuple(min(size, right_area[axis]) for size, axis in zip(start, ('width', 'height')))
        fitted = wait(lambda: w if (w := desk.window(CHROME)) and not w['layout_pending'] and not w['maximized']
                      and (w['width'], w['height']) == fitted_size and w['x'] >= right_area['x'] else None,
                      'Chrome restores its preferred floating size within the secondary work area')
        assert (fitted['id'], fitted['pid']) == (original['id'], original['pid'])
        assert 'fragment=address pointer narrow' in fitted['title']
        result['transferred_chrome'] = {
            mode: {key: w[key] for key in ('id', 'pid', 'x', 'y', 'width', 'height', 'title', 'buffer')}
            for mode, w in (('filled', moved), ('floating', fitted))
        }
        chrome_action('move_to_other_display')
        chrome_action('activate')
        moved_back = observe('transferred_back_to_primary', wide_area, start)
        assert 'fragment=address pointer narrow' in moved_back['title']
        result['checks'].append('restoring and moving back recovers the original Chrome size and typed text')
        return

    def fullscreen_on(output):
        width = max(output['width'], minimum[0])
        height = output['height']
        window = wait(lambda: w if (w := desk.window(CHROME)) and w['fullscreen']
                      and not w['layout_pending'] and (w['width'], w['height']) == (width, height)
                      and w['title'].startswith(f'Luma Chrome fit {width}x{height} ')
                      else None, 'the fullscreen Chrome surface and viewport follow the live output')
        assert (window['id'], window['pid']) == (original['id'], original['pid'])
        return window

    desk.send('key', 'F11')
    fullscreen = fullscreen_on(compact_output)
    result['compact_fullscreen'] = {name: fullscreen[name] for name in ('x', 'y', 'width', 'height')}

    def painted():
        image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        if image.getpixel((160, 220)) == (240, 168, 36):
            return image

    shot = wait(painted, 'the real fullscreen probe paints the primary')
    desk.send('mousemove', 160, 220)
    wait(lambda: desk.control.request('metrics')['pointer_window'] == fullscreen['id'],
         'the primary still dispatches pointer input to fullscreen Chrome')
    desk.send('mousemove', *overflow_point, 'sleep', .2)
    result['fullscreen_scope'] = dict(primary_rgb=shot.getpixel((160, 220)), secondary_rgb=shot.getpixel(overflow_point),
                                      secondary_point=overflow_point,
                                      secondary_pointer_window=desk.control.request('metrics')['pointer_window'])
    screen = desk.run/'compact-chrome-fullscreen.png'
    shot.save(screen)
    result['fullscreen_screenshot'] = str(screen.relative_to(ROOT))
    assert result['fullscreen_scope']['secondary_rgb'] != (240, 168, 36), result['fullscreen_scope']
    assert result['fullscreen_scope']['secondary_pointer_window'] != fullscreen['id'], result['fullscreen_scope']
    result['checks'].append('the fullscreen browser paints and receives pointer input only on its assigned output')

    ratio = min(compact_output['width']/fullscreen['width'], compact_output['height']/fullscreen['height'])
    left = compact_output['x'] + (compact_output['width']-fullscreen['width']*ratio)/2
    top = compact_output['y'] + (compact_output['height']-fullscreen['height']*ratio)/2
    def display_point(x, y):
        return round(left + x*ratio), round(top + y*ratio)

    left_pixel = display_point(24, 128)
    right_pixel = display_point(fullscreen['width']-24, 128)
    result['fitted_pixels'] = {'left': shot.getpixel(left_pixel), 'right': shot.getpixel(right_pixel),
                               'letterbox': shot.getpixel((160, 36))}
    assert result['fitted_pixels'] == {'left': (192, 52, 48), 'right': (42, 174, 92),
                                       'letterbox': (0, 0, 0)}, result['fitted_pixels']
    result['checks'].append('both opposite fullscreen edges paint at their fitted positions with black letterboxing')

    desk.send('mousemove', *display_point(40, 144), 'click', 1)
    wait(lambda: 'edges=1,0' in desk.window(CHROME)['title'], 'the fitted left button receives the primary click')
    start_x = fullscreen['width']-40
    desk.send('mousemove', *display_point(start_x, 144), 'mousedown', 1)
    try:
        wait(lambda: 'edges=1,1' in desk.window(CHROME)['title'], 'the fitted right button receives the held press')
        desk.send('mousemove', *display_point(start_x-50, 144))
        title = wait(lambda: title if (title := desk.window(CHROME)['title'])
                     and re.search(r'drag=(49|50|51) ', title) else None,
                     'a held pointer moves the original browser event by the matching 50 client pixels')
        result['fitted_pointer_title'] = title
    finally:
        desk.send('mouseup', 1)
    result['checks'].append('both fitted edge controls receive real pointer input and the held drag follows client coordinates')

    expanded_fullscreen = fullscreen_on(resize(2560, 900))
    assert (expanded_fullscreen['x'], expanded_fullscreen['y']) == (wide['x'], wide['y'])
    assert 'edges=1,1 drag=50' in expanded_fullscreen['title']
    result['expanded_fullscreen'] = {key: expanded_fullscreen[key] for key in ('x', 'y', 'width', 'height')}
    shrunk_fullscreen = fullscreen_on(resize(640, 480))
    assert 'edges=1,1 drag=50' in shrunk_fullscreen['title']
    def refitted():
        image = painted()
        return image is not None and image.getpixel(left_pixel) == (192, 52, 48) and image.getpixel(right_pixel) == (42, 174, 92)
    wait(refitted, 'both fitted edges are repainted after live fullscreen shrink')
    result['checks'].append('the same fullscreen window expands to the full output and refits on live shrink')

    desk.send('key', 'F11')
    observe('after_fullscreen', area, compact_size)
    result['checks'].append('exiting fullscreen restores the same fitted floating window')

    resize(2560, 900)
    restored = observe('reexpanded', wide_area, start)
    assert restored['title'].endswith('pointer narrow - Google Chrome')
    result['checks'].append('the original Chrome window and page survive expansion')

    desk.send('key', 'ctrl+shift+w')
    wait(lambda: not desk.window(CHROME) and not Path(f'/proc/{original["pid"]}').exists(),
         'the original private browser exits')
    resize(640, 480)
    new_profile = home/'second-launch'
    new_profile.mkdir()
    install_chrome(desk, new_profile, browser, page.as_uri())
    first = result['first_mapped'][CHROME] = desk.open_app('Google Chrome', CHROME, desktop_id=CHROME_DESKTOP)
    assert (first['width'], first['height']) == compact_size and first['id'] != original['id'], first
    result['checks'].append('a fresh Chrome launch first appears at its compact floating size')


def exercise_compact_secondary(desk, home, browser, result):
    page = home/'scale-probe.html'
    page.write_text('''<!doctype html>
<title>Luma Chrome scale</title>
<style>
body { margin: 0; background: rgb(240, 168, 36); }
button { position: fixed; top: 45%; right: 8px; width: 72px; height: 42px; border: 0; background: rgb(42, 174, 92); }
</style>
<button>Right</button>
<script>
let hits = 0;
function report() {
    document.title = `Luma Chrome scale ${innerWidth}x${innerHeight} dpr=${devicePixelRatio} hits=${hits}`;
}
window.addEventListener('resize', report);
matchMedia('(resolution: 1dppx)').addEventListener('change', report);
document.querySelector('button').addEventListener('click', () => { hits++; report(); });
report();
</script>
''')
    install_chrome(desk, home, browser, page.as_uri())
    original = desk.open_app('Google Chrome', CHROME, desktop_id=CHROME_DESKTOP)
    subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '640', '480'],
                   env=desk.env, check=True, timeout=5)
    left, right = wait(lambda: outputs if len(outputs := desk.state()['outputs']) == 2 and
                       (outputs[0]['width'], outputs[0]['height']) == (320, 480) else None,
                       'the compact mixed-scale outputs are presented')
    assert (left['scale'], right['scale'], right['width'], right['height']) == (1.0, 2.0, 160, 240)

    def fullscreen(target):
        def ready():
            window = desk.window(CHROME)
            if window:
                result['latest_chrome'] = {k: window[k] for k in ('id', 'pid', 'x', 'y', 'width', 'height', 'title', 'buffer')}
                if (window['fullscreen'] and not window['layout_pending']
                        and window['x'] == target['x'] + (target['width'] - window['width']) // 2
                        and result['latest_chrome']['title'].startswith('Luma Chrome scale')):
                    return window
            return None
        window = wait(ready, 'the same browser commits its fullscreen rectangle')
        assert (window['id'], window['pid']) == (original['id'], original['pid'])
        return window

    def action(operation):
        activate_window_menu(desk.control, desk.run, original['id'], desk.send, operation=operation)

    action('fullscreen')
    primary = fullscreen(left)
    assert 'dpr=1 ' in primary['title']
    action('move_to_other_display')
    secondary = fullscreen(right)
    assert secondary['x'] < right['x'] - right['width'], secondary
    result['checks'].append('the narrow secondary owns a browser whose logical rectangle overlaps the primary more')

    def resolved_scale():
        w = fullscreen(right)
        matched_buffer = all(w['buffer'][axis] == w[axis] * 2 for axis in ('width', 'height'))
        return w if 'dpr=2 ' in w['title'] and matched_buffer else None
    scaled = wait(resolved_scale, 'the browser uses the assigned secondary DPR and actual 2x buffer')
    result['secondary_chrome'] = {k: scaled[k] for k in ('x', 'y', 'width', 'height', 'title', 'buffer')}
    result['checks'].append('the actual fullscreen browser adopts the assigned secondary preferred scale')

    ratio = right['width'] / scaled['width']
    x = right['x'] + round((scaled['width']-38) * ratio * right['scale'])
    y = round(((right['height']-scaled['height']*ratio)/2
               + (scaled['height']*.45+20)*ratio) * right['scale'])
    edge = right['x'] + round((scaled['width']-16) * ratio * right['scale'])

    def fitted_frame():
        image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        return image if (image.getpixel((edge, y)) == (42, 174, 92)
                         and image.getpixel((right['x']-5, y)) != (240, 168, 36)) else None
    image = wait(fitted_frame, 'the fitted browser paints its right button only on the secondary')
    desk.send('mousemove', x, y, 'click', 1)
    wait(lambda: 'hits=1 ' in fullscreen(right)['title'], 'the fitted right edge receives the real pointer click')
    screenshot = desk.run/'compact-secondary-chrome.png'
    image.save(screenshot)
    result['secondary_screenshot'] = str(screenshot.relative_to(ROOT))
    result['checks'].append('the fitted second display shows the browser and maps its right edge input')

    action('move_to_other_display')
    def returned_scale():
        w = fullscreen(left)
        return ('dpr=1 hits=1 ' in w['title']
                and all(w['buffer'][axis] == w[axis] for axis in ('width', 'height')))
    wait(returned_scale, 'the original browser returns to the primary DPR and retains the click count')
    result['checks'].append('moving back restores the primary preferred scale and keeps the original page')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--live-output', action='store_true', help='change the output with both windows already open')
    modes.add_argument('--compact-minimum', action='store_true', help='shrink a dual output below the Chrome window minimum')
    modes.add_argument('--compact-fill', action='store_true', help='fill a primary work area below the Chrome minimum size')
    modes.add_argument('--compact-secondary', action='store_true', help='move an oversized fullscreen Chrome window to a 2x secondary')
    modes.add_argument('--active-bundle', type=Path, metavar='STORE',
                       help='check Chrome width and height through the selected release and its default remote entry')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--report', type=Path, help='new directory for the result and session evidence')
    args = parser.parse_args()
    if args.active_bundle and args.installed_bundle:
        parser.error('--active-bundle and --installed-bundle are mutually exclusive')
    remote_input = args.remote_input or args.active_bundle is not None
    if args.report:
        report = args.report.absolute()
        report.mkdir(mode=0o700, parents=True)
    else:
        base = ROOT/'.local/verification'
        report = Path(tempfile.mkdtemp(prefix='floating-window-fit-', dir=base))
    print(report, flush=True)
    paths = ('crates/luma-compositor/src/handlers/compositor.rs', 'crates/luma-compositor/src/focus.rs',
             'crates/luma-compositor/src/handlers/scaling.rs', 'crates/luma-compositor/src/handlers/xdg_shell.rs',
             'crates/luma-compositor/src/window_layout.rs', 'crates/luma-compositor/src/window_state.rs',
             'crates/luma-compositor/src/window_placement.rs', 'crates/luma-compositor/src/tiling.rs',
             'crates/luma-compositor/src/startup_fit.rs', 'crates/luma-compositor/src/grabs/move_grab.rs',
             'crates/luma-compositor/src/grabs/resize_grab.rs', 'crates/luma-compositor/src/winit/render.rs',
             'crates/luma-compositor/src/control.rs', 'crates/luma-compositor/src/state.rs',
             'crates/luma-compositor/src/pointer_focus.rs', 'scripts/validation_dock.py', 'scripts/capture.py',
             'crates/luma-compositor/src/shell_actions.rs', 'shell/Shell.qml', 'shell/window_actions.py',
             'scripts/verify-floating-window-fit.py')
    result = dict(passed=False, remote=remote_input, live_output=args.live_output,
                  compact_minimum=args.compact_minimum, compact_fill=args.compact_fill,
                  compact_secondary=args.compact_secondary,
                  checks=[], windows={}, first_mapped={}, after_change={}, observed={},
                  sources={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in paths})
    try:
        browser = shutil.which('google-chrome-stable')
        assert browser, 'Install Google Chrome for the private Wayland test'
        result['browser'] = subprocess.check_output([browser, '--version'], text=True, timeout=5).strip()
        flags = ('--profile', 'release')
        if args.compact_minimum or args.compact_fill:
            flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
        if args.compact_secondary:
            flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '2')
        if not remote_input:
            flags += ('--max-output-size', '3200x2400')
        product, launcher = ROOT, None
        bundle_name = None
        if args.active_bundle or args.installed_bundle:
            if args.active_bundle:
                releases = Releases(args.active_bundle)
                selection = releases.state()
                bundle_name = selection['active']
                assert bundle_name, 'Select a complete release before running the default entry check'
                result['selection'] = selection
                flags = ('--with-screen-cast',)
            else:
                store, bundle_name = args.installed_bundle
                releases = Releases(Path(store))
            product, manifest = releases.validate(bundle_name)
            launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                        'launch']
            if args.installed_bundle:
                launcher += ['--bundle', bundle_name]
            launcher.append('--')
            result['bundle'] = dict(name=manifest['name'], commit=manifest['commit'],
                                    payload_sha256=manifest['payload']['sha256'])
        with tempfile.TemporaryDirectory(prefix='luma-floating-window-fit-') as directory:
            home = Path(directory)
            (home/'.bashrc').write_text("PS1='luma$ '\n: > \"$HOME/terminal-ready\"\n")
            run = report/'session'
            with SESSION['launch'](run, home, None, demo=False, remote=remote_input, session_root=product,
                                   launcher=launcher, extra_args=flags,
                                   extra_env={'SHELL': '/bin/bash'}) as (process, session):
                result['core'] = session['compositor_build']
                if bundle_name:
                    binary = Path('/proc', str(session['compositor_pid']), 'exe')
                    assert binary.resolve(strict=True) == product/'target'/manifest['profile']/'luma-compositor'
                    assert hashlib.sha256(binary.read_bytes()).hexdigest() == result['core']['sha256']
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if remote_input else None
                    try:
                        desk = SESSION['Desktop'](run, session, control, remote)
                        if args.active_bundle:
                            exercise_default_chrome(desk, remote, home, browser, result)
                        elif args.compact_secondary:
                            exercise_compact_secondary(desk, home, browser, result)
                        elif args.compact_minimum or args.compact_fill:
                            exercise_compact_minimum(desk, home, browser, result, args.compact_fill)
                        else:
                            exercise(desk, remote, home, browser, args.live_output, result)
                    finally:
                        if remote:
                            remote.close(control)
            assert process.returncode == 0
        if args.active_bundle:
            assert releases.state() == selection
        if bundle_name:
            assert releases.validate(bundle_name) == (product, manifest)
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
