#!/usr/bin/env python3
"""Rotate the native virtual secondary through the real Displays page."""
import argparse
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import signal
import time

from PIL import Image

from capture import capture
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
    data = wait(ready, 'actual Settings sees the presented rotated layout')
    if data['model'].get('confirming'):
        live.keep_preview(desk)
        data = wait(ready, 'Settings retains the chosen rotation')
    return data


def report_modes(report, outputs):
    expected = sorted((o['name'], dual.rect(o)) for o in outputs)
    wait(lambda: sorted((o['name'], o['rect']) for o in helpers.read(report).get('screens', [])) == expected,
         'the same Qt client observes the new Wayland logical modes')


def click_probe(desk, report, right, x, y):
    window = desk.window(dual.APP)
    scale = right['scale']
    before = helpers.read(report)
    left, top = before['content_origin']
    px = (window['x'] - right['x'] + left + x) * scale
    py = (window['y'] - right['y'] + top + y) * scale
    width, height = right['physical_width'], right['physical_height']
    dx, dy = {0: (px, py), 90: (width - py, px),
              180: (width - px, height - py), 270: (py, height - px)}[right['rotation']]
    desk.send('mousemove', right['x'] + round(dx), round(dy), 'click', 1)
    return wait(lambda: pos if (sample := helpers.read(report))['click_count'] > before['click_count']
                and (pos := sample.get('click'))
                and abs(pos[0] - x) <= 1 and abs(pos[1] - y) <= 1 else None,
                f'physical click reaches the expected logical coordinate at {right["rotation"]} degrees')


def exercise(desk, report, record, profile):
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

    def arrangement(outputs):
        diagram = live.settings(desk).get('ui', {}).get('display_arrangement', {})
        if not diagram.get('visible') or len(diagram['cells']) != len(outputs):
            return None
        for cell, output in zip(diagram['cells'], outputs, strict=True):
            size = cell['rect']
            details = f"{output['width']} × {output['height']} · {round(output['scale'] * 100)}% · {output['rotation']}°"
            if (cell['name'] != output['name'] or cell['details'] != details
                    or abs(size['width'] - output['width'] * diagram['scale']) >= 0.5
                    or abs(size['height'] - output['height'] * diagram['scale']) >= 0.5):
                return None
        return diagram

    upright_arrangement = wait(lambda: arrangement((left, right)), 'the arrangement shows both upright output modes')
    for output, rotation in ((left['name'], 90), (right['name'], 45), (right['name'], '90')):
        reply = control.request('configure_virtual_output', output=output, scale=1, rotation=rotation)
        assert reply['status'] == 'rejected'
    choose(desk, 90)
    assert live.settings(desk)['model']['dirty']
    assert modes(desk, 1920, 800, 0, 1)
    assert arrangement((left, right))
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
    wait(lambda: live.settings(desk)['ui'].get('confirmation_visible'), 'the resumed client presents the trial')
    rotated_arrangement = wait(lambda: arrangement((left, right)), 'the diagram shows the presented rotated mode')
    assert all(cell['label_visible'] for cell in rotated_arrangement['cells'])
    first_preview = desk.state()['display_preview']
    assert first_preview['presented'] and 0 < first_preview['seconds'] <= 15
    assert control.request('confirm_output_preview',
                           configuration_id=first_preview['configuration_id'])['reason'] == 'stale_output_preview'
    saved = profile/'config/display-virtual.json'
    assert not saved.exists()
    capture(desk.session['display'],desk.session['xauthority'],run/'rotation-preview.png',desk.session['host_window'])
    desk.send('key', 'Escape')
    original = wait(lambda: modes(desk, 1920, 800, 0, 1), 'Escape restores both prior secondary settings')
    report_modes(report, original)
    wait(lambda: (w := desk.window(dual.APP)) and w['id'] == floating['id'] and w['fullscreen']
         and not w['layout_pending'] and dual.rect(w) == dual.rect(original[1]),
         'the original fullscreen client commits the reverted layout')
    colors = mixed.sample(desk, 'reverted-fullscreen', [(65, 65), (1855, 735)], [mixed.LEFT, dual.COLOR])
    assert desk.state()['display_preview'] is None and not saved.exists()
    record('Escape restores the upright secondary and the original fullscreen window without saving', pixels=colors)
    wait(lambda: arrangement(original), 'the arrangement follows the output rollback')
    record('the diagram follows applied rotation and rollback while ignoring unsubmitted drafts',
           upright=upright_arrangement, rotated=rotated_arrangement)

    live.choose(desk, 1.25)
    choose(desk, 90)
    desk.control_click('display-settings.json', live.SETTINGS, 'apply')
    left, right = wait(lambda: modes(desk, 1920, 800, 90, 1.25), 'the same explicit edit applies again')
    settled(desk, 90, 1.25)
    report_modes(report, (left, right))
    capture(desk.session['display'], desk.session['xauthority'], run/'display-arrangement-rotated.png',
            desk.session['host_window'])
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
    assert [a['rotation'] for a in queued] == [90, 90, 180, 270, 0]
    assert all(a['scale'] == 1.25 and a['output'] == mixed.SECONDARY for a in queued)
    assert len({a['reply']['configuration_id'] for a in final['events']
                if a.get('reply', {}).get('status') == 'accepted'}) == 7
    record('returning to upright releases the rotated presentation and preserves primary pixels', pixels=colors)

    def preview(rotation, scale):
        activate_window_menu(control, run, settings['id'], desk.send)
        live.choose(desk, scale)
        choose(desk, rotation)
        desk.control_click('display-settings.json', live.SETTINGS, 'apply')
        wait(lambda: live.settings(desk)['ui'].get('confirmation_visible'), 'the actual secondary preview is visible')
        info = desk.state()['display_preview']
        assert info['presented']
        return info['configuration_id']

    def saved_mode(scale, connected=True):
        expected = dict(topology='virtual', connected=connected, scale=scale, rotation=0)
        wait(lambda: helpers.read(saved).get('mode') == expected, 'the intended virtual mode is the only saved mode')
        return saved.read_bytes()

    confirmed = saved_mode(1.25)
    serial = preview(270, 2.0)
    desk.send('windowsize', '--sync', desk.session['host_window'], 1920, 840)
    wait(lambda: modes(desk, 1920, 840, 270, 2.0), 'trial survives an actual host resize')
    assert desk.state()['display_preview']['configuration_id'] == serial
    after = wait(lambda: modes(desk, 1920, 840, 0, 1.25), 'the untouched preview expires after host resize', 20)
    report_modes(report, after)
    assert saved.read_bytes() == confirmed
    record('timeout restores the prior scale and orientation on the latest host canvas')

    preview(90, 2.0)
    reply = control.request('configure_virtual_output_scale', output=mixed.SECONDARY, scale=1.0)
    assert reply['status'] == 'accepted'
    wait(lambda: modes(desk, 1920, 840, 0, 1.0), 'an explicit scale-only update does not retain a trial rotation')
    saved_mode(1.0)
    assert desk.state()['display_preview'] is None
    record('a scale-only update replaces the trial and does not save its rotation')

    preview(90, 1.5)
    assert control.request('set_virtual_secondary_connected', connected=False)['status'] == 'accepted'
    wait(lambda: not desk.state()['virtual_secondary_connected'], 'the secondary actually disconnects during the trial')
    assert desk.state()['display_preview'] is None
    saved_mode(1.0, connected=False)
    assert control.request('set_virtual_secondary_connected', connected=True)['status'] == 'accepted'
    restored = wait(lambda: modes(desk, 1920, 840, 0, 1.0), 'replug uses the last confirmed orientation and scale')
    report_modes(report, restored)
    saved_mode(1.0)
    record('disconnecting during a trial saves the previous secondary mode and replug uses it')

    desk.send('windowsize', '--sync', desk.session['host_window'], 1920, 1200)
    _, right = wait(lambda: modes(desk, 1920, 1200, 0, 1), 'large upright host canvas')
    assert control.request('configure_virtual_output', output=right['name'], rotation=90,
                           scale=1)['status'] == 'accepted'
    wait(lambda: modes(desk, 1920, 1200, 90, 1), 'wide rotated secondary')
    activate_window_menu(control, run, settings['id'], desk.send, operation='move_to_other_display')

    def floating_settings():
        window = desk.window(live.SETTINGS)
        mode = desk.state()['outputs'][1]
        if window and window['x'] >= mode['x'] and not window['layout_pending']:
            assert (window['id'], window['pid']) == (settings['id'], settings['pid'])
            return window

    original = wait(floating_settings, 'original floating Settings moves to the rotated secondary')
    original_size = original['width'], original['height']
    sizes = []
    for width, height, expected_size in ((1280, 1200, original_size),
                                         (1920, 600, (600, original_size[1])),
                                         (1920, 1200, original_size)):
        desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
        left, right = wait(lambda: modes(desk, width, height, 90, 1), 'resized rotated host canvas')
        wait(lambda: (output := live.settings(desk)['model']['output'])['width'] == left['width']
             and output['height'] == left['height'], 'Settings observes both host dimensions')
        wait(lambda: ((window := floating_settings()) and
                      (window['width'], window['height']) == expected_size),
             'Settings fits the secondary work area')
        # Also observe the settled buffer after Settings consumes the new output snapshot.
        time.sleep(0.35)
        window = wait(floating_settings, 'stable floating Settings buffer on the secondary')
        assert (window['width'], window['height']) == expected_size, (window, left, right)
        assert (window['buffer']['width'], window['buffer']['height']) == expected_size, window['buffer']
        sizes.append(dict(primary=left['work_area'], secondary=right['work_area'], window=dual.rect(window)))
    record('floating Settings uses its own rotated output while the primary narrows or shortens', sizes=sizes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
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
             'settings/Displays.qml', 'settings/DisplayArrangement.qml', 'settings/main.py', 'shell/WallpaperWindow.qml')
    sources.update({name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in paths})
    result = dict(passed=False, checks=[], source_sha256=sources)

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        with helpers.launch(run, home, profile, demo=False,
                            extra_args=[*mixed.wallpaper.DUAL, '--profile', args.profile]) as (_, session):
            report = dual.install_probe(base, profile, run)
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                exercise(helpers.Desktop(run, session, control), report, record, profile)
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
