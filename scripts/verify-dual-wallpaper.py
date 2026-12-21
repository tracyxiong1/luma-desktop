#!/usr/bin/env python3
"""Verify independent, persistent wallpaper images on real virtual outputs."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

from PIL import Image

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import wait
from validation_wallpaper import ASSET, filled, near


ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT/'scripts'/f'verify-{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wallpaper = load('wallpaper')
dual = load('dual-output')
helpers = wallpaper.helpers
PRIMARY, SECONDARY = 'winit', 'winit-right'
LEFT_OLD, LEFT_NEW, RIGHT = (44, 80, 124), (43, 114, 83), (166, 72, 106)
DUAL = ('--with-virtual-dual-output', '--max-output-size', '3200x2400')


def backgrounds(desk):
    return {w['title'].removeprefix('Luma Desktop Background: '): w
            for w in desk.state()['windows'] if w.get('shell_panel') == 'wallpaper'
            and w['mapped'] and w['buffer']}


def shown(desk):
    return wallpaper.workspace.model(desk)['desktop_shown']


def expose(desk):
    if not shown(desk):
        wallpaper.key(desk, 'd')
        wait(lambda: shown(desk), 'real Show Desktop')


def select(desk, name):
    wallpaper.settings_page(desk)
    def state():
        return wallpaper.ui(desk).get('wallpaper', {})
    output = wait(lambda: data if (data := state()).get('output_names') == [PRIMARY, SECONDARY] else None,
                  'actual Wallpaper display selector lists both outputs')
    if output['selected_output'] != name:
        desk.click(desk.window(wallpaper.SETTINGS), output['output_choice'])
        wait(lambda: state().get('output_popup'), 'actual Wallpaper display selector opens')
        desk.send('key', 'Home' if name == PRIMARY else 'End', 'key', 'Return')
        wait(lambda: state().get('selected_output') == name, 'actual Wallpaper selector changes display')


def pixels(desk, filename, expected):
    def sample():
        session = desk.session
        image = capture(session['display'], session['xauthority'], desk.run/(filename+'.png'), session['host_window'])
        values = []
        for o, color in zip(desk.state()['outputs'], expected, strict=True):
            point = o['width']//2, o['height']//2
            actual = image.getpixel((o['x'] + point[0], o['y'] + point[1]))
            if color is None or isinstance(color, Path):
                reference = filled((o['width'], o['height']), color or ASSET)
                if not near(actual, reference.getpixel(point)):
                    return None
            elif actual != color:
                return None
            values.append(actual)
        return values
    return wait(sample, 'actual per-output wallpaper pixels match '+filename)


def write_image(path, rgb, **options):
    Image.new('RGB', (300, 180), rgb).save(path, **options)
    path.chmod(0o600)


def main():
    base = ROOT/'.local/verification'/f'dual-wallpaper-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    lease = SessionProfile(profile)
    config = Path(lease.environment()['XDG_CONFIG_HOME'])
    left = config/'wallpaper.png'
    right = config/f'wallpaper-output-{hashlib.sha256(SECONDARY.encode()).hexdigest()}.png'
    write_image(left, LEFT_OLD)
    lease.close()
    source = home/'selection.webp'
    write_image(source, RIGHT, lossless=True)
    sources = wallpaper.workspace.sources()
    paths = ('scripts/verify-dual-wallpaper.py', 'scripts/verify-dual-output.py', 'scripts/verify-wallpaper.py',
             'scripts/wallpaper.py', 'scripts/wallpaper_import.py', 'scripts/raster_image.py',
             'scripts/capture.py', 'shell/WallpaperWindow.qml', 'settings/Wallpaper.qml', 'settings/main.py',
             'settings/Displays.qml', 'scripts/validation_wallpaper.py', 'ui/Luma/WallpaperImage.qml',
             str(ASSET.relative_to(ROOT)), 'ui/wallpapers/tide.png')
    sources.update({path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in paths})
    result = dict(passed=False, checks=[], core_builds=[], source_sha256=sources)

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        run = base/'native'
        with helpers.launch(run, home, profile, extra_args=DUAL) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                expose(desk)
                sample = pixels(desk, 'legacy-primary', (LEFT_OLD, None))
                assert set(backgrounds(desk)) == {PRIMARY, SECONDARY}
                record('a saved single-display image remains the left primary wallpaper on dual startup', pixels=sample)

                initial = left.read_bytes()
                select(desk, SECONDARY)
                wallpaper.choose_first_image(desk)
                wait(lambda: right.is_file() and SECONDARY in backgrounds(desk), 'right wallpaper maps after actual import')
                assert right.stat().st_mode & 0o777 == 0o600 and left.read_bytes() == initial
                expose(desk)
                sample = pixels(desk, 'independent-right', (LEFT_OLD, RIGHT))
                right_copy = right.read_bytes()
                record('real Settings imports a WebP on the right independently of the configured left image', pixels=sample)

                write_image(source, LEFT_NEW, lossless=True)
                select(desk, PRIMARY)
                wallpaper.choose_first_image(desk)
                wait(lambda: left.read_bytes() != initial, 'the actual primary import replaces just the left copy')
                expose(desk)
                sample = pixels(desk, 'independent-left', (LEFT_NEW, RIGHT))
                left_copy = left.read_bytes()
                assert right.read_bytes() == right_copy
                record('the selector switches back to the left image without rewriting the right copy', pixels=sample)

                source.write_bytes(b'not an image')
                select(desk, SECONDARY)
                wallpaper.choose_first_image(desk)
                wait(lambda: 'Choose a supported' in wallpaper.ui(desk)['wallpaper']['message'],
                     'malformed image error stays with the actual right selection')
                assert right.read_bytes() == right_copy and left.read_bytes() == left_copy
                source.unlink()
                expose(desk)
                original = {name: w['id'] for name, w in backgrounds(desk).items()}
                desk.send('windowsize', '--sync', session['host_window'], 1600, 720)
                wait(lambda: set(backgrounds(desk)) == {PRIMARY, SECONDARY}
                     and all(dual.rect(w) == ([0 if name == PRIMARY else 800, 0, 800, 720])
                             and w['buffer']['width'] == 800 and w['buffer']['height'] == 720
                             for name,w in backgrounds(desk).items()), 'both wallpaper buffers follow their own resized output')
                assert {name: w['id'] for name, w in backgrounds(desk).items()} == original
                sample = pixels(desk, 'reshaped', (LEFT_NEW, RIGHT))
                record('a bad import preserves both wallpapers and host resize keeps both existing surfaces', pixels=sample)

                dual.install_probe(base, profile, run)
                probe = desk.open_app('Output Probe', dual.APP)
                dual.drag(desk, probe, 1250, 250)
                wait(lambda: (w := desk.window(dual.APP)) and w['x'] >= 800, 'actual probe moves to the right')
                desk.send('key', 'F11')
                wait(lambda: (w := desk.window(dual.APP)) and w['fullscreen'] and not w['layout_pending']
                     and w['x'] == 800, 'actual right fullscreen client')
                def presented():
                    ids = control.request('metrics')['presented_windows']
                    return original[PRIMARY] in ids and original[SECONDARY] not in ids
                wait(presented, 'right fullscreen suppresses the right wallpaper only')
                record('fullscreen on the right leaves the left wallpaper in the presented frame')

        run = base/'single-output'
        with helpers.launch(run, home, profile, demo=False) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                sample = pixels(desk, 'single-output', (LEFT_NEW,))
                assert set(backgrounds(desk)) == {PRIMARY}
                assert right.read_bytes() == right_copy
                record('reopening with one output shows the primary image and retains the secondary copy', pixels=sample)

        run = base/'reopened'
        with helpers.launch(run, home, profile, extra_args=DUAL, demo=False) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                # Attach after the Shell has remapped both wallpapers, before
                # sending any application or window-management input.
                desk = helpers.Desktop(run, session, control)
                sample = pixels(desk, 'reopened-outputs', (LEFT_NEW, RIGHT))
                assert not source.exists() and left.read_bytes() == left_copy and right.read_bytes() == right_copy
                record('reopening the same profile restores both copies after the local source is gone', pixels=sample)

                select(desk, SECONDARY)
                original = {name: window['id'] for name, window in backgrounds(desk).items()}
                wallpaper.click(desk, 'clear')
                wait(lambda: not right.exists() and wallpaper.ui(desk)['wallpaper']['using_default'],
                     'actual Use Default switches just the right wallpaper source')
                assert left.read_bytes() == left_copy
                expose(desk)
                sample = pixels(desk, 'right-default', (LEFT_NEW, None))
                assert {name: window['id'] for name, window in backgrounds(desk).items()} == original
                record('Use Default resets only the selected right output', pixels=sample)
                select(desk, SECONDARY)
                wallpaper.click(desk, 'tide')
                wait(right.is_file, 'Tide is stored on the right output')
                expose(desk)
                sample = pixels(desk, 'right-tide', (LEFT_NEW, ROOT/'ui/wallpapers/tide.png'))
                assert left.read_bytes() == left_copy
                assert {name: window['id'] for name, window in backgrounds(desk).items()} == original
                record('Tide replaces only the secondary background in place', pixels=sample)
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
