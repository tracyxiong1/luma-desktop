#!/usr/bin/env python3
"""Measure actual Wayland mode, pixels, density and pointer input across the seam."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import wait


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('dual_wallpaper_validation', ROOT/'scripts/verify-dual-wallpaper.py')
wallpaper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wallpaper)
dual = wallpaper.dual
helpers = wallpaper.helpers
PRIMARY, SECONDARY = wallpaper.PRIMARY, wallpaper.SECONDARY
LEFT, RIGHT = (36, 74, 127), (26, 100, 64)


def physical(output, dx, dy, window):
    scale = output['scale']
    x_origin = 0 if output['primary'] else output['x']
    return (x_origin + round((window['x'] - output['x'] + dx) * scale),
            round((window['y'] - output['y'] + dy) * scale))


def sample(desk, path, targets, expected):
    def match():
        session = desk.session
        image = capture(session['display'], session['xauthority'], desk.run/(path+'.png'), session['host_window'])
        values = [image.getpixel(point) for point in targets]
        return values if values == expected else None
    return wait(match, 'actual host pixels match '+path)


def model(desk, width, height, scale):
    half = width // 2
    left, right = desk.state()['outputs']
    consistent = (dual.rect(left) == [0, 0, half, height] and left['scale'] == 1.0
                  and dual.rect(right) == [half, 0, round(half/scale), round(height/scale)]
                  and right['scale'] == scale
                  and all((o['physical_width'], o['physical_height']) == (half, height) for o in (left, right)))
    return (left, right) if consistent else None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--scale', type=float, choices=(1.25, 1.5, 2.0), default=1.5)
    scale = parser.parse_args().scale
    base = ROOT/'.local/verification'/f'mixed-dpi-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    lease = SessionProfile(profile)
    config = Path(lease.environment()['XDG_CONFIG_HOME'])
    wallpaper.write_image(config/'wallpaper.png', LEFT)
    digest = hashlib.sha256(SECONDARY.encode()).hexdigest()
    wallpaper.write_image(config/f'wallpaper-output-{digest}.png', RIGHT)
    lease.close()
    sources = dual.workspace.sources()
    paths = ('scripts/verify-mixed-dpi.py', 'scripts/verify-dual-wallpaper.py', 'scripts/verify-dual-output.py',
             'scripts/verify-wallpaper.py', 'scripts/wallpaper.py', 'scripts/capture.py', 'shell/WallpaperWindow.qml')
    sources.update({path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in paths})
    result = dict(passed=False, checks=[], scale=scale, source_sha256=sources)

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        run = base/'native'
        args = (*wallpaper.DUAL, '--virtual-secondary-scale', str(scale))
        with helpers.launch(run, home, profile, demo=False, extra_args=args) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            report = dual.install_probe(base, profile, run)
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                desk.send('windowsize', '--sync', session['host_window'], 1920, 960)
                first, second = wait(lambda: model(desk, 1920, 960, scale), 'mixed physical and logical Wayland modes')

                def background_buffers():
                    surfaces = wallpaper.backgrounds(desk)
                    return set(surfaces) == {PRIMARY, SECONDARY} and all(
                        (w['buffer']['width'], w['buffer']['height']) == (960,960) for w in surfaces.values())

                wait(background_buffers, 'independent wallpaper buffers in both physical regions')
                colors = sample(desk, 'wallpaper', [(60, 60), (1800, 900)], [LEFT, RIGHT])
                record('different Wayland logical modes fill their respective physical regions', pixels=colors)

                probe = desk.open_app('Output Probe', dual.APP)
                def report_on(name, ratio):
                    data = helpers.read(report)
                    return data if data.get('window', {}).get('name') == name and data.get('dpr') == ratio else None

                initial = wait(lambda: report_on(PRIMARY, 1.0), 'real Qt starts with the left scale')
                assert sorted(row['rect'] for row in initial['screens']) == [dual.rect(first), dual.rect(second)]
                assert probe['buffer']['width'] == probe['width']
                dual.drag(desk, probe, 1280, 315)

                def mapped_buffer(ratio):
                    w = desk.window(dual.APP)
                    if w and (w['buffer']['width'], w['buffer']['height']) == (
                            round(w['width'] * ratio), round(w['height'] * ratio)):
                        return w

                wait(lambda: report_on(SECONDARY, scale), 'Qt gets actual preferred scale on the right')
                moved = wait(lambda: w if (w := mapped_buffer(scale)) and w['x'] >= second['x'] else None,
                             'right client commits a buffer at its new scale')
                record('crossing the seam updates the real client screen, DPR and buffer', buffer=moved['buffer'])

                desk.send('mousemove', *physical(second, 81, 105, moved), 'click', 1)
                position = wait(lambda: helpers.read(report).get('click'), 'real right-output pointer delivery')
                assert all(abs(actual - expected) <= 1 for actual, expected in zip(position, (81, 105), strict=True))
                record('a right-output host pixel click reaches the exact logical client coordinate', click=position)

                desk.send('key', 'F11')
                wait(lambda: (w := mapped_buffer(scale)) and w['fullscreen'] and not w['layout_pending']
                     and dual.rect(w) == dual.rect(second), 'right fullscreen commits at its own scale')
                colors = sample(desk, 'right-fullscreen', [(60, 60), (1900, 942)], [LEFT, dual.COLOR])
                record('right fullscreen fills its physical output while the left retains its own wall pixels', pixels=colors)

                desk.send('windowsize', '--sync', session['host_window'], 2160, 1020)
                left, right = wait(lambda: model(desk, 2160, 1020, scale), 'mixed modes survive host resize')
                wait(lambda: (w := mapped_buffer(scale)) and w['fullscreen'] and not w['layout_pending']
                     and dual.rect(w) == dual.rect(right), 'fullscreen reflows to the resized right output')
                sample(desk, 'resized-fullscreen', [(60, 60), (2130, 995)], [LEFT, dual.COLOR])
                desk.send('key', 'F11')
                floating = wait(lambda: w if (w := mapped_buffer(scale)) and not w['fullscreen']
                                and not w['layout_pending'] and w['x'] == moved['x'] + 120 else None,
                                'unfullscreen restores the translated logical right window')
                record('host resize keeps both scales and restores the original position relative to the right output',
                       rect=dual.rect(floating))

                desk.send('mousemove', *physical(right, 30, 15, floating), 'mousedown', 1,
                          'sleep', '.12', 'mousemove', 420, 340, 'mouseup', 1)
                wait(lambda: report_on(PRIMARY, 1.0), 'moving back delivers the original left DPR')
                returned = wait(lambda: w if (w := mapped_buffer(1.0))
                                and w['x'] + w['width'] < left['width'] else None, 'actual restored left buffer')
                assert returned['id'] == moved['id']
                record('dragging back restores the same client surface to its 1x buffer', buffer=returned['buffer'])
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
