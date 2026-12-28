#!/usr/bin/env python3
"""Verify the visible Dock name hint and normal input in an isolated session."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import time
import traceback

from PIL import ImageChops

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait
from validation_dock import side_dock_height, open_dock_options
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
SHORT = ('org.luma.ShortDockLabel.desktop', 'Canvas')
LONG = ('org.luma.LongDockLabel.desktop', 'Studio Notebook for Field Recordings')
NOTES = 'org.luma.Probe'
STUDIO = 'org.luma.LauncherProbe'


def short_label(position, worktree):
    return 'Q' if position == 'bottom' and worktree else SHORT[1]


def long_label(position, width, worktree):
    if worktree and position != 'bottom' and width == 320:
        # Keep the purple SR monogram used in the side artwork checks.
        return 'Studio Notebook for Location Sound and Remote Audio Restoration'
    return LONG[1]


def exercise(desk, position, size, scale, report, record, *, cycle_output, pointer_resize, expect_deferred_hint, worktree, check_shadow, glass):
    width, height = size
    short_name = short_label(position, worktree)
    long_name = long_label(position, width, worktree)

    def ui():
        return SESSION['read'](desk.run/'shell-state.json').get('switcher_ui', {})

    def hint():
        return ui().get('dock_name_hint', {})

    def entry(identity):
        return next((row for row in ui().get('dock_buttons', []) if row['desktop_id'] == identity), None)

    def current_menu():
        dock_id = int(entry(LONG[0])['key'].split(':')[1])
        return next((menu for menu in ui().get('window_menus', []) if menu['dock_id'] == dock_id), {})

    def dock():
        return next((window for window in desk.state()['windows']
                     if window['shell_panel'] == 'dock' and window['visible'] and window['buffer']), None)

    def move(x, y):
        desk.send('mousemove', round(x*scale), round(y*scale))

    def hover_target(identity):
        panel = dock()
        row = entry(identity)
        viewport = ui()['dock_area']
        offset = panel['geometry_offset']
        if position == 'bottom' and width == 320:
            def activation():
                return next(item for item in ui()['dock_controls'] if item['key'] == row['key'])
            for _ in ui()['dock_buttons']:
                control = activation()
                if control['in_view']:
                    break
                move(panel['x']-offset['x']+viewport['x']+viewport['width']/2,
                     panel['y']-offset['y']+viewport['y']+viewport['height']/2)
                position_before = ui()['dock_scroll']['position']
                desk.send('click', 4 if control['geometry']['x'] < viewport['x'] else 5)
                wait(lambda: ui()['dock_scroll']['position'] != position_before,
                     'the real wheel reveals another compact Dock icon')
            control = activation()
            assert control['in_view'], control
            box = control['geometry']
        else:
            box = row['geometry']
        assert box['visible'] and box['enabled']
        left, top = max(box['x'], viewport['x']), max(box['y'], viewport['y'])
        right = min(box['x']+box['width'], viewport['x']+viewport['width'])
        bottom = min(box['y']+box['height'], viewport['y']+viewport['height'])
        assert right > left and bottom > top, (box, viewport)
        point = (panel['x']-offset['x']+(left+right)/2, panel['y']-offset['y']+(top+bottom)/2)
        return panel, point

    def hover(identity):
        panel, point = hover_target(identity)
        move(*point)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == panel['id'],
             'the actual pointer reaches the Dock')
        return point

    def frame(path=None):
        return capture(desk.session['display'], desk.session['xauthority'], path, desk.session['host_window'])

    def sample_logical(box):
        panel = dock()
        x, y = panel['x']+box['x'], panel['y']+box['y']
        assert 0 <= x < x+box['width'] <= width and 28 <= y < y+box['height'] <= height, box
        if position == 'bottom':
            assert y+box['height'] < panel['y']
        elif position == 'left':
            assert x > panel['x']+panel['width']
        else:
            assert x+box['width'] < panel['x']
        return tuple(round(edge*scale) for edge in (x, y, x+box['width'], y+box['height']))

    def configure_output(logical_width, logical_height, selected_scale):
        options = dict(width=logical_width, height=logical_height, scale=selected_scale)
        change = (desk.remote.configure_output(**options) if desk.remote
                  else desk.control.request('configure_output', **options))
        assert change['status'] == 'accepted', change
        return wait(lambda: output if (output := desk.state()['outputs'][0])['presented_configuration_id']
                    == change['configuration_id'] else None, 'the compositor presents the new output configuration')

    initial_width, initial_height = max(640, width), max(480, height)
    configure_output(initial_width, initial_height, scale)
    if (width, height) != (initial_width, initial_height):
        desk.send('windowsize', '--sync', desk.session['host_window'], round(width*scale), round(height*scale))

    def presented_size():
        output = desk.state()['outputs'][0]
        return ((output['width'], output['height'], output['scale']) == (width, height, scale)
                and output['presented_configuration_id'] == output['configuration_id'])

    wait(presented_size, 'the compact output is actually presented')
    wait(lambda: desk.state()['dock_position'] == position
         and ui().get('dock_scroll', {}).get('vertical') == (position != 'bottom'), 'the configured Dock edge is shown')
    wait(lambda: dock() and entry(SHORT[0]) and entry(LONG[0]), 'both fixture entries and the Dock are shown')
    window = wait(lambda: desk.window(NOTES), 'the original Notes presents its buffer')
    if worktree and position != 'bottom':
        # The initial buffer can still use the host size before output negotiation.
        def sidebar_ready():
            panel = dock()
            view = ui()
            expected = side_dock_height(desk.state(), height)
            if (panel and not panel['layout_pending'] and panel['height'] == view['dock_height'] == expected
                    and len(view['dock_buttons']) == 3):
                return view

        snapshot = wait(sidebar_ready, 'the compositor and Shell agree on the target sidebar height')
        scroll = snapshot['dock_scroll']
        boxes = [row['geometry'] for row in snapshot['dock_buttons']]
        pitch = boxes[1]['y'] - boxes[0]['y']
        viewport = scroll['viewport_height']
        assert scroll['content_height'] > viewport, scroll
        hover(SHORT[0])
        assert pitch > 0 and viewport >= boxes[0]['height'], (scroll, boxes)
        assert (viewport - boxes[0]['height']) % pitch == 0, (scroll, boxes)
        record('sidebar fits complete rows', viewport=viewport, pitch=pitch)
        desk.send('click', 5)
        wait(lambda: ui()['dock_scroll']['position'] == pitch, 'one notch reveals the next full row')
        desk.send('click', 4)
        wait(lambda: ui()['dock_scroll']['position'] == 0, 'one reverse notch restores the first row')
        record('wheel moves by exactly one sidebar row in both directions')

    if worktree and position == 'bottom' and width == 320:
        # Adding Notes changes the fitted pitch. A point from the two-pin
        # layout can land on the new third icon once its buffer arrives.
        def narrow_ready():
            panel, view = dock(), ui()
            return (panel and not panel['layout_pending'] and len(view['dock_buttons']) == 3
                    and panel['width'] == view['dock_width'] and panel['height'] == view['dock_height'])
        wait(narrow_ready, 'the narrow Dock has the final three-entry geometry')

    if position == 'bottom' and width == 640:
        snapshot = wait(lambda: view if len((view := ui())['dock_buttons']) == 3 else None,
                        'two pinned entries and the running Notes')
        area = snapshot['dock_area']
        boxes = [row['geometry'] for row in snapshot['dock_buttons']]
        assert all(area['x'] <= box['x'] and box['x']+box['width'] <= area['x']+area['width']
                   for box in boxes), (area, boxes)
        assert all(a['x']+a['width'] <= b['x'] for a, b in zip(boxes, boxes[1:]))
        assert snapshot['dock_scroll']['content_width'] <= area['width']
        record('three complete entries fit without clipping or scrolling', viewport=area, entries=boxes)
    desk.click(window, {'x': 96, 'y': 102, 'width': 8, 'height': 8})
    wait(lambda: desk.window(NOTES)['active'], 'the real click focuses the original Notes')
    assert not hint()
    if expect_deferred_hint:
        assert ui()['dock_name_hint_instantiated'] is False
        record('the first painted Dock and Notes have no tooltip window yet')
    if worktree and width == 640 and position == 'bottom' and ui()['dock_magnification'] and not expect_deferred_hint:
        panel = dock()
        def tool_scales():
            return {c['key']: c['tool_scale'] for c in ui()['dock_controls'] if ':' not in c['key']}

        for key, label in [('launcher', 'Applications'), ('apps', 'Switch applications'), ('windows', 'App Windows'),
                           ('desktops', 'Desktops'), ('top-menus', 'Spaces Menu')]:
            tool = next(c['geometry'] for c in ui()['dock_controls'] if c['key'] == key)
            x = panel['x'] + tool['x'] + tool['width']/2
            y = panel['y'] + tool['y'] + tool['height']/2 - 30
            move(x, y)
            time.sleep(.55)
            frame(report/f'{key}-upper-edge.png')
            assert hint().get('text') == label, (key, tool, hint())
            record('upper edge of '+key, geometry=tool, point=[x, y], text=label)
            if key in ('launcher', 'desktops', 'top-menus'):
                before = tool_scales()
                desk.send('mousedown', 1)
                try:
                    time.sleep(.3)
                    frame(report/f'{key}-upper-press.png')
                    held = tool_scales()
                    record('press on '+key, before=before, held=held)
                    assert before[key] > 1.1 and all(abs(held[k]-v) < .01 for k, v in before.items()), (before, held)
                finally:
                    desk.send('mouseup', 1)
                menu = 'workspace_menu' if key == 'desktops' else 'top_menu'
                wait(lambda: ui()['catalog_popup_native_focused'] if key == 'launcher' else ui()[menu]['native_focused'],
                     key+' opens from the magnified upper edge')
                desk.send('key', 'Escape')
                wait(lambda: desk.window(NOTES)['active'] and not desk.control.request('metrics')['pointer_grabbed'],
                     key+' releases the original Notes')
        trash = next(c['geometry'] for c in ui()['dock_controls'] if c['key'] == 'trash')
        tx = panel['x'] + trash['x'] + trash['width']/2
        ty = panel['y'] + trash['y'] + trash['height']/2
        for name, dy in [('bottom', 23), ('rim', -29)]:
            move(tx, ty+dy)
            time.sleep(.55)
            frame(report/f'trash-{name}.png')
            record('hover on the visible Trash '+name, geometry=trash, point=[tx, ty+dy], hint=hint())
            assert hint().get('text', '').startswith('Trash'), (trash, tx, ty+dy, hint())
            desk.send('click', 3)
            wait(lambda: ui()['trash_menu'].get('native_focused'), 'the visible Trash '+name+' opens its menu')
            desk.send('key', 'Escape')
            wait(lambda: not ui()['trash_menu'].get('visible') and desk.window(NOTES)['active'], 'Escape restores Notes')
        move(window['x']+100, window['y']+106)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == window['id'] and not hint(), 'leave Trash')
        time.sleep(.25)
    baseline = frame()
    scan = expect_deferred_hint and worktree and position == 'bottom' and width == 640
    if scan:
        # Start browsing on one icon and cross to another before the first
        # tooltip appears. Only the final name should be presented.
        hover(SHORT[0])
        time.sleep(.18)
        assert not hint() and not ui()['dock_name_hint_instantiated']
    started = time.monotonic()
    hover(LONG[0])
    shown = wait(lambda: box if (box := hint()).get('text') == long_name else None, 'hover shows the full application name')
    elapsed = time.monotonic() - started
    if scan:
        assert elapsed < .28, elapsed
    record('first name hint follows the current pointer target', seconds=elapsed, crossed=scan)
    if shown['truncated']:
        time.sleep(.3)
        frame(report/'truncated-name.png')
    assert not shown['truncated'], shown
    if width == 320 and position != 'bottom':
        assert shown['lines'] >= 2, shown
        if worktree:
            box = entry(LONG[0])['geometry']
            assert shown['lines'] == 4 and not shown['clipped_frames'], shown
            assert abs(shown['y'] + shown['height']/2 - box['y'] - box['height']/2) <= 1, (shown, box)
    crop = sample_logical(shown)

    def painted():
        presented = frame()
        delta = ImageChops.difference(baseline.crop(crop), presented.crop(crop)).getbbox()
        if delta and delta[2]-delta[0] > (crop[2]-crop[0])/2 and delta[3]-delta[1] >= 12:
            return presented, delta

    image, delta = wait(painted, 'the expected tooltip rectangle contains real compositor pixels')
    image.save(report/'dock-name-hint.png')
    if worktree and position != 'bottom' and scale >= 1.5 and check_shadow:
        key = 'chooser:' + entry(LONG[0])['key'].split(':', 1)[1]
        button = next(c['geometry'] for c in ui()['dock_controls'] if c['key'] == key)
        panel = dock()
        cx, cy = (panel[axis] - panel['geometry_offset'][axis] + button[axis] + button['width']/2
                  for axis in ('x', 'y'))
        gray = image.convert('L')
        def peak(dx, dy):
            x, y = round((cx+dx)*scale), round((cy+dy)*scale)
            return gray.crop((x-1, y-1, x+2, y+2)).getextrema()[1]
        # Two bright shoulders and a dark gap distinguish the V from a solid triangle.
        gap = peak(0, -2)
        strokes = [peak(-3, -2), peak(3, -2), peak(0, 1.5)]
        assert min(strokes) > gap + 65, (strokes, gap)
        record('sidebar chooser paints an open chevron', strokes=strokes, gap=gap)
    if glass and position == 'bottom' and width == 640 and scale == 1:
        # Interior samples avoid the outer stroke and the text baseline.
        x = (crop[0] + crop[2]) // 2
        gray = image.convert('L')
        rim, face, lower = [gray.getpixel((x, crop[1]+dy)) for dy in (6, 10, 30)]
        assert rim > face+5 and face > lower+6, (rim, face, lower)
        record('the reflected rim fades across the translucent name hint', levels=[rim, face, lower])
        if check_shadow:
            # The light Notes window crosses the left end of the name hint.
            # A translucent fill alone preserves a one-pixel step at this edge.
            y = crop[1] + 9
            def samples(frame):
                line = frame.crop((crop[0]+16, y, crop[0]+44, y+1)).convert('L')
                return [line.getpixel((i, 0)) for i in range(line.width)]
            def steepest(line):
                return max(abs(b-a) for a, b in zip(line, line[1:]))
            raw, filtered = samples(baseline), samples(image)
            assert steepest(raw) > 140, raw
            assert filtered[-1] - filtered[0] >= 15 and steepest(filtered) <= 6, filtered
            record('the passive tooltip blurs the Notes edge without hiding it', raw=raw, filtered=filtered)
    if check_shadow and position == 'bottom' and width == 640 and scale == 1:
        # The right edge falls on the light Notes surface. Compare to the same
        # pixels before hover so the face border cannot satisfy this check.
        y = crop[1] + 18
        def shade(x):
            return sum(baseline.getpixel((x, y))[:3]) - sum(image.getpixel((x, y))[:3])
        levels = [shade(crop[2] - distance) for distance in (5, 3, 1)]
        assert levels[0] > levels[1] > levels[2] and abs(levels[2]) <= 3, levels
        record('the shadow fades to the original window before the tooltip edge', levels=levels)
    assert desk.window(NOTES)['id'] == window['id'] and desk.window(NOTES)['active']
    assert not desk.control.request('metrics')['pointer_grabbed']
    if expect_deferred_hint:
        assert ui()['dock_name_hint_instantiated'] is True
    record('the full name is painted beside the compact Dock with no pointer grab or focus change',
           geometry=shown, pixels=crop, changed_pixels_box=delta)

    if pointer_resize:
        panel = dock()
        old_button = entry(LONG[0])['geometry']
        width = 800
        output = configure_output(width, height, scale)
        wait(lambda: presented_size() and (current := dock()) and current['id'] == panel['id']
             and (current['x'], current['y']) == (panel['x'], panel['y'])
             and entry(LONG[0])['geometry'] == old_button,
             'widening the output leaves the original button under the stationary pointer')
        assert desk.control.request('metrics')['pointer_window'] == panel['id']
        # Leave time for the compositor and Qt to apply the new popup role.
        time.sleep(.9)
        layout = wait(lambda: box if (box := hint()).get('text') == long_name else None,
                      'the hovered name stays visible after the output is widened')
        crop = sample_logical(layout)
        with_hint = frame()
        assert with_hint.size == (round(width*scale), round(height*scale))
        with_hint.save(report/'dock-pointer-hint-after-resize.png')
        openings = []
        for _ in range(2):
            desk.send('click', 3)
            menu = wait(lambda: opened if (opened := current_menu()).get('native_focused')
                        and opened.get('opening') and opened['opening'] not in openings and not hint() else None,
                        'right click opens a fresh menu for the original app on the widened output')
            openings.append(menu['opening'])
            desk.send('key', 'Escape')
            wait(lambda: not current_menu().get('visible')
                 and (metrics := desk.control.request('metrics'))['pointer_window'] == panel['id']
                 and not metrics['pointer_grabbed'],
                 'Escape closes the menu and returns the stationary pointer to the Dock')
        record('right clicks after widening open two distinct menus without moving the pointer',
               configuration=output['presented_configuration_id'], openings=openings)
        notes = desk.window(NOTES)
        move(notes['x']+100, notes['y']+106)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == window['id'] and not hint(),
             'the pointer moves to the original application and hides the hint')

        def cleared():
            delta = ImageChops.difference(with_hint.crop(crop), frame().crop(crop)).getbbox()
            if delta and delta[2]-delta[0] > (crop[2]-crop[0])/2 and delta[3]-delta[1] >= 12:
                return delta

        delta = wait(cleared, 'the widened frame contained the real pointer hint pixels')
        assert desk.window(NOTES)['id'] == window['id'] and desk.window(NOTES)['active']
        record('widening the output keeps the pointer hint painted over the same Dock app',
               configuration=output['presented_configuration_id'], geometry=layout, pixels=crop,
               changed_pixels_box=delta)
        return

    def short_label_visible():
        # Older bundles exposed labels on wide bottom Docks. An icon-only
        # strip needs a hint even for a short application name.
        row = entry(SHORT[0])
        if 'inline_label' not in row:
            return position == 'bottom' and width > 320
        assert row['inline_label'] in ('', short_name)
        return bool(row['inline_label'])

    if worktree and position != 'bottom' and width == 320:
        panel = dock()
        area = ui()['dock_area']
        tool_region = tuple(round(v*scale) for v in
                            (panel['x']+12, panel['y']+area['y']-pitch,
                             panel['x']+panel['width']-12, panel['y']+area['y']-4))
        idle_tools = image.crop(tool_region)

        def check_row(identity, name, label):
            def centered():
                box = entry(identity)['geometry']
                h = hint()
                if (h.get('text') == name and h.get('name_presented') and not h['truncated']
                        and abs(h['y']+h['height']/2-box['y']-box['height']/2) <= 1):
                    return h
            h = wait(centered, label+' name is painted on its current row')
            sample_logical(h)
            tools = frame(report/(label+'.png')).crop(tool_region)
            delta = ImageChops.difference(idle_tools, tools).getbbox()
            assert delta is None, (label, tool_region, delta)
            record(label+' name follows the current row', geometry=h)
            assert not h['clipped_frames'], h

        # Keep the pointer stationary as the text changes from four lines
        # to one. Then move to the other row and reverse the wheel step.
        desk.send('click', 5)
        wait(lambda: ui()['dock_scroll']['position'] == pitch, 'scroll the long name to the upper row')
        check_row('org.luma.Notes.desktop', 'Luma Notes', 'lower-notes')
        hover(LONG[0])
        check_row(LONG[0], long_name, 'upper-studio')
        desk.send('click', 4)
        wait(lambda: ui()['dock_scroll']['position'] == 0, 'scroll the long name back down')
        check_row(SHORT[0], short_name, 'upper-canvas')
        hover(LONG[0])
        check_row(LONG[0], long_name, 'lower-studio')

    crossing_started = time.monotonic()
    hover(SHORT[0])
    if short_label_visible():
        wait(lambda: not hint(), 'the truncated name hint closes when leaving its entry')
        time.sleep(.7)  # Observe beyond the hover delay, including older bundles.
        assert not hint(), hint()
        record('a bottom Dock label with room for its full name stays free of a tooltip')
    else:
        # Text and the native tooltip geometry can arrive on adjacent frames.
        short = wait(lambda: box if (box := hint()).get('text') == short_name
                     and not box['truncated'] else None, 'the new hint fits the complete application name')
        crossing_elapsed = time.monotonic() - crossing_started
        if worktree and width == 640 and position == 'bottom' and ui()['dock_magnification']:
            assert shown['settle_ms'] == 160 and short['settle_ms'] == 72, (shown, short)
        assert sample_logical(short) != crop
        if position == 'bottom' and worktree:
            assert short.get('tip_x') is not None, short
            assert short['height'] == shown['height'] or shown['lines'] > 1, (short, shown)
            tip_x = round((dock()['x'] + short['tip_x']) * scale)
            tip_y = sample_logical(short)[3] - round(9 * scale)
            def painted_tip():
                image = frame()
                # The tip extends below the rounded face, between its shadow and the Dock.
                pixel = image.getpixel((tip_x, tip_y))
                original = baseline.getpixel((tip_x, tip_y))
                return image if max(abs(a-b) for a, b in zip(pixel, original)) >= 10 else None
            tip_frame = wait(painted_tip, 'one-letter label paints a tip below its face')
            tip_frame.save(report/'short-tip.png')
            if glass and check_shadow and scale == 1 and width == 640:
                # Sample the inner rim and the glass immediately above and below it.
                levels = [tip_frame.getpixel((tip_x, tip_y + dy))[0] for dy in (-5, -4, -3)]
                assert abs(levels[1] - (levels[0] + levels[2]) / 2) <= 12, levels
                record('the glass reflection stops at the tip opening', levels=levels)
        record('the compact Dock hint follows the pointer to a different icon', geometry=short, seconds=crossing_elapsed)

    if worktree and position != 'bottom' and width == 640:
        for _ in range(6):
            for identity, name in (LONG, SHORT):
                hover(identity)
                current = wait(lambda: value if (value := hint()).get('text') == name
                               and value.get('name_presented') else None, 'side Dock switches to '+name)
                assert current['lines'] == 1 and not current['truncated'], current
                assert current['clipped_frames'] == 0, current
        record('side Dock switches between long and short names without a truncated frame')

    if worktree and width == 640 and (position != 'bottom' or not ui()['dock_magnification']):
        # A steady sequence of short crossings should never paint the
        # intermediate names, even with the magnification wave disabled.
        # Geometry is fixed here. Repeated layout and compositor queries
        # between two pointer events can turn a quick step into a dwell.
        targets = [hover_target(identity[0])[1] for identity in (LONG, SHORT)]
        initial = wait(lambda: value if (value := hint()).get('name_presented') and value['text'] == short_name else None,
                       'the starting name has reached its first painted frame')
        samples, inputs = [], []
        for point in targets * 3:
            inputs.append(time.monotonic())
            move(*point)
            time.sleep(.026)
            box = hint()
            samples.append(dict(text=box.get('text', ''), painted=box.get('name_presented', False),
                                count=box.get('presented_names')))
        # The endpoint also occurred mid-sweep. Wait past the settle
        # timer and never accept the starting frame as the final one.
        time.sleep(.20)
        settled = wait(lambda: value if (value := hint()).get('text') == short_name
                       and value.get('name_presented') and value['presented_names'] > initial['presented_names']
                       else None, 'the last unzoomed name is painted')
        # A transient name can fit between two polling samples. Count each
        # name's first frame as well as checking the sampled text.
        painted_names = settled['presented_names'] - initial['presented_names']
        if desk.remote:
            lease = desk.control.request('remote_input_status')['remote_input']
            assert lease['phase'] == 'active' and lease['browser_lease'] == desk.remote.lease
        record('unzoomed sweep suppresses intermediate names', samples=samples,
               gaps_ms=[round((b-a)*1000, 1) for a, b in zip(inputs, inputs[1:])],
               final=settled['text'], delay=settled['settle_ms'], painted_names=painted_names)
        assert painted_names == 1 and settled['settle_ms'] == 160, (initial, settled)
        # A requested name can be withdrawn before frameSwapped.
        assert all(not s['painted'] or s['text'] == short_name for s in samples), samples

        # Start another scan from outside the Dock. When the 300 ms
        # initial dwell expires midway, no intermediate name should paint.
        move(window['x']+100, window['y']+106)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == window['id'] and not hint(),
             'return to Notes before starting a fresh sweep')
        started = time.monotonic()
        for point in targets * 8:
            move(*point)
            time.sleep(.025)
        duration = time.monotonic() - started
        # The endpoint also occurred mid-sweep. Include any pending
        # presentation after the 160 ms settle timer before counting.
        time.sleep(.22)
        final = wait(lambda: value if (value := hint()).get('text') == short_name
                     and value.get('name_presented') and value['presented_names'] > settled['presented_names']
                     else None, 'fresh sweep ends on the short name')
        fresh_names = final['presented_names'] - settled['presented_names']
        record('a sweep crossing the first dwell paints only its last name',
               seconds=duration, painted_names=fresh_names, final=final['text'])
        assert duration > .3 and fresh_names == 1, (duration, fresh_names)

    if worktree and position == 'bottom' and width == 640 and ui()['dock_magnification']:
        # A horizontal pass through the second icon crosses its drag handle.
        # The wave must not collapse between the gap and the icon center.
        panel = dock()
        grip = entry(LONG[0])['pin_grip']
        for start in (SHORT, LONG):
            hover(start[0])
            time.sleep(.08)
            move(panel['x']+grip['x']+grip['width']/2, panel['y']+grip['y']+grip['height']/2)
            time.sleep(.12)
            scales = [row['icon_scale'] for row in ui()['dock_buttons'][:2]]
            frame(report/('grip-crossing-'+start[1].split()[0]+'.png'))
            record('the incoming icon stays enlarged across its grip', scales=scales, start=start[0])
            assert scales[1] > 1.08, scales
        # The launch button and its menu share the same artwork.
        hover(LONG[0])
        wait(lambda: hint().get('text') == long_name, 'the app name appears at the icon center')
        box = entry(LONG[0])['geometry']
        move(panel['x']+box['x']+box['width']-5, panel['y']+box['y']+box['height']/2)
        time.sleep(.55)
        edge = entry(LONG[0])
        shown = hint()
        frame(report/'chooser-edge.png')
        record('the menu edge shares magnification and the application name',
               scale=edge['icon_scale'], spread=edge['icon_spread'], geometry=shown)
        assert edge['icon_scale'] > 1.08 and shown.get('text') == long_name, (edge['icon_scale'], shown)
        assert abs(shown['tip_x']-box['x']-box['width']/2-edge['icon_spread']) <= .5, shown
        desk.send('click', 1)
        wait(lambda: current_menu().get('native_focused') and not hint(),
             'the enlarged menu edge still opens the menu')
        assert not desk.window(STUDIO)

        def chooser_center(identity):
            target = entry(identity)['geometry']
            return panel['x']+target['x']+target['width']-5, panel['y']+target['y']+target['height']/2

        def resting():
            return all(row['icon_scale'] == 1 and row['icon_spread'] == 0 for row in ui()['dock_buttons'])

        wait(resting, 'the open menu releases its magnification')
        short_edge, long_edge = chooser_center(SHORT[0]), chooser_center(LONG[0])
        move(*short_edge)
        time.sleep(.45)
        frame(report/'chooser-menu-sweep.png')
        assert current_menu().get('native_focused') and not hint()
        menu_scales = [row['icon_scale'] for row in ui()['dock_buttons']]
        desk.send('key', 'Escape')
        wait(lambda: not current_menu().get('visible') and desk.window(NOTES)['active'],
             'Escape returns to Notes after the edge click')
        wait(lambda: hint().get('text') == short_name and entry(SHORT[0])['icon_scale'] > 1.08,
             'Escape restores only the current menu edge')
        for point in (long_edge, short_edge)*3:
            move(*point)
            time.sleep(.026)
        move(window['x']+100, window['y']+106)
        time.sleep(.45)
        frame(report/'chooser-after-exit.png')
        assert not hint() and resting() and not desk.control.request('metrics')['pointer_grabbed']
        record('a menu edge sweep leaves no old hint or enlarged artwork on exit', menu_scales=menu_scales)
        assert all(value == 1 for value in menu_scales), menu_scales
    if worktree and position == 'bottom' and width == 640 and scale == 2 and ui()['dock_magnification']:
        # Cross several targets, then verify that a single correction after
        # resting no longer inherits the sustained sweep delay.
        for identity in (LONG, SHORT, LONG, SHORT, LONG, SHORT):
            hover(identity[0])
            time.sleep(.032)
        settled = wait(lambda: value if (value := hint()).get('text') == short_name
                       and not ui()['dock_sweeping'] else None, 'native 2x sweep settles on its last icon')
        assert settled['settle_ms'] == 160, settled
        hover(LONG[0])
        corrected = wait(lambda: value if (value := hint()).get('text') == long_name
                         else None, 'native 2x correction selects the previous icon')
        assert corrected['settle_ms'] == 72, corrected
        record('native 2x sweep keeps the original delay and resets after rest')

    original_point = hover(LONG[0])
    wait(lambda: hint().get('text') == long_name, 'the original icon can show its hint again')
    if worktree and position == 'bottom' and width == 640:
        # A quick excursion into Notes is not an inter-icon gap.
        left = time.monotonic()
        move(window['x']+100, window['y']+106)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == window['id'] and not hint(),
             'the visible name closes on entering the application window')
        entered = time.monotonic()
        move(*original_point)
        wait(lambda: hint().get('text') == long_name, 'a new dwell can show the original name')
        dwell = time.monotonic() - entered
        record('leaving the Dock resets the initial name delay', away=entered-left, dwell=dwell)
        assert dwell >= .25, (entered-left, dwell)
    scroll_before_menu = ui()['dock_scroll']['position']
    menu_crossing = worktree and width == 640
    if menu_crossing:
        before_menu = wait(lambda: h if (h := hint()).get('name_presented') else None,
                           'the original name is painted before opening the menu')
    desk.send('click', 3)

    wait(lambda: current_menu().get('native_focused') and not hint(), 'the real Dock menu replaces the passive hint')
    if menu_crossing:
        # The popup owns the pointer grab, so hover() cannot require the
        # Dock window to receive these moves until Escape returns the grab.
        panel = dock()
        neighbor = entry(SHORT[0])
        for box in (neighbor['geometry'], neighbor['pin_grip']):
            move(panel['x']+box['x']+box['width']/2, panel['y']+box['y']+box['height']/2)
            time.sleep(.72)
            assert current_menu().get('native_focused') and not hint(), (box, hint())
        move(*original_point)
        time.sleep(.45)
        assert current_menu().get('native_focused') and not hint(), hint()
        frame(report/'dock-menu-after-crossing.png')
        menu = current_menu()
        commands = [menu[k] for k in ('options_action', 'open_action')]
        bounds = desk.control.request('metrics')['shell_popup_geometry']
        record('a stopped pin shows Options and Open without exposing reordering', rows=commands, bounds=bounds)
        assert all(row['visible'] and row['in_view'] and not row['truncated'] for row in commands), commands
        assert len({row['width'] for row in commands}) == 1 and 168 <= bounds['width'] < 220, bounds
        axis, extent, aim = ('x', 'width', original_point[0]) if position == 'bottom' else ('y', 'height', original_point[1])
        assert abs(bounds[axis] + bounds[extent]/2 - aim) <= 1, (bounds, original_point)
        options = open_dock_options(desk, current_menu, menu)
        for key in ('pin_action', 'pin_move_left', 'back_action'):
            assert options[key]['visible'] and options[key]['in_view'] and not options[key]['truncated']
        desk.send('key', 'Escape')
        wait(lambda: (m := current_menu()) and m['opening'] == menu['opening']
             and m['options_action']['focused'], 'Escape returns to the original Options control')
    desk.send('key', 'Escape')
    wait(lambda: not current_menu().get('visible') and not desk.control.request('metrics')['pointer_grabbed'],
         'Escape closes the actual menu and releases its pointer grab')
    move(window['x']+100, window['y']+106)
    wait(lambda: desk.control.request('metrics')['pointer_window'] == window['id'] and not hint(),
         'the pointer actually leaves the Dock for the original app')
    assert desk.window(NOTES)['id'] == window['id'] and desk.window(NOTES)['active']
    record('right click opens the standard menu and leaving the Dock restores the original app context')

    def returned_hint():
        layout = ui()
        scroll = layout['dock_scroll']['position']
        assert scroll == scroll_before_menu, (scroll_before_menu, scroll)
        shown = layout['dock_name_hint']
        return shown if shown.get('text') == long_name and shown.get('source') == 'pointer' else None

    move(*original_point)
    returned = wait(returned_hint, 're-entering at the original coordinates restores the pointer hint')
    if menu_crossing:
        painted_again = wait(lambda: h if (h := returned_hint()) and h.get('name_presented') else None,
                             'the original name is painted again after leaving and returning')
        assert painted_again['presented_names'] == before_menu['presented_names'] + 1, (before_menu, painted_again)
        record('the menu suppresses adjacent names and grip instructions through a pointer sweep')
        desk.send('click', 3)
        wait(lambda: current_menu().get('native_focused') and not hint(), 'reopen on the same icon')
        desk.send('key', 'Escape')
        wait(lambda: not current_menu().get('visible') and desk.window(NOTES)['active'],
             'Escape returns focus to the original window without pointer motion')
        time.sleep(.65)
        parked_name = hint()
        record('Escape over the opener restores the stationary pointer name', geometry=parked_name)
        assert parked_name.get('text') == long_name and parked_name['source'] == 'pointer', parked_name
        assert parked_name['name_presented'] and parked_name['presented_names'] == painted_again['presented_names']+1
        assert not desk.control.request('metrics')['pointer_grabbed']
    record('closing the pointer menu preserves the scroll position and original hover target',
           scroll=scroll_before_menu, point=original_point, geometry=returned)

    def focus_control(key):
        return next((control for control in ui().get('dock_controls', [])
                     if control['key'] == key and control['focused'] and control['in_view']), None)

    desk.send('key', 'Super_L+F6')
    wait(lambda: focus_control('launcher') and ui()['dock_keyboard']['active'] and not hint(),
         'keyboard entry focuses Applications and clears the pointer hint')

    def focused_key():
        return next((control['key'] for control in ui().get('dock_controls', []) if control['focused']), None)

    def focus_entry(identity):
        key = entry(identity)['key']
        current = wait(focused_key, 'a Dock control has keyboard focus')
        for _ in ui()['dock_controls']:
            if current == key and focus_control(key):
                return key
            desk.send('key', 'Tab')
            current = wait(lambda: new if (new := focused_key()) != current else None,
                           'Tab moves keyboard focus inside the Dock')
        raise AssertionError(f'Tab did not reach {identity}')

    def keyboard_hint(name):
        def shown():
            box = hint()
            if box.get('text') == name and box.get('source') == 'keyboard' and not box['truncated']:
                return box
        return wait(shown, f'keyboard focus shows the full name {name}')

    # Keep the pointer over a different app while moving focus by keyboard.
    hover(SHORT[0])
    focus_entry(SHORT[0])
    if short_label_visible():
        assert not hint(), hint()
    else:
        sample_logical(keyboard_hint(short_name))
    before_keyboard_hint = frame()
    key = focus_entry(LONG[0])
    shown = keyboard_hint(long_name)
    crop = sample_logical(shown)

    def keyboard_painted():
        image = frame()
        delta = ImageChops.difference(before_keyboard_hint.crop(crop), image.crop(crop)).getbbox()
        return image if delta and delta[3]-delta[1] >= 12 else None

    try:
        image = wait(keyboard_painted, 'compositor paints the hint for the keyboard-focused icon')
    except AssertionError:
        frame(report/'missing-keyboard-name-hint.png')
        raise
    image.save(report/'dock-keyboard-name-hint.png')
    if worktree and width == 640:
        # The pointer is stationary over Canvas while the keyboard is on
        # Studio. Its menu badge must match the idle row, even at 2x.
        row = entry(SHORT[0])
        assert row['hovered']
        chooser = 'chooser:' + row['key'].split(':', 1)[1]
        area = next(item['geometry'] for item in ui()['dock_controls'] if item['key'] == chooser)
        panel = dock()
        x, y = panel['x'] + area['x'], panel['y'] + area['y']
        badge = tuple(round(v * scale) for v in (x, y, x + area['width'], y + area['width']))
        move(window['x']+100, window['y']+106)
        wait(lambda: not entry(SHORT[0])['hovered'], 'pointer leaves the unselected app')
        time.sleep(.2)
        idle = frame(report/'dock-keyboard-idle.png')
        delta = ImageChops.difference(image.crop(badge), idle.crop(badge)).getbbox()
        record('the pointer does not reveal a second menu badge during keyboard focus',
               badge=badge, changed=delta)
        assert delta is None, (badge, delta)
        # Parking the pointer on a grip must not reveal a second tooltip
        # or its drag handle while the other entry owns keyboard focus.
        grip = row['pin_grip']
        gx, gy = panel['x'] + grip['x'], panel['y'] + grip['y']
        bounds = tuple(round(v * scale) for v in (gx, gy, gx + grip['width'], gy + grip['height']))
        move(gx + grip['width']/2, gy + grip['height']/2)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == panel['id'],
             'pointer reaches the pin grip on the Dock')
        time.sleep(.8)
        parked = frame(report/'dock-keyboard-grip.png')
        changed = ImageChops.difference(parked.crop(bounds), idle.crop(bounds)).getbbox()
        tip_area = ((panel['x'] + 6, panel['y'], panel['x'] + 160, gy - 4)
                    if position == 'bottom' else
                    (panel['x'] + 6, gy - 60, panel['x'] + panel['width'] - 6, gy - 4))
        tip = tuple(round(v * scale) for v in tip_area)
        covered = ImageChops.difference(parked.crop(tip), idle.crop(tip)).getbbox()
        record('drag grip stays quiet during keyboard selection', bounds=bounds, changed=changed,
               tip=tip, covered=covered)
        assert changed is None and covered is None, (bounds, changed, tip, covered)
        assert focus_control(key)
        hover(SHORT[0])
        keyboard_hint(long_name)
    assert focus_control(key)
    assert not desk.control.request('metrics')['pointer_grabbed']
    record('the passive, fully visible name follows keyboard focus with the pointer over another entry', geometry=shown)

    desk.send('key', 'Tab')
    chooser_key = 'chooser:' + key.split(':', 1)[1]
    wait(lambda: focus_control(chooser_key), 'Tab reaches the focused app menu button')
    keyboard_hint(long_name)
    if worktree and width == 640:
        # Keep the pointer on the other app's grip for both entry paths.
        # Menus temporarily move focus out of the Dock window.
        move(gx + grip['width']/2, gy + grip['height']/2)
        desk.send('key', 'space')
        wait(lambda: current_menu().get('native_focused') and not hint(),
             'Space opens the chooser menu and dismisses the keyboard name')
        time.sleep(.75)
        assert current_menu().get('native_focused') and not hint(), hint()
        desk.send('key', 'Escape')
        wait(lambda: focus_control(chooser_key) and not current_menu().get('visible'),
             'Escape restores the original chooser with the pointer over a different grip')
        keyboard_hint(long_name)
        time.sleep(.75)
        assert focus_control(chooser_key) and hint().get('source') == 'keyboard', hint()
        assert not desk.control.request('metrics')['pointer_grabbed']
        record('a parked grip cannot take focus or replace the chooser name after Escape')
    desk.send('key', 'shift+Tab', 'key', 'shift+F10')
    wait(lambda: current_menu().get('native_focused') and not hint(), 'the application menu supersedes the keyboard hint')
    if worktree and width == 640:
        time.sleep(.75)
        assert current_menu().get('native_focused') and not hint(), hint()
    desk.send('key', 'Escape')
    wait(lambda: focus_control(key), 'Escape returns to the original keyboard-focused app')
    keyboard_hint(long_name)
    record('the same app label covers both controls and returns after closing its window menu')

    desk.send('key', 'Home')
    wait(lambda: focus_control('launcher') and not hint(), 'Home leaves keyboard focus on Applications')
    if worktree and width == 640:
        time.sleep(.75)
        assert focus_control('launcher') and not hint(), hint()
        assert not desk.control.request('metrics')['pointer_grabbed']
        record('the grip stays silent after Escape from Shift+F10 and Home')
        hover(SHORT[0])
    focus_entry(LONG[0])
    keyboard_hint(long_name)
    record('dismissing the hint with Home preserves Applications focus and Tab can return')

    if cycle_output:
        generation = ui()['dock_keyboard']['generation']
        configurations = ((800, 544, scale), (800, 544, 1.25), (640, 480, 2), (800, 544, 1), (*size, scale))
        for width, height, scale in configurations:
            output = configure_output(width, height, scale)
            assert (output['width'], output['height'], output['scale']) == (width, height, scale), output
            wait(lambda: focus_control(key) and ui()['dock_keyboard']['generation'] == generation,
                 'the same Dock control keeps keyboard focus across output reconfiguration')
            # The Core publishes output presentation before Qt processes its new surface scale.
            time.sleep(.25)
            layout = keyboard_hint(long_name)
            assert focus_control(key) and ui()['dock_keyboard']['generation'] == generation
            pixels = sample_logical(layout)
            with_hint = frame()
            physical = (round(width*scale), round(height*scale))
            assert with_hint.size == physical, (with_hint.size, physical)
            with_hint.save(report/f'dock-keyboard-output-{width}x{height}-{scale}.png')
            desk.send('key', 'Home')
            wait(lambda: focus_control('launcher') and not hint(), 'Home dismisses the hint on the resized output')

            def repainted():
                cleared = frame()
                delta = ImageChops.difference(with_hint.crop(pixels), cleared.crop(pixels)).getbbox()
                if delta and delta[2]-delta[0] > (pixels[2]-pixels[0])/2 and delta[3]-delta[1] >= 12:
                    return delta

            try:
                delta = wait(repainted, 'real pixels disappear at the keyboard hint bounds')
            except AssertionError:
                frame(report/'dock-output-without-hint.png')
                write_private_json(report/'failed-output-hint.json', dict(geometry=layout, pixels=pixels))
                raise
            record('the same focused name paints at the new output size',
                   configuration=output['presented_configuration_id'], generation=generation, scale=scale,
                   size=(width, height), geometry=layout, pixels=pixels, changed_pixels_box=delta)
            focus_entry(LONG[0])
            keyboard_hint(long_name)

    notes = desk.window(NOTES)
    assert notes['id'] == window['id']
    move(notes['x']+100, notes['y']+106)
    desk.send('key', 'Escape')
    wait(lambda: not ui()['root_focused'] and not hint() and desk.window(NOTES)['active'],
         'Escape clears the keyboard hint and returns to the original Notes')
    assert desk.window(NOTES)['id'] == window['id']
    if expect_deferred_hint:
        assert ui()['dock_name_hint_instantiated'] is True
    record('Escape clears the keyboard hint and returns to the original Notes window')
    if worktree and width == 640 and not cycle_output:
        move(gx + grip['width']/2, gy + grip['height']/2)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == panel['id'],
             'the grip is reachable after leaving keyboard mode')
        grip_hint = wait(lambda: h if (h := hint()).get('source') == 'grip' and h.get('name_presented')
                         else None, 'the drag instruction appears outside the Dock')
        assert 'Drag' in grip_hint['text'] and not grip_hint['truncated'], grip_hint
        hint_box = sample_logical(grip_hint)
        restored_grip = frame(report/'dock-pointer-grip.png')
        changed = ImageChops.difference(restored_grip.crop(bounds), idle.crop(bounds)).getbbox()
        assert changed, bounds
        move(notes['x']+100, notes['y']+106)
        wait(lambda: not hint(), 'the drag instruction closes on exit')
        wait(lambda: ImageChops.difference(restored_grip.crop(hint_box), frame().crop(hint_box)).getbbox(),
             'the drag instruction had visible pixels')
        assert desk.window(NOTES)['active'] and not desk.control.request('metrics')['pointer_grabbed']
        record('pointer drag feedback returns outside the Dock after Escape', changed=changed, geometry=grip_hint)
        # Leave a second grip dwell pending while sweeping across the icons.
        # Its timer must never replace the final application's name.
        move(gx + grip['width']/2, gy + grip['height']/2)
        time.sleep(.12)
        for identity in (LONG[0], SHORT[0], LONG[0]):
            hover(identity)
        wait(lambda: hint().get('text') == long_name, 'the sweep settles on Studio')
        time.sleep(.7)
        settled = hint()
        assert settled.get('source') == 'pointer' and settled['text'] == long_name, settled
        record('a pending grip delay cannot replace the last icon name after a sweep')

        move(gx + grip['width']/2, gy + grip['height']/2)
        wait(lambda: hint().get('source') == 'grip', 'the grip instruction returns before dragging')
        desk.send('mousedown', 1)
        try:
            move(notes['x']+100, notes['y']+106)
            wait(lambda: hint().get('source') == 'drag', 'the removal preview replaces the grip')
            desk.send('key', 'Escape')
            wait(lambda: not hint() and not ui().get('dock_pin_drag', {}).get('active'),
                 'Escape cancels the preview with the button still down')
        finally:
            desk.send('mouseup', 1)
        time.sleep(.7)
        assert not hint() and not desk.control.request('metrics')['pointer_grabbed']
        assert desk.window(NOTES)['active'] and entry(SHORT[0])['pin_grip']['visible']
        record('Escape and release leave neither a grip nor a removal preview after the dwell delay')

        def activate(identity, app):
            hover(identity)
            wait(lambda: hint().get('source') == 'pointer' and hint().get('name_presented'),
                 'the name is visible before clicking '+app)
            desk.send('click', 1)
            active = wait(lambda: w if (w := desk.window(app)) and w['active'] else None, 'activate '+app)
            time.sleep(.6)
            assert not hint(), (app, hint())
            assert desk.window(app)['active'] and not desk.control.request('metrics')['pointer_grabbed']
            return active['id']

        studio = activate(LONG[0], STUDIO)
        if position != 'bottom':
            # The sidebar only fits two rows at this height.
            desk.send('click', 5)
            wait(lambda: ui()['dock_scroll']['position'] > 0, 'the wheel reveals Notes beside Studio')
        assert activate('org.luma.Notes.desktop', NOTES) == notes['id']
        assert activate(LONG[0], STUDIO) == studio
        record('launch and switch dismiss the parked pointer hint without replacing either window')
        panel = dock()

        def tool_center(key):
            box = next(c['geometry'] for c in ui()['dock_controls'] if c['key'] == key)
            return panel['x']+box['x']+box['width']/2, panel['y']+box['y']+box['height']/2

        edge = tool_center('trash')
        adjacent = tool_center('top-menus')
        move(*adjacent)
        wait(lambda: hint().get('text') == 'Spaces Menu' and hint().get('name_presented'),
             'the last utility has a painted label')
        move(*edge)
        wait(lambda: hint().get('text', '').startswith('Trash'), 'the end of the Dock shows Trash')
        desk.send('click', 3)
        wait(lambda: ui()['trash_menu'].get('native_focused') and not hint(), 'Trash opens its menu')
        move(*adjacent)
        time.sleep(.6)
        frame(report/'trash-menu-crossing.png')
        assert ui()['trash_menu'].get('native_focused') and not hint(), hint()
        if ui()['dock_magnification'] and position == 'bottom':
            tools = {c['key']: [c['tool_scale'], c['tool_spread']] for c in ui()['dock_controls']}
            record('the Trash menu releases the magnification wave over adjacent tools', tools=tools)
            assert all(pair == [1, 0] for pair in tools.values()), tools
            # The popup owns pointer input even when Qt forwards motion to the Dock.
            row = entry(LONG[0])
            tile = row['geometry']
            x, y = panel['x']+tile['x'], panel['y']+tile['y']
            region = tuple(round(edge*scale) for edge in (x, y, x+tile['width'], y+tile['height']))
            idle = frame().crop(region)
            grip = row['pin_grip']
            changed = {}
            for target, point in [('chooser', chooser_center(LONG[0])),
                                  ('grip', (panel['x']+grip['x']+grip['width']/2, panel['y']+grip['y']+grip['height']/2))]:
                move(*point)
                time.sleep(.45)
                assert ui()['trash_menu'].get('native_focused') and not hint()
                crossed = frame(report/f'trash-menu-{target}.png').crop(region)
                # A 2x redraw can round the translucent icon edge by one channel level.
                delta = ImageChops.difference(idle, crossed)
                changed[target] = delta.point(lambda value: 0 if value <= 1 else value).getbbox()
            record('the open Trash menu keeps application chooser badges and drag handles hidden', changed=changed)
            assert not any(changed.values()), changed
            move(*adjacent)
        if position != 'bottom':
            popup = desk.control.request('metrics')['shell_popup_geometry']
            center = popup['y'] + popup['height']/2
            record('the side Trash menu follows the icon center', popup=popup, icon=edge, offset=center-edge[1])
            assert abs(center-edge[1]) <= 1, (popup, edge)
            assert popup['y'] >= 28 and popup['y'] + popup['height'] <= height - 8, popup
        desk.send('key', 'Escape')
        wait(lambda: not ui()['trash_menu'].get('visible'), 'Escape closes Trash')
        time.sleep(.65)
        neighbor = hint()
        record('Escape over a different icon restores only its name', geometry=neighbor)
        assert neighbor.get('text') == 'Spaces Menu' and neighbor['name_presented'], neighbor
        if ui()['dock_magnification'] and position == 'bottom':
            assert next(c['tool_scale'] for c in ui()['dock_controls'] if c['key'] == 'top-menus') > 1
            desk.send('click', 1)
            wait(lambda: ui()['top_menu'].get('native_focused'), 'the adjacent Spaces menu opens')
            move(*edge)
            time.sleep(.45)
            frame(report/'spaces-menu-crossing.png')
            assert ui()['top_menu'].get('native_focused') and not hint()
            assert all(c['tool_scale'] == 1 and c['tool_spread'] == 0 for c in ui()['dock_controls'])
            desk.send('key', 'Escape')
            wait(lambda: not ui()['top_menu'].get('visible') and hint().get('text', '').startswith('Trash'),
                 'closing Spaces restores the current Trash hover')
        assert desk.window(STUDIO)['active'] and not desk.control.request('metrics')['pointer_grabbed']
        move(*edge)
        wait(lambda: hint().get('text', '').startswith('Trash'), 'Trash restores its label')
        move(*adjacent)
        wait(lambda: hint().get('text') == 'Spaces Menu', 'moving back restores the neighboring name')
        move(*edge)
        move(width/2, height/2)
        wait(lambda: not hint(), 'leaving the Dock dismisses the edge label')
        time.sleep(.45)
        assert not hint() and desk.window(STUDIO)['active']
        record('Trash and adjacent labels stay out of the menu and clear on a fast exit')
        if position != 'bottom':
            panel = dock()
            row = entry(LONG[0])
            mark = row['status_mark']
            assert mark['kind'] == 'running' and mark['geometry']['visible'], mark
            dot = mark['geometry']
            cx = panel['x'] + dot['x'] + dot['width']/2
            cy = panel['y'] + dot['y'] + dot['height']/2
            sample = tuple(round(v*scale) for v in (cx-1, cy-1, cx+1, cy+1))
            before = frame(report/'running-icon.png').crop(sample)
            ink = bytes.fromhex(mark['color'].lstrip('#'))
            assert any(max(abs(a-b) for a, b in zip(pixel, ink)) < 15 for _, pixel in before.getcolors()), mark
            handle = row['pin_grip']
            move(panel['x']+handle['x']+handle['width']/2, panel['y']+handle['y']+handle['height']/2)
            wait(lambda: hint().get('source') == 'grip', 'hovering the running app shows its drag instruction')
            after = frame(report/'running-grip.png').crop(sample)
            changed = ImageChops.difference(before, after).getbbox()
            record('the running dot stays visible under grip hover', sample=sample, changed=changed)
            assert not changed, (sample, before.getcolors(), after.getcolors())
            if desk.remote:
                offsets = []
                menu_hints = []
                for screen_height in (height, 1080):
                    if screen_height != height:
                        configure_output(width, screen_height, scale)
                        wait(lambda: dock() and not dock()['layout_pending']
                             and dock()['height'] == ui()['dock_height'] == side_dock_height(desk.state(), screen_height),
                             'the resized sidebar has its final height')
                    for key in ('launcher', 'desktops'):
                        panel = dock()
                        center = tool_center(key)
                        move(*center)
                        title = 'Applications' if key == 'launcher' else 'Desktops'
                        wait(lambda: (h := hint()).get('text') == title and h.get('name_presented'),
                             'the tool name appears before clicking')
                        before = desk.state()
                        desk.send('click', 1)

                        def focused():
                            return (ui()['catalog_popup_native_focused'] if key == 'launcher'
                                    else ui()['workspace_menu']['native_focused'])

                        wait(focused, key+' receives native focus')
                        time.sleep(.45)
                        popup = desk.control.request('metrics')['shell_popup_geometry']
                        crossing = [hint().get('text', '')]
                        expected = max(28, min(center[1]-popup['height']/2, screen_height-8-popup['height']))
                        offsets.append(popup['y']-expected)
                        frame(report/f'side-{key}-{screen_height}.png')
                        record(key+' placement beside the Dock', icon=center, popup=popup,
                               screen_height=screen_height, offset=offsets[-1])
                        assert 28 <= popup['y'] <= screen_height-8-popup['height'], popup
                        edge_x = panel['x'] + panel['width'] if position == 'left' else panel['x']
                        direction = 1 if position == 'left' else -1
                        # Cross the eight-pixel gap directly on the short output.
                        # On the tall one, pause on the neighboring tool first.
                        if screen_height == 1080:
                            move(*tool_center('apps' if key == 'launcher' else 'top-menus'))
                            time.sleep(.45)
                            crossing.append(hint().get('text', ''))
                            frame(report/f'side-{key}-neighbor.png')
                        for dx in (-2, 4, 12, 40):
                            move(edge_x + direction*dx, center[1])
                            time.sleep(.08)
                            assert focused(), (key, dx)
                            crossing.append(hint().get('text', ''))
                        after = desk.state()
                        assert before['workspaces']['revision'] == after['workspaces']['revision']
                        assert before['launch_intents']['total_accepted'] == after['launch_intents']['total_accepted']
                        menu_hints.extend(crossing)
                        record('crossing the gap keeps the menu open without triggering commands',
                               tool=key, hints=crossing, screen_height=screen_height)
                        if key == 'launcher' and screen_height == 1080:
                            desk.send('type', '--clearmodifiers', '--', LONG[0])
                            filtered = wait(lambda: box if (box := desk.control.request('metrics')['shell_popup_geometry'])
                                            and 0 < box['height'] < popup['height'] else None,
                                            'the launcher contracts to the matching app')
                            assert filtered['y'] == popup['y'], (filtered, popup)
                            record('filtering preserves the launcher search field position', popup=filtered)
                        desk.send('key', 'Escape')
                        wait(lambda: not focused(), key+' closes')
                assert all(abs(offset) <= 1 for offset in offsets), offsets
                assert not any(menu_hints), menu_hints
    if width == 320 and position != 'bottom' and worktree:
        panel = dock()
        for key in ('apps', 'windows', 'desktops', 'top-menus'):
            tool = next(c for c in ui()['dock_controls'] if c['key'] == key)
            box = tool['geometry']
            center = box['y'] + box['height']/2
            move(panel['x']+box['x']+box['width']/2, panel['y']+center)
            # The compact display labels intentionally differ from the spoken names.
            labels = {'windows': ('App Windows', 'Switch windows in current application'),
                      'top-menus': ('Spaces Menu', 'Menu bar desktops')}
            title, spoken = labels.get(key, (tool['name'], tool['name']))
            assert tool['name'] == spoken, tool
            shown = wait(lambda: h if (h := hint()).get('text') == title and not h['truncated']
                         else None, 'full side tool name for '+key)
            sample_logical(shown)
            assert abs(shown['y'] + shown['height']/2 - center) <= 1, (key, shown, box)
        image = frame(report/'side-tools.png')
        # The two fixtures have no supplied icons. Their blue and purple
        # monograms should be distinguishable on both light and dark surfaces.
        for identity, direction in ((SHORT[0], 1), (LONG[0], -1)):
            box = entry(identity)['geometry']
            x, y = panel['x']+box['x'], panel['y']+box['y']
            tile = image.crop(tuple(round(n*scale) for n in (x, y, x+box['width'], y+box['height'])))
            area = sum(n for n, (r, g, b) in tile.convert('RGB').getcolors(tile.width*tile.height)
                       if b > r+25 and (g-r)*direction > 18)
            assert area >= 140*scale*scale, (identity, area)
            # Sample matching pixels above and below the lettering, excluding
            # the neutral surface and the white or black text.
            rgb = tile.convert('RGB')
            rows = []
            for y in range(rgb.height):
                colors = [r+g+b for x in range(rgb.width)
                          for r, g, b in [rgb.getpixel((x, y))]
                          if b > r+25 and (g-r)*direction > 18]
                if len(colors) >= 10*scale:
                    rows.append(sum(colors)/len(colors))
            # A full side row keeps its target and reserves space for the status mark.
            assert box['height'] == 54 and entry(identity)['icon_size'] == 36, entry(identity)
            assert 26*scale <= len(rows) <= 36*scale + 1, (identity, len(rows))
            record('side icon fills the reserved artwork area', app=identity, painted_rows=len(rows))
            # The bright folded lip crosses the lower sixth at some scales.
            # Compare the face above the fold, independently of raster rounding.
            upper, lower = rows[len(rows)//6], rows[3*len(rows)//4]
            assert upper > lower + 45, (identity, upper, lower)
            record('monogram face darkens above the fold', app=identity, upper=upper, lower=lower)
        record('two iconless entries use distinct colored initials')
        record('all four compact side tools show their display labels on the matching row')


def minimized_apps(desk, scale, report, record, *, portrait=False, dark=False):
    from validation_dock import activate_window_menu

    if desk.remote:
        desk.remote.configure_output(1280, 800, scale)
        wait(lambda: (out := desk.state()['outputs'][0])['scale'] == scale
             and out['width'] == 1280, 'scaled desktop')

    files = desk.open_app('Files', 'org.luma.Files')
    if portrait:
        frame = wait(lambda: SESSION['read'](desk.run/'files-state.json').get('ui', {}).get('resizeFrame'),
                     'Files publishes its resize handles')
        handle = next(h for h in frame['handles'] if h['name'] == 'right')
        x, y = [round((files[k] - files['geometry_offset'][k] + frame['origin'][k] + handle[k] + handle[size]/2)*scale)
                for k, size in [('x', 'w'), ('y', 'h')]]
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            wait(lambda: desk.control.request('metrics')['pointer_resize_window'] == files['id'], 'Files resize grab')
            desk.send('mousemove', x - round((files['width'] - 360)*scale), y)
            files = wait(lambda: w if (w := desk.window('org.luma.Files')) and w['width'] < w['height']
                         and not w['layout_pending'] else None, 'portrait Files')
        finally:
            desk.send('mouseup', 1)
        record('narrow Files window', width=files['width'], height=files['height'])
    windows = [files, desk.open_app('Notes', NOTES, desktop_id='org.luma.Notes.desktop')]
    for window in reversed(windows):
        activate_window_menu(desk.control, desk.run, window['id'], desk.send, operation='minimize')
        wait(lambda: not desk.window(window['app_id']), 'window minimized')

    def previews():
        return {int(p['window']): p['clip'] for p in desk.state()['minimized_dock_previews']}

    def hint():
        return SESSION['read'](desk.run/'shell-state.json')['switcher_ui'].get('dock_name_hint', {})

    def hover(window):
        x, y, width, height = wait(lambda: previews().get(window['id']), 'visible '+window['title'])
        start = time.monotonic()
        desk.send('mousemove', round((x+width/2)*scale), round((y+height/2)*scale))
        shown = wait(lambda: h if (h := hint()).get('source') == 'pointer' and window['title'] in h['text']
                     and not h['truncated'] else None, 'full pointer title '+window['title'])
        elapsed = time.monotonic()-start
        key = 'minimized:' + str(window['id'])
        card = next(c['geometry'] for c in SESSION['read'](desk.run/'shell-state.json')['switcher_ui']['dock_controls']
                    if c['key'] == key)
        assert abs(shown['x'] + shown['width']/2 - card['x'] - card['width']/2) <= 1, (shown, card)
        assert not desk.control.request('metrics')['pointer_grabbed'], shown
        # Sample once after the title appears, including after Dock resize.
        frame = capture(desk.session['display'], desk.session['xauthority'], None,
                        desk.session['host_window'])
        # Sample beside the painted edge, excluding any unused space in the viewport.
        left, bottom = x+width, y+height
        if portrait and window['app_id'] != NOTES:
            left = x + (width + height*window['width']/window['height'])/2
        badge = frame.crop(tuple(round(n*scale) for n in (left, bottom-18, left+22, bottom+2))).convert('RGB')
        colors = badge.getcolors(badge.width*badge.height)
        # Both icons switch their white surfaces to dark neutral fills in dark mode.
        paper = (sum(n for n, rgb in colors if max(rgb) < 64 and max(rgb) - min(rgb) < 24)
                 if dark else sum(n for n, rgb in colors if min(rgb) > 205))
        if window['app_id'] == NOTES:
            accent = sum(n for n, (r, g, b) in colors if r > 230 and g > 160 and b < 150)
        else:
            accent = sum(n for n, (r, g, b) in colors if b > 205 and g > 110 and r < 100)
        frame.save(report/(window['app_id']+'.png'))
        assert min(paper, accent) >= 25*scale*scale, (window['title'], paper, accent)
        record('pointer reaches '+window['title'], hint=shown, seconds=elapsed,
               badge_paper=paper, badge_accent=accent)
        return elapsed

    wait(lambda: len(previews()) == 2, 'both original previews')
    # The last minimized window may hand keyboard focus to the Dock.
    if desk.state()['dock_keyboard']['active']:
        desk.send('key', 'Escape')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'release Dock keyboard focus')
    layout = SESSION['read'](desk.run/'shell-state.json')['switcher_ui']
    cards = [c for c in layout['dock_controls'] if c['key'].startswith('minimized:')]
    assert len(cards) == 2 and all(c['in_view'] for c in cards), cards
    assert not layout['dock_scroll']['track']['visible']
    record('both previews fit without scrolling', cards=cards, area=layout['dock_area'])
    hover(windows[0])
    elapsed = hover(windows[1])
    assert elapsed < .55, elapsed
    for window in reversed(windows):
        if window == windows[0]:
            def settled():
                state = desk.state()
                panel = next(w for w in state['windows'] if w.get('shell_panel') == 'dock')
                return (state['dock_items'] == 3 and panel['width'] == 580
                        and not panel['layout_pending'] and len(state['minimized_dock_previews']) == 1)
            wait(settled, 'remaining card has moved into the smaller Dock')
            hover(window)
        if portrait and window == files:
            x, y, width, height = previews()[files['id']]
            def switcher():
                return SESSION['read'](desk.run/'shell-state.json')['switcher_ui']

            desk.send('click', 3)
            wait(lambda: any(m.get('native_focused') and any(row['focused'] and row['window'] == str(files['id'])
                             for row in m['items']) for m in switcher()['window_menus']),
                 'the preview menu selects the original Files window')
            time.sleep(.25)
            menu_frame = capture(desk.session['display'], desk.session['xauthority'], report/'preview-menu.png',
                                 desk.session['host_window'])
            opacities = [b['icon_opacity'] for b in switcher()['dock_buttons']]
            assert all(value == 1 for value in opacities), opacities
            desk.send('key', 'Escape')
            wait(lambda: not any(m.get('visible') for m in switcher()['window_menus']) and hint().get('name_presented'),
                 'Escape returns to the preview name')
            idle = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            # Sample the plate below the preview, clear of both the compositor's image and the popup shadow.
            probe = (round((x+width/2)*scale), round((y+height+3)*scale))
            selected = menu_frame.getpixel(probe)[:3]
            normal = idle.getpixel(probe)[:3]
            assert max(abs(a-b) for a, b in zip(selected, normal)) > 12, (selected, normal)
            record('the window menu marks only the preview and Escape clears it', selected=selected, normal=normal)
            desk.send('mousedown', 1)
            try:
                def pressed_feedback():
                    pressed = capture(desk.session['display'], desk.session['xauthority'], report/'pressed-preview.png',
                                      desk.session['host_window'])
                    region = tuple(round(edge*scale) for edge in (x-12, y-14, x+width+32, y+height+14))
                    delta = ImageChops.difference(idle.crop(region).convert('RGB'), pressed.crop(region).convert('RGB'))
                    return delta.convert('L').point(lambda value: 255 if value > 8 else 0).getbbox()

                bounds = wait(pressed_feedback, 'the minimized window shows press feedback')
                assert bounds[1] >= 5*scale and bounds[3] <= (height+23)*scale, bounds
                assert bounds[2]-bounds[0] >= width*scale, bounds
                record('press feedback surrounds the preview without filling the entire Dock height', bounds=bounds)
            finally:
                desk.send('mouseup', 1)
        else:
            desk.send('click', 1)
        wait(lambda: (w := desk.window(window['app_id'])) and w['active'] and w['id'] == window['id']
             and w['id'] not in previews(), 'restore original '+window['title'])
    record('clicks restore the two named windows', crossing_seconds=elapsed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dock-position', required=True, choices=('left', 'bottom', 'right'))
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--glass', action='store_true', help='enable translucent popup surfaces')
    parser.add_argument('--narrow', action='store_true', help='use a 320×360 native output')
    parser.add_argument('--scheme', default='light', choices=('light', 'dark'))
    parser.add_argument('--scale', default=1.5, type=float, choices=(1, 1.25, 1.5, 2))
    parser.add_argument('--cycle-output', action='store_true',
                        help='change both size and scale of a standard output while a Dock name is visible')
    parser.add_argument('--pointer-resize', action='store_true',
                        help='widen the output while the pointer stays over the same left Dock button')
    parser.add_argument('--expect-deferred-hint', action='store_true', help='check first use creates the tooltip window')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--magnify', action='store_true', help='exercise the magnified bottom icon strip')
    parser.add_argument('--minimized-apps', action='store_true')
    parser.add_argument('--portrait-files', action='store_true', help='minimize a narrow Files window beside Notes')
    args = parser.parse_args()
    if args.portrait_files and not args.minimized_apps:
        parser.error('--portrait-files requires --minimized-apps')
    if args.magnify and (args.dock_position != 'bottom' or args.minimized_apps or args.installed_bundle):
        parser.error('--magnify needs the worktree bottom icon strip')
    if args.minimized_apps and (args.dock_position != 'bottom' or args.narrow or args.pointer_resize
                                or args.cycle_output or args.expect_deferred_hint):
        parser.error('--minimized-apps uses a wide bottom Dock')
    if args.narrow and args.remote_input:
        parser.error('--narrow uses a native output below the remote size minimum')
    if args.narrow and args.cycle_output:
        parser.error('--cycle-output requires the standard-size starting output')
    if args.pointer_resize and (args.narrow or args.cycle_output or args.dock_position != 'left'):
        parser.error('--pointer-resize requires a standard-size left Dock')
    size = (320, 360) if args.narrow else (640, 480)
    if args.minimized_apps:
        size = (1280, 800)
        if not args.remote_input:
            args.scale = 1
    base = Path(tempfile.mkdtemp(prefix='dock-name-hint-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, position=args.dock_position, size=size, scale=args.scale, scheme=args.scheme, glass=args.glass,
                  remote=args.remote_input, magnify=args.magnify, cycle_output=args.cycle_output, pointer_resize=args.pointer_resize, checks=[])

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    try:
        product, bundle, launch = ROOT, None, SESSION['launch']
        if args.installed_bundle:
            product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
            result['installed_bundle'] = {name: bundle[name] for name in ('name', 'commit', 'profile')}
        profile_name = bundle['profile'] if bundle else 'release'
        with tempfile.TemporaryDirectory(prefix='dock-name-profile-') as temporary:
            home, profile = (Path(temporary)/name for name in ('home', 'profile'))
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            config = profile/'config/luma'
            config.mkdir(mode=0o700)
            if args.minimized_apps:
                write_private_json(config/'appearance.json', dict(version=1, scheme=args.scheme,
                                   dock_separate_minimized=True, translucent_dock=True, translucent_popups=args.glass))
            else:
                write_private_json(config/'appearance.json',
                                   {'version': 1, 'scheme': args.scheme, 'dock_position': args.dock_position, 'translucent_popups': args.glass,
                                    **({'dock_magnification': True} if args.magnify else {})})
                write_private_json(config/'dock-pins.json', {'version': 1, 'entries': [SHORT[0], LONG[0]]})
                for identity, name in ((SHORT[0], short_label(args.dock_position, not bundle)), LONG):
                    if identity == LONG[0] and not bundle:
                        install_fixture_entry(profile/'data', identity, long_label(args.dock_position, size[0], True),
                                              [ROOT/'.local/venv/bin/python', ROOT/'tests/clients/launcher_probe.py'],
                                              visible=True, app_ids=(STUDIO,))
                    else:
                        install_fixture_entry(profile/'data', identity, name, ['/usr/bin/true'], visible=True)
            run = base/'session'
            flags = ('--profile', profile_name)
            if (args.scale == 2 or args.cycle_output) and not args.remote_input:
                # Initial scale selection uses 640×480 logical pixels (1280×960 physical).
                flags += ('--max-output-size', '3200x2400')
            with launch(run, home, profile, demo=not args.minimized_apps, remote=args.remote_input, extra_args=flags) as (process, session), \
                    ControlClient(session['runtime']) as control:
                result['compositor'] = session['compositor_build']
                result['shell_sha256'] = hashlib.sha256((product/'shell/Shell.qml').read_bytes()).hexdigest()
                if bundle:
                    assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                        product/'target'/profile_name/'luma-compositor')
                    assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = SESSION['Desktop'](run, session, control, remote)
                    if args.minimized_apps:
                        try:
                            minimized_apps(desk, args.scale, base, record,
                                           portrait=args.portrait_files, dark=args.scheme == 'dark')
                        except AssertionError:
                            (base/'failure.json').write_text(json.dumps(SESSION['read'](run/'shell-state.json')))
                            capture(session['display'], session['xauthority'], base/'failure.png', session['host_window'])
                            raise
                    else:
                        if args.magnify:
                            wait(lambda: SESSION['read'](run/'shell-state.json').get('switcher_ui', {}).get('dock_magnification'),
                                 'the Shell loads the magnified Dock')
                        exercise(desk, args.dock_position, size, args.scale, base, record,
                                 cycle_output=args.cycle_output, pointer_resize=args.pointer_resize,
                                 expect_deferred_hint=args.expect_deferred_hint, worktree=not bundle,
                                 check_shadow=not bundle and args.scheme == 'light', glass=args.glass)
                finally:
                    if remote:
                        remote.close(control)
            assert process.returncode == 0
            if not bundle:
                errors = [line for line in (run/'shell.log').read_text(errors='replace').splitlines()
                          if 'Shell.qml:' in line and 'ReferenceError:' in line]
                assert not errors, errors[:3]
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
