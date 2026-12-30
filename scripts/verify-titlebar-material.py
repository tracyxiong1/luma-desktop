#!/usr/bin/env python3
"""Read actual title-bar pixels from Notes, Files and System Settings."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from PIL import Image, ImageDraw

from capture import capture
from session_profile import SessionProfile
from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
menu = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))
helpers, placement = (menu[name] for name in ('helpers', 'placement'))
SETTINGS, LEFT, RIGHT = (menu[name] for name in ('SETTINGS', 'LEFT', 'RIGHT'))
NOTES = 'org.luma.Probe'
FILES = 'org.luma.Files'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    directory = ROOT/'.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='titlebar-material-', dir=directory))
    print(base, flush=True)
    home, profile, run = base/'home', base/'profile', base/'live'
    home.mkdir(mode=0o700)
    # A pre-existing profile without appearance preferences must retain its
    # solid surfaces. Fresh profile defaults are checked by verify-dock-defaults.
    SessionProfile(profile).close()
    target = profile/'config/wallpaper.png'
    preferences = profile/'config/luma/appearance.json'
    tokens = helpers.read(ROOT/'ui/tokens.json')
    header = tuple(bytes.fromhex(tokens['colors']['light']['header'][1:]))
    contrast = tuple(bytes.fromhex(tokens['highContrastColors']['light']['header'][1:]))
    dark = tuple(bytes.fromhex(tokens['colors']['dark']['header'][1:]))
    inputs = ['protocols/ext-background-effect-v1.xml', 'files/Files.qml', 'settings/Displays.qml', 'shell/Probe.qml', 'files/window_placement_client.c',
              'scripts/build.sh', 'scripts/appearance.py', 'scripts/window_material.py',
              'ui/tokens.json', 'ui/Luma/ToolbarSurface.qml', 'ui/Luma/ToolbarFeedback.qml', 'ui/Luma/WindowTitleBar.qml', 'ui/Luma/WindowBackdrop.qml',
              'ui/Luma/WindowResizeFrame.qml', 'crates/luma-compositor/src/render.rs',
              'scripts/verify-output-churn.py', 'scripts/verify-titlebar-material.py', 'crates/luma-compositor/src/background_effect.rs',
              'crates/luma-compositor/src/render/backdrop.rs', 'crates/luma-compositor/src/render/shadow.rs',
              'protocols/luma-window-placement-v1.xml', 'crates/luma-compositor/src/placement_protocol.rs',
              'crates/luma-compositor/src/dock_keyboard.rs', 'crates/luma-compositor/src/focus.rs',
              'crates/luma-compositor/src/render/backdrop_blur.frag',
              'crates/luma-compositor/src/render/shadow.frag']
    protocol = ROOT/inputs[0]
    package = next((ROOT/'.local/cargo/registry/src').glob('*/wayland-protocols-0.32.13'))
    locked = package/'protocols/staging/ext-background-effect/ext-background-effect-v1.xml'
    assert protocol.read_bytes() == locked.read_bytes()
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(path) for path in reference]
    result = dict(passed=False, remote_input=args.remote_input, checks=[],
                  source_sha256={path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in inputs})

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    def exercise(desk, remote):
        session = desk.session

        def output():
            return desk.state()['outputs'][0]

        def shot(name):
            return capture(session['display'], session['xauthority'], run/(name+'.png'), session['host_window'])

        def window(app):
            return wait(lambda: desk.window(app), 'mapped '+app)

        def bounds(app):
            w = window(app)
            scale = output()['scale']
            geometry = w['geometry_offset']
            x, y = w['x']-geometry['x'], w['y']-geometry['y']
            return tuple(round(value*scale) for value in (x, y, w['width'], w['height']))

        def wallpaper(app, left=LEFT, right=RIGHT, split=None):
            x, _, width, _ = bounds(app)
            info = output()
            image = Image.new('RGB', (info['physical_width'], info['physical_height']), left)
            ImageDraw.Draw(image).rectangle((x+(width//2 if split is None else split), 0, image.width-1, image.height-1), fill=right)
            publish(image)

        def publish(image):
            file = target.with_suffix('.next')
            image.save(file, format='PNG')
            file.chmod(0o600)
            file.replace(target)

        def samples(name, app, check):
            x, y, width, _ = bounds(app)
            row = y+round(8*output()['scale'])
            def pixels():
                image = shot(name)
                return [image.getpixel((x+width//2+offset, row)) for offset in (-60, -3, 3, 60)]
            try:
                return wait(lambda: value if check(value := pixels()) else None, name)
            except AssertionError as error:
                raise AssertionError(f'{error}, observed {pixels()}, bounds {(x, y, width)}') from error

        def solid_sidebar(name, app, palette='colors'):
            x, y, _, _ = bounds(app)
            scale = output()['scale']
            colors = tokens[palette]['light']
            expected = tuple(bytes.fromhex(colors['sidebar'][1:]))
            rim = tuple(bytes.fromhex(colors['window'][1:]))
            def continuous():
                image = shot(name)
                def pixel(dx, dy):
                    return image.getpixel((x+round(dx*scale), y+round(dy*scale)))
                return (all(pixel(10, dy) == expected for dy in (14, 32, 39, 45))
                        # At 1.5× the two one-unit strokes occupy four device pixels.
                        and all(pixel(3, dy) == rim for dy in (32, 45)))
            wait(continuous, name+' solid sidebar wraps the window controls')
            record(name+' keeps the inset sidebar continuous across the title bar', sidebar=expected)

        def gradient(pixels, reverse=False):
            a, l, r, b = [p[0] for p in pixels]
            if reverse:
                a, l, r, b = b, r, l, a
            return a < l < r < b and b-a > 30

        def clear_corner(pixel, background):
            # The compositor casts a black shadow under floating windows.
            # The unpainted corner must retain the wallpaper chromaticity.
            attenuation = max(pixel) / max(background)
            return 0.6 <= attenuation <= 1 and all(
                abs(c - b * attenuation) <= 2 for c, b in zip(pixel, background))

        def settings_ready():
            data = helpers.read(run/'display-settings.json').get('ui', {})
            return (data if data.get('section') == 'appearance' and data.get('native_focused')
                    and data['application_blur_control']['x'] >= data['viewport']['x'] else None)

        def setting(key):
            desk.appearance_click(SETTINGS, key)

        def close(app):
            closing = window(app)
            desk.click(closing, dict(x=11, y=8, width=21, height=28))
            wait(lambda: not desk.window(app), 'normal title-bar close '+app)
            # The last buffer disappears before the Shell retires the running Dock item.
            wait(lambda: not any(closing['id'] in row['window_ids']
                                 for row in helpers.read(run/'shell-state.json')['dock_applications']),
                 'Dock retires the closed window for '+app)

        desk.open_app('System Settings', SETTINGS)
        wallpaper(SETTINGS)
        samples('solid-legacy', SETTINGS, lambda p: p == [header]*4)
        solid_sidebar('settings-unified', SETTINGS)

        def heading(expected):
            ui = helpers.read(run/'display-settings.json').get('ui', {})
            chrome = ui.get('chrome', {})
            return chrome.get('caption') == 'System Settings' and chrome.get('displayCaption') == expected

        wait(lambda: heading('Displays'), 'wide Settings opens with the Displays heading')
        desk.send('key', 'ctrl+f')
        desk.send('type', '--clearmodifiers', '--', 'dark')
        wait(lambda: heading('Search Results'), 'search replaces the section heading')
        desk.send('key', 'Escape')
        wait(lambda: heading('Displays'), 'Escape restores the current section heading')
        setting('appearance')
        wait(settings_ready, 'active Appearance page')
        assert heading('Appearance')
        record('Settings shows the current section or search heading while preserving its window name')
        setting('application_blur_control')
        wait(lambda: helpers.read(preferences).get('application_blur') is True, 'stored blur preference')
        settings_pixels = samples('settings-blur', SETTINGS, gradient)
        assert settings_ready()['chrome']['materialActive']

        x, y, width, height = bounds(SETTINGS)
        before = shot('settings-before-wallpaper')
        def sidebar_seam(image, scale, origin):
            # Settings reserves 160 logical pixels for the inset sidebar.
            left, top = origin
            row = top + round(8 * scale)
            return [image.getpixel((left + round((160 + dx) * scale), row))
                    for dx in (-1, 0, 6, 13, 18)]

        def check_seam(pixels, scale):
            green = [rgb[1] for rgb in pixels]
            assert abs(green[0]-green[1]) <= (3 if scale == 1 else 5) and green[1] > green[2] > green[3], green
            assert abs(green[3]-green[4]) <= 3 and green[0]-green[4] > 15, green
            record('the sidebar rim fades into the translucent toolbar before the title',
                   green=green, scale=scale)

        check_seam(sidebar_seam(before, 1, (x, y)), 1)
        # On both halves of the test wallpaper green is 65 before shading.
        # A 20px arc crosses the diagonal between the 4px and 7px probes.
        corners = []
        for cx, dx in ((x, 1), (x+width-1, -1)):
            for cy, dy in ((y, 1), (y+height-1, -1)):
                outside, inside = [before.getpixel((cx+dx*d, cy+dy*d)) for d in (4, 7)]
                assert 35 < outside[1] < LEFT[1] and inside[1] > 180, (cx, cy, outside, inside)
                corners.append((outside, inside))
        record('all four floating corners expose shaded wallpaper before the frame', pixels=corners)
        section = settings_ready()['appearance']
        # Sample inside the leading edge before the icon, clear of the Notes window.
        point = (x + round((section['x']+4)*output()['scale']),
                 y + round((section['y']+section['height']/2)*output()['scale']))
        active_fill = before.getpixel(point)
        assert active_fill == tuple(bytes.fromhex(tokens['colors']['light']['accent'][1:])), active_fill
        # Sample the unobstructed side on the blue half of the wallpaper.
        # The contact line is dark, but the diffuse tail must fade smoothly.
        offsets = (1, 5, 12, 24, 36, 49)
        side = [LEFT[2] - before.getpixel((x-d, y+height//2))[2] for d in offsets]
        assert all(a > b for a, b in zip(side, side[1:])), side
        assert 8 <= side[3] <= 16 and side[-1] == 0, side
        # A shifted diffuse lobe alone leaves a flat band below the contact line.
        below = [LEFT[2] - before.getpixel((x+50, y+height+d-1))[2] for d in (4, 7, 10, 12)]
        assert below[0] > below[1] > below[2] >= below[3], below
        bottom = below[-1]
        assert bottom > side[2] + 10, (bottom, side)
        # The diffuse layer should roll off around the corner, even where
        # the downward displacement keeps the straight bottom edge dark.
        diagonal = [LEFT[2] - before.getpixel((x-d, y+height+d-1))[2]
                    for d in (3, 6, 10, 12, 16, 20)]
        assert all(a > b for a, b in zip(diagonal, diagonal[1:])), diagonal
        assert diagonal[0] < bottom-8 and diagonal[3] < side[2]//2, (diagonal, bottom, side)
        record('diffuse shadow softens around the lower corner', diagonal=diagonal)
        record('floating Settings casts a gradual shadow weighted below the window',
               distances=offsets, side=side, below_at_12=bottom, below_at_4_7_10_12=below)
        def panel():
            return helpers.read(run/'shell-state.json')['top_panel']

        def discs(image):
            return [image.getpixel((x+dx, y+20)) for dx in (22, 42, 62)]

        active_discs = discs(before)
        assert active_discs == [tuple(bytes.fromhex(tokens['colors']['light'][key][1:]))
                                for key in ('chromeClose', 'chromeMinimize', 'chromeFullscreen')], active_discs

        def menu_shadow(name, popup=False):
            def presented():
                image = shot(name)
                if not popup and (discs(image) != active_discs or image.getpixel(point) != active_fill):
                    return None
                if popup:
                    # Focus can arrive before the first frame. Check for the
                    # menu surface over the blue wallpaper above Settings.
                    box = desk.control.request('metrics').get('shell_popup_geometry')
                    # Sample the clear end of the heading, away from the application name.
                    if not box or image.getpixel((box['x']+box['width']-30, box['y']+16))[1] < 130:
                        return None
                return image
            image = wait(presented, name+' painted')
            # Stay clear of the popup's own shadow below its last row.
            losses = [LEFT[2] - image.getpixel((x-d, y+3*height//4))[2] for d in offsets]
            assert losses == side, (name, losses, side)

        desk.send('key', 'Super_L+F2')
        wait(lambda: panel()['native_focused'] and panel()['desktop_focused'], 'keyboard enters menu bar')
        desk.send('key', 'Right')
        wait(lambda: panel()['window_focused'], 'Window heading focused')
        menu_shadow('settings-menu-heading')
        desk.send('key', 'space')
        wait(lambda: panel()['menu'].get('native_focused'), 'Window menu owns keyboard')
        menu_shadow('settings-window-menu', popup=True)

        def dismiss_window_menu():
            desk.send('key', 'Escape')
            wait(lambda: not panel()['menu']['visible'], 'Window menu closed')
            if wait(lambda: 'app' if window(SETTINGS)['active'] else
                    'bar' if panel()['native_focused'] else None, 'menu focus returned') == 'bar':
                desk.send('key', 'Escape')
            wait(lambda: window(SETTINGS)['active'], 'Settings receives keyboard again')

        dismiss_window_menu()
        button = panel()['window_button']
        desk.send('mousemove', round((button['x'] + button['width']/2)*output()['scale']), 0, 'click', 1)
        wait(lambda: panel()['menu'].get('native_focused'), 'pointer opens Window menu')
        menu_shadow('settings-pointer-menu', popup=True)
        dismiss_window_menu()
        record('menu bar and Window popup retain the original application shadow', samples=side)
        # Leave the probe point clear of both the new window and its shadow.
        other = desk.open_app('Notes', NOTES, desktop_id='org.luma.Notes.desktop')
        if other['x'] < x + 60:
            placement['drag'](desk, dict(x=110, y=12, width=66, height=12),
                              x + 80 - other['x'], 0, window=other)
        wait(lambda: (note := desk.window(NOTES)) and note['active'] and note['x'] >= x + 60,
             'Notes takes focus clear of the Settings shadow')
        def bevel(image):
            return [image.getpixel((x+40, y+i))[1] for i in range(3)]
        focused_edge = bevel(before)
        assert focused_edge[1] > focused_edge[2]+2, focused_edge
        edges = {}
        def focus_frame(label, active):
            # Compositor shadow and client selection can change on separate frames.
            if window(SETTINGS)['active'] != active:
                return None
            frame = shot(label)
            loss = LEFT[2] - frame.getpixel((x-12, y+height//2))[2]
            fill = frame.getpixel(point)
            edges[label] = bevel(frame)
            if active:
                if loss == side[2] and fill == active_fill and edges[label] == focused_edge and settings_ready():
                    return loss, fill
            elif (10 <= loss <= 20 and max(fill)-min(fill) < 40
                  and edges[label][1] == edges[label][2]
                  and all(max(rgb)-min(rgb) < 16 for rgb in discs(frame))):
                return loss, fill

        inactive, muted_fill = wait(lambda: focus_frame('settings-inactive', False),
                                    'background Settings presents the muted section and lighter shadow')
        # Expose the Notes title beyond Settings so both focus states are visible.
        note_x = bounds(NOTES)[0]
        scale = output()['scale']
        placement['drag'](desk, dict(x=110, y=12, width=66, height=12),
                          round((x+width-note_x)/scale), 0, window=window(NOTES))

        def title_present(label, key):
            left, top, _, _ = bounds(NOTES)
            box = (left+round(85*scale), top+round(12*scale),
                   left+round(145*scale), top+round(32*scale))
            ink = tuple(bytes.fromhex(tokens['colors']['light'][key][1:]))
            return ink in shot(label).crop(box).get_flattened_data()

        wait(lambda: title_present('notes-focused', 'text'), 'active document title')
        desk.click(window(SETTINGS), dict(x=110, y=12, width=40, height=12))
        wait(lambda: settings_ready() and title_present('notes-background', 'muted'),
             'background document title')
        # Bring the toolbar back on screen while keeping it to the right of Settings.
        right_edge = output()['physical_width'] - round(20*scale)
        left, _, note_width, _ = bounds(NOTES)
        placement['drag'](desk, dict(x=110, y=12, width=66, height=12),
                          round((right_edge-left-note_width)/scale), 0, window=window(NOTES))

        def toolbar_positioned():
            left, _, width, _ = bounds(NOTES)
            return left + width == right_edge

        try:
            wait(toolbar_positioned, 'Notes toolbar reaches its expected right margin')
        except AssertionError:
            shot('notes-position-failed')
            raise AssertionError(f'Notes bounds {bounds(NOTES)}, expected right edge {right_edge}') from None

        def tool_present(label, key):
            left, top, width, _ = bounds(NOTES)
            if left + width != right_edge:
                return False
            # Search sits in a 36px group with a 12px trailing margin.
            cx, cy = right_edge-round(30*scale), top+round(22*scale)
            pad = round(10*scale)
            box = (cx-pad, cy-pad, cx+pad, cy+pad)
            ink = tuple(bytes.fromhex(tokens['colors']['light'][key][1:]))
            return ink in shot(label).crop(box).get_flattened_data()

        wait(lambda: tool_present('tools-focused', 'text'), 'active Notes search icon')
        desk.click(window(SETTINGS), dict(x=110, y=12, width=40, height=12))
        wait(lambda: settings_ready() and tool_present('tools-background', 'muted'),
             'inactive Notes search icon')
        record('Notes toolbar symbols follow document focus')
        # Notes remembers its origin on close. Keep its resize grip on screen
        # for the later resize exercise.
        placement['drag'](desk, dict(x=350, y=12, width=12, height=12),
                          round((note_x-bounds(NOTES)[0])/scale), 0, window=window(NOTES))
        wait(lambda: window(NOTES)['active'] and bounds(NOTES)[0] == note_x,
             'Notes returns to its original position')
        record('Notes title softens when Settings takes focus')
        close(NOTES)
        wait(lambda: focus_frame('settings-refocused', True),
             'refocusing Settings restores the original section accent and shadow')
        record('the selected sidebar section softens behind Notes and regains the accent on return',
               point=point, active=active_fill, inactive=muted_fill)
        muted_edge = edges['settings-inactive']
        assert muted_edge[0] > focused_edge[0]+20 and muted_edge[1] == muted_edge[2], edges
        assert edges['settings-refocused'] == focused_edge, edges
        record('inner highlight disappears behind Notes and returns with the stronger outer edge', edges=edges)
        record('focus changes shadow strength on the same surface', active=side[2], inactive=inactive)
        body = (x+width-24, y+height-55)
        assert clear_corner(before.getpixel((x+2, y+2)), LEFT), before.getpixel((x+2, y+2))
        wallpaper(SETTINGS, RIGHT, LEFT)
        samples('settings-flipped', SETTINGS, lambda p: gradient(p, True))
        after = shot('settings-after-wallpaper')
        assert after.getpixel(body) == before.getpixel(body)
        sidebar_point = (x+10, y+45)
        assert before.getpixel(sidebar_point) != after.getpixel(sidebar_point)
        rim = tuple(bytes.fromhex(tokens['colors']['light']['window'][1:]))
        for frame in (before, after):
            assert frame.getpixel((x+2, y+60))[:3] == rim
            assert frame.getpixel((x+6, y+60))[:3] != rim
            assert all(abs(a-b) <= 2 for a, b in zip(frame.getpixel((x+10, y+32)), frame.getpixel(sidebar_point)))
        assert clear_corner(after.getpixel((x+2, y+2)), RIGHT), after.getpixel((x+2, y+2))
        record('Settings paints a blurred title bar, opaque body and unfiltered rounded corner',
               pixels=settings_pixels, body=after.getpixel(body))

        setting('dark')
        samples('dark-blurred', SETTINGS, lambda p: gradient(p, True) and max(c[0] for c in p) < dark[0]+65)
        setting('light')
        samples('light-restored', SETTINGS, lambda p: gradient(p, True) and min(c[0] for c in p) > 165)
        setting('contrast_control')
        samples('contrast-solid', SETTINGS, lambda p: p == [contrast]*4)
        solid_sidebar('settings-unified-contrast', SETTINGS, 'highContrastColors')
        assert helpers.read(preferences)['application_blur']
        accent = tuple(bytes.fromhex(tokens['highContrastColors']['light']['accent'][1:]))
        desk.open_app('Notes', NOTES, desktop_id='org.luma.Notes.desktop')
        def contrast_background():
            if not window(NOTES)['active'] or window(SETTINGS)['active']:
                return False
            frame = shot('contrast-background')
            # Reject stale foreground frames even though the selection stays blue.
            close_pixel = frame.getpixel((x+round(22*scale), y+round(22*scale)))
            heading_box = (x+round(180*scale), y+round(10*scale),
                           x+round(280*scale), y+round(34*scale))
            ink = tuple(bytes.fromhex(tokens['highContrastColors']['light']['text'][1:]))
            return (max(close_pixel)-min(close_pixel) < 40 and frame.getpixel(point) == accent
                    and ink in frame.crop(heading_box).get_flattened_data())

        wait(contrast_background, 'inactive high contrast heading and selection')
        record('high contrast preserves the selected section behind Notes', accent=accent)
        close(NOTES)
        wait(settings_ready, 'Settings regains focus in high contrast')
        setting('contrast_control')
        samples('contrast-restored', SETTINGS, lambda p: gradient(p, True))
        record('dark tint changes live and high contrast uses solid chrome without losing the preference')
        close(SETTINGS)

        desk.open_app('Files', FILES)
        wallpaper(FILES)
        # Files blends the header into the list, starting at 72% opacity.
        # At row 8 of 44 the remaining wallpaper span is ~23% of Settings.
        # Check both directions so static toolbar shading cannot pass.
        span = settings_pixels[-1][0] - settings_pixels[0][0]
        def list_header(pixels):
            a, l, r, b = [p[0] for p in pixels]
            return a < l < r < b and abs((b-a) - span*0.28*(1-8/44)) <= 2
        files_pixels = samples('files-blurred', FILES, list_header)
        wallpaper(FILES, RIGHT, LEFT)
        flipped = samples('files-blurred-flipped', FILES, lambda p: list_header(p[::-1]))
        record('Files header retains the subdued wallpaper transition in both directions',
               normal=files_pixels, flipped=flipped, reference_span=span)
        x, y, width, height = bounds(FILES)
        scale = output()['scale']
        mid = round(85 * scale)
        row = y + height - round(80 * scale)
        body = (x + round(194 * scale), row)
        corner = (x + 2, y + height - 3)

        def sidebar(reverse):
            name = 'files-sidebar-flipped' if reverse else 'files-sidebar'
            def painted():
                frame = shot(name)
                pixels = [frame.getpixel((x + mid + dx, row)) for dx in (-60, -3, 3, 60)]
                # The strip directly below the title belongs to the sidebar too.
                top = [frame.getpixel((x + mid + dx, y + round(56 * scale))) for dx in (-60, -3, 3, 60)]
                if gradient(pixels, reverse) and gradient(top, reverse):
                    # Compare empty strips across the 52px unified title boundary.
                    cap = [frame.getpixel((x + mid + dx, y + round(47 * scale))) for dx in (-60, -3, 3, 60)]
                    if all(abs(a-b) <= 2 for upper, lower in zip(cap, top) for a, b in zip(upper, lower)):
                        return pixels, frame.getpixel(body), frame.getpixel(corner), top, cap
            return wait(painted, name)

        wallpaper(FILES, split=mid)
        first = sidebar(False)
        # The old five-column kernel left six-pixel plateaus and repeated
        # narrow strokes from underlying windows at the same interval.
        with Image.open(run/'files-sidebar.png') as frame:
            ramp = [frame.getpixel((x + mid + dx, row))[0] for dx in range(-14, 15)]
        assert len(set(ramp)) >= 15 and max(abs(a-b) for a, b in zip(ramp, ramp[1:])) <= 8, ramp
        record('sidebar glass spreads a hard edge across distinct pixel columns', ramp=ramp)
        wallpaper(FILES, RIGHT, LEFT, split=mid)
        second = sidebar(True)
        assert first[1] == second[1] and clear_corner(first[2], LEFT) and clear_corner(second[2], RIGHT), (first, second)
        sidebar_spans = [abs(pixels[-1][0] - pixels[0][0])
                         for sample in (first, second) for pixels in (sample[0], sample[3], sample[4])]
        assert all(1.3 * span < value < 1.6 * span for value in sidebar_spans), (span, sidebar_spans)
        record('Active light sidebar transmits more wallpaper color than the header',
               header_span=span, sidebar_spans=sidebar_spans)
        record('Files sidebar blurs a moving color boundary while the list stays opaque and the corner clear',
               before=first, after=second)
        # A diagonal stripe repeating along the old (5,-1) and (1,5)
        # sample vectors reached the sidebar with its contrast intact.
        info = output()
        size = (info['physical_width'], info['physical_height'])
        rows = [bytes(255 if (5*i-j) % 26 < 13 else 0 for i in range(size[0])) for j in range(26)]
        stripes = Image.frombytes('L', size, b''.join(rows[j % 26] for j in range(size[1]))).convert('RGB')
        publish(stripes)
        def stripe_sample():
            frame = shot('files-sidebar-stripes')
            area = frame.crop((x+mid-30, row-8, x+mid+30, row+8))
            if any(max(pixel)-min(pixel) > 3 for _, pixel in area.getcolors(area.width * area.height)):
                return None
            return area.getchannel('R').getextrema()
        low, high = wait(stripe_sample, 'neutral stripe pattern reaches the sidebar')
        record('diagonal line contrast through window glass', low=low, high=high)
        assert high-low <= 48, (low, high)
        close(FILES)
        assert not desk.window(SETTINGS)
        record('an independently launched Files window negotiates blur on its own Wayland surface',
               pixels=files_pixels)

        desk.open_app('Notes', NOTES, desktop_id='org.luma.Notes.desktop')
        wallpaper(NOTES)
        notes_pixels = samples('notes-blurred', NOTES, gradient)
        note = window(NOTES)
        placement['drag'](desk, dict(x=110, y=12, width=66, height=12), 36, 20, window=note)
        wait(lambda: (moved := desk.window(NOTES)) and moved['x'] == note['x']+36
             and moved['y'] == note['y']+20, 'live title-bar drag')
        wallpaper(NOTES, RIGHT, LEFT)
        samples('notes-moved', NOTES, lambda p: gradient(p, True))
        record('the actual Notes title bar keeps its local material through a real move', pixels=notes_pixels)

        note = window(NOTES)
        # Grab 9px in from both sides, inside the painted 20px arc and 12px handle.
        placement['drag'](desk, dict(x=note['width']-12, y=note['height']-12, width=6, height=6),
                          64, 27, window=note)
        wait(lambda: (resized := desk.window(NOTES)) and resized['width'] == note['width']+64
             and resized['height'] == note['height']+27, 'actual corner resize with a Qt commit')
        wallpaper(NOTES, RIGHT, LEFT)
        samples('notes-resized', NOTES, lambda p: gradient(p, True))
        x, y, _, _ = bounds(NOTES)
        alpha = tokens['material']['titleBarTintAlpha']
        expected = tuple(round(a*alpha + b*(1-alpha)) for a, b in zip(header, LEFT))
        # The 32px Notes toolbar groups occupy y=6..37 in a 44px title.
        # Check the untinted-by-paper band above the tools and the fade below them.
        edge = shot('notes-new-edge')
        column = x + note['width'] + 24
        added = edge.getpixel((column, y+4))
        paper = tuple(bytes.fromhex(tokens['colors']['light']['surface'][1:]))
        for dy in (40, 43, 44, 52):
            fade = min(1, ((dy + .5) / 44 - .2) / .8)
            target_color = tuple(round(a*(1-fade) + b*fade) for a,b in zip(expected, paper))
            actual = edge.getpixel((column, y+dy))
            assert all(abs(a-b) <= 3 for a,b in zip(actual, target_color)), (dy, actual, target_color)
        assert all(abs(a-b) <= 3 for a, b in zip(added, expected)), (added, expected)
        record('resizing moves the region boundary to the new logical title-bar edge', new_pixel=added)

        def double_click():
            x, y, _, _ = bounds(NOTES)
            desk.send('mousemove', x+145, y+13, 'click', 1, 'sleep', .08, 'click', 1)
        double_click()
        wait(lambda: (filled := desk.window(NOTES)) and filled['maximized'] and not filled['layout_pending'],
             'Notes fills through a title-bar double click')
        samples('filled-solid', NOTES, lambda p: p == [header]*4)
        activate_window_menu(desk.control, run, window(NOTES)['id'], desk.send, operation='unmaximize')
        wait(lambda: (floating := desk.window(NOTES)) and not floating['maximized'] and not floating['layout_pending'],
             'Notes leaves filled layout')
        wallpaper(NOTES, RIGHT, LEFT)
        samples('filled-restored', NOTES, lambda p: gradient(p, True))
        record('filling the work area makes the title bar solid and restoring the window brings its blur back')

        fullscreen_button = dict(x=53, y=8, width=21, height=28)
        desk.click(window(NOTES), fullscreen_button)
        wait(lambda: (full := desk.window(NOTES)) and full['fullscreen'] and not full['layout_pending'],
             'fullscreen Notes commits')
        samples('fullscreen-solid', NOTES, lambda p: p == [header]*4)
        desk.click(window(NOTES), fullscreen_button)
        wait(lambda: (normal := desk.window(NOTES)) and not normal['fullscreen'] and not normal['layout_pending'],
             'floating Notes commits again')
        wallpaper(NOTES)
        samples('floating-restored', NOTES, gradient)
        record('fullscreen uses solid chrome and returning to floating reuses the live surface')

        if remote:
            # Negotiate DesktopSize before the mode change. The requested
            # strip extends beyond the original 1280px framebuffer.
            framebuffer_sample = runpy.run_path(str(ROOT/'scripts/verify-output-churn.py'))['FramebufferSample']
            display = framebuffer_sample(remote)
            remote.configure_output(1440, 960, 1.5)
            wait(lambda: output()['scale'] == 1.5, 'actual 1.5× output')
            wallpaper(NOTES)
            rendered = samples('fractional', NOTES, gradient)
            x, y, width, _ = bounds(NOTES)
            info = output()
            physical = [info['physical_width'], info['physical_height']]
            wait(lambda: display.read(x+width//2-60, y+12) == rendered[0] and display.size == physical,
                 'RFB reaches the resized framebuffer before the full title-bar read', 8)
            # A resized framebuffer can already match the first solid
            # sample while the wallpaper boundary still belongs to the old mode.
            def matching_strip():
                image = menu['remote_strip'](remote, x, width, 37, y=y)
                image.save(run/'decoded-rfb.png')
                decoded = [image.getpixel((width//2+offset, 12)) for offset in (-60, -3, 3, 60)]
                return decoded if decoded == rendered else None
            decoded = wait(matching_strip, 'all four RFB samples match one rendered frame', 8)
            record('authenticated RFB decodes the same Qt title-bar pixels at 1.5×', pixels=decoded)

        first_pid = window(NOTES)['pid']
        close(NOTES)
        # This unpinned profile loses its last Dock cell when Notes exits.
        # An empty window_ids list can precede removal of the cell itself.
        wait(lambda: not helpers.read(run/'shell-state.json')['dock_applications'],
             'the last running application leaves the Dock')
        desk.open_app('Notes', NOTES, desktop_id='org.luma.Notes.desktop')
        wallpaper(NOTES)
        samples('notes-new-surface', NOTES, gradient)
        assert window(NOTES)['pid'] != first_pid
        close(NOTES)
        wait(lambda: not helpers.read(run/'shell-state.json')['dock_applications'],
             'the replacement Notes leaves the Dock before launching Settings')
        record('closing the original Qt window and opening a new process binds a fresh region')

        desk.open_app('System Settings', SETTINGS)
        setting('appearance')
        wait(settings_ready, 'actual Appearance page after reopening')
        wallpaper(SETTINGS)
        samples('before-disable', SETTINGS, gradient)
        if remote:
            for factor in (1.5, 1.25, 2, 1.5):
                if output()['scale'] != factor:
                    # remote_strip requests Raw alone. Restore DesktopSize before resizing.
                    display = framebuffer_sample(remote)
                    remote.configure_output(1440, 960, factor)
                    wait(lambda: output()['scale'] == factor, 'Settings output scale')
                    wallpaper(SETTINGS)
                name = f'settings-seam-{factor}'
                samples(name, SETTINGS, gradient)
                left, top, _, _ = bounds(SETTINGS)
                frame = shot(name)
                expected = sidebar_seam(frame, factor, (left, top))
                check_seam(expected, factor)
                info = output()
                physical = [info['physical_width'], info['physical_height']]
                wait(lambda: display.read(left+round(159*factor), top+round(8*factor)) == expected[0]
                     and display.size == physical, 'Settings framebuffer reaches requested mode', 8)

                def matching_seam():
                    strip = menu['remote_strip'](remote, left, round(190*factor), round(16*factor), y=top)
                    strip.save(run/(name+'-rfb.png'))
                    return sidebar_seam(strip, factor, (0, 0)) == expected

                wait(matching_seam, 'remote Settings sidebar and toolbar pixels match the compositor', 8)
                record('Settings sidebar transition survives RFB transport', scale=factor, pixels=expected)
                if factor == 2:
                    # Move Settings out of the sampled scene before checking Files.
                    close(SETTINGS)
                    desk.open_app('Files', FILES)
                    wallpaper(FILES)
                    files_header = samples('files-title-2x', FILES, list_header)
                    fx, fy, fw, fh = bounds(FILES)
                    wallpaper(FILES, split=170)
                    offsets = (-60, -3, 3, 60)
                    def files_ramp(image):
                        return [image.getpixel((170+dx, 0)) for dx in offsets]

                    def dense_sidebar():
                        frame = shot(f'files-sidebar-2x-{fw}')
                        values = files_ramp(frame.crop((fx, fy+fh-160, fx+240, fy+fh-159)))
                        return values if gradient(values) else None

                    expected_sidebar = wait(dense_sidebar, 'Files sidebar keeps a soft edge at 2×')
                    def remote_sidebar():
                        strip = menu['remote_strip'](remote, fx, 240, 1, y=fy+fh-160)
                        strip.save(run/f'files-sidebar-2x-{fw}-rfb.png')
                        return files_ramp(strip) == expected_sidebar

                    wait(remote_sidebar, 'Files sidebar matches the 2× remote framebuffer', 8)
                    record('Files keeps both filtered bands at 2×', size=[fw, fh],
                           header=files_header, sidebar=expected_sidebar)
                    original = window(FILES)
                    grip = dict(x=original['width']-12, y=original['height']-12, width=6, height=6)
                    placement['drag'](desk, grip, 160, 80, window=original)
                    wait(lambda: bounds(FILES)[2:] == (fw+320, fh+160), 'resize Files at double scale')
                    fx, fy, fw, fh = bounds(FILES)
                    wallpaper(FILES)
                    large_header = samples('files-large-title-2x', FILES, list_header)
                    wallpaper(FILES, split=170)
                    expected_sidebar = wait(dense_sidebar, 'enlarged Files sidebar keeps a soft edge')
                    wait(remote_sidebar, 'enlarged Files sidebar matches remote pixels', 8)
                    record('both bands stay filtered after dragging the Files corner at 2×',
                           size=[fw, fh], header=large_header, sidebar=expected_sidebar)
                    close(FILES)
                    desk.open_app('System Settings', SETTINGS)
                    setting('appearance')
                    wait(settings_ready, 'Appearance after checking Files at 2×')
        setting('application_blur_control')
        samples('after-disable', SETTINGS, lambda p: p == [header]*4)
        solid_sidebar('settings-unified-restored', SETTINGS)
        assert not helpers.read(preferences).get('application_blur', False)
        close(SETTINGS)
        desk.open_app('Files', FILES)
        solid_sidebar('files-unified', FILES)
        close(FILES)
        record('disabling the feature removes the region and restores the original opaque title bar')

    try:
        with helpers.launch(run, home, profile, remote=args.remote_input, demo=False) as (_, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            result['native_helper_sha256'] = hashlib.sha256(
                (ROOT/'.local/files-placement/libfiles-placement.so').read_bytes()).hexdigest()
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(helpers.Desktop(run, session, control, remote), remote)
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in reference] == identities
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
