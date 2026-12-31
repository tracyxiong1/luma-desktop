#!/usr/bin/env python3
"""Exercise rounded, independently selectable material on the actual Dock."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from capture import capture
from profile_record import write_private_json
from session_profile import SessionProfile
from control_client import ControlClient
from releasectl import Releases
from compositor_sources import presentation_sources
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
menu = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))
helpers, placement = menu['helpers'], menu['placement']
SETTINGS, LEFT, RIGHT = (menu[name] for name in ('SETTINGS', 'LEFT', 'RIGHT'))

# The default side Dock has a 6 px inset and a 16 px status slot.
SIDE_MARK_CENTER = 6 + 16 // 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--reduce-motion', action='store_true')
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--profile', choices=('debug', 'release'), default='debug')
    source.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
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
    # A pre-existing profile without appearance preferences must retain its
    # solid surfaces. Fresh profile defaults are checked by verify-dock-defaults.
    SessionProfile(profile).close()
    target = profile/'config/wallpaper.png'
    preference = profile/'config/luma/appearance.json'
    inputs = [*presentation_sources(product), 'crates/luma-compositor/src/frame_trace.rs',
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
            desk.appearance_click(SETTINGS, name)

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
        points('solid-legacy', lambda p: p[:4] == [normal['dock']]*4 and p[4:] == [LEFT, RIGHT])
        denied = desk.control.request('set_dock_material', radius=tokens['radius']['dock'])
        assert denied['status'] == 'rejected' and denied['reason'] == 'shell_registration_required'
        record('opaque legacy profile and transparent corners retain their original pixels')

        settings = desk.open_app('System Settings', SETTINGS)
        # The floating shadow extends below Settings. Keep it out of the
        # wallpaper samples used to prove that Dock corners are transparent.
        frame = wait(lambda: helpers.read(run/'display-settings.json').get('ui', {}).get('chrome', {}).get('drag'),
                     'Settings title bar')
        if settings['y'] > 42:
            placement['drag'](desk, frame, 0, 42-settings['y'], window=settings)
            wait(lambda: desk.window(SETTINGS)['y'] == 42, 'Settings clears the Dock samples')
        click('appearance')
        click('dock_material_control')
        wait(lambda: helpers.read(preference).get('translucent_dock') is True, 'Dock preference is saved')
        initial = points('dock-only', lambda p: gradient(p) and p[4:] == [LEFT, RIGHT])
        if not args.installed_bundle:
            x, y, width, height = dock_rect()
            frame = shot('rounded-rim')
            # Both left corners cover the same blue wallpaper. Compare the
            # directional glint against the inner wash at matching depths.
            def lift(offset):
                return (frame.getpixel((x+offset, y+offset))[0]
                        - frame.getpixel((x+offset, y+height-1-offset))[0])
            rim, inside = lift(7), lift(9)
            assert rim > inside + 40, (rim, inside)
            # On the blue half, compare the narrow shaded band against the
            # same wallpaper farther inside, clear of icons and separators.
            lip = [frame.getpixel((x+width//2-60, y+height-i)) for i in (1, 4, 8)]
            assert lip[0][0] > lip[2][0] + 30 and lip[1][2] < lip[2][2] - 15, lip
            record('directional reflection follows the rounded Dock edge', rim=rim, inside=inside, lip=lip)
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
        # Both points see the new window shadow. Only the upper sample also
        # picks up the bright body of Notes through the blur kernel.
        inner = (point[0], round((y+8)*scale))
        before = shot('before-window')
        background = before.getpixel(point)
        baseline = background[0] - before.getpixel(inner)[0]
        placement['drag'](desk, frame, 0, dy, window=window)
        wait(lambda: note()['y']+note()['height'] == y, 'Notes reaches the Dock edge')
        def edge_contribution():
            frame = shot('window-backdrop')
            value = frame.getpixel(point)
            return value if value[0] - frame.getpixel(inner)[0] > baseline + 9 else None

        changed = wait(edge_contribution, 'visible Notes contributes through the edge of the rounded Dock')
        placement['drag'](desk, frame, 0, -dy, window=note())
        wait(lambda: note()['y'] == window['y'], 'Notes leaves the Dock sampling region')
        wait(lambda: shot('window-retired').getpixel(point) == background, 'moved Notes leaves no backdrop residue')
        record('moving Notes into and away from the Dock edge updates the surrounding sample',
               previous=background, adjacent=changed)

        reset_trace()
        menu['wallpaper'](target, RIGHT, LEFT)
        points('wallpaper-dock', lambda p: gradient(p, True) and p[4:] == [RIGHT, LEFT])
        flipped_bar = points('wallpaper-bar', lambda p: gradient(p, True), panel=True)
        # Older installed bundles draw the changed scene directly first.
        rebuilt = {'refreshed': 2, 'reused': 0, 'direct_layers': 0}
        direct = {'refreshed': 0, 'reused': 0, 'direct_layers': 2}
        changed_filters = wait(lambda: next((row for row in filter_samples()
                                            if row == rebuilt or (args.installed_bundle and row == direct)), None),
                               'both filters replace the previous wallpaper')
        if not args.installed_bundle:
            assert all(row['direct_layers'] == 0 for row in filter_samples())
        if changed_filters == rebuilt:
            reset_trace()
        desk.send('key', 'Right', 'sleep', .12, 'key', 'Right')
        settled = rebuilt if changed_filters == direct else expected
        wait(lambda: settled in filter_samples(), 'both wallpaper filters settle after redraw')
        record('changed wallpaper replaces both cached layers and redraw settles',
               changed=changed_filters, settled=settled)
        record('both sampling buffers retire their pixels when the wallpaper changes')

        settings = desk.window(SETTINGS)
        activate_window_menu(desk.control, run, settings['id'], desk.send)
        click('dark')
        dark_dock = points('dark-dock', lambda p: gradient(p, True) and max(c[0] for c in p[:4]) < 115)
        # Require visible wallpaper color through the dark glass after the theme switch.
        minimum_span = 64 if args.installed_bundle else 74
        assert dark_dock[0][0] - dark_dock[3][0] >= minimum_span, dark_dock
        # Current menu bars use white text and the same luminance limit in both schemes.
        fixed_bar = not args.installed_bundle or tokens['material']['menuBarTintAlpha'] in (0.0, 0.04)
        def same_bar(values):
            # A cached RGBA8 pass may round a channel by one level.
            return gradient(values, True) and all(abs(a-b) <= 1 for actual, expected in zip(values, flipped_bar)
                                                  for a, b in zip(actual, expected))
        dark_menu = points('dark-bar', lambda p: same_bar(p) if fixed_bar else
                           gradient(p, True) and max(c[0] for c in p) < 115, panel=True)
        click('light')
        points('light-dock', lambda p: gradient(p, True) and max(c[0] for c in p[:4]) > max(c[0] for c in dark_dock[:4]) + 60)
        points('light-bar', lambda p: same_bar(p) if fixed_bar else
               gradient(p, True) and max(c[0] for c in p) > max(c[0] for c in dark_menu[:4]) + 60, panel=True)
        record('switching light and dark changes the tint while preserving both underlying gradients',
               dark_dock=dark_dock, dark_menu=dark_menu)
        if not args.installed_bundle:
            # The white running mark must remain distinct from the glass,
            # even over white wallpaper, without darkening the entire Dock.
            def status_mark(value, kind='running', focused=False, prefix=''):
                solid = (value,) * 3
                menu['wallpaper'](target, solid, solid)
                def painted():
                    row = next((b for b in helpers.read(run/'shell-state.json')['switcher_ui']['dock_buttons']
                                if b['desktop_id'] == 'org.luma.Notes.desktop'), None)
                    if not row or row['status_mark']['kind'] != kind:
                        return None
                    box = row['status_mark']['geometry']
                    x, y, width, height = dock_rect()
                    image = shot(f'{prefix}{kind}-{value}' + ('-focused' if focused else ''))
                    # A side Dock can shade its own transparent corner. Sample
                    # the wallpaper above the shadow before reading the mark.
                    if image.getpixel((x+3, y-32 if prefix else y+3)) != solid:
                        return None
                    cx = round(x + box['x'] + box['width']/2)
                    cy = int(y + box['y'] + box['height']/2)
                    vertical = prefix in ('left-', 'right-')
                    if vertical:
                        slot = row['geometry']
                        assert abs(cy - (y + slot['y'] + slot['height']/2)) <= 1, (box, slot)
                        edge = x if prefix == 'left-' else x + width
                        assert abs(cx - edge) == SIDE_MARK_CENTER, (box, edge, cx)
                    line = [image.getpixel((cx, cy+i) if vertical else (cx+i, cy))[0] for i in range(-6, 6)]
                    if kind == 'minimized':
                        # White paper needs the dark rim to separate the line
                        # from the background. A font arrow cannot fill the span.
                        if min(line[3:9]) < 240 or min(line[:3]) >= 145 or min(line[9:]) >= 145:
                            return None
                        if focused:
                            # Check the rim toward the closest focus stroke.
                            if vertical:
                                # The ring surrounds the artwork now, inside the running mark.
                                direction = 1 if prefix == 'left-' else -1
                                # The two center pixels straddle cx. Start on the
                                # outer one so left and right sample mirrored offsets.
                                outer = cx - 1 if direction > 0 else cx
                                rim = [image.getpixel((outer + direction*i, cy))[0] for i in range(1, 8)]
                                if min(rim[:3]) >= 145 or max(rim[5:]) <= 235:
                                    return None
                            else:
                                # The bottom focus stroke sits five pixels below the mark center.
                                below = [image.getpixel((cx, cy+i))[0] for i in range(1, 6)]
                                if not (min(below[:2]) < 145 and max(below[2:]) > 235):
                                    return None
                        return line, []
                    if (line[0] > 205 if value else line[0] < 100):
                        # At 1x the unpinned strip separates Settings from
                        # Switcher and the last tool from Trash.
                        center = x + width//2
                        edges = [[image.getpixel((center+offset+i, y+height//2))[0]
                                  for i in range(-3, 3)] for offset in (-62, 190)]
                        for offset in (-62, 190):
                            for sign in (-1, 1):
                                contrasts = []
                                for distance in (10, 17, 20):
                                    row_y = y + height//2 + sign*distance
                                    strip = [image.getpixel((center+offset+i, row_y))[0] for i in range(-3, 3)]
                                    contrasts.append(max(strip)-min(strip))
                                assert contrasts[0] > contrasts[1] > contrasts[2], (offset, sign, contrasts)
                        return line, edges
                line, edges = wait(painted, kind+' indicator over wallpaper '+str(value))
                assert min(line[5:7]) >= 240 and max(min(line[:5]), min(line[7:])) < 145, line
                for edge in edges:
                    contrast = edge[0]-min(edge) if value else max(edge)-edge[0]
                    assert contrast >= 40, (value, edge)
                if edges:
                    record('both glass dividers remain visible on '+str(value), edges=edges)
                return line

            settings = desk.window(SETTINGS)
            frame = helpers.read(run/'display-settings.json')['ui']['chrome']['drag']
            placement['drag'](desk, frame, 240-settings['x'], 0, window=settings)
            wait(lambda: desk.window(SETTINGS)['x'] == 240, 'Settings clears both display edges')
            bright = status_mark(255)
            # The shadow is outside the input rectangle and should fade out
            # before reaching the display edge. Use a blank white background.
            x, y, width, height = dock_rect()
            frame = shot('dock-shadow')
            bottom = y + height
            inset = frame.height - bottom
            assert inset >= 6, inset
            offsets = (0, 4, 8, 14) if inset >= 15 else (0, inset//3, 2*inset//3, inset-1)
            def shade(dx):
                return [frame.getpixel((x+dx, bottom+i))[0] for i in offsets]
            levels = shade(width//2)
            assert levels[0] < 205 and levels[0] < levels[1] < levels[2] < levels[3], levels
            assert levels[3] >= 252, levels
            assert min(shade(0)[0], shade(width-1)[0]) > levels[0] + 40
            assert frame.getpixel((x+width//2, y-1)) == (255, 255, 255)
            record('bottom Dock casts a tapered shadow clear of the top and outer corners', red=levels)
            def position(side):
                def ui():
                    return helpers.read(run/'display-settings.json')['ui']
                click('dock_position_control')
                wait(lambda: ui()['dock_position_popup'] and ui()['dock_position_highlighted'] >= 0,
                     'Dock position menu highlights the current choice')
                desk.send('mousemove', 640, 300)
                index = ('left', 'bottom', 'right').index(side)
                for _ in range(4):
                    current = ui()['dock_position_highlighted']
                    if current == index:
                        break
                    desk.send('key', 'Down' if current < index else 'Up')
                    try:
                        wait(lambda: ui()['dock_position_highlighted'] != current, 'highlight moves', timeout=2)
                    except AssertionError:
                        # The pointer can briefly reselect the original row while
                        # the remote popup opens. Only retry inside the same menu.
                        shot('position-highlight-'+side)
                        if not ui()['dock_position_popup']:
                            raise
                assert ui()['dock_position_highlighted'] == index, (side, ui()['dock_position_highlighted'])
                desk.send('key', 'Return')
                wait(lambda: desk.state()['dock_position'] == side and ui()['dock_position'] == side
                     and helpers.read(run/'shell-state.json')['switcher_ui']['dock_scroll']['vertical'] == (side != 'bottom'),
                     'Dock moves to '+side)

            screen = frame.width
            side_levels = None
            for side in ('left', 'right'):
                position(side)
                def side_shadow():
                    sx, sy, sw, sh = dock_rect()
                    if sw >= sh:
                        return None
                    image = shot('shadow-'+side)
                    # The compositor can paint the shadow before Qt commits
                    # the vertical layout and finishes painting Notes. Check
                    # the yellow header spans both sides of the centerline.
                    if not args.installed_bundle:
                        center = sx + sw//2
                        def yellow(x, y):
                            r, g, b = image.getpixel((x, y))
                            return r > 225 and g > 155 and b < 145
                        if not any(yellow(center-14, row) and yellow(center+14, row)
                                   for row in range(sy+sh//2, sy+sh-60)):
                            return None
                    edge, step = (sx-1, -1) if side == 'left' else (sx+sw, 1)
                    samples = [image.getpixel((edge+step*i, sy+sh//2))[0] for i in (0, 4, 8, 14)]
                    if samples[0] >= 205:
                        return None
                    assert all(a < b for a, b in zip(samples, samples[1:])) and samples[-1] >= 252, samples
                    # Notes covers the midpoint of the old left edge after reflow.
                    assert image.getpixel((screen-1-edge, sy+sh*5//6)) == (255, 255, 255)
                    assert image.getpixel((screen//2, bottom)) == (255, 255, 255)
                    return samples
                measured = wait(side_shadow, side+' shadow replaces the previous shadow')
                # All edges share contact depth, but only the two side
                # insets have room for the same full-length falloff.
                assert abs(measured[0] - levels[0]) <= 2, measured
                if side_levels is not None:
                    assert max(abs(a-b) for a,b in zip(measured, side_levels)) <= 2, measured
                side_levels = measured
                record(side+' Dock shadow follows the display edge', red=measured)
            def mark_state(kind):
                ui = helpers.read(run/'shell-state.json')['switcher_ui']
                return next((row['status_mark'] for row in ui['dock_buttons']
                             if row['desktop_id'] == 'org.luma.Notes.desktop'
                             and row['status_mark']['kind'] == kind), None)

            if args.reduce_motion:
                write_private_json(preference, dict(helpers.read(preference), reduce_motion=True))
                wait(lambda: helpers.read(run/'shell-state.json')['switcher_ui']['motion']['reduced'],
                     'Shell adopts reduced motion before minimization')
            original = note()['id']
            def check_minimize(side):
                prefix = '' if side == 'bottom' else side+'-'
                def positioned_mark():
                    mark = mark_state('running')
                    if not mark or side == 'bottom':
                        return mark
                    box = mark['geometry']
                    center = box['x'] + box['width']/2
                    target = SIDE_MARK_CENTER if side == 'left' else dock_rect()[2] - SIDE_MARK_CENTER
                    return mark if center == target else None
                initial = wait(positioned_mark, side+' running mark reaches the outer edge')
                activate_window_menu(desk.control, run, original, desk.send, operation='minimize')
                wait(lambda: desk.state()['dock_keyboard']['active'], 'minimize returns keyboard focus to the Dock')
                status_mark(0, 'minimized', focused=True, prefix=prefix)
                desk.send('key', 'Escape')
                wait(lambda: not desk.state()['dock_keyboard']['active'], 'Dock focus ring retires')
                dim_line = status_mark(0, 'minimized', prefix=prefix)
                bright_line = status_mark(255, 'minimized', prefix=prefix)
                collapsed = mark_state('minimized')
                activate_window_menu(desk.control, run, original, desk.send)
                assert note()['id'] == original and not note()['minimized']
                restored = wait(lambda: mark_state('running'), 'Notes returns to its running mark')
                step = 0 if args.reduce_motion else 1
                assert collapsed['transitions'] == initial['transitions'] + step, (initial, collapsed)
                assert restored['transitions'] == collapsed['transitions'] + step, (collapsed, restored)
                assert initial['geometry'] == collapsed['geometry'] == restored['geometry']
                record(side+' minimize and restore keep the mark centered and respect reduced motion',
                       reduced=args.reduce_motion, transitions=restored['transitions'] - initial['transitions'])
                activate_window_menu(desk.control, run, settings['id'], desk.send)
                record(side+' grouped Notes changes to a line on both backgrounds and restores the same window',
                       dim=dim_line, bright=bright_line)

            check_minimize('right')
            position('left')
            check_minimize('left')
            position('bottom')
            wait(lambda: dock_rect() == (x, y, width, height), 'original bottom geometry returns')
            dim = status_mark(0)
            record('running dot keeps a white center and dark edges over white and black', bright=bright, dim=dim)
            check_minimize('bottom')
            menu['wallpaper'](target, RIGHT, LEFT)
            points('restored-gradient', lambda p: gradient(p, True) and p[4:] == [RIGHT, LEFT])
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
        options = {} if args.installed_bundle else {'extra_args': ('--profile', args.profile)}
        with launch(run, home, profile, remote=args.remote_input, **options) as (process, live):
            result['profile'] = live['compositor_build']['profile']
            if not args.installed_bundle:
                assert result['profile'] == args.profile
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
