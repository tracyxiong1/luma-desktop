#!/usr/bin/env python3
"""Check the README preview in an isolated desktop."""
import argparse
from contextlib import ExitStack
from pathlib import Path
import runpy
import tempfile
import time

from capture import capture
from control_client import ControlClient
from validation_remote import RemoteInput
from profile_record import read_private_json, write_private_json
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def check_dock_corners(image, dock, scale, first, trash):
    # Read inward from each edge. The upper-left reflection is the
    # brightest, while the lower-left corner faces away from the light.
    # Stop at the artwork bounds so a tile or metal rim isn't read as glass.
    bounds = {1: (first['x'] + first['width']/2, 48),
              -1: (dock['width'] - trash['x'] - trash['width']/2, 53)}
    for sx, sy, contrast in ((1, 1, 130), (-1, 1, 80), (1, -1, 45), (-1, -1, 75)):
        x = int((dock['x'] + (dock['width'] if sx < 0 else 0)) * scale + .5) - (sx < 0)
        y = int((dock['y'] + (dock['height'] if sy < 0 else 0)) * scale + .5) - (sy < 0)
        center, size = bounds[sx]
        for dx in range(round(4 * scale), round(20 * scale)):
            depth = (dock['height'] - size)/2 if dx >= round((center - size/2) * scale) else 20
            levels = [image.getpixel((x + sx * dx, y + sy * dy))[1]
                      for dy in range(-1, round(depth * scale))]
            sample = (scale, sx, sy, dx, levels)
            assert max(levels) - min(levels) >= contrast, sample
            assert max(b - a for a, b in zip(levels, levels[1:])) <= 139, sample


def check_magnified_pin(image, pin, x, cy):
    # The 120px artwork grows up from the resting tile's bottom edge.
    y = cy - 12
    if pin == 'org.luma.Files.desktop':
        # Left eye against the white face.
        levels = [image.getpixel((x+i, y-18))[1] for i in range(-35, -18)]
        threshold = 140
    elif pin == 'org.luma.Terminal.desktop':
        # Cursor above the lower metallic rim.
        levels = [image.getpixel((x+15, y+i))[1] for i in range(7, 26)]
        threshold = 125
    elif pin == 'org.luma.Notes.desktop':
        # White stitch against the amber binding.
        levels = [image.getpixel((x+5, y+i))[1] for i in range(-37, -22)]
        threshold = 60
    elif pin == 'org.luma.Settings.desktop':
        # Top spoke against the recessed gear.
        levels = [image.getpixel((x+i, y-21))[1] for i in range(-14, 15)]
        threshold = 120
    else:
        raise AssertionError(pin)
    assert max(b-a for a, b in zip(levels, levels[1:])) >= threshold, (pin, levels)


def check_layout_menu(desk, files_ui, screenshot, base, scale):
    window = desk.window('org.luma.Files')
    green = files_ui()['chrome']['fullscreen']
    desk.send('mousemove', *desk.hit_point(window, green))
    tiles = wait(lambda: files_ui()['chrome']['tileActions'], 'green button opens window layouts')
    assert len(tiles) == 8 and tiles[0]['enabled']
    # Pause in the toolbar clearance for longer than the 220ms dismissal timer.
    gap = dict(green, y=green['y'] + green['height'] + 2, height=0)
    desk.send('mousemove', *desk.hit_point(window, gap))
    wait(lambda: not files_ui()['chrome']['fullscreen']['hovered'], 'pointer leaves green')
    time.sleep(0.4)
    assert files_ui()['chrome']['tileActions'], 'layout menu closed in the gap below green'
    desk.send('mousemove', *desk.hit_point(window, tiles[0]))

    def highlighted_layout():
        chrome = files_ui()['chrome']
        if not chrome['layoutShortcut'] or not chrome['layoutHeading']:
            return None
        image = screenshot()
        cx, cy = desk.hit_point(window, tiles[0])
        sample = image.crop((cx-round(20*scale), cy-round(14*scale), cx+round(20*scale), cy+round(14*scale))).convert('RGB')
        if sum(b-r > 100 for r, g, b in sample.get_flattened_data()) > 500*scale*scale:
            return image

    layout = wait(highlighted_layout, 'left tile highlighted with shortcut')
    layout.save(base/'layouts.png')
    actions = files_ui()['chrome']['layoutActions']
    # The 22px heading immediately above the grid shares its right
    # edge with Fill and Center in these noncompact windows.
    heading = dict(actions[0], y=tiles[0]['y']-22, height=22)
    starts = []
    for action in [heading, *actions[:2]]:
        right, cy = desk.hit_point(window, dict(action, x=action['x']+action['width'], width=0))
        left, half = right-round(50*scale), round(7*scale)
        band = layout.crop((left, cy-half, right-round(27*scale), cy+half)).convert('L')
        ink = band.point(lambda v: 255 if v < 173 else 0)
        bounds = ink.getbbox()
        assert bounds, action
        starts.append(left + bounds[0])
        mark = ink.crop((bounds[0], 0, bounds[0]+round(8*scale), 2*half)).getbbox()
        assert abs(mark[1] + mark[3] - 2*half) <= 2, (action, mark)
    assert len(starts) == 3 and len(set(starts)) == 1, starts
    print('Control columns', starts, flush=True)
    fullscreen = actions[-1]
    desk.send('mousemove', *desk.hit_point(window, fullscreen))

    def fullscreen_highlight():
        image = screenshot()
        x, y = desk.hit_point(window, dict(fullscreen, width=35))
        # Both diagonal triangles turn white on the blue selection.
        def red(dx, dy):
            return image.getpixel((x + round(dx*scale), y + round(dy*scale)))[0]
        if (min(red(-4, -4), red(4, 4)) > 220 and
                max(red(-4, 4), red(4, -4), red(0, 0)) < 80):
            return image

    wait(fullscreen_highlight, 'fullscreen diagonal pair on hover').save(base/'fullscreen-hover.png')
    desk.send('mousemove', 20, 200)
    wait(lambda: not files_ui()['chrome']['tileActions'], 'window layout menu dismisses')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--remote", action="store_true")
    parser.add_argument("--profile", choices=("debug", "release"), default="debug")
    parser.add_argument('--dock-scale', type=float, choices=(1.25, 1.5, 2), help='check the scaled Dock and window layout menu')
    parser.add_argument('--media-places', action='store_true', help='check custom media folders in Files')
    args = parser.parse_args()
    if args.media_places and args.dock_scale:
        parser.error('media places use the standard preview size')
    if args.remote and args.dock_scale:
        parser.error('scaled Dock captures use the local host window')
    base = Path(tempfile.mkdtemp(prefix='desktop-preview-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run = base/'session'
    flags = ['--desktop-preview', '--profile', args.profile]
    if args.dock_scale:
        flags.extend(['--max-output-size', '3200x2400'])
    with tempfile.TemporaryDirectory(dir=base) as home:
        with SESSION['launch'](run, Path(home), None, demo=False, remote=args.remote,
                               extra_args=flags) as (_, session):
            assert session['session_profile'] is None
            config = run/'config/luma'
            if args.media_places:
                media = {'Pictures': '照片', 'Music': '唱片', 'Movies': '视频'}
                for name in media.values():
                    (Path(home)/name).mkdir()
                (config.parent/'user-dirs.dirs').write_text(
                    'XDG_DESKTOP_DIR="$HOME/"\nXDG_DOCUMENTS_DIR="$HOME/"\n'
                    'XDG_DOWNLOAD_DIR="$HOME/"\nXDG_PICTURES_DIR="$HOME/照片"\n'
                    'XDG_MUSIC_DIR="$HOME/唱片"\nXDG_VIDEOS_DIR="$HOME/视频"\n')
            appearance = read_private_json(config/'appearance.json', 4096)
            assert all(appearance[k] for k in ('translucent_menu_bar', 'translucent_dock',
                                                'translucent_popups', 'application_blur', 'dock_magnification'))
            pins = read_private_json(config/'dock-pins.json', 4096)['entries']
            assert pins[0] == 'org.luma.Files.desktop' and pins[-2:] == ['org.luma.Notes.desktop', 'org.luma.Settings.desktop']

            def ready():
                state = SESSION['read'](run/'shell-state.json')
                ui = state.get('switcher_ui', {})
                return (ui.get('dock_magnification') and
                        [row['desktop_id'] for row in ui['dock_buttons']] == pins and
                        not any(w['role'] == 'application' for w in state['state']['windows']))

            wait(ready, 'first-run Dock without demo windows')

            def painted(image):
                w, h = image.size
                bar = image.crop((0, 0, 120, 28)).convert('L')
                dock = image.crop((w//2-120, h-76, w//2+120, h-12)).convert('L')
                coast = image.crop((0, 28, w, h-82)).convert('L')
                if all(high-low > 100 for low, high in (area.getextrema() for area in (bar, dock, coast))):
                    return image

            with ControlClient(session['runtime']) as control, ExitStack() as cleanup:
                remote = None
                if args.remote:
                    remote = RemoteInput(session, run, control)
                    cleanup.callback(remote.close, control)
                    strip = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))['remote_strip']
                    size = remote.handshake

                def screenshot():
                    if remote:
                        return strip(remote, 0, size['width'], size['height'])
                    return capture(session['display'], session['xauthority'], None, session['host_window'])

                desk = SESSION['Desktop'](run, session, control, remote)
                scale = args.dock_scale or 1
                if args.dock_scale:
                    response = control.request('configure_output', width=1024, height=768, scale=scale)
                    assert response['status'] == 'accepted', response
                    wait(lambda: desk.state()['outputs'][0]['presented_configuration_id'] == response['configuration_id'],
                         'scaled output presented')
                state = SESSION['read'](run/'shell-state.json')
                dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
                pins_by_id = {r['pin_id']: 'application:'+str(r['id']) for r in state['dock_applications']}
                buttons = {b['key']: b['geometry'] for b in state['switcher_ui']['dock_controls']}

                # The click target can exclude the chooser. Artwork centers
                # on the whole button even when that target is narrower.
                pin_boxes = {b['key']: b['geometry'] for b in state['switcher_ui']['dock_buttons']}
                previous_strip = None

                def dividers(hover=None):
                    nonlocal previous_strip
                    ui = SESSION['read'](run/'shell-state.json')['switcher_ui']
                    # Locate the midpoint of the facing artwork edges. Magnification
                    # moves the neighbours as well as resizing the hovered tile.
                    tiles = {r['key']: (r['tool_scale'], r['tool_spread']) for r in ui['dock_controls']}
                    tiles.update({r['key']: (r['icon_scale'], r['icon_spread']) for r in ui['dock_buttons']})
                    # The 53px bin has 9.5px of headroom, versus 12px for a square tile.
                    if hover and tiles[hover][0] < (1.17 if hover == 'trash' else 1.23):
                        return None
                    if not hover and any(zoom != 1 or shift for zoom, shift in tiles.values()):
                        return None
                    def midpoint(before, after):
                        zoom_a, shift_a = tiles[before]
                        zoom_b, shift_b = tiles[after]
                        return (shift_a + 24 * (zoom_a - 1) + shift_b - 24 * (zoom_b - 1)) / 2
                    left = midpoint(pins_by_id[pins[-1]], 'launcher')
                    right = midpoint('top-menus', 'trash')
                    image = painted(screenshot())
                    if image is None:
                        return None
                    # A dark stroke and a bright stroke must have the same
                    # physical width, with clear glass on both sides.
                    stroke = round(scale)
                    cy = round((dock['y'] + dock['height']/2) * scale)
                    for key, offset in (('launcher', left), ('trash', right)):
                        # The narrower Trash silhouette shifts its resting divider by 2 logical pixels.
                        edge = buttons[key]['x'] - 4.5 + (2 if key == 'trash' else 0)
                        # Surface position and the local grid snap independently.
                        cx = int(dock['x'] * scale + .5) + int((edge + offset) * scale + .5)
                        band = image.crop((cx-stroke-1, cy-6, cx+stroke+1, cy+6)).convert('L')
                        for y in range(band.height):
                            row = [band.getpixel((x, y)) for x in range(band.width)]
                            if (max(row[1:1+stroke]) > row[0]-8 or
                                    min(row[1+stroke:-1]) < row[-1]+30):
                                return None
                    # State updates can precede presentation. Compare the painted
                    # artwork across polls before measuring magnified edges.
                    if scale == 2 and hover:
                        strip = (hover, image.crop(tuple(round(v * scale) for v in (
                            dock['x'], dock['y'], dock['x'] + dock['width'],
                            dock['y'] + dock['height']))).tobytes())
                        settled = previous_strip == strip
                        previous_strip = strip
                        if not settled:
                            return None
                        tool = pin_boxes.get(hover, buttons[hover])
                        center = round((dock['x'] + tool['x'] + tool['width']/2) * scale)
                        if hover in pins_by_id.values():
                            pin = next(pin for pin, key in pins_by_id.items() if key == hover)
                            check_magnified_pin(image, pin, center, cy)
                            return image
                        if hover == 'trash':
                            # The silver lip drops sharply into the dark interior.
                            levels = [image.getpixel((center, y))[1] for y in range(cy-70, cy-58)]
                            assert max(a-b for a, b in zip(levels, levels[1:])) >= 125, levels
                            return image
                        if hover == 'launcher':
                            # Two separate white strokes in the amber notes tile.
                            levels = [image.getpixel((center, y))[1] for y in range(cy-48, cy-32)]
                            assert min(max(levels[:7]), max(levels[9:])) >= 245, levels
                            assert max(b-a for a, b in zip(levels[7:], levels[8:])) >= 65, levels
                            return image
                        # Sample both edges of the first orange stroke. At peak
                        # scale its center is 12/64 of a 120px tile above center,
                        # with the tile lifted another 12px by bottom anchoring.
                        x = center - 6
                        levels = [image.getpixel((x, y))[1] for y in range(cy-41, cy-27)]
                        steps = [b-a for a, b in zip(levels, levels[1:])]
                        assert min(steps) <= -130 and max(steps) >= 130, (x, cy, levels)
                    return image

                def reduced_motion(enabled):
                    write_private_json(config/'appearance.json', dict(appearance, reduce_motion=enabled))
                    wait(lambda: SESSION['read'](run/'shell-state.json')['switcher_ui']['motion']['reduced'] == enabled,
                         'apply the motion preference')

                # Keep the pointer and its magnification wave off the resting Dock.
                desk.send("mousemove", 20, 200)
                desktop_image = wait(dividers, 'both dividers painted beside the initial pins')
                desktop_image.save(base/'desktop.png')
                # The miniature terminal needs both the chevron and the cursor.
                tool = buttons['windows']
                cx = dock['x'] + tool['x'] + tool['width']/2
                cy = dock['y'] + dock['height']/2
                for start, end in ((-16, -12), (-11, -8)):
                    area = desktop_image.crop(tuple(round(v * scale) for v in
                                                   (cx+start, cy+8, cx+end, cy+14))).convert('RGB')
                    assert max(min(rgb) for rgb in area.get_flattened_data()) > 170, (scale, start)
                if scale == 2:
                    # A one-logical-pixel inset used to create a second bright
                    # stripe two physical pixels inside the glass.
                    x, y = dock['x'] * 2, dock['y'] * 2
                    for dx, dy, sx, sy in ((0, dock['height'], 1, 0), (96, 0, 0, 1)):
                        levels = [desktop_image.getpixel((x + dx + i*sx, y + dy + i*sy))[1]
                                  for i in range(5)]
                        assert all(b <= a + 3 for a, b in zip(levels, levels[1:])), levels
                check_dock_corners(desktop_image, dock, scale, pin_boxes[pins_by_id[pins[0]]], buttons['trash'])

                # A vertical slice through the lower Control Center thumb
                # should show two distinct gaps between the thumb and rim.
                panel = SESSION['read'](run/'shell-state.json')['top_panel']
                control_box = panel['control_button']
                center = control_box['x'] + control_box['width']/2
                column = int((center + 4.5) * scale)
                pixels = desktop_image.crop((column, 0, column+1, round(28*scale))).convert('L')
                def band(top, bottom):
                    return [pixels.getpixel((0, y)) for y in range(round(top*scale), round(bottom*scale))]

                rim = min(max(band(15, 16)), max(band(21, 22)))
                thumb = max(band(17, 20))
                gap = max(min(band(16, 17)), min(band(20, 21)))
                assert min(rim, thumb) - gap >= 95, (scale, rim, thumb, gap)
                # Check the center of the clapper, where an open curve
                # used to leave a notch at high output scales.
                bell = panel['notification_button']
                bx = (bell['x'] + bell['width']/2) * scale
                by = round((bell['y'] + bell['height']/2 + 6) * scale)
                edge = desktop_image.crop((round(bx-scale), by-1, round(bx+scale), by+1)).convert('L')
                assert all(edge.getpixel((x, 1)) - edge.getpixel((x, 0)) >= 150
                           for x in range(edge.width)), (scale, list(edge.get_flattened_data()))

                if scale == 2:
                    for pin, name in zip(pins[1:3], ('terminal', 'notes')):
                        key = pins_by_id[pin]
                        desk.send('mousemove', *desk.hit_point(dock, buttons[key]))
                        wait(lambda: dividers(key), 'settled artwork at '+name).save(base/(name+'.png'))
                for key, name in ((pins_by_id[pins[-1]], 'settings'), ('launcher', 'launcher'),
                                  ('top-menus', 'top-menus'), ('trash', 'trash'),
                                  (pins_by_id[pins[0]], 'files-pin')):
                    desk.send('mousemove', *desk.hit_point(dock, buttons[key]))
                    wait(lambda: dividers(key), 'divider spacing at '+name).save(base/(name+'.png'))
                    if key == 'trash':
                        reduced_motion(True)
                        wait(lambda: dividers('trash'), 'both dividers follow instant magnification over Trash').save(base/'reduced.png')
                        reduced_motion(False)
                desk.click(dock, buttons[pins_by_id[pins[0]]])
                wait(lambda: (w := desk.window('org.luma.Files')) and w['active'], 'Files opens')
                desk.send('mousemove', 20, 200)

                def files_ui():
                    return SESSION['read'](run/'files-state.json').get('ui', {})

                wait(lambda: files_ui().get('chrome', {}).get('height') == 52, 'unified Files title bar')

                if args.dock_scale:
                    check_layout_menu(desk, files_ui, screenshot, base, scale)
                    return

                def controls_painted():
                    chrome = files_ui()['chrome']
                    window = desk.window('org.luma.Files')
                    image = screenshot()
                    inset = chrome['height'] // 2
                    for index, key in enumerate(('close', 'minimize', 'fullscreen')):
                        box = chrome[key]
                        cx = 26 + 20 * index
                        if not box['x'] < cx < box['x'] + box['width']:
                            return None
                        # Check the painted diameter, not just the larger input target.
                        for dx, dy in ((-4, 0), (4, 0), (0, -4), (0, 4)):
                            pixel = image.getpixel((window['x'] + cx + dx, window['y'] + int(inset) + dy))
                            rgb = bytes.fromhex(box['fill'][1:])
                            if max(abs(a-b) for a, b in zip(pixel, rgb)) > 25:
                                return None
                    return image

                def sidebar_blue(image, window, x, y):
                    r, g, b = image.getpixel((window['x'] + x, window['y'] + y))[:3]
                    return b - r

                def files_painted():
                    image = controls_painted()
                    if image is None:
                        return None
                    # The locations model may populate after the title bar appears.
                    window = desk.window('org.luma.Files')
                    x, y = window['x'] + 18, window['y'] + 99
                    home = image.crop((x, y, x + 18, y + 18)).convert('RGB')
                    # The Home glyph can paint before the selection tint settles.
                    if (sum(b - r > 80 for r, g, b in home.get_flattened_data()) >= 50
                            and all(sidebar_blue(image, window, dx, 108) > 25 for dx in (12, 157))):
                        return image

                def check_column_join(image, width, height):
                    # Sample the clear margin beside the final toolbar button.
                    window = desk.window("org.luma.Files")
                    x, y = window['x'] + width - 6, window['y'] + height
                    above, below = (image.getpixel((x, row))[:3] for row in (y - 1, y))
                    assert min(below) >= 250 and max(abs(a - b) for a, b in zip(above, below)) <= 2, (width, above, below)

                initial = wait(files_painted, 'window controls and Home sidebar icon')
                initial.save(base/'files.png')
                # The 170 px sidebar has a 4 px frame and 8 px of clear glass
                # on both sides of Home. Its icon shares the close button axis.
                window = desk.window('org.luma.Files')
                edges = [sidebar_blue(initial, window, x, 108) for x in (11, 12, 157, 158)]
                assert [v > 25 for v in edges] == [False, True, True, False], edges
                columns = [x for x in range(14, 40)
                           if any(sidebar_blue(initial, window, x, y) > 80 for y in range(99, 117))]
                assert abs(columns[0] + columns[-1] - files_ui()['chrome']['height']) <= 2, columns
                if args.media_places:
                    def listing():
                        return SESSION['read'](run/'files-state.json')
                    locations = [row for row in listing()['places'] if row.get('standard') and not row['mount']]
                    assert [row['label'] for row in locations] == ['Home', *media], locations
                    def symbol(image, box, inset):
                        left, top = round(box['x']) + inset, round(box['y'])
                        dots = {(x, y) for x in range(17) for y in range(round(box['height']))
                                if sidebar_blue(image, left+x, top+y) > 80}
                        if not dots:
                            return set()
                        first = min(y for x, y in dots)
                        return {(x, y-first) for x, y in dots}

                    title_marks = set()
                    for label, name in media.items():
                        destination = str(Path(home)/name)
                        row = next(item['geometry'] for item in files_ui()['visiblePlaces']
                                   if item['path'] == destination)
                        reference = symbol(initial, row, 6)
                        assert len(reference) >= 35, label
                        desk.click(window, row)
                        wait(lambda: (state := listing())['path'] == destination
                             and not state['busy'] and not state['error'], 'open '+label)

                        def painted_place():
                            image = screenshot()
                            crumb = files_ui()['crumbs'][-1]
                            if crumb['label'] != name:
                                return None
                            path_icon = symbol(image, crumb['geometry'], 20)
                            # Antialiasing differs over glass and the white path bar.
                            if len(reference & path_icon) < 0.75 * len(reference | path_icon):
                                return None
                            return image

                        frame = wait(painted_place, 'path bar symbol for '+label)
                        frame.save(base/(label+'.png'))
                        x = window['x'] + round(files_ui()['tabs']['x']) + 14
                        y = window['y'] + 28
                        title_marks.add(frame.crop((x-5, y-5, x+5, y+5)).tobytes())
                    assert len(title_marks) == len(media), 'each folder has a distinct title mark'
                    return
                search = files_ui()['nameFilterButton']
                right_inset = window['width'] - (search['x'] + search['width']/2)
                assert right_inset == files_ui()['chrome']['height']/2, (right_inset, search)
                check_column_join(initial, 940, 52)
                # The path bar fades from the list into the status area.
                trail = files_ui()['trailBox']
                tx, ty = desk.hit_point(desk.window('org.luma.Files'), trail)
                half = int(trail['height'] / 2)
                levels = [initial.getpixel((tx, ty + dy))[0] for dy in (-half, 1-half, 0, half-1)]
                line, top, middle, bottom = levels
                assert 10 <= top - line <= 22 and top > middle > bottom, levels
                check_layout_menu(desk, files_ui, screenshot, base, scale)
                window = desk.window('org.luma.Files')
                resize = files_ui()['resizeFrame']
                handle = next(h for h in resize['handles'] if h['name'] == 'right')
                x, y = desk.hit_point(window, dict(x=resize['origin']['x'] + handle['x'],
                                                   y=resize['origin']['y'] + handle['y'],
                                                   width=handle['w'], height=handle['h']))
                desk.send('mousemove', x, y, 'mousedown', 1)
                try:
                    wait(lambda: control.request('metrics').get('pointer_resize_window') == window['id'],
                         'grab the Files resize handle')
                    for width in (939, 880, 879, 760):
                        desk.send('mousemove', x + width - resize['width'], y)
                        wait(lambda: files_ui()['resizeFrame']['width'] == width, f'{width}px toolbar')
                        ui = files_ui()
                        assert ui['unifiedToolbar'] and ui['singleToolbar'] == (width >= 880)
                        assert ui['chrome']['drag']['width'] >= 96
                        group = [ui['chrome']['fullscreen'], ui['sidebarButton'], ui['back'], ui['forward']]
                        assert all(a['x'] + a['width'] <= b['x'] for a, b in zip(group, group[1:]))
                        assert group[-1]['x'] + group[-1]['width'] <= ui['listing']['x'] - 11
                    def medium_frame():
                        image = controls_painted()
                        if image is None:
                            return None
                        # The last presented frame can lag one resize behind the model.
                        y_mid = window['y'] + 200
                        edge = window['x'] + 760
                        if (min(image.getpixel((edge-12, y_mid))[:3]) > 230 and
                                min(image.getpixel((edge+12, y_mid))[:3]) < 210):
                            return image
                    medium = wait(medium_frame, '760px window edge and controls')
                    medium.save(base/'medium.png')
                    # Keep the space between the search lens and the path clear,
                    # while retaining both the chevron and the complete Home icon.
                    search, trail = ui['nameFilterButton'], ui['trailBox']
                    cx = window['x'] + round(search['x'] + search['width']/2)
                    cy = window['y'] + round(search['y'] + search['height']/2)
                    start = window['x'] + round(trail['x'])
                    gap = medium.crop((cx + 7, cy - 4, start, cy + 2)).convert('L')
                    assert gap.width >= 12 and gap.getextrema()[0] > 190, (gap.width, gap.getextrema())
                    arrow = medium.crop((start + 5, cy - 5, start + 13, cy + 5)).convert('L')
                    assert arrow.getextrema()[0] < 130, arrow.getextrema()
                    home = medium.crop((start + 20, cy - 9, start + 37, cy + 9)).convert('RGB')
                    assert sum(b - r > 80 for r, g, b in home.get_flattened_data()) >= 50
                    check_column_join(medium, 760, 52 + 44)
                finally:
                    desk.send('mouseup', 1)

                def click_tool(key):
                    desk.click(desk.window('org.luma.Files'), files_ui()[key])

                def both_tabs():
                    ui = files_ui()
                    strip = ui['tabs']
                    targets = [row['geometry'] for row in ui['tabTargets']]
                    if (ui['busy'] or len(targets) != 2 or ui['trailBox']['width'] < 100
                            or ui['chrome']['drag']['width'] < 96
                            or targets[0]['x'] < strip['x']
                            or targets[-1]['x'] + targets[-1]['width'] > strip['x'] + strip['width']):
                        return None
                    image = medium_frame()
                    if image is None:
                        return None
                    for target in targets:
                        cx, cy = desk.hit_point(window, target)
                        label = image.crop((cx-20, cy-7, cx+20, cy+7)).convert('L')
                        if sum(label.histogram()[:130]) < 30:
                            return None
                    return image

                click_tool('changeView')
                wait(lambda: files_ui()['iconView'], 'medium icon view')
                add_point = desk.hit_point(window, files_ui()['newTab'])
                if remote:
                    desk.send('mousemove', *add_point, 'click', 1, 'sleep', .12, 'click', 1)
                else:
                    desk.send('mousemove', *add_point, 'click', '--repeat', 2, '--delay', 120, 1)
                wait(lambda: len(files_ui()['tabTargets']) == 3, 'repeat New Tab at the same point', 3)
                click_tool('closeTab')
                wait(both_tabs, 'return to two tabs with Reopen visible')
                assert desk.hit_point(window, files_ui()['newTab']) == add_point
                click_tool('closeTab')

                def restore_button():
                    ui = files_ui()
                    box = ui['reopenTab']
                    if not box or ui['tabPicker'] or box['x'] < ui['chrome']['drag']['x'] + 96:
                        return None
                    if box['x'] + box['width'] + 2 != ui['newTab']['x']:
                        return None
                    image = medium_frame()
                    if image is None:
                        return None
                    cx, cy = desk.hit_point(window, box)
                    icon = image.crop((cx-9, cy-9, cx+9, cy+9)).convert('L')
                    return box if sum(icon.histogram()[:145]) >= 20 else None

                desk.click(window, wait(restore_button, 'restore icon painted before New Tab'))
                wait(lambda: files_ui().get('tabPicker'), 'two tabs after restoring the closed tab')
                desk.send('mousemove', 30, 40)

                restored = wait(both_tabs, 'two complete Home tabs and a readable path')
                restored.save(base/'tabs.png')
                # Shrinking the tab strip must not leave a partial capsule
                # behind in the clear drag area next to the restored tab.
                drag = files_ui()['chrome']['drag']
                drag_x, drag_y = desk.hit_point(window, drag)
                radius = int(drag['width'] / 2) - 10
                band = restored.crop((drag_x-radius, drag_y-2, drag_x+radius, drag_y+2)).convert('L')
                lo, hi = band.getextrema()
                assert hi - lo <= 4, (drag, lo, hi)
                click_tool('iconSizeControl')
                wait(lambda: files_ui()['iconSizePopup'], 'icon sizes open from the compact button')
                desk.send('key', 'Escape')
                wait(lambda: not files_ui()['iconSizePopup'], 'dismiss the icon size menu')
                click_tool('closeTab')
                wait(lambda: not files_ui().get('tabPicker'), 'one tab')
                desk.send('mousemove', x + 760 - resize['width'], y, 'mousedown', 1)
                try:
                    wait(lambda: control.request('metrics').get('pointer_resize_window') == window['id'],
                         'grab the medium Files resize handle')
                    desk.send('mousemove', x + 700 - resize['width'], y)
                    wait(lambda: files_ui()['chrome']['height'] == 44,
                         'switch to compact toolbar')
                finally:
                    desk.send('mouseup', 1)
                compact = wait(controls_painted, 'compact window controls')
                compact.save(base/'compact.png')
                # The separate toolbar must not shift the selected row sideways.
                compact_edges = [sidebar_blue(compact, window, x, 148) for x in (11, 12, 157, 158)]
                assert [v > 25 for v in compact_edges] == [False, True, True, False], compact_edges
                compact_icon = [x for x in range(14, 40)
                                if any(sidebar_blue(compact, window, x, y) > 80 for y in range(139, 157))]
                assert compact_icon == columns, (compact_icon, columns)
                desk.click(desk.window('org.luma.Files'), files_ui()['chrome']['close'])
                wait(lambda: not desk.window('org.luma.Files'), 'compact close button dismisses Files')


if __name__ == '__main__':
    main()
