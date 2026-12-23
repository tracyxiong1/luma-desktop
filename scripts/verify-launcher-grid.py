#!/usr/bin/env python3
"""Exercise the Dock application grid and its shared search and activation path."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile
import time

from capture import capture
from profile_record import read_private_json, write_private_json
from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def exercise(desk, result):
    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def ui():
        return shell()['switcher_ui']

    def actions():
        return ui()['catalog_actions']

    def selected(index, columns=4):
        target = shell()['filtered_catalog'][index]['desktop_id']
        def current():
            state = actions()
            return (state if state.get('grid_columns') == columns and state.get('result_in_view')
                    and state['result_desktop_id'] == target and state['result_popup_geometry'] else None)
        return wait(current, f'visible item {index} in {columns} columns')

    def click(box, button=1):
        popup = desk.control.request('metrics')['shell_popup_geometry']
        x, y = (round(popup[k] + box[k] + box[size] / 2) for k, size in [('x','width'), ('y','height')])
        result.setdefault("clicks", []).append(dict(x=x, y=y, popup=popup, box=box, button=button))
        desk.send('mousemove', x, y, 'click', button)

    def painted(name, item):
        path = desk.run/(name+'.png')
        def presented():
            popup = desk.control.request('metrics')['shell_popup_geometry']
            current = actions()
            box = current['result_popup_geometry']
            if not popup or not box:
                return False
            frame = capture(desk.session['display'], desk.session['xauthority'], path, desk.session['host_window'])
            x, y = (round(popup[k] + box[k]) for k in ('x', 'y'))
            r, g, b = frame.getpixel((x+9, y+9))[:3]
            if name == 'grid':
                # Check both edges against the hit box. The shared toolbar
                # surface defaults to 32px, but launcher scopes are taller.
                samples = []
                for button in current['search_scopes']:
                    cx = round(popup['x'] + button['x'] + button['width']/2)
                    top = round(popup['y'] + button['y'])
                    bottom = top + round(button['height'])
                    if not (0 <= cx < frame.width and 0 <= top < bottom < frame.height):
                        return False
                    upper, lower, shadow, outside = [frame.getpixel((cx, row))[0]
                                                     for row in (top+1, bottom-2, bottom-1, bottom)]
                    samples.append([upper, lower, shadow, outside])
                result['scope_edges'] = samples
                if len(samples) != 4 or not all(a > b > d > c for a, b, c, d in samples):
                    return False
            return b-r > 25 and (r > 150 if item['grid_columns'] else r < 70)
        wait(presented, 'painted '+name)

    wait(lambda: ui().get('buttons', {}).get('launcher'), 'Dock initialized')
    dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
    assert desk.state()['outputs'][0]['scale'] == 1
    desk.click(dock, ui()['buttons']['launcher'])
    wait(lambda: ui()['catalog_popup_native_focused'] and actions()['search_focused'], 'Applications')
    first = selected(0)
    opening = first['opening']
    wait(lambda: shell()['popup_material_radius'] == 24, 'blur follows launcher corners')
    painted('grid', first)
    # The first pin is Files. Its left cheek and eye swap contrast
    # without remapping the popup or changing the search focus.
    preference = Path(desk.session['session_profile'])/'config/luma/appearance.json'
    appearance = read_private_json(preference, 4096)
    def files_face(scheme):
        state = selected(0)
        assert state['opening'] == opening and state['search_focused']
        box = state['result_popup_geometry']
        popup = desk.control.request('metrics')['shell_popup_geometry']
        x = round(popup['x'] + box['x'] + (box['width'] - 48)/2)
        y = round(popup["y"] + box["y"] + 10)
        frame = capture(desk.session['display'], desk.session['xauthority'], desk.run/('grid-'+scheme+'.png'),
                        desk.session['host_window'])
        cheek = frame.getpixel((x+9, y+22))[1]
        eye = frame.getpixel((x+13, y+16))[1]
        result['files_'+scheme] = [cheek, eye]
        return eye - cheek > 100 if scheme == 'dark' else cheek - eye > 100

    def check_hover(scheme):
        popup = desk.control.request('metrics')['shell_popup_geometry']
        box = selected(0)['result_popup_geometry']
        x = round(popup['x'] + box['x'])
        y = round(popup['y'] + box['y'] + box['height']/2)
        second = x + round(box['width']) + 4

        def sample(label):
            path = desk.run/f'grid-{scheme}-{label}.png'
            frame = capture(desk.session['display'], desk.session['xauthority'], path, desk.session['host_window'])
            return [frame.getpixel((left + 10, y))[:3] for left in (x, second)]

        before = sample('rest')
        desk.send('mousemove', second + 20, y)

        def hovered():
            after = sample('hover')
            delta = after[1][1] - before[1][1]
            if 8 <= (delta if scheme == 'dark' else -delta) <= 32:
                return after

        after = wait(hovered, 'subtle grid hover in '+scheme)
        assert before[0] == after[0] and selected(0)['search_focused']
        result['hover_'+scheme] = dict(before=before, after=after)
        desk.send('mousemove', x + 20, y)
        wait(lambda: sample('leave') == before, 'moving to the selection clears hover')

    for scheme in ('dark', 'light'):
        write_private_json(preference, dict(appearance, scheme=scheme))
        wait(lambda: files_face(scheme), 'Files in the open grid follows '+scheme+' appearance')
        check_hover(scheme)
    desk.send('key', 'Down')
    wait(lambda: actions()['result_focused'], 'keyboard enters first tile')
    # Measure the actual hit boxes at both ends of the first row.
    for index in range(1, first['grid_columns']):
        desk.send('key', 'Right')
        last = selected(index)['result_popup_geometry']
    popup = desk.control.request('metrics')['shell_popup_geometry']
    margins = [first['result_popup_geometry']['x'], popup['width'] - last['x'] - last['width']]
    result['grid_margins'] = margins
    assert abs(margins[0] - margins[1]) <= 1, margins
    columns = first['grid_columns']
    count = len(shell()['filtered_catalog'])
    last_row = (count - 1) // columns * columns
    desk.send('key', 'End')
    selected(count - 1)
    for index in range(count - 2, last_row - 1, -1):
        desk.send('key', 'Left')
        selected(index)
    # Down at the bottom must not move sideways. Follow with Up so a
    # stale snapshot from before Down cannot satisfy the assertion.
    desk.send('key', 'Down', 'key', 'Up')
    selected(last_row - columns)
    desk.send('key', 'Page_Down')
    selected(last_row)
    desk.send('key', 'Home')
    selected(0)
    desk.send('key', 'Right')
    selected(1)
    desk.send('key', 'Page_Up', 'key', 'Down')
    selected(columns + 1)
    result['vertical_navigation'] = dict(count=count, last_row=last_row)
    desk.send('key', 'Home')
    selected(0)
    for key, index in [('Right', 1), ('Down', 5), ('Left', 4), ('Up', 0),
                       ('End', len(shell()['filtered_catalog'])-1), ('Home', 0), ('Right', 1)]:
        desk.send('key', key)
        state = selected(index)
        if index < 3:
            assert not state['result_title']['truncated'], state['result_title']
    # Right-click an unselected tile. It must open that app's actions,
    # without launching it or applying actions to the keyboard selection.
    click(first['result_popup_geometry'], 3)
    wait(lambda: actions()['desktop_id'] == 'org.luma.Files.desktop', 'right-click Files')
    assert not desk.window('org.luma.Files')
    desk.send('key', 'Left')
    wait(lambda: not actions()['desktop_id'], 'return from Files actions')
    assert selected(0)['opening'] == opening
    desk.send('key', 'Right')
    selected(1)
    desk.send('key', 'shift+F10')
    wait(lambda: actions()['desktop_id'] == 'org.luma.Terminal.desktop', 'keyboard context actions')
    desk.send('key', 'Left')
    wait(lambda: not actions()['desktop_id'], 'return from keyboard actions')
    assert selected(1)['opening'] == opening
    desk.send('key', 'Tab', 'key', 'space')
    wait(lambda: actions()['desktop_id'] == 'org.luma.Terminal.desktop', 'actions for selected tile')
    desk.send('key', 'Left')
    wait(lambda: not actions()['desktop_id'], 'back from actions')
    assert selected(1)['opening'] == opening
    if desk.remote:
        desk.remote.configure_output(640, 480, 1)
        wait(lambda: actions()['grid_columns'] == 0, 'compact list')
        wait(lambda: shell()['popup_material_radius'] == 16, 'compact launcher corners')
        assert selected(1, 0)['result_focused']
        desk.remote.configure_output(1280, 800, 1)
        wait(lambda: shell()['popup_material_radius'] == 24, 'restored launcher corners')
        assert selected(1)['result_focused']
    desk.send('key', 'ctrl+g')
    row = selected(1, 0)
    painted('list', row)
    if desk.remote:
        # Toggling the view focuses search and retains the second result.
        assert row['search_focused']
        def check_scroll_label(key):
            row = selected(1, 0)
            popup = desk.control.request('metrics')['shell_popup_geometry']
            box = row['result_popup_geometry']
            right = round(popup['x'] + box['x'] + box['width'])
            y = round(popup['y'] + box['y'] + 1.5 * box['height'] + 4)
            desk.send('mousemove', right - 24, y)

            def action_ink():
                frame = capture(desk.session['display'], desk.session['xauthority'], None,
                                desk.session['host_window'])
                crop = frame.crop((right - 48, y - 17, right - 4, y + 17))
                return sum(value < 130 for value in crop.getchannel("G").tobytes())

            wait(lambda: 20 < action_ink() < 500, 'pointer reveals the Open label')
            samples = []
            for delta in (4, -4) * 5:
                desk.remote.scroll_pixels(delta)
                time.sleep(.04)
                samples.append(action_ink())
            result[key] = samples
            assert samples.count(0) >= 5, samples
            wait(lambda: 20 < action_ink() < 500, 'Open returns when the list stops')
            assert selected(1, 0)['search_focused']

        # The shell reports its material before Wayland applies the new
        # anchor. A click at the previous center can now be outside the popup.
        def anchored(contrast):
            snapshot = shell()
            if snapshot['popup_material_radius'] != (None if contrast else 24):
                return None
            button = snapshot['switcher_ui']['buttons']['launcher']
            dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
            cx, _ = desk.hit_point(dock, button)
            popup = desk.control.request('metrics')['shell_popup_geometry']
            if not popup or abs(popup['x'] + popup['width']/2 - cx) > 1:
                return None
            return popup

        original = wait(lambda: anchored(False), 'launcher centered on the icon Dock')
        check_scroll_label('scroll_action_ink')
        write_private_json(preference, dict(appearance, scheme='light', high_contrast=True))
        def moved():
            popup = anchored(True)
            return popup if popup and popup != original else None
        contrast = wait(moved, 'opaque launcher centered on the labelled Dock')
        check_scroll_label('contrast_scroll_action_ink')
        write_private_json(preference, dict(appearance, scheme='light'))
        wait(lambda: anchored(False) == original, 'launcher returns to the icon Dock with blur')
        result['popup_positions'] = dict(normal=original, contrast=contrast)
        # The scroll and contrast changes above can relayout the list.
        # Target the current Terminal row after restoring the theme.
        result['before_scroll_box'] = row['result_popup_geometry']
        row = selected(1, 0)
        result['after_scroll_box'] = row['result_popup_geometry']
    click(row['result_popup_geometry'], 3)
    try:
        wait(lambda: actions()['desktop_id'] == 'org.luma.Terminal.desktop', 'list context actions')
    except AssertionError:
        result['failed_list_actions'] = actions()
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'list-failed.png', desk.session['host_window'])
        raise
    desk.send('key', 'Left')
    wait(lambda: not actions()['desktop_id'], 'return from list actions')
    row = selected(1, 0)
    assert row['opening'] == opening and row['result_focused']
    click(row['view_toggle'])
    tile = selected(1)
    assert tile['opening'] == opening
    desk.send('key', 'ctrl+a')
    desk.send('type', '--clearmodifiers', '--', 'org.luma.Settings.desktop')
    wait(lambda: actions()['grid_columns'] == 0 and actions()['result_desktop_id'] == 'org.luma.Settings.desktop',
         'typing searches in list view')
    match = actions()
    click(match['result_popup_geometry'], 3)
    wait(lambda: actions()['desktop_id'] == 'org.luma.Settings.desktop', 'filtered context actions')
    def icon_visible():
        popup = desk.control.request('metrics')['shell_popup_geometry']
        frame = capture(desk.session['display'], desk.session['xauthority'], desk.run/'actions.png',
                        desk.session['host_window'])
        x, y = (round(popup[k] + popup[size]/2) for k, size in [('x','width'), ('y','height')])
        lo, hi = frame.crop((x-36, y-36, x+36, y+36)).getextrema()[0]
        return hi - lo > 80
    wait(icon_visible, 'the actions page shows the Settings artwork')
    if desk.remote:
        click(actions()['heading']['back'])
    else:
        desk.send('click', 8)
    wait(lambda: not actions()['desktop_id'] and actions()['result_focused']
         and actions()['result_desktop_id'] == 'org.luma.Settings.desktop'
         and actions()['opening'] == opening, 'Back restores the original filtered selection')
    assert shell()['catalog_query'] == 'org.luma.Settings.desktop'
    desk.send('key', 'Up')
    wait(lambda: actions()['search_focused'], 'Up returns to the retained search field')
    desk.send('key', 'ctrl+a', 'key', 'BackSpace')
    wait(lambda: actions()['result_desktop_id'] == 'org.luma.Files.desktop', 'first pin returns')
    first = selected(0)
    assert first['opening'] == opening
    click(first['result_popup_geometry'])
    wait(lambda: desk.window('org.luma.Files') and desk.window('org.luma.Files')['active'], 'grid opens Files')
    wait(lambda: shell()['popup_material_radius'] == 16, 'launcher releases the menu blur mask')
    result.update(columns=4, keyboard=True, toggle=True, search=True, launch=True, context_actions=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--profile', choices=('debug', 'release'), default='release')
    parser.add_argument('--chinese', action='store_true')
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='launcher-grid-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile, run = base/'home', base/'profile', base/'session'
    home.mkdir()

    result = dict(passed=False, remote=args.remote_input, chinese=args.chinese)
    try:
        with SESSION['launch'](run, home, profile, demo=False, remote=args.remote_input,
                               extra_env={'LC_ALL': 'zh_CN.UTF-8'} if args.chinese else {},
                               extra_args=('--profile', args.profile)) as (_, session), ControlClient(session['runtime']) as control:
            result['compositor'] = session['compositor_build']
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(SESSION['Desktop'](run, session, control, remote), result)
            finally:
                if remote:
                    remote.close(control)
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
