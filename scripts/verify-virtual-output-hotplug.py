#!/usr/bin/env python3
"""Disconnect and reconnect a real Wayland output through native System Settings."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import time

from control_client import ControlClient
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window_menu


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('live_scale_validation', ROOT/'scripts/verify-live-output-scale.py')
live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)
mixed, dual, helpers = live.mixed, live.dual, live.helpers


def exercise(desk, report, wallpaper_paths, record):
    control = desk.control
    run = desk.run
    desk.send('windowsize', '--sync', desk.session['host_window'], 1920, 960)
    wait(lambda: mixed.model(desk, 1920, 960, 1.5), 'actual dual output at startup')
    settings = desk.open_app('System Settings', live.SETTINGS)
    live.choose(desk, 1.25)
    left, right = live.apply(desk, 1.25)
    live.settled(desk, 1.25)

    def by_id(identifier):
        return next((w for w in desk.state()['windows'] if w['id'] == identifier), None)

    def screens(expected):
        rows = helpers.read(report).get('screens', [])
        return rows if sorted((o['name'], o['rect']) for o in rows) == sorted(expected) else None

    def toggle(connected):
        wait(lambda: (m := live.settings(desk).get('model', {})).get('can_toggle_secondary')
             and m.get('virtual_secondary_connected') is not connected, 'visible secondary toggle is ready')
        desk.control_click('display-settings.json', live.SETTINGS, 'secondary_toggle')
        return wait(lambda: state if (state := desk.state())['virtual_secondary_connected'] is connected
                    else None, 'compositor publishes the actual connector state')

    def settle(connected):
        return wait(lambda: d if (d := live.settings(desk))['model']['virtual_secondary_connected'] is connected
                    and not d['model']['busy'] and not d['model']['error']
                    and d['ui']['display_arrangement']['visible'] is connected
                    and len(d['ui']['display_arrangement']['cells']) == (2 if connected else 0) else None,
                    'actual Displays waits for the matching topology and application layouts')

    note = wait(lambda: desk.window('org.luma.Probe'), 'original Notes is visible')
    activate_window_menu(control, run, note['id'], desk.send)
    start_x, start_y = note['x'] + 175, note['y'] + 15
    desk.send('mousemove', start_x, start_y, 'mousedown', 1, 'sleep', '.10',
              'mousemove', start_x + 25, start_y, 'sleep', '.12', 'mousemove', 1220, 275, 'mouseup', 1)
    moved_note = wait(lambda: w if (w := by_id(note['id'])) and w['x'] >= right['x']
                      else None, 'actual Notes moves to the secondary display')
    activate_window_menu(control, run, note['id'], desk.send, operation='tile_right')
    tiled_note = wait(lambda: w if (w := by_id(note['id']))['tile'] == 'right'
                      and not w['layout_pending'] else None, 'actual Notes tiles on the right output')
    assert tiled_note['x'] == right['x'] + right['width'] // 2
    activate_window_menu(control, run, note['id'], desk.send, operation='minimize')
    wait(lambda: by_id(note['id'])['minimized'], 'actual Notes is minimized from the right')
    record('the right output owns a minimized tiled native window before hotplug', rect=dual.rect(tiled_note))

    probe = desk.open_app('Output Probe', dual.APP)
    expect_dual = [(o['name'], dual.rect(o)) for o in (left, right)]
    wait(lambda: screens(expect_dual), 'actual Qt enumerates both outputs')
    dual.drag(desk, probe, 1360, 390)
    floating = wait(lambda: w if (w := by_id(probe['id'])) and w['x'] >= right['x']
                    else None, 'original Qt window can be dragged to the secondary')
    desk.send('key', 'F11')
    wait(lambda: (w := by_id(probe['id']))['fullscreen'] and not w['layout_pending']
         and dual.rect(w) == dual.rect(right), 'actual Qt window is fullscreen on the right')
    activate_window_menu(control, run, settings['id'], desk.send)

    with_pid = os.pidfd_open(probe['pid'])
    try:
        signal.pidfd_send_signal(with_pid, signal.SIGSTOP)
        try:
            unplugged = toggle(False)
            primary, = unplugged['outputs']
            assert dual.rect(primary) == [0, 0, 1920, 960] and primary['scale'] == 1
            pending = wait(lambda: value if (value := live.settings(desk)).get('pending')
                           and value['pending'].get('configuration_id') == primary['configuration_id'] else None,
                           'Settings sees the accepted hotplug and waits for the actual client')
            assert pending['model']['busy'] and by_id(probe['id'])['layout_pending']
            assert by_id(note['id'])['minimized']
        finally:
            signal.pidfd_send_signal(with_pid, signal.SIGCONT)
    finally:
        os.close(with_pid)
    settle(False)
    wait(lambda: screens([(primary['name'], dual.rect(primary))]), 'original Qt sees the removed Wayland screen')
    restored = wait(lambda: w if (w := by_id(probe['id'])) and not w['fullscreen'] and not w['layout_pending']
                    and w['buffer']['width'] == w['width'] else None, 'same Qt window exits fullscreen at primary scale')
    assert (restored['pid'], restored['width'], restored['height']) == (
        probe['pid'], floating['width'], floating['height'])
    assert restored['x'] == floating['x'] - right['x']
    assert by_id(settings['id'])['pid'] == settings['pid']
    assert control.request('configure_output', width=1280, height=800, scale=1)['status'] == 'rejected'
    record('unplug removes the Wayland output and waits for in-place fullscreen recovery',
           primary=dual.rect(primary), rect=dual.rect(restored))

    colors = mixed.sample(desk, 'expanded-primary', [(60, 60), (1860, 60)], [mixed.LEFT, mixed.LEFT])
    wait(lambda: set(mixed.wallpaper.backgrounds(desk)) == {mixed.PRIMARY}, 'only the primary wallpaper surface remains')
    assert all(path.read_bytes() == data for path, data in wallpaper_paths.items())
    record('the primary wallpaper covers the old secondary region and both stored images survive', pixels=colors)

    activate_window_menu(control, run, note['id'], desk.send)
    restored_tile = wait(lambda: w if (w := by_id(note['id']))['visible'] and not w['minimized']
                         and w['tile'] == 'right' and not w['layout_pending']
                         else None, 'Dock restores the same minimized tile on the expanded primary')
    assert restored_tile['x'] == primary['width'] // 2
    activate_window_menu(control, run, note['id'], desk.send, operation='untile')
    visible_note = wait(lambda: w if not (w := by_id(note['id']))['tile'] and not w['layout_pending']
                        else None, 'the original floating position follows the window onto the primary')
    assert visible_note['pid'] == note['pid'] and visible_note['x'] == moved_note['x'] - right['x']
    desk.click(visible_note, dict(x=105, y=180, width=0, height=0))
    desk.send('type', '--clearmodifiers', '--', 'ready after unplug')
    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'ready after unplug',
         'the restored Notes accepts real typing')
    record('a minimized right tile adapts to the primary and restores its floating location and input',
           tiled=dual.rect(restored_tile), floating=dual.rect(visible_note))

    desk.send('windowsize', '--sync', desk.session['host_window'], 2160, 1020)
    wait(lambda: dual.rect(desk.state()['outputs'][0]) == [0, 0, 2160, 1020], 'host resizes the single active output')
    activate_window_menu(control, run, settings['id'], desk.send)
    toggle(True)
    final = settle(True)
    left, right = wait(lambda: mixed.model(desk, 2160, 1020, 1.25), 'replug keeps the last applied secondary scale')
    expect_dual = [(o['name'], dual.rect(o)) for o in (left, right)]
    wait(lambda: screens(expect_dual), 'the same Qt client enumerates the recreated Wayland output')
    assert all(by_id(w['id'])['x'] < right['x'] for w in (settings, note, probe))
    colors = mixed.sample(desk, 'reattached-secondary', [(60, 60), (2100, 60)], [mixed.LEFT, mixed.RIGHT])
    assert all(path.read_bytes() == data for path, data in wallpaper_paths.items())
    assert [a['request']['connected'] for a in final['events'] if 'connected' in a.get('request', {})] == [False, True]
    accepted = [a['reply']['configuration_id'] for a in final['events'] if a.get('reply', {}).get('status') == 'accepted']
    assert len(accepted) == 3 and len(set(accepted)) == 3
    record('replug keeps scale, wallpapers, window identities and uses the current host canvas',
           outputs=[dual.rect(left), dual.rect(right)], pixels=colors)

    activate_window_menu(control, run, probe['id'], desk.send)
    dual.drag(desk, by_id(probe['id']), 1600, 330)
    new_position = wait(lambda: w if (w := by_id(probe['id'])) and w['x'] >= right['x']
                        and helpers.read(report).get('dpr') == 1.25 else None,
                        'same window can move onto the recreated output')
    before = helpers.read(report)
    dx, dy = before['content_origin']
    desk.send('mousemove', *mixed.physical(right, dx + 94, dy + 115, new_position), 'click', 1)
    click = wait(lambda: pos if (sample := helpers.read(report))['click_count'] > before['click_count']
                 and (pos := sample.get('click'))
                 and abs(pos[0] - 94) <= 1 and abs(pos[1] - 115) <= 1 else None,
                 'pointer projects into the recreated output through the live scale')
    record('actual input reaches the same application on the new output', click=click,
           content_origin=[dx, dy])

    activate_window_menu(control, run, settings['id'], desk.send)
    live.choose(desk, 2)
    assert not live.settings(desk)['model']['can_toggle_secondary']
    assert control.request('set_virtual_secondary_connected', connected='false')['status'] == 'rejected'
    assert desk.state()['virtual_secondary_connected']
    assert control.request('set_virtual_secondary_connected', connected=False)['status'] == 'accepted'
    unplugged = settle(False)
    assert unplugged['model']['can_toggle_secondary'] and not unplugged['model']['dirty']
    toggle(True)
    settle(True)
    wait(lambda: screens(expect_dual), 'original client sees the same two screens after a second hotplug')
    assert desk.state()['outputs'][1]['scale'] == 1.25
    record('an external hotplug discards only the vanished scale draft and allows reconnect')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'virtual-output-hotplug-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile, run = base/'home', base/'profile', base/'native'
    home.mkdir(parents=True, mode=0o700)
    lease = SessionProfile(profile)
    config = Path(lease.environment()['XDG_CONFIG_HOME'])
    left = config/'wallpaper.png'
    digest = hashlib.sha256(mixed.SECONDARY.encode()).hexdigest()
    right = config/f'wallpaper-output-{digest}.png'
    mixed.wallpaper.write_image(left, mixed.LEFT)
    mixed.wallpaper.write_image(right, mixed.RIGHT)
    lease.close()

    sources = dual.workspace.sources()
    paths = ('scripts/verify-virtual-output-hotplug.py', 'scripts/verify-live-output-scale.py',
             'scripts/verify-mixed-dpi.py', 'scripts/verify-dual-output.py', 'scripts/verify-dual-wallpaper.py',
             'scripts/verify-wallpaper.py', 'scripts/wallpaper.py', 'scripts/capture.py',
             'settings/Displays.qml', 'settings/DisplayArrangement.qml', 'settings/main.py',
             'shell/Probe.qml', 'shell/WallpaperWindow.qml')
    sources.update({name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in paths})
    result = dict(passed=False, checks=[], source_sha256=sources)

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        flags = (*mixed.wallpaper.DUAL, '--virtual-secondary-scale', '1.5', '--profile', args.profile)
        with helpers.launch(run, home, profile, extra_args=flags) as (_, session):
            report = dual.install_probe(base, profile, run)
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                exercise(helpers.Desktop(run, session, control), report,
                         {path: path.read_bytes() for path in (left, right)}, record)
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
