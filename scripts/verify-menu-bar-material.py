#!/usr/bin/env python3
"""Sample the real menu bar above a wallpaper and a moving Wayland window."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import struct
import tempfile

from PIL import Image, ImageDraw

from capture import capture
from session_profile import SessionProfile
from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
placement = runpy.run_path(str(ROOT/'scripts/verify-window-placement.py'))
helpers = placement['helpers']
SETTINGS = 'org.luma.Settings'
LEFT = (25, 65, 245)
RIGHT = (245, 65, 25)


def wallpaper(destination, left, right):
    image = Image.new('RGB', (1280, 800), left)
    ImageDraw.Draw(image).rectangle((640, 0, 1279, 799), fill=right)
    temporary = destination.with_suffix('.next')
    image.save(temporary, format='PNG')
    temporary.chmod(0o600)
    os.replace(temporary, destination)


def remote_strip(remote, x, width, height, *, y=0):
    pixel_format = struct.pack('!BBBBHHHBBBxxx', 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
    remote.send(b'\x00'*4 + pixel_format, 'request little-endian true color')
    remote.send(struct.pack('!BBHi', 2, 0, 1, 0), 'request raw RFB encoding')
    remote.send(struct.pack('!BBHHHH', 3, 0, x, y, width, height), 'request the backdrop pixels')
    kind, _, count = struct.unpack('!BBH', remote.socket.receive(4))
    assert kind == 0 and count > 0
    image = Image.new('RGB', (width, height))
    coverage = Image.new('1', image.size)
    for _ in range(count):
        left, top, w, h, encoding = struct.unpack('!HHHHi', remote.socket.receive(12))
        assert encoding == 0 and 0 < left+w <= 3200 and 0 < top+h <= 2400, (left, top, w, h, encoding)
        pixels = remote.socket.receive(w*h*4)
        destination = max(left, x), max(top, y), min(left+w, x+width), min(top+h, y+height)
        if destination[0] < destination[2] and destination[1] < destination[3]:
            tile = Image.frombytes('RGB', (w, h), pixels, 'raw', 'BGRX')
            bounds = (destination[0]-left, destination[1]-top, destination[2]-left, destination[3]-top)
            local = (destination[0]-x, destination[1]-y, destination[2]-x, destination[3]-y)
            image.paste(tile.crop(bounds), local[:2])
            coverage.paste(1, local)
    assert coverage.getextrema() == (1, 1), 'RFB update did not cover the requested strip'
    return image


def check_capsule(frame):
    # The 32 x 24 system highlight has semicircular ends. Sample both
    # sides of the arc on flat wallpaper, away from the star and text.
    for y in (4, 23):
        for outside, corner, rim in ((11, 15, 17), (44, 40, 38)):
            background, clear, edge = [frame.getpixel((x, y))[0] for x in (outside, corner, rim)]
            assert abs(clear - background) <= 2 and edge - clear >= 12, (corner, y, background, clear, edge)


def check_reflection(frame):
    # Stay inside the rim and outside the star on both sides of its center.
    upper, face, lower = [frame.getpixel((28, y))[:3] for y in (3, 5, 24)]
    assert all(a - b >= 6 and b - c >= 6 for a, b, c in zip(upper, face, lower)), (upper, face, lower)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    parent = ROOT/'.local/verification'
    parent.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='menu-bar-material-', dir=parent))
    print(base, flush=True)
    home, profile = base/'home', base/'profile'
    home.mkdir(mode=0o700)
    # A pre-existing profile without appearance preferences must retain its
    # solid surfaces. Fresh profile defaults are checked by verify-dock-defaults.
    SessionProfile(profile).close()
    target = profile/'config/wallpaper.png'
    preference = profile/'config/luma/appearance.json'
    inputs = ['crates/luma-compositor/src/winit/render.rs',
              'crates/luma-compositor/src/winit/render/backdrop.rs',
              'crates/luma-compositor/src/winit/render/backdrop_blur.frag',
              'crates/luma-compositor/src/state.rs', 'crates/luma-compositor/src/control.rs',
              'scripts/appearance.py', 'scripts/appearance_preferences.py',
              'shell/main.py', 'shell/TopPanel.qml', 'settings/Displays.qml', 'ui/tokens.json',
              'scripts/verify-menu-bar-material.py']
    tokens = helpers.read(ROOT/'ui/tokens.json')
    header = tuple(bytes.fromhex(tokens['colors']['light']['header'][1:]))
    contrast_header = tuple(bytes.fromhex(tokens['highContrastColors']['light']['header'][1:]))
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(path) for path in reference]
    result = dict(passed=False, build_profile=args.profile, remote_input=args.remote_input, checks=[],
                  source_sha256={path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in inputs})

    def record(name, **values):
        result['checks'].append(dict(name=name, **values))
        print(name, flush=True)

    def exercise(desk, remote):
        session, run = desk.session, desk.run

        def shot(name):
            return capture(session['display'], session['xauthority'], run/(name+'.png'), session['host_window'])

        def sampled(name, valid):
            def matches():
                image = shot(name)
                pixels = [image.getpixel((image.width//2 + dx, round(14*scale())))
                          for dx in (-65, -3, 3, 65)]
                return pixels if valid(pixels) else None
            try:
                return wait(matches, name)
            except AssertionError as error:
                image = shot(name)
                pixels = [image.getpixel((image.width//2 + dx, round(14*scale())))
                          for dx in (-65, -3, 3, 65)]
                raise AssertionError(f'{error}, observed {pixels}') from error

        def scale():
            return desk.state()['outputs'][0]['scale']

        def settings(control):
            desk.appearance_click(SETTINGS, control)

        def note():
            return next((w for w in desk.state()['windows'] if w['pid'] == session['demo_pid']
                         and w['mapped'] and w['visible'] and w['buffer']), None)

        def gradient(points):
            a, left_edge, right_edge, b = [pixel[0] for pixel in points]
            return b-a >= 28 and a < left_edge < right_edge < b

        wallpaper(target, LEFT, RIGHT)
        wait(lambda: any(window['shell_panel'] == 'wallpaper' and window['buffer']
                         for window in desk.state()['windows']), 'wallpaper commits a real buffer')
        sampled('opaque-legacy', lambda points: points == [header]*4)
        report = desk.control.request('set_menu_bar_material', enabled=True)
        assert report['status'] == 'rejected' and report['reason'] == 'shell_registration_required'
        record('legacy menu bar starts solid and an unregistered peer cannot request material')

        desk.open_app('System Settings', SETTINGS)
        settings('appearance')
        def appearance_ready():
            ui = helpers.read(run/'display-settings.json').get('ui', {})
            return (ui.get('section') == 'appearance' and ui.get('native_focused')
                    and ui['material_control']['x'] >= ui['viewport']['x']
                    and ui['material_control']['y'] >= ui['viewport']['y'])
        wait(appearance_ready, 'visible Appearance control coordinates')
        settings('material_control')
        wait(lambda: helpers.read(preference).get('translucent_menu_bar') is True, 'saved real checkbox')
        blended = sampled('translucency', gradient)
        record('real menu bar pixels blend both wallpaper colors across the edge', pixels=blended)

        # A dark sky should flow through the bar without a visible navy band.
        sky = (36, 68, 105)
        wallpaper(target, sky, sky)
        sky_pixels = sampled('sky', lambda points: all(
            max(abs(a-b) for a, b in zip(pixel, sky)) <= 1 for pixel in points))
        record('dark wallpaper stays within one level per channel', pixels=sky_pixels)

        white = (255, 255, 255)
        wallpaper(target, white, white)
        # Wait for a neutral frame before measuring contrast against white text.
        neutral = sampled('white-wallpaper', lambda points: all(
            min(pixel) > 80 and max(pixel) - min(pixel) < 16 for pixel in points))
        def contrast(pixel):
            rgb = [c / 255 for c in pixel]
            linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in rgb]
            luminance = sum(v * w for v, w in zip(linear, (.2126, .7152, .0722)))
            return 1.05 / (luminance + .05)
        ratio = min(map(contrast, neutral))
        assert ratio >= 4.5, (ratio, neutral)
        record('white menu text retains contrast over a white wallpaper', pixels=neutral, ratio=ratio)
        # Count shaded pixels directly under the white strokes, separately
        # for the app title, menu headers and clock on a uniform background.
        with Image.open(run/'white-wallpaper.png') as frame:
            def shaded(left, right):
                return sum(frame.getpixel((x, y-1))[0] > 185 and frame.getpixel((x, y))[0] < neutral[0][0]-15
                           for x in range(left, right) for y in range(3, 25))
            counts = [shaded(54, 150), shaded(165, 290), shaded(frame.width-88, frame.width-20)]
            assert min(counts) >= 12, counts
            record('glass menu text casts a lower edge over pale wallpaper', shaded=counts)
            panel = helpers.read(run/'shell-state.json')['top_panel']
            edges = {}
            for name in ('system', 'search', 'notification', 'control'):
                button = panel[name+'_button']
                center = round(button['x'] + button['width']/2)
                edges[name] = shaded(center-9, center+9)
            assert min(edges.values()) >= 3, edges
            record('glass symbols retain a shaded lower edge on white', shaded=edges)
        # The first menu is centered at x=28. Sample above its glyph, inside
        # the rounded highlight, while the white wallpaper remains in place.
        def highlight(name, previous):
            def changed():
                frame = shot(name)
                pixel = frame.getpixel((28, 5))[:3]
                if frame.getpixel((28, 2))[0] - pixel[0] < 16:
                    return None
                return pixel if max(abs(a-b) for a, b in zip(pixel, previous)) >= 4 else None
            return wait(changed, name)
        def check_highlights(scene, background):
            desk.send('mousemove', 28, 14)
            hover = highlight(scene+'-hover', background)
            if scene == 'white':
                # Check the release separately from pressing a menu. An
                # overloaded display can coalesce intermediate frames.
                desk.send('mousemove', 640, 40)
                release = []
                def restored():
                    frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                    pixel = frame.getpixel((28, 5))[:3]
                    if not release or release[-1] != pixel:
                        release.append(pixel)
                    return pixel == background
                # Take a short burst before the normal 50 ms polling interval.
                if not any(restored() for _ in range(8)):
                    wait(restored, 'hover leaves no tint on the menu bar')
                assert all(hover[0]-1 <= rgb[0] <= background[0]+1 for rgb in release), release
                record('the system menu hover returns to bare wallpaper', pixels=release)
                desk.send('mousemove', 28, 14)
                hover = highlight(scene+'-restored-hover', background)
            desk.send('mousedown', 1)
            try:
                pressed = highlight(scene+'-pressed', hover)
            finally:
                desk.send('mouseup', 1)
            # Remote key delivery may outrun the new popup's focus on release builds.
            wait(lambda: helpers.read(run/'shell-state.json')['switcher_ui']['catalog_popup_native_focused'],
                 'the system menu receives keyboard focus before Escape')
            desk.send('key', 'Escape')
            wait(lambda: not helpers.read(run/'shell-state.json')['catalog_popup_visible'],
                 'the system menu closes before the next pointer action')
            desk.send('mousemove', 640, 40)
            ratios = [contrast(pixel) for pixel in (hover, pressed)]
            assert min(ratios) >= 4.5, (hover, pressed, ratios)
            # The previous blue fill changed by only a few levels on pale
            # wallpaper. Check the interior independently of the bright rim.
            steps = [max(abs(a-b) for a, b in zip(first, second))
                     for first, second in ((background, hover), (hover, pressed))]
            assert min(steps) >= 10, (scene, background, hover, pressed)
            with Image.open(run/(scene+'-hover.png')) as frame:
                check_capsule(frame)
            with Image.open(run/(scene+'-pressed.png')) as frame:
                check_capsule(frame)
                check_reflection(frame)
            record(scene+' hover and press remain distinct under white symbols',
                   pixels=[hover, pressed], ratios=ratios, steps=steps)

        check_highlights('white', neutral[0])
        # Both halves used to hit the same brightness cap. Require a visible
        # difference under the text, including across the filtered seam.
        wallpaper(target, (128, 128, 128), white)
        def highlight_detail(points):
            levels = [p[0] for p in points]
            return (all(max(p)-min(p) <= 2 for p in points)
                    and levels[-1] - levels[0] >= 10
                    and levels[0] < levels[1] < levels[2] < levels[3])
        tones = sampled('highlight-detail', highlight_detail)
        assert min(map(contrast, tones)) >= 4.5, tones
        record('mid-gray and white retain separate tones through the menu bar', pixels=tones)
        # Saturated reds expose the error in a squared-channel approximation.
        for name, rgb in [('red', (255, 0, 0)), ('magenta', (255, 0, 255))]:
            wallpaper(target, rgb, rgb)
            pixels = sampled(name, lambda points: all(
                r > 160 and g < 3 and abs(b - (r if rgb[2] else 0)) <= 2
                for r, g, b in points))
            minimum = min(map(contrast, pixels))
            assert minimum >= 4.5, (name, minimum, pixels)
            record(name+' wallpaper retains hue and white text contrast', pixels=pixels, ratio=minimum)
        wallpaper(target, sky, sky)
        sampled('sky-restored', lambda points: points == sky_pixels)
        check_highlights('sky', sky_pixels[0])
        # Match the old fill so opacity alone cannot distinguish the states.
        slate = (80, 84, 91)
        wallpaper(target, slate, slate)
        slate_pixels = sampled('slate-wallpaper', lambda points: all(
            max(abs(a-b) for a, b in zip(p, slate)) <= 3 for p in points))
        check_highlights('slate', slate_pixels[0])
        # White menu text uses the same background treatment in both schemes.
        # Wait for the Shell itself, then replace the wallpaper so stale light
        # frames cannot satisfy the dark-mode pixel check.
        appearance = run/'appearance'/f"{session['shell_pid']}.json"
        settings('dark')
        wait(lambda: helpers.read(appearance).get('scheme') == 'dark', 'Shell switches to dark')
        wallpaper(target, RIGHT, LEFT)
        dark = sampled('dark-wallpaper', lambda points: gradient(list(reversed(points))))
        wallpaper(target, white, white)
        sampled('dark-white-wallpaper', lambda points: points == neutral)
        record('dark mode retains wallpaper color and the same white text contrast', pixels=dark, ratio=ratio)
        settings('light')
        wait(lambda: helpers.read(appearance).get('scheme') == 'light', 'Shell returns to light')
        wallpaper(target, LEFT, RIGHT)
        sampled('color-restored', gradient)

        window = wait(note, 'actual Notes window')
        activate_window_menu(desk.control, run, window['id'], desk.send)
        frame = wait(lambda: helpers.read(run/'qt-ime.json').get('chrome', {}).get('chrome', {}).get('drag'),
                     'actual Notes titlebar')
        window = note()
        assert window['y'] > 40
        x = round((window['x']+window['width']/2)*scale())
        y = round(24*scale())
        background = shot('before-window').getpixel((x, y))
        placement['drag'](desk, frame, 0, 28-window['y'], window=window)
        wait(lambda: note()['y'] == 28, 'Notes touches the bottom of the menu bar')
        over_window = wait(lambda: current if (current := shot('window-backdrop').getpixel((x, y)))[0]
                           > background[0]+8 else None, 'neighboring Notes pixels feed the material')
        placement['drag'](desk, frame, 0, window['y']-28, window=note())
        wait(lambda: note()['y'] == window['y'], 'Notes leaves the sample region')
        wait(lambda: shot('window-retired').getpixel((x, y)) == background, 'no residue after moving the window')
        record('moving Notes into and out of the sampling strip changes only the live backdrop',
               wallpaper_pixel=background, window_pixel=over_window)

        wallpaper(target, RIGHT, LEFT)
        flipped = sampled('wallpaper-updated', lambda points: gradient(list(reversed(points))))
        record('replacing the live wallpaper retires the previous blurred pixels', pixels=flipped)

        settings_window = desk.window(SETTINGS)
        activate_window_menu(desk.control, run, settings_window['id'], desk.send)
        settings('contrast_control')
        sampled('high-contrast', lambda points: points == [contrast_header]*4)
        assert helpers.read(preference).get('translucent_menu_bar') is True
        settings('contrast_control')
        sampled('restored-material', lambda points: gradient(list(reversed(points))))
        record('Increase contrast suppresses material and releasing it restores the preference')

        if not remote:
            restarted = helpers.command(run, 'restart-shell')
            assert restarted.returncode == 0, restarted.stderr
            wait(lambda: (state := helpers.read(run/'session.json')).get('shell_status') == 'running'
                 and state['shell_pid'] != session['shell_pid'], 'replacement Shell starts')
            sampled('shell-restarted', lambda points: gradient(list(reversed(points))))
            record('the replacement Shell restores the saved material without relaunching the desktop')

        if remote:
            previous = desk.state()['outputs'][0]
            remote.configure_output(1440, 960, 1.5)
            wait(lambda: scale() == 1.5
                 and desk.state()['outputs'][0]['configuration_id'] != previous['configuration_id'],
                 'actual RFB output commits 1.5×')
            rendered = sampled('fractional', lambda points: gradient(list(reversed(points))))
            output = desk.state()['outputs'][0]
            strip = remote_strip(remote, output['physical_width']//2-66, 133, 42)
            strip.save(run/'decoded-rfb.png')
            transferred = [strip.getpixel((66+dx, 21)) for dx in (-65, -3, 3, 65)]
            assert transferred == rendered, (transferred, rendered)
            record('decoded authenticated RFB pixels match at the committed 1.5× scale', pixels=transferred)

        settings('material_control')
        sampled('solid-restored', lambda points: points == [header]*4)
        assert not helpers.read(preference).get('translucent_menu_bar', False)
        record('turning material off immediately renders the original opaque color')

    try:
        with helpers.launch(base/'live', home, profile, remote=args.remote_input,
                            extra_args=('--profile', args.profile)) as (_, session):
            executable = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
            assert executable == (ROOT/'target'/args.profile/'luma-compositor').resolve(), executable
            result['core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, base/'live', control) if args.remote_input else None
                try:
                    exercise(helpers.Desktop(base/'live', session, control, remote), remote)
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in reference] == identities
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
