#!/usr/bin/env python3
"""Rotate the native virtual secondary through the real Displays page."""
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import signal
import time

from PIL import Image

from control_client import ControlClient
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window_menu


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('live_scale_validation', ROOT/'scripts/verify-live-output-scale.py')
live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)
mixed, dual, helpers = live.mixed, live.dual, live.helpers
QUADRANTS = [(50, 100, 145), (220, 140, 35), (38, 145, 80), (139, 55, 158)]
CORNER_ORDER = {0: (0, 1, 2, 3), 90: (2, 0, 3, 1), 180: (3, 2, 1, 0), 270: (1, 3, 0, 2)}


def modes(desk, width, height, rotation, scale):
    outputs = desk.state()['outputs']
    if len(outputs) != 2:
        return None
    left, right = outputs
    half = width // 2
    logical = (height, half) if rotation in (90, 270) else (half, height)
    rect = [half, 0, *(math.ceil(value / scale) for value in logical)]
    if (dual.rect(left) != [0, 0, half, height] or left['rotation'] != 0 or left['scale'] != 1
            or dual.rect(right) != rect or right['rotation'] != rotation or right['scale'] != scale
            or (right['physical_width'], right['physical_height']) != (half, height)):
        return None
    return left, right


def wallpaper_pixels(desk, width, height, rotation, label):
    half = width // 2
    points = [(65, 65), (half + 65, 65), (width - 65, 65),
              (half + 65, height - 65), (width - 65, height - 65)]
    expected = [mixed.LEFT, *(QUADRANTS[i] for i in CORNER_ORDER[rotation])]
    return mixed.sample(desk, label, points, expected)


def quadrant_wallpaper(path):
    pattern = Image.new('RGB', (128, 128))
    for index, color in enumerate(QUADRANTS):
        x, y = (index % 2) * 64, (index // 2) * 64
        pattern.paste(color, (x, y, x + 64, y + 64))
    pattern.save(path)
    path.chmod(0o600)


def choose(desk, rotation):
    wait(lambda: live.settings(desk).get('model', {}).get('can_edit_virtual_scale'),
         'actual rotation control is available')
    desk.control_click('display-settings.json', live.SETTINGS, 'rotation')
    wait(lambda: live.settings(desk)['ui']['rotation_popup'], 'actual rotation menu opens')
    desk.send('key', 'Home', *['Down'] * (rotation // 90), 'Return')
    wait(lambda: live.settings(desk)['model']['draft']['rotation'] == rotation
         and not live.settings(desk)['ui']['rotation_popup'], 'actual rotation draft changes')


def settled(desk, rotation, scale):
    def ready():
        payload = live.settings(desk)
        model = payload['model']
        return payload if (model['draft'].get('rotation') == rotation and model['draft']['scale'] == scale
                           and not model['busy'] and not model['dirty'] and not model['error']) else None
    return wait(ready, 'actual Settings settles after the rotated layout commits')


def report_modes(report, outputs):
    expected = sorted((o['name'], dual.rect(o)) for o in outputs)
    wait(lambda: sorted((o['name'], o['rect']) for o in helpers.read(report).get('screens', [])) == expected,
         'the same Qt client observes the new Wayland logical modes')


def click_probe(desk, report, right, x, y):
    window = desk.window(dual.APP)
    scale = right['scale']
    px, py = (window['x'] - right['x'] + x) * scale, (window['y'] + y) * scale
    width, height = right['physical_width'], right['physical_height']
    dx, dy = {0: (px, py), 90: (width - py, px),
              180: (width - px, height - py), 270: (py, height - px)}[right['rotation']]
    desk.send('mousemove', right['x'] + round(dx), round(dy), 'click', 1)
    return wait(lambda: pos if (pos := helpers.read(report).get('click'))
                and abs(pos[0] - x) <= 1 and abs(pos[1] - y) <= 1 else None,
                f'physical click reaches the expected logical coordinate at {right["rotation"]} degrees')


def exercise(desk, report, record):
    control, run = desk.control, desk.run
    desk.send('windowsize', '--sync', desk.session['host_window'], 1920, 800)
    left, right = wait(lambda: modes(desk, 1920, 800, 0, 1), 'two upright output modes')
    colors = wallpaper_pixels(desk, 1920, 800, 0, 'upright-before')
    probe = desk.open_app('Output Probe', dual.APP)
    dual.drag(desk, probe, 1330, 340)
    floating = wait(lambda: w if (w := desk.window(dual.APP)) and w['x'] >= right['x'] else None,
                    'same window is dragged into the right output')
    desk.send('key', 'F11')
    wait(lambda: (w := desk.window(dual.APP)) and w['fullscreen'] and not w['layout_pending']
         and dual.rect(w) == dual.rect(right), 'right window is fullscreen before rotation')
    settings = desk.open_app('System Settings', live.SETTINGS)
    for output, rotation in ((left['name'], 90), (right['name'], 45), (right['name'], '90')):
        reply = control.request('configure_virtual_output', output=output, scale=1, rotation=rotation)
        assert reply['status'] == 'rejected'
    choose(desk, 90)
    assert live.settings(desk)['model']['dirty']
    assert modes(desk, 1920, 800, 0, 1)
    desk.control_click('display-settings.json', live.SETTINGS, 'reset')
    assert not settled(desk, 0, 1)['events']
    record('upright pixels and modes are unchanged by invalid requests and Reset', pixels=colors)

    live.choose(desk, 1.25)
    choose(desk, 90)
    process = os.pidfd_open(floating['pid'])
    try:
        signal.pidfd_send_signal(process, signal.SIGSTOP)
        try:
            desk.control_click('display-settings.json', live.SETTINGS, 'apply')
            left, right = wait(lambda: modes(desk, 1920, 800, 90, 1.25), 'rotation and scale publish together')
            wait(lambda: (pending := live.settings(desk).get('pending')) and
                 pending.get('configuration_id') == right['configuration_id'], 'Settings sees the accepted rotation')
            assert live.settings(desk)['model']['busy'] and desk.window(dual.APP)['layout_pending']
        finally:
            signal.pidfd_send_signal(process, signal.SIGCONT)
    finally:
        os.close(process)
    settled(desk, 90, 1.25)
    report_modes(report, (left, right))
    rotated = desk.window(dual.APP)
    assert rotated['id'] == floating['id'] and rotated['fullscreen'] and dual.rect(rotated) == dual.rect(right)
    expected_buffer = (right['physical_height'], right['physical_width'])
    wait(lambda: (buf := desk.window(dual.APP)['buffer'])
         and (buf['width'], buf['height']) == expected_buffer, 'fullscreen uses the oriented native buffer extent')
    colors = mixed.sample(desk, 'fullscreen-90', [(65, 65), (1855, 735)], [mixed.LEFT, dual.COLOR])
    position = click_probe(desk, report, right, 94, 117)
    record('90 degrees and fractional scale apply together and wait for the same fullscreen client',
           output=dual.rect(right), buffer=expected_buffer, click=position, pixels=colors)
    desk.send('key', 'F11')
    wait(lambda: (w := desk.window(dual.APP)) and not w['fullscreen'] and not w['layout_pending'],
         'actual client leaves fullscreen on the rotated output')
    colors = wallpaper_pixels(desk, 1920, 800, 90, 'wallpaper-90')
    assert desk.window(dual.APP)['id'] == floating['id']
    record('90 degree wallpaper quadrants rotate while the primary pixels remain upright', pixels=colors)

    def apply(rotation, width=1920, height=800):
        activate_window_menu(control, run, settings['id'], desk.send)
        choose(desk, rotation)
        desk.control_click('display-settings.json', live.SETTINGS, 'apply')
        geometry = wait(lambda: modes(desk, width, height, rotation, 1.25), 'actual orientation applies')
        settled(desk, rotation, 1.25)
        report_modes(report, geometry)
        return geometry[1]

    for rotation, point in ((180, (83, 121)), (270, (102, 139))):
        right = apply(rotation)
        colors = wallpaper_pixels(desk, 1920, 800, rotation, f'wallpaper-{rotation}')
        position = click_probe(desk, report, right, *point)
        assert desk.window(dual.APP)['id'] == floating['id'] and desk.window(dual.APP)['x'] >= right['x']
        record(f'{rotation} degrees rotate the pixels and invert actual pointer coordinates', pixels=colors, click=position)

    desk.send('windowsize', '--sync', desk.session['host_window'], 2080, 900)
    resized = wait(lambda: modes(desk, 2080, 900, 270, 1.25), 'host resize preserves secondary orientation')
    report_modes(report, resized)
    wallpaper_pixels(desk, 2080, 900, 270, 'rotation-after-resize')
    activate_window_menu(control, run, settings['id'], desk.send)
    for connected in (False, True):
        wait(lambda: live.settings(desk)['model']['can_toggle_secondary'], 'real secondary toggle is ready')
        desk.control_click('display-settings.json', live.SETTINGS, 'secondary_toggle')
        wait(lambda: (model := live.settings(desk)['model'])['virtual_secondary_connected'] is connected
             and not model['busy'] and not model['error'], 'hotplug commits through the same Displays window')
    replugged = wait(lambda: modes(desk, 2080, 900, 270, 1.25), 'hotplug recreates the rotated output')
    report_modes(report, replugged)
    colors = wallpaper_pixels(desk, 2080, 900, 270, 'rotation-after-hotplug')
    record('host resize and reconnect preserve the real secondary rotation, scale and wallpaper',
           outputs=[dual.rect(w) for w in replugged], pixels=colors)

    apply(0, 2080, 900)
    colors = wallpaper_pixels(desk, 2080, 900, 0, 'upright-after')
    final = settled(desk, 0, 1.25)
    queued = [a['request'] for a in final['events'] if 'rotation' in a.get('request', {})]
    assert [a['rotation'] for a in queued] == [90, 180, 270, 0]
    assert all(a['scale'] == 1.25 and a['output'] == mixed.SECONDARY for a in queued)
    assert len({a['reply']['configuration_id'] for a in final['events']
                if a.get('reply', {}).get('status') == 'accepted'}) == 6
    record('returning to upright releases the rotated presentation and preserves primary pixels', pixels=colors)


def main():
    base = ROOT/'.local/verification'/f'virtual-output-rotation-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile, run = base/'home', base/'profile', base/'native'
    home.mkdir(parents=True, mode=0o700)
    lease = SessionProfile(profile)
    config = Path(lease.environment()['XDG_CONFIG_HOME'])
    mixed.wallpaper.write_image(config/'wallpaper.png', mixed.LEFT)
    digest = hashlib.sha256(mixed.SECONDARY.encode()).hexdigest()
    quadrant_wallpaper(config/f'wallpaper-output-{digest}.png')
    lease.close()

    sources = dual.workspace.sources()
    paths = ('scripts/verify-virtual-output-rotation.py', 'scripts/verify-live-output-scale.py',
             'scripts/verify-mixed-dpi.py', 'scripts/verify-dual-output.py', 'scripts/verify-dual-wallpaper.py',
             'scripts/verify-wallpaper.py', 'scripts/wallpaper.py', 'scripts/capture.py',
             'settings/Displays.qml', 'settings/main.py', 'shell/WallpaperWindow.qml')
    sources.update({name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in paths})
    result = dict(passed=False, checks=[], source_sha256=sources)

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        with helpers.launch(run, home, profile, demo=False, extra_args=mixed.wallpaper.DUAL) as (_, session):
            report = dual.install_probe(base, profile, run)
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                exercise(helpers.Desktop(run, session, control), report, record)
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
