#!/usr/bin/env python3
"""Measure actual Wayland mode, pixels, density and pointer input across the seam."""
import argparse
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import time

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import DesktopTarget, wait


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('dual_wallpaper_validation', ROOT/'scripts/verify-dual-wallpaper.py')
wallpaper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wallpaper)
dual = wallpaper.dual
helpers = wallpaper.helpers
PRIMARY, SECONDARY = wallpaper.PRIMARY, wallpaper.SECONDARY
LEFT, RIGHT = (36, 74, 127), (26, 100, 64)


def physical(output, dx, dy, window, *, host_x=None):
    scale = output['scale']
    x_origin = output['x'] if host_x is None else host_x
    return (x_origin + round((window['x'] - output['x'] + dx) * scale),
            round((window['y'] - output['y'] + dy) * scale))


def sample(desk, path, targets, expected):
    def match():
        session = desk.session
        image = capture(session['display'], session['xauthority'], desk.run/(path+'.png'), session['host_window'])
        values = [image.getpixel(point) for point in targets]
        return values if values == expected else None
    return wait(match, 'actual host pixels match '+path)


def model(desk, width, height, scale, *, primary_scale=1.0):
    half = width // 2
    left, right = desk.state()['outputs']
    consistent = (dual.rect(left) == [0, 0, math.ceil(half/primary_scale), math.ceil(height/primary_scale)]
                  and left['scale'] == primary_scale
                  and dual.rect(right) == [left['width'], 0, math.ceil(half/scale), math.ceil(height/scale)]
                  and right['scale'] == scale
                  and all((o['physical_width'], o['physical_height']) == (half, height) for o in (left, right)))
    return (left, right) if consistent else None


def wallpaper_ids(desk, outputs):
    # These fixtures divide exactly at every tested scale, with no rotation.
    surfaces = wallpaper.backgrounds(desk)
    if set(surfaces) != {PRIMARY, SECONDARY}:
        return None
    for output in outputs:
        window = surfaces[output['name']]
        if dual.rect(window) != dual.rect(output) or any(
                window['buffer'][axis] != output['physical_' + axis] for axis in ('width', 'height')):
            return None
    return {name: window['id'] for name, window in surfaces.items()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--scale', type=float, choices=(1.25, 1.5, 2.0), default=1.5)
    parser.add_argument('--primary-scale', type=float, choices=(1.0, 1.25, 1.5, 2.0), default=1.0)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--switcher', action='store_true', help='verify the keyboard preview on each output')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if not __debug__:
        parser.error('Assertions required')
    target = DesktopTarget(vars(helpers), args.installed_bundle)
    scale, primary_scale = args.scale, args.primary_scale
    base = ROOT/'.local/verification'/f'mixed-dpi-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    lease = SessionProfile(profile)
    config = Path(lease.environment()['XDG_CONFIG_HOME'])
    wallpaper.write_image(config/'wallpaper.png', LEFT)
    digest = hashlib.sha256(SECONDARY.encode()).hexdigest()
    wallpaper.write_image(config/f'wallpaper-output-{digest}.png', RIGHT)
    if primary_scale != 1.0:
        path = config/'display-virtual.json'
        path.write_text(json.dumps(dict(version=1, mode=dict(topology='virtual', connected=True,
            primary_scale=primary_scale, scale=scale, rotation=0))))
        path.chmod(0o600)
    lease.close()
    sources = dual.workspace.sources(target.root)
    paths = ('scripts/verify-mixed-dpi.py', 'scripts/verify-dual-wallpaper.py', 'scripts/verify-dual-output.py',
             'scripts/verify-wallpaper.py', 'scripts/wallpaper.py', 'scripts/capture.py', 'shell/WallpaperWindow.qml')
    sources.update(target.sources(ROOT/path for path in paths))
    result = dict(passed=False, checks=[], scale=scale, primary_scale=primary_scale, source_sha256=sources)

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        run = base/'native'
        flags = (*wallpaper.DUAL, '--virtual-secondary-scale', str(scale))
        if not target.manifest:
            flags += ('--profile', args.profile)
        with target.launch(run, home, profile, demo=False, extra_args=flags) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            report = dual.install_probe(base, profile, run, session_root=target.root)
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                desk.send('windowsize', '--sync', session['host_window'], 1920, 960)
                first, second = wait(lambda: model(desk, 1920, 960, scale, primary_scale=primary_scale),
                                     'mixed physical and logical Wayland modes')

                backgrounds = wait(lambda: wallpaper_ids(desk, (first, second)),
                                   'each wallpaper matches its logical output and physical buffer')
                colors = sample(desk, 'wallpaper', [(60, 60), (1800, 900)], [LEFT, RIGHT])
                record('different Wayland logical modes fill their respective physical regions', pixels=colors)

                if args.switcher:
                    desk.open_app('Luma Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')
                probe = desk.open_app('Output Probe', dual.APP)
                def report_on(name, ratio):
                    data = helpers.read(report)
                    return data if data.get('window', {}).get('name') == name and data.get('dpr') == ratio else None

                initial = wait(lambda: report_on(PRIMARY, primary_scale), 'real Qt starts with the left scale')
                assert sorted(row['rect'] for row in initial['screens']) == [dual.rect(first), dual.rect(second)]
                assert probe['buffer']['width'] == math.floor(probe['width'] * primary_scale + 0.5)
                desk.send('mousemove', *physical(first, 30, 15, probe), 'mousedown', 1,
                          'sleep', '.12', 'mousemove', 1280, 315, 'mouseup', 1)

                def mapped_buffer(ratio):
                    w = desk.window(dual.APP)
                    if w and (w['buffer']['width'], w['buffer']['height']) == (
                            math.floor(w['width'] * ratio + 0.5), math.floor(w['height'] * ratio + 0.5)):
                        return w

                wait(lambda: report_on(SECONDARY, scale), 'Qt gets actual preferred scale on the right')
                moved = wait(lambda: w if (w := mapped_buffer(scale)) and w['x'] >= second['x'] else None,
                             'right client commits a buffer at its new scale')
                record('crossing the seam updates the real client screen, DPR and buffer', buffer=moved['buffer'])

                dx, dy = helpers.read(report)['content_origin']
                desk.send('mousemove', *physical(second, dx+81, dy+105, moved, host_x=960), 'click', 1)
                position = wait(lambda: helpers.read(report).get('click'), 'real right-output pointer delivery')
                assert all(abs(actual - expected) <= 1 for actual, expected in zip(position, (81, 105), strict=True))
                record('a right-output host pixel click reaches the exact logical client coordinate', click=position)

                desk.send('key', 'F11')
                wait(lambda: (w := mapped_buffer(scale)) and w['fullscreen'] and not w['layout_pending']
                     and dual.rect(w) == dual.rect(second), 'right fullscreen commits at its own scale')
                colors = sample(desk, 'right-fullscreen', [(60, 60), (1900, 942)], [LEFT, dual.COLOR])
                record('right fullscreen fills its physical output while the left retains its own wall pixels', pixels=colors)

                def preview(output, host_x, label):
                    ratio = output['scale']
                    def ready():
                        state = desk.state()
                        for w in state['windows']:
                            if w.get('shell_panel') != 'switcher_preview' or not w['visible'] or not w['buffer']:
                                continue
                            if (abs(2*(w['x']-output['x'])+w['width']-output['width']) <= 1
                                    and abs(2*w['y']+w['height']-output['height']) <= 1
                                    and abs(w['buffer']['width']-w['width']*ratio) <= 1
                                    and abs(w['buffer']['height']-w['height']*ratio) <= 1
                                    and w['id'] in control.request('metrics')['presented_windows']):
                                return w
                    desk.send('keydown', 'Super_L', 'key', 'Tab')
                    try:
                        try:
                            panel = wait(ready, f'{label} centered preview with native buffer at {ratio}x', 5)
                        except AssertionError:
                            (run/f'{label}-state.json').write_text(json.dumps(desk.state()))
                            raise
                        assert desk.window(dual.APP)['active'] and not panel['active']
                        # Canvas artwork may be populated after the first mapped buffer.
                        def painted():
                            frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                            center = host_x + output['physical_width']//2
                            y = output['physical_height']//2
                            # On the red fullscreen probe, ignore an entirely transparent
                            # startup frame, but reject a visible plate with missing icons.
                            if label == 'right' and frame.getpixel((center, y))[:3] == dual.COLOR:
                                return None
                            for side in (-1, 1):
                                x = center + round(side*50*ratio)
                                r = round(32*ratio)
                                lo, hi = frame.crop((x-r,y-r,x+r,y+r)).convert('L').getextrema()
                                if hi-lo <= 60:
                                    if label == 'right':
                                        frame.save(run/'incomplete-preview.png')
                                        raise AssertionError(f'missing icon on visible preview at {x}')
                                    return None
                            return frame
                        wait(painted, f'{label} application artwork rendered', 4).save(run/f'{label}-switcher.png')
                        record(f'{label} preview uses the focused output scale', rect=dual.rect(panel), buffer=panel['buffer'])
                    finally:
                        desk.send('key', 'Escape', 'keyup', 'Super_L')
                    wait(lambda: not desk.state()['switcher']['active'] and desk.window(dual.APP)['active'],
                         'cancel keeps focus on the original client')

                if args.switcher:
                    preview(second, 960, 'right')

                stationary_x, stationary_y = 1090, 450

                def clicked(x, y):
                    position = helpers.read(report).get('click')
                    if position and abs(position[0]-x) <= 1 and abs(position[1]-y) <= 1:
                        return position

                desk.send('mousemove', stationary_x, stationary_y, 'click', 1)
                before = wait(lambda: clicked((stationary_x-960)/scale, stationary_y/scale),
                              'the pointer reaches the original fullscreen frame')
                desk.send('windowsize', '--sync', session['host_window'], 2160, 1020)
                left, right = wait(lambda: model(desk, 2160, 1020, scale, primary_scale=primary_scale),
                                   'mixed modes survive host resize')
                wait(lambda: (w := mapped_buffer(scale)) and w['fullscreen'] and not w['layout_pending']
                     and dual.rect(w) == dual.rect(right), 'fullscreen reflows to the resized right output')
                sample(desk, 'resized-fullscreen', [(60, 60), (2130, 995)], [LEFT, dual.COLOR])
                desk.send('click', 1)
                try:
                    position = wait(lambda: clicked((stationary_x-1080)/scale, stationary_y/scale),
                                    'a stationary host cursor hits the same fullscreen client after crossing the new seam', 3)
                except AssertionError:
                    result['stationary_click'] = dict(before=before, after=helpers.read(report).get('click'))
                    raise
                record('the first click under a stationary host cursor uses the new display geometry',
                       before=before, after=position, host=[stationary_x,stationary_y])
                desk.send('key', 'F11')
                floating = wait(lambda: w if (w := mapped_buffer(scale)) and not w['fullscreen']
                                and not w['layout_pending'] and w['x'] == moved['x'] + right['x'] - second['x'] else None,
                                'unfullscreen restores the translated logical right window')
                wait(lambda: wallpaper_ids(desk, (left, right)) == backgrounds,
                     'both original wallpapers follow their outputs after resize and unfullscreen')
                record('host resize keeps both scales and restores the original position relative to the right output',
                       rect=dual.rect(floating))

                desk.send('mousemove', *physical(right, 30, 15, floating, host_x=1080), 'mousedown', 1,
                          'sleep', '.12', 'mousemove', 420, 340, 'mouseup', 1)
                wait(lambda: report_on(PRIMARY, primary_scale), 'moving back delivers the original left DPR')
                returned = wait(lambda: w if (w := mapped_buffer(primary_scale))
                                and w['x'] + w['width'] < left['width'] else None, 'actual restored left buffer')
                assert returned['id'] == moved['id']
                record('dragging back restores the same client surface to its original left scale', buffer=returned['buffer'])
                if args.switcher:
                    preview(left, 0, 'left')
        target.check_seal(result)
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
