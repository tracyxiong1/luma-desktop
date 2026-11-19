#!/usr/bin/env python3
"""Check actual Dock thumbnail pixels, window identity, and popup retirement."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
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


def exercise(base, run, desk, record):
    install_fixture_entry(base/'profile/data', APP+'.desktop', 'Thumbnail Probe',
                          [ROOT/'.local/venv/bin/python', ROOT/'tests/clients/dock_thumbnail_probe.py'],
                          visible=True, app_ids=[APP])
    desk.open_app('Thumbnail Probe', APP)
    state = desk.state

    def windows():
        return {window['title']: window for window in state()['windows']
                if window['app_id'] == APP and window['mapped'] and window['buffer']}

    def grouped():
        value = windows()
        if len(value) == 2 and len({w['application'] for w in value.values()}) == 1:
            return value

    original = wait(grouped, 'two painted Wayland roots with proven application association')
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
            image = capture(desk.session['display'], desk.session['xauthority'], run/f'{name}.png',
                            desk.session['host_window'])
            colors = [image.getpixel((x, y))[:3] for x in xs]
            if colors == list(PALETTES[palette]):
                return dict(viewport=preview, pixels=colors, points=[(x, y) for x in xs])
        return wait(correct, 'actual window pixels at the fitted Dock thumbnail: '+name)

    launch = wait(lambda: next((slot for slot in helpers.read(run/'application-service-state.json').get('launches', [])
                                if slot.get('pid') == first['pid']), None), 'original application identity')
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
    wait(lambda: (w := windows().get(second['title'])) and w['minimized'] and not w['visible'],
         'second real window stays minimized')
    if desk.remote:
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

    select(second)
    frame = pixels('minimized-preview', second, 1)
    assert frame['viewport']['minimized'] and not windows()[second['title']]['visible']
    record('selection shows the minimized original window pixels without restoring it', **frame)

    select(first)
    pixels('selected-before-close', first, 2)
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
    assert [image.getpixel(tuple(point))[:3] for point in frame['points']] != list(PALETTES[1])
    assert windows()[second['title']]['minimized']
    record('Escape removes thumbnail pixels and keeps the original window minimized')

    open_menu()
    pixels('before-restore', second, 1)
    desk.send('key', 'Return')
    wait(lambda: not state().get('dock_thumbnail') and (window := windows()[second['title']])
         and window['active'] and window['visible'] and not window['minimized'], 'real action restores the same window')
    record('confirmation restores the original minimized window and retires its preview')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'dock-thumbnails-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    source_paths = [Path(__file__), ROOT/'tests/clients/dock_thumbnail_probe.py', ROOT/'shell/Shell.qml',
                    ROOT/'shell/main.py', ROOT/'shell/popup_authority.py', ROOT/'scripts/validation_dock.py',
                    ROOT/'scripts/capture.py', *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, checks=[], source_sha256={str(path.relative_to(ROOT)):
        hashlib.sha256(path.read_bytes()).hexdigest() for path in source_paths},
        input_mode='authenticated RFB' if args.remote_input else 'native XTEST')

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    try:
        with helpers.launch(run, home, base/'profile', remote=args.remote_input, demo=False) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                try:
                    exercise(base, run, desk, record)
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
