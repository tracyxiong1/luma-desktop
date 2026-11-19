#!/usr/bin/env python3
"""Check actual Dock thumbnail pixels, window identity, and popup retirement."""
import argparse
from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('validation_helpers', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)
APP = 'org.luma.DockThumbnailProbe'
PALETTES = (((213, 44, 74), (232, 125, 56)),
            ((46, 115, 197), (32, 159, 127)),
            ((127, 58, 194), (214, 180, 62)))
TOP_LEFT = (44, 43, 36)


def has_buffer(window):
    return bool((window['buffer'] or {}).get('width'))


def exercise(base, run, desk, record, backend, dual_output=False):
    state = desk.state

    def resize_dual(width, height, scale):
        if desk.remote:
            desk.remote.configure_output(width, height, scale)
        else:
            desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
        physical = (round(width*scale), round(height*scale))

        def ready():
            snapshot = state()
            canvas = snapshot.get('output_canvas') or {}
            outputs = snapshot['outputs']
            if (len(outputs) == 2 and outputs[0]['scale'] == scale and outputs[1]['scale'] == 1.5
                    and (canvas.get('physical_width'), canvas.get('physical_height')) == physical):
                return outputs

        return wait(ready, 'the real mixed-DPI dual output is published')

    def remote_output_change(endpoint, **values):
        desk.remote.sequence += 1
        code, _, body = desk.remote.http(endpoint, dict(
            lease=desk.remote.lease, sequence=desk.remote.sequence, **values))
        assert code == 202, body

    if dual_output:
        if desk.remote:
            resize_dual(1280, 720, 1.25)
        else:
            resize_dual(1600, 900, 1)
    fixture = ROOT/'tests/clients/dock_thumbnail_probe.py'
    application = [ROOT/'.local/venv/bin/python', fixture]
    app_id = APP
    if backend == 'x11':
        application += ['-platform', 'xcb']
        app_id = fixture.name
    install_fixture_entry(base/'profile/data', APP+'.desktop', 'Thumbnail Probe',
                          application, visible=True, app_ids=[app_id])
    desk.open_app('Thumbnail Probe', app_id, desktop_id=APP+'.desktop')

    def windows():
        return {window['title']: window for window in state()['windows']
                if window['app_id'] == app_id and window['backend'] == backend and window['mapped']}

    def grouped():
        value = windows()
        applications = {window['application'] for window in value.values()}
        if (len(value) == 2 and len(applications) == 1 and all(applications)
                and all(map(has_buffer, value.values()))):
            return value

    original = wait(grouped, f'two painted {backend} roots with proven application association')
    first, second = (original[f'Thumbnail probe {index}'] for index in (0, 1))
    assert first['pid'] == second['pid'] and first['application'] == second['application']

    def ui():
        return helpers.read(run/'shell-state.json')['switcher_ui']

    def menu():
        choices = ui()['window_menus']
        return next((row for row in choices if row['application'] == first['application']
                     and row['visible'] and row['opening'] and row['native_focused']), None)

    def open_menu():
        def dock_entry():
            buttons = ui()['dock_buttons']
            return next((row['geometry'] for row in buttons if row['application'] == first['application']
                         and row['geometry']['visible']), None)
        entry = wait(dock_entry, 'live Dock entry for both windows')
        dock = wait(lambda: next((w for w in state()['windows']
                                 if w.get('shell_panel') == 'dock' and w['visible']), None), 'native Dock')
        scale = state()['outputs'][0]['scale']
        desk.send('mousemove', round((dock['x']+entry['x']+30)*scale),
                  round((dock['y']+entry['y']+entry['height']/2)*scale), 'click', 3)
        return wait(menu, 'actual focused Dock popup')

    def select(window):
        current = wait(menu, 'original Dock menu still open')
        for _ in current['items']:
            if current['items'][current['current_index']]['window'] == str(window['id']):
                return
            prior = current['current_index']
            desk.send('key', 'Down')
            current = wait(lambda: row if (row := menu()) and row['current_index'] != prior else None,
                           'real keyboard selection changes')
        raise AssertionError('Window missing from the Dock popup')

    def pixels(name, original_window, palette):
        def correct():
            snapshot = state()
            preview = snapshot.get('dock_thumbnail')
            if not preview or preview['window'] != original_window['id']:
                return
            scale = snapshot['outputs'][0]['scale']
            width, height = (preview[key] for key in ('width', 'height'))
            ratio = min(width/original_window['width'], height/original_window['height'])
            offset_x = (width - original_window['width']*ratio)/2
            xs = [round((preview['x']+offset_x+original_window['width']*ratio*fraction)*scale)
                  for fraction in (.25, .75)]
            y = round((preview['y']+height/2)*scale)
            marker_y = round((preview['y']+height/2-original_window['height']*ratio*.375)*scale)
            points = [(x, y) for x in xs] + [(xs[0], marker_y)]
            image = capture(desk.session['display'], desk.session['xauthority'], run/f'{name}.png',
                            desk.session['host_window'])
            colors = [image.getpixel(point)[:3] for point in points]
            if colors == [*PALETTES[palette], TOP_LEFT]:
                return dict(viewport=preview, pixels=colors, points=points)
        return wait(correct, 'actual window pixels at the fitted Dock thumbnail: '+name)

    launch = wait(lambda: next((slot for slot in helpers.read(run/'application-service-state.json').get('launches', [])
                                if slot.get('pid') == first['pid'] and slot['desktop_id'] == APP+'.desktop'),
                               None), 'original application identity')
    process_directory = run/'applications'/launch['instance']
    sequence = 0

    def command(operation, index, **values):
        nonlocal sequence
        sequence += 1
        (process_directory/'command.json').write_text(json.dumps(dict(operation=operation, window=index,
                                                                     sequence=sequence, **values)))
        wait(lambda: (process_directory/'processed').is_file()
             and (process_directory/'processed').read_text() == str(sequence), 'paint fixture acts: '+operation)

    activate_window_menu(desk.control, run, second['id'], desk.send, operation='minimize')
    wait(lambda: (w := windows().get(second['title'])) and w['minimized'] and not w['visible']
         and (backend != 'x11' or not has_buffer(w)),
         'second real window stays minimized')
    if dual_output:
        left, right = state()['outputs']
        assert first['x'] < right['x']
        scale = left['scale']
        sx, sy = round((first['x']+35)*scale), round((first['y']+15)*scale)
        desk.send('mousemove', sx, sy, 'mousedown', 1, 'sleep', '.10',
                  'mousemove', sx+30, sy, 'sleep', '.12',
                  'mousemove', left['physical_width']+155, 220, 'mouseup', 1)

        def on_secondary():
            window = windows()[first['title']]
            fitted = window['x'] >= right['x'] and window['x']+window['width'] <= right['x']+right['width']
            buffer = (window.get('buffer') or {}).get('width', 0)
            if fitted and window['visible'] and (backend == 'x11' or buffer > window['width']):
                return window

        moved = wait(on_secondary, 'actual window and its scaled buffer move fully onto the secondary output')
        assert moved['id'] == first['id']
        record('the same test window moves to the fractional-scale secondary output', source=moved['buffer'],
               output=right, x=moved['x'], width=moved['width'])
    elif desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: state()['outputs'][0]['scale'] == 1.5, 'real fractional RFB output')

    opening = open_menu()['opening']
    select(first)
    frame = pixels('first-preview', first, 0)
    assert not frame['viewport']['minimized']
    record('the first Dock selection contains its actual fitted window pixels', **frame)

    command('paint', 0, palette=2)
    frame = pixels('repainted-preview', first, 2)
    assert menu()['opening'] == opening
    record('repainting the actual window updates pixels in the same open Dock menu', **frame)

    if dual_output:
        left, right = state()['outputs']
        assert all(x < left['physical_width'] for x, _ in frame['points'])
        record('the primary Dock paints the secondary window without changing its output', **frame)
        if desk.remote:
            remote_output_change('/output/secondary/rotation', rotation=180)
            wait(lambda: state()['outputs'][1]['rotation'] == 180, 'authorized secondary rotation applies')
            if menu():
                desk.send('key', 'Escape')
            wait(lambda: menu() is None, 'previous menu closes before reopening on rotated outputs')
            opening = open_menu()['opening']
            select(first)
            command('paint', 0, palette=0)
            frame = pixels('after-secondary-rotation', first, 0)
            assert menu()['opening'] == opening and windows()[first['title']]['x'] >= right['x']
            record('the primary Dock still paints an upright live thumbnail from a rotated secondary', **frame)

        if desk.remote:
            resize_dual(1400, 760, 1)
        else:
            resize_dual(1280, 760, 1)
        wait(lambda: menu() is None and not state().get('dock_thumbnail')
             and not desk.control.request('metrics')['pointer_grabbed'],
             'primary output change dismisses the old Dock popup and clears its preview')
        assert windows()[second['title']]['minimized']
        record('changing the primary output closes the old menu and its input context')
        opening = open_menu()['opening']
        select(first)
        frame = pixels('reopened-after-primary-change', first, 0 if desk.remote else 2)
        assert all(x < state()['outputs'][0]['physical_width'] for x, _ in frame['points'])
        record('reopening targets the same secondary window at the new primary pixel coordinates', **frame)

        if desk.remote:
            remote_output_change('/output/secondary', connected=False)
            wait(lambda: len(state()['outputs']) == 1 and menu() is None
                 and not state().get('dock_thumbnail'), 'secondary withdrawal retires the old primary popup')
            assert windows()[first['title']]['id'] == first['id']
            open_menu()
            select(first)
            frame = pixels('after-secondary-unplug', first, 0)
            record('unplugging the secondary retires its old menu and the migrated window is still previewable', **frame)
            remote_output_change('/output/secondary', connected=True)
            wait(lambda: len(state()['outputs']) == 2 and menu() is None
                 and not state().get('dock_thumbnail'), 'secondary return retires the old full-width primary popup')
            assert state()['outputs'][1]['rotation'] == 180
            opening = open_menu()['opening']
            select(first)
            frame = pixels('after-secondary-replug', first, 0)
            assert all(x < state()['outputs'][0]['physical_width'] for x, _ in frame['points'])
            record('reconnecting the rotated output opens a fresh menu on the narrower primary', **frame)

    select(second)
    frame = pixels('minimized-preview', second, 1)
    assert frame['viewport']['minimized'] and not windows()[second['title']]['visible']
    record('selection shows the minimized original window pixels without restoring it',
           live_buffer=has_buffer(windows()[second['title']]), **frame)

    select(first)
    pixels('selected-before-close', first, 0 if dual_output and desk.remote else 2)
    command('close', 0)
    wait(lambda: first['title'] not in windows() and menu() and len(menu()['items']) == 1,
         'open menu removes the original withdrawn target')
    frame = pixels('survivor-preview', second, 1)
    assert menu()['opening'] == opening
    record('withdrawn selection retires its original preview and the menu paints the survivor', **frame)

    if desk.remote:
        desk.remote.close(desk.control)
        wait(lambda: not state().get('dock_thumbnail') and menu() is None, 'lease retirement clears preview and grab')
        desk.remote = RemoteInput(desk.session, run, desk.control)
        open_menu()
        frame = pixels('after-reconnect', second, 1)
        record('RFB disconnect removes the preview and a new lease opens a new one', **frame)

    desk.send('key', 'Escape')
    wait(lambda: not state().get('dock_thumbnail') and menu() is None, 'Escape retires preview state')
    image = capture(desk.session['display'], desk.session['xauthority'], run/'after-escape.png',
                    desk.session['host_window'])
    assert [image.getpixel(tuple(point))[:3] for point in frame['points']] != [*PALETTES[1], TOP_LEFT]
    assert windows()[second['title']]['minimized']
    record('Escape removes thumbnail pixels and keeps the original window minimized')

    open_menu()
    pixels('before-restore', second, 1)
    desk.send('key', 'Return')
    wait(lambda: not state().get('dock_thumbnail') and (window := windows()[second['title']])
         and window['active'] and window['visible'] and not window['minimized'], 'real action restores the same window')
    record('confirmation restores the original minimized window and retires its preview')

    if backend == 'x11':
        command('paint', 1, palette=0)
        open_menu()
        frame = pixels('restored-repaint', second, 0)
        assert not frame['viewport']['minimized']
        record('the restored XWayland window supplies new pixels after its Wayland surface is replaced', **frame)
        desk.send('key', 'Escape')
        wait(lambda: menu() is None, 'restored window menu closes')
        activate_window_menu(desk.control, run, second['id'], desk.send, operation='minimize')
        wait(lambda: (w := windows().get(second['title'])) and w['minimized'] and not has_buffer(w),
             'restored XWayland window is minimized again')
        open_menu()
        frame = pixels('minimized-again', second, 0)
        assert frame['viewport']['minimized']
        command('close', 1)
        wait(lambda: second['title'] not in windows() and not state().get('dock_thumbnail'),
             'withdrawn minimized XWayland window retires its retained preview')
        record('a second minimization captures the new pixels, and close removes the retained preview', **frame)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--xwayland', action='store_true')
    parser.add_argument('--dual-output', action='store_true')
    parser.add_argument('--with-material', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'dock-thumbnails-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    source_paths = [Path(__file__), ROOT/'tests/clients/dock_thumbnail_probe.py', ROOT/'shell/Shell.qml',
                    ROOT/'shell/main.py', ROOT/'shell/popup_authority.py', ROOT/'scripts/validation_dock.py',
                    ROOT/'scripts/capture.py', *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, checks=[], source_sha256={str(path.relative_to(ROOT)):
        hashlib.sha256(path.read_bytes()).hexdigest() for path in source_paths},
        input_mode='authenticated RFB' if args.remote_input else 'native XTEST',
        window_backend='x11' if args.xwayland else 'wayland', dual_output=args.dual_output,
        with_material=args.with_material)

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    try:
        flags = ['--with-x11'] if args.xwayland else []
        if args.dual_output:
            flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']
            if not args.remote_input:
                flags += ['--max-output-size', '3200x2400']
        if args.with_material:
            with closing(SessionProfile(base/'profile')) as profile:
                config = profile.path/'config/luma'
                config.mkdir(mode=0o700)
                (config/'appearance.json').write_text(
                    '{"version":1,"scheme":"light","translucent_dock":true,"translucent_popups":true}\n')
        with helpers.launch(run, home, base/'profile', remote=args.remote_input, demo=False,
                            extra_args=flags) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                try:
                    if args.with_material:
                        def visible_material():
                            state = desk.state()
                            dock = next((w for w in state['windows']
                                         if w['shell_panel'] == 'dock' and has_buffer(w)), None)
                            if not dock:
                                return None
                            scale = state['outputs'][0]['scale']
                            point = round((dock['x']+dock['width']/2)*scale), round((dock['y']+8)*scale)
                            image = capture(session['display'], session['xauthority'],
                                            run/'translucent-dock.png', session['host_window'])
                            pixel = image.getpixel(point)
                            return pixel if 140 <= pixel[0] < 207 else None
                        record('saved Dock material is visibly active before opening the menu',
                               pixel=wait(visible_material, 'painted translucent Dock at startup'))
                    exercise(base, run, desk, record, result['window_backend'], args.dual_output)
                finally:
                    if desk.remote:
                        desk.remote.close(control)
        assert [path_identity(path) for path in references] == before
        record('isolated session retires and reference display identity remains intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
