#!/usr/bin/env python3
"""Exercise rounded, independently selectable material on the actual Dock."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
menu = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))
helpers, placement = menu['helpers'], menu['placement']
SETTINGS, LEFT, RIGHT = (menu[name] for name in ('SETTINGS', 'LEFT', 'RIGHT'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, launch = ROOT, helpers.launch
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle, launch = helpers.installed_launch(store, name)
    directory = ROOT/'.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='dock-material-', dir=directory))
    print(base, flush=True)
    home, profile, run = base/'home', base/'profile', base/'live'
    home.mkdir(mode=0o700)
    target = profile/'config/wallpaper.png'
    preference = profile/'config/luma/appearance.json'
    inputs = ['crates/luma-compositor/src/winit/render.rs',
              'crates/luma-compositor/src/winit/render/backdrop.rs',
              'crates/luma-compositor/src/winit/render/backdrop_blur.frag',
              'crates/luma-compositor/src/frame_trace.rs', 'crates/luma-compositor/src/winit.rs',
              'crates/luma-compositor/src/state.rs', 'crates/luma-compositor/src/control.rs',
              'scripts/appearance.py', 'scripts/appearance_preferences.py',
              'shell/main.py', 'shell/TopPanel.qml', 'shell/Shell.qml', 'settings/Displays.qml',
              'ui/tokens.json', 'scripts/verify-dock-material.py', 'scripts/verify-menu-bar-material.py']
    tokens = helpers.read(product/'ui/tokens.json')
    normal = {name: tuple(bytes.fromhex(tokens['colors']['light'][name][1:])) for name in ('dock', 'header')}
    contrast = {name: tuple(bytes.fromhex(tokens['highContrastColors']['light'][name][1:]))
                for name in ('dock', 'header')}
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(path) for path in reference]
    result = dict(passed=False, remote_input=args.remote_input, checks=[],
                  source_sha256={path: hashlib.sha256(((ROOT if path.startswith('scripts/verify-') else product)/
                                                       path).read_bytes()).hexdigest() for path in inputs})
    if args.installed_bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    def exercise(desk, remote):
        session = desk.session

        def shot(label):
            return capture(session['display'], session['xauthority'], run/(label+'.png'), session['host_window'])

        def output():
            return desk.state()['outputs'][0]

        def dock():
            return next((w for w in desk.state()['windows'] if w['shell_panel'] == 'dock' and w['buffer']), None)

        def dock_rect():
            scale = output()['scale']
            w = dock()
            return tuple(round(w[key]*scale) for key in ('x', 'y', 'width', 'height'))

        def points(name, test, *, panel=False):
            def sample():
                x, y, width, _ = dock_rect()
                scale = output()['scale']
                image = shot(name)
                row = round(14*scale) if panel else y+round(8*scale)
                row_pixels = [image.getpixel((x+width//2+offset, row)) for offset in (-65, -3, 3, 65)]
                values = row_pixels if panel else row_pixels + [image.getpixel((x+3, y+3)),
                                                               image.getpixel((x+width-4, y+3))]
                return values
            try:
                return wait(lambda: values if test(values := sample()) else None, name)
            except AssertionError as error:
                raise AssertionError(f'{error}, observed {sample()}') from error

        def gradient(values, reversed=False):
            a, l, r, b = [color[0] for color in values[:4]]
            if reversed:
                a, l, r, b = b, r, l, a
            return a < l < r < b and b-a >= 32

        def click(name):
            if name == 'appearance':
                desk.control_click('display-settings.json', SETTINGS, name)
                return

            def ready():
                view = helpers.read(run/'display-settings.json').get('ui', {})
                window = desk.window(SETTINGS)
                if (window and view.get('section') == 'appearance' and view.get('native_focused')
                        and not view.get('scrolling') and view.get(name, {}).get('enabled')):
                    return window, view

            for _ in range(24):
                window, view = wait(ready, 'Settings control geometry settles')
                box, viewport = view[name], view['viewport']
                x = box['x'] + box['width']/2
                y = box['y'] + box['height']/2
                if viewport['x'] <= x < viewport['x'] + viewport['width']:
                    if viewport['y'] <= y < viewport['y'] + viewport['height']:
                        desk.click(window, box)
                        return
                offset = window['geometry_offset']
                scale = output()['scale']
                desk.send('mousemove', round((window['x'] - offset['x'] + viewport['x'] + viewport['width']/2)*scale),
                          round((window['y'] - offset['y'] + viewport['y'] + viewport['height']/2)*scale),
                          'click', 4 if y < viewport['y'] else 5)
                wait(lambda: helpers.read(run/'display-settings.json')['ui']['content_y'] != view['content_y'],
                     'the recorded wheel input scrolls the Appearance viewport')
            raise AssertionError(f'Settings control is outside the viewport: {name}')

        def note():
            return next((w for w in desk.state()['windows'] if w['pid'] == session['demo_pid']
                         and w['mapped'] and w['buffer']), None)

        def reset_trace():
            assert desk.control.request('trace_frames', enabled=True)['status'] == 'accepted'

        def filter_samples():
            return [frame['backdrop_filters']
                    for frame in desk.control.request('metrics')['frame_trace']['samples']
                    if 'backdrop_filters' in frame]

        menu['wallpaper'](target, LEFT, RIGHT)
        wait(dock, 'actual Dock surface')
        points('solid-default', lambda p: p[:4] == [normal['dock']]*4 and p[4:] == [LEFT, RIGHT])
        denied = desk.control.request('set_dock_material', radius=tokens['radius']['dock'])
        assert denied['status'] == 'rejected' and denied['reason'] == 'shell_registration_required'
        record('opaque default and transparent corners retain their original pixels')

        desk.open_app('System Settings', SETTINGS)
        click('appearance')
        click('dock_material_control')
        wait(lambda: helpers.read(preference).get('translucent_dock') is True, 'Dock preference is saved')
        initial = points('dock-only', lambda p: gradient(p) and p[4:] == [LEFT, RIGHT])
        points('bar-stays-solid', lambda p: p == [normal['header']]*4, panel=True)
        record('Dock blurs through the real wallpaper and clips both corners without changing the menu bar',
               pixels=initial)

        click('material_control')
        points('both-bar', gradient, panel=True)
        points('both-dock', lambda p: p == initial)
        record('both materials render independently in the same frame')

        window = wait(note, 'real Notes window')
        activate_window_menu(desk.control, run, window['id'], desk.send)
        frame = wait(lambda: helpers.read(run/'qt-ime.json').get('chrome', {}).get('chrome', {}).get('drag'),
                     'native Notes titlebar')
        reset_trace()
        expected = {'refreshed': 0, 'reused': 2, 'direct_layers': 0}
        desk.send('key', 'Right', 'sleep', .12, 'key', 'Right')
        wait(lambda: expected in filter_samples(), 'both shell filters finish warming')
        before_reuse = points('cache-before', gradient)
        reset_trace()
        for key in ('a', 'b', 'c'):
            desk.send('key', key, 'sleep', .10)
        wait(lambda: (run/'input.txt').read_text() == 'abc', 'real Notes repaints its text')
        reused = wait(lambda: count if (count := filter_samples().count(expected)) >= 3 else None,
                      'three Notes redraws reuse both static shell filters')
        points('cache-after', lambda p: p == before_reuse)
        record('unrelated Notes repaint repeatedly reuses the same two filtered layers',
               matching_frames=reused, counts=expected)

        window = note()
        y = dock()['y']
        dy = y-window['height']-window['y']
        scale = output()['scale']
        point = (round((dock()['x']+58)*scale), round((y+4)*scale))
        background = shot('before-window').getpixel(point)
        placement['drag'](desk, frame, 0, dy, window=window)
        wait(lambda: note()['y']+note()['height'] == y, 'Notes reaches the Dock edge')
        changed = wait(lambda: value if (value := shot('window-backdrop').getpixel(point))[0] > background[0]+9 else None,
                       'visible Notes contributes through the edge of the rounded Dock')
        placement['drag'](desk, frame, 0, -dy, window=note())
        wait(lambda: note()['y'] == window['y'], 'Notes leaves the Dock sampling region')
        wait(lambda: shot('window-retired').getpixel(point) == background, 'moved Notes leaves no backdrop residue')
        record('moving Notes into and away from the Dock edge updates the surrounding sample',
               previous=background, adjacent=changed)

        reset_trace()
        menu['wallpaper'](target, RIGHT, LEFT)
        points('wallpaper-dock', lambda p: gradient(p, True) and p[4:] == [RIGHT, LEFT])
        points('wallpaper-bar', lambda p: gradient(p, True), panel=True)
        direct = wait(lambda: next((row for row in filter_samples() if row['direct_layers'] == 2), None),
                      'the changed wallpaper goes through both current filters directly')
        desk.send('key', 'Right', 'sleep', .12, 'key', 'Right')
        restored = wait(lambda: next((row for row in filter_samples() if row['refreshed'] == 2), None),
                        'both sampled layers rebuilt after the wallpaper changed')
        record('changed wallpaper bypasses the old filtered pixels and subsequent redraw rebuilds the cache',
               changed=direct, settled=restored)
        record('both sampling buffers retire their pixels when the wallpaper changes')

        settings = desk.window(SETTINGS)
        activate_window_menu(desk.control, run, settings['id'], desk.send)
        click('dark')
        dark_dock = points('dark-dock', lambda p: gradient(p, True) and max(c[0] for c in p[:4]) < 115)
        dark_menu = points('dark-bar', lambda p: gradient(p, True) and max(c[0] for c in p) < 115, panel=True)
        click('light')
        points('light-dock', lambda p: gradient(p, True) and min(c[0] for c in p[:4]) > 160)
        points('light-bar', lambda p: gradient(p, True) and min(c[0] for c in p) > 160, panel=True)
        record('switching light and dark changes the tint while preserving both underlying gradients',
               dark_dock=dark_dock, dark_menu=dark_menu)
        click('contrast_control')
        points('solid-dock-contrast', lambda p: p[:4] == [contrast['dock']]*4 and p[4:] == [RIGHT, LEFT])
        points('solid-bar-contrast', lambda p: p == [contrast['header']]*4, panel=True)
        assert all(helpers.read(preference)[key] is True for key in ('translucent_dock', 'translucent_menu_bar'))
        click('contrast_control')
        points('contrast-restores-dock', lambda p: gradient(p, True))
        points('contrast-restores-bar', lambda p: gradient(p, True), panel=True)
        record('Increase contrast clears both materials while preserving the two preferences')

        if remote:
            remote.configure_output(1440, 960, 1.5)
            wait(lambda: output()['scale'] == 1.5, 'RFB output changes to 1.5×')
            rendered = points('fractional', lambda p: gradient(p, True) and p[4:] == [RIGHT, LEFT])
            x, y, width, height = dock_rect()
            strip = menu['remote_strip'](remote, x, width, height, y=y)
            strip.save(run/'decoded-rfb.png')
            decoded = [strip.getpixel((width//2+offset, 12)) for offset in (-65, -3, 3, 65)]
            decoded.extend([strip.getpixel((3, 3)), strip.getpixel((width-4, 3))])
            assert rendered == decoded, (rendered, decoded)
            record('authenticated RFB at 1.5× decodes the same rounded Dock pixels', pixels=decoded)
        else:
            restarted = helpers.command(run, 'restart-shell', session_root=product)
            assert restarted.returncode == 0, restarted.stderr
            wait(lambda: (live := helpers.read(run/'session.json')).get('shell_status') == 'running'
                 and live['shell_pid'] != session['shell_pid'], 'fresh Shell renders the Dock')
            points('restarted-dock', lambda p: gradient(p, True) and p[4:] == [RIGHT, LEFT])
            points('restarted-bar', lambda p: gradient(p, True), panel=True)
            record('replacement Shell restores both materials from saved preferences')

        click('dock_material_control')
        points('dock-disabled', lambda p: p[:4] == [normal['dock']]*4 and p[4:] == [RIGHT, LEFT])
        points('bar-stays-translucent', lambda p: gradient(p, True), panel=True)
        saved = helpers.read(preference)
        assert not saved.get('translucent_dock', False) and saved['translucent_menu_bar']
        record('disabling Dock material clears its effect and preserves the menu bar material')

    try:
        with launch(run, home, profile, remote=args.remote_input) as (process, live):
            result['core_sha256'] = live['compositor_build']['sha256']
            if args.installed_bundle:
                runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_compositor'](live, product, bundle)
            with ControlClient(live['runtime']) as control:
                remote = RemoteInput(live, run, control) if args.remote_input else None
                try:
                    exercise(helpers.Desktop(run, live, control, remote), remote)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0
        if args.installed_bundle:
            assert releases.validate(name)[1] == bundle
            result['sealed_after_run'] = True
        assert [path_identity(path) for path in reference] == identities
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
