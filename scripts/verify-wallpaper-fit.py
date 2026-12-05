#!/usr/bin/env python3
"""Verify independent wallpaper scaling and preview pixels on a real desktop."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from PIL import Image, ImageDraw

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
DUAL = runpy.run_path(str(ROOT/'scripts/verify-dual-wallpaper.py'))
WALLPAPER = DUAL['wallpaper']
HELPERS = DUAL['helpers']
PRIMARY, SECONDARY = DUAL['PRIMARY'], DUAL['SECONDARY']
DEFAULT = (26, 26, 26)
COLORS = ((214, 46, 70), (53, 167, 99), (58, 101, 226))
OTHER = ((240, 168, 44), (82, 119, 164), (174, 73, 164))
POINTS = ((.15, .5), (.5, .5), (.85, .5), (.5, .18))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def expected(colors, placement):
    if placement == 'fill':
        return [colors[1]]*len(POINTS)
    return [*colors, DEFAULT if placement == 'fit' else colors[1]]


def pattern(path, colors):
    image = Image.new('RGB', (600, 180), colors[1])
    pen = ImageDraw.Draw(image)
    pen.rectangle((0, 0, 130, 179), fill=colors[0])
    pen.rectangle((470, 0, 599, 179), fill=colors[2])
    image.save(path)
    path.chmod(0o600)


def capture_pixels(desk, path, rectangles):
    s = desk.session
    frame = capture(s['display'], s['xauthority'], path, s['host_window'])
    return [[frame.getpixel((round(x+width*nx), round(y+height*ny)))[:3]
             for nx, ny in POINTS] for x, y, width, height in rectangles]


def desktop_pixels(desk, name, left, right):
    DUAL['expose'](desk)
    def painted():
        outputs = {o['name']: o for o in desk.state()['outputs']}
        areas = [(o['x'], o['y'], o['width'], o['height']) for o in (outputs[PRIMARY], outputs[SECONDARY])]
        actual = capture_pixels(desk, desk.run/(name+'.png'), areas)
        return actual if actual == [left, right] else None
    return wait(painted, 'actual desktop pixels for '+name)


def settings_page(desk, target):
    DUAL['select'](desk, target)
    def ready():
        state = ui(desk)
        window = desk.window(WALLPAPER.SETTINGS)
        return (window, state['fit_choice']) if (window and window['active']
                and state.get('selected_output') == target and not state.get('output_popup')
                and state.get('fit_choice', {}).get('enabled')) else None
    return wait(ready, 'active Wallpaper scaling control for '+target)


def ui(desk):
    return WALLPAPER.ui(desk).get('wallpaper', {})


def choose_fit(desk, target, value):
    choices = {'fill': ['Home'], 'fit': ['Home', 'Down'], 'stretch': ['End']}
    window, choice = settings_page(desk, target)
    desk.click(window, choice)
    wait(lambda: ui(desk).get('fit_popup_opened'), 'real Wallpaper scaling popup opens')
    desk.send('key', *choices[value], 'key', 'Return')


def set_fit(desk, target, value):
    choose_fit(desk, target, value)
    return wait(lambda: data if (data := ui(desk)).get('image_fit') == value
                and data.get('visible_fit') == value else None, 'actual Wallpaper scaling changes to '+value)


def preview(desk, name, target, colors, placement):
    def painted():
        view = ui(desk)
        window = desk.window(WALLPAPER.SETTINGS)
        if not view.get('image_ready') or not window or view.get('selected_output') != target:
            return None
        output = next(o for o in desk.state()['outputs'] if o['name'] == target)
        box = view['preview']
        aspect_error = abs(box['width']/box['height'] - output['width']/output['height'])
        assert aspect_error < .005, (box, output)
        offset = window['geometry_offset']
        area = (window['x'] - offset['x'] + box['x'], window['y'] - offset['y'] + box['y'],
                box['width'], box['height'])
        path = desk.run/(name+'.png')
        actual, = capture_pixels(desk, path, [area])
        if actual == expected(colors, placement):
            return dict(colors=actual, screenshot_sha256=digest(path), frame=box)
    return wait(painted, 'Settings preview pixels match '+placement)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='wallpaper-fit-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile = base/'home', base/'profile'
    home.mkdir(mode=0o700)
    lease = SessionProfile(profile)
    try:
        left = profile/'config/wallpaper.png'
        right = left.with_name('wallpaper-output-'+hashlib.sha256(SECONDARY.encode()).hexdigest()+'.png')
        pattern(left, COLORS)
        pattern(right, OTHER)
    finally:
        lease.close()
    left_fit, right_fit = [path.with_suffix('.layout.json') for path in (left, right)]
    image_digests = [digest(path) for path in (left, right)]
    product_sources = ('settings/Wallpaper.qml', 'shell/WallpaperWindow.qml',
                       'ui/Luma/WallpaperImage.qml', 'ui/Luma/qmldir',
                       'scripts/wallpaper.py', 'scripts/profile_record.py')
    harness_sources = ('scripts/verify-wallpaper.py', 'scripts/verify-dual-wallpaper.py',
                       'scripts/verify-wallpaper-fit.py')
    result = dict(passed=False, remote_input=args.remote_input, gpu_validation=False, checks=[])
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]

    def record(name, **evidence):
        result['checks'].append(dict(name=name, **evidence))
        print(name, flush=True)

    def persist(path, mode):
        assert json.loads(path.read_text()) == {'version': 1, 'fit': mode}
        assert path.stat().st_mode & 0o777 == 0o600

    flags = ('--with-virtual-dual-output',)
    if not args.remote_input:
        flags += ('--max-output-size', '3200x2400')
    product, launch = ROOT, HELPERS.launch
    try:
        if args.installed_bundle:
            store, bundle_name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle, launch = HELPERS.installed_launch(store, bundle_name)
            result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
            release_checks = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
        result['sources'] = {path: digest(product/path) for path in product_sources}
        result['sources'].update({path: digest(ROOT/path) for path in harness_sources})

        run = base/'edit'
        with launch(run, home, profile, demo=False, remote=args.remote_input, extra_args=flags) as (_, session):
            if args.installed_bundle:
                release_checks['verify_compositor'](session, product, bundle)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = HELPERS.Desktop(run, session, control, remote)
                    values = desktop_pixels(desk, 'legacy-fill', expected(COLORS, 'fill'), expected(OTHER, 'fill'))
                    assert not left_fit.exists() and not right_fit.exists()
                    record('existing profile images render with Fill and require no migration', pixels=values)

                    set_fit(desk, PRIMARY, 'fit')
                    if args.installed_bundle:
                        release_checks['verify_qt'](desk.window(WALLPAPER.SETTINGS)['pid'], product, 'settings/main.py')
                    painted = preview(desk, 'primary-fit-preview', PRIMARY, COLORS, 'fit')
                    persist(left_fit, 'fit')
                    values = desktop_pixels(desk, 'primary-fit', expected(COLORS, 'fit'), expected(OTHER, 'fill'))
                    assert not right_fit.exists()
                    record('Fit retains the complete primary image and the settings preview shows the same bars',
                           pixels=values, preview=painted)

                    set_fit(desk, SECONDARY, 'stretch')
                    painted = preview(desk, 'secondary-stretch-preview', SECONDARY, OTHER, 'stretch')
                    persist(right_fit, 'stretch')
                    values = desktop_pixels(desk, 'different-modes', expected(COLORS, 'fit'), expected(OTHER, 'stretch'))
                    assert [digest(path) for path in (left, right)] == image_digests
                    record('the secondary image stretches independently without rewriting either image',
                           pixels=values, preview=painted)

                    settings_page(desk, SECONDARY)
                    write_private_json(right_fit, {'version': 1, 'fit': ['invalid']})
                    wait(lambda: 'scaling preference could not be read' in ui(desk).get('message', ''),
                         'malformed mode reports an error in the Wallpaper page')
                    assert ui(desk)['image_fit'] == 'stretch'
                    values = desktop_pixels(desk, 'invalid-setting-retains', expected(COLORS, 'fit'), expected(OTHER, 'stretch'))
                    set_fit(desk, SECONDARY, 'fill')
                    persist(right_fit, 'fill')
                    desktop_pixels(desk, 'repair-fill', expected(COLORS, 'fit'), expected(OTHER, 'fill'))
                    set_fit(desk, SECONDARY, 'stretch')
                    persist(right_fit, 'stretch')
                    record('a malformed mode retains the live image placement and choosing a valid mode repairs it', pixels=values)

                    config = right_fit.parent
                    mode = config.stat().st_mode & 0o777
                    config.chmod(0o500)
                    try:
                        choose_fit(desk, SECONDARY, 'fill')
                        failed = wait(lambda: data if 'scaling preference could not be saved' in
                                      (data := ui(desk)).get('message', '') else None,
                                      'unwritable profile reports a scaling save error')
                        assert failed['visible_fit'] == failed['image_fit'] == 'stretch', failed
                        persist(right_fit, 'stretch')
                        painted = preview(desk, 'failed-save-preview', SECONDARY, OTHER, 'stretch')
                        values = desktop_pixels(desk, 'failed-save-retains', expected(COLORS, 'fit'),
                                                expected(OTHER, 'stretch'))
                        record('a failed save keeps the original choice and both displays unchanged',
                               pixels=values, preview=painted)
                    finally:
                        config.chmod(mode)

                    if not remote:
                        desk.send('windowsize', '--sync', session['host_window'], 1600, 740)
                        wait(lambda: desk.state()['outputs'][0]['width'] == 800, 'actual wider host output')
                        values = desktop_pixels(desk, 'resized-fit', expected(COLORS, 'fit'), expected(OTHER, 'stretch'))
                        record('Fit and Stretch follow real desktop output resize', pixels=values)
                finally:
                    if remote:
                        remote.close(control)

        run = base/'reopened'
        with launch(run, home, profile, demo=False, remote=args.remote_input, extra_args=flags) as (_, session):
            if args.installed_bundle:
                release_checks['verify_compositor'](session, product, bundle)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = HELPERS.Desktop(run, session, control, remote)
                    values = desktop_pixels(desk, 'restored-modes', expected(COLORS, 'fit'), expected(OTHER, 'stretch'))
                    settings_page(desk, PRIMARY)
                    if args.installed_bundle:
                        release_checks['verify_qt'](desk.window(WALLPAPER.SETTINGS)['pid'], product, 'settings/main.py')
                    assert ui(desk)['visible_fit'] == 'fit'
                    settings_page(desk, SECONDARY)
                    assert ui(desk)['visible_fit'] == 'stretch'
                    record('both per-display choices survive a real profile reopen', pixels=values)
                    WALLPAPER.click(desk, 'clear')
                    wait(lambda: not right.exists() and not ui(desk)['fit_choice']['enabled'], 'real Use Default removes the selected image')
                    persist(right_fit, 'stretch')
                    pattern(home/'01-wallpaper.png', OTHER)
                    WALLPAPER.choose_first_image(desk)
                    wait(lambda: right.is_file(), 'real picker imports the replacement')
                    values = desktop_pixels(desk, 'restored-fit-after-import', expected(COLORS, 'fit'), expected(OTHER, 'stretch'))
                    record('Use Default removes the image and the saved scaling applies to the next image', pixels=values)
                finally:
                    if remote:
                        remote.close(control)
        assert before == [path_identity(path) for path in refs]
        if args.installed_bundle:
            assert releases.validate(bundle_name) == (product, bundle)
            result['sealed_after_run'] = True
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
