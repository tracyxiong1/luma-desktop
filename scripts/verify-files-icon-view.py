#!/usr/bin/env python3
"""Verify the Files icon grid through real native or authenticated RFB input."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time
import traceback

from capture import capture
from control_client import ControlClient
from validation import paused_process, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APP['helpers'], APP['FILES']


def exercise(desk, home, config, record, *, screenshot=False, worktree=False):
    workspace = home/'Project Files'
    workspace.mkdir()
    archive, inbox = workspace/'Archive', workspace/'Inbox'
    archive.mkdir()
    inbox.mkdir()
    for name in ('Meeting Notes.txt', 'Notes.txt', 'Q项目年度计划报告.txt',
                 'Q项目年度计划报告最终修改交付版本附录及财务数据.txt',
                 'ProjectBuild20261224.zip', 'ProjectBuild.tarball'):
        (workspace/name).write_text(f'Contents of {name}\n')
    if worktree:
        (workspace/'Quick Link.txt').symlink_to('ProjectBuild.tarball')
        (workspace/'Quick Lost.txt').symlink_to('Missing.txt')
    raw = workspace/os.fsdecode(b'draft-\xff.txt')
    raw.write_bytes(b'the original draft\x00')
    raw_label = os.fsencode(raw.name).decode('utf-8', 'replace')
    for index in range(25):
        (workspace/f'Reference {index:02d}.txt').touch()
    window = desk.open_app('Files', FILES)
    APP['navigate'](desk, workspace)
    APP['expect_tabs'](desk.run, [workspace], 0)

    def state(slot=1):
        return APP['files_state'](desk.run, slot)

    def ui(slot=1):
        return state(slot).get('ui', {})

    def check_mode(icons, slot=1):
        return wait(lambda: (view := ui(slot)).get('iconView') is icons and view.get('visibleRows') and view,
                    'Files presents the requested view')

    def window_by_id(identity):
        return next((row for row in desk.state()['windows'] if row['id'] == identity and row['visible']), None)

    def activate_box(box):
        desk.click(window_by_id(window['id']), box)

    def tile(name):
        return wait(lambda: next((row for row in ui().get('visibleRows', ()) if row['name'] == name), None),
                    'the visible entry '+name)

    def selection():
        data = state()
        names = [row['name'] for row in data['rows']]
        return {names[index] for index in data['selected_rows']}

    def focus():
        data = state()
        index = data['selected']
        return data['rows'][index]['name'] if index >= 0 else None

    def point(box):
        current = window_by_id(window['id'])
        scale = desk.state()['outputs'][0]['scale']
        offset = current['geometry_offset']
        return (round((current['x'] - offset['x'] + box['x'] + box['width']/2) * scale),
                round((current['y'] - offset['y'] + box['y'] + box['height']/2) * scale))

    def hover_scroll(box, name):
        # Sample clear space near the left edge, away from the icon and label.
        x, y = point(dict(box, width=14))
        selected, focused = selection(), focus()
        desk.send('mousemove', 1, 1)

        def pixel():
            image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            return image.getpixel((x, y))

        time.sleep(.2)
        rest = pixel()
        desk.send('mousemove', x, y)
        hover = wait(lambda: rgb if (rgb := pixel()) != rest else None, name+' hover')
        samples = []
        for delta in (3, -3) * 4:
            desk.remote.scroll_pixels(delta)
            time.sleep(.035)
            samples.append(pixel())
        (desk.run/f'{name}-hover.json').write_text(json.dumps(dict(
            point=[x, y], rest=rest, hover=hover, scrolling=samples))+'\n')
        assert samples.count(rest) >= 3, (name, rest, hover, samples)
        wait(lambda: pixel() == hover, name+' hover returns when scrolling stops')
        assert selection() == selected and focus() == focused
        record(f'hover in {name} clears during scrolling and returns without changing selection')

    def pixel_scroll():
        if not desk.remote or not worktree:
            return
        layout = ui()
        start, selected = layout['contentY'], selection()
        hover_scroll(tile(inbox.name)['geometry'], 'icons' if layout['iconView'] else 'list')
        x, y = point(layout['listing'])
        desk.send('mousemove', x, y)
        for delta in (12, -12):
            desk.remote.scroll_pixels(delta)
            expected = start + (12 if delta > 0 else 0)
            wait(lambda: abs(ui()['contentY'] - expected) <= 1, f'Files scroll to {expected}')
            assert selection() == selected
        record('small pixel scroll and reversal in ' + ('icons' if ui()['iconView'] else 'list'))

    assert check_mode(False)['columns'] == 1 and not config.exists()
    pixel_scroll()
    activate_box(tile(archive.name)['geometry'])
    wait(lambda: selection() == {archive.name}, 'the original row is selected')
    activate_box(ui()['changeView'])
    # The toolbar tooltip would cover the first row's document icons.
    desk.send('mousemove', 1, 1)
    check_mode(True)

    def grid_ready():
        view = ui()
        boxes = {row['name']: row['geometry'] for row in view.get('visibleRows', ())}
        left, right = boxes.get(archive.name), boxes.get(inbox.name)
        return (left and right and left['y'] == right['y'] and left['x'] < right['x']
                and view['columns'] >= 3 and view)

    view = wait(grid_ready, 'the two folders share the first grid row after layout')
    pixel_scroll()
    assert selection() == {archive.name} and focus() == archive.name
    assert json.loads(config.read_text()) == {'view': 'icons'}
    record('the toolbar switches list to a real multicolumn grid without losing the selected folder')

    if screenshot:
        # Layout diagnostics can arrive while the previous list is still on screen.
        def grid_frame():
            image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            for folder in (archive, inbox):
                cx, cy = point(tile(folder.name)['geometry'])
                patch = image.crop((cx-12, cy-18, cx+12, cy))
                if sum(n for n, (r, g, b) in patch.convert('RGB').getcolors(432)
                       if b > 210 and g > 125 and b-r > 55) < 160:
                    return None
            if worktree:
                # The toolbar releases focus one frame after changing the layout.
                cx, cy = point(tile(archive.name)['geometry'])
                scale = desk.state()['outputs'][0]['scale']
                r, _, b = image.getpixel((round(cx - 25*scale), round(cy + 23*scale)))[:3]
                if b-r <= 120:
                    return None
            return image
        image = wait(grid_frame, 'both folders and the focused filename are painted')
        image.save(desk.run/'files-icons.png')
        if worktree:
            wait(lambda: ui()['vividSelection'], 'the grid owns selection focus after the toolbar releases it')
            cx, cy = point(tile(archive.name)['geometry'])
            scale = desk.state()['outputs'][0]['scale']
            def sample(dx, dy):
                return image.getpixel((round(cx + scale*dx), round(cy + scale*dy)))[:3]
            # Compare the neutral icon surround, filename highlight and empty tile margin.
            halo, margin = sample(-23, -10), sample(-36, -10)
            assert max(halo)-min(halo) < 10 and sum(halo) < sum(margin)-40, (halo, margin)
            label = sample(-25, 23)
            assert label[2]-label[0] > 120 and sample(-36, 23) == margin, (label, margin)
            # The document icons must share a baseline even if only one label wraps.
            def document_patch(name):
                x, y = point(tile(name)['geometry'])
                return image.crop((x-18, y-38, x+18, y+5)).tobytes()
            assert document_patch('Meeting Notes.txt') == document_patch('Notes.txt')

            def corner_ink(name, side):
                x, y = point(tile(name)['geometry'])
                patch = image.crop((x + (4 if side == 'right' else -23), y - 12,
                                    x + (23 if side == 'right' else -4), y + 7))
                return sum(n for n, rgb in patch.getcolors(patch.width*patch.height) if max(rgb[:3]) < 110)

            arrow = corner_ink('Quick Link.txt', 'left')
            warning = corner_ink('Quick Lost.txt', 'left')
            assert arrow > warning > 10, (arrow, warning)
            assert all(corner_ink(name, 'right') == 0 for name in ('Quick Link.txt', 'Quick Lost.txt'))
            assert corner_ink('Notes.txt', 'left') == 0
            record('link and broken-link badges occupy the lower left of the document icon only')
            # Last row of the 44px unified header meets the empty grid gutter.
            edge_x, edge_y = point(dict(x=450, y=43, width=0, height=0))
            edge = image.getpixel((edge_x, edge_y))[:3]
            gutter = image.getpixel((edge_x, edge_y + round(3*scale)))[:3]
            assert max(abs(a-b) for a, b in zip(edge, gutter)) <= 3, (edge, gutter)
            record('the unified toolbar fades into the grid without a horizontal rule')
            record('selection hugs the filename and leaves neutral space around the icon')

    if worktree:
        wrapped = tile('Meeting Notes.txt')
        assert not wrapped['nameTruncated'] and wrapped['nameLines'] == 2, wrapped
        build = tile('ProjectBuild20261224.zip')
        assert not build['nameTruncated'] and build['nameLines'] == 2, build
        suffix = tile('ProjectBuild.tarball')
        assert not suffix['nameTruncated'] and suffix['nameLines'] == 2, suffix
        chinese = tile('Q项目年度计划报告.txt')
        assert not chinese['nameTruncated'] and chinese['nameLines'] == 2, chinese
        long_name = tile('Q项目年度计划报告最终修改交付版本附录及财务数据.txt')
        assert long_name['nameTruncated'] and long_name['nameLines'] == 2, long_name
        desk.send('mousemove', *point(long_name['nameBox']))
        wait(lambda: ui()['detailHintText'] == long_name['name'], 'hover reveals the complete filename')
        desk.send('mousemove', 1, 1)
        wait(lambda: not ui()['detailHintText'], 'the complete filename hides after pointer exit')
        assert tile(archive.name)['nameLines'] == 1
        record('unbroken build names and Chinese captions wrap without splitting extensions')

    names = [row['name'] for row in state()['rows']]
    columns = view['columns']
    desk.send('key', 'ctrl+Right')
    wait(lambda: focus() == inbox.name and selection() == {archive.name}, 'Control moves focus without changing selection')
    desk.send('key', 'Down')
    wait(lambda: focus() == names[1 + columns] and selection() == {names[1 + columns]}, 'Down moves to the same column')
    desk.send('key', 'shift+Left')
    wait(lambda: selection() == {names[columns], names[1 + columns]}, 'Shift extends the original range across tiles')
    desk.send('key', 'ctrl+2')
    check_mode(False)
    assert focus() == names[columns] and selection() == {names[columns], names[1 + columns]}
    desk.send('key', 'ctrl+1', 'key', 'Home')
    check_mode(True)
    wait(lambda: focus() == archive.name, 'Home returns to the first tile')
    desk.send('key', 'Page_Down')
    wait(lambda: ui()['contentY'] > 0 and (name := focus()) in names and names.index(name) >= columns,
         'paging advances by complete grid rows')
    desk.send('key', 'Home')
    wait(lambda: focus() == archive.name and ui()['contentY'] == 0, 'Home brings the first row into view')
    record('grid arrows, selection modifiers and page navigation use the shared Files selection model')

    def start_drag(name=raw_label, *, refresh=False):
        x, y = point(tile(name)['geometry'])
        generation = state()['generation']
        desk.send('mousemove', x, y, 'mousedown', 1)
        if refresh:
            desk.send('key', 'F5')
            wait(lambda: (current := state())['generation'] > generation and not current['busy'],
                 'the unchanged drag source survives a refresh during the press')
        desk.send('sleep', .06, 'mousemove', x + 28, y)
        wait(lambda: ui()['fileDragActive'], 'the native file drag starts from a tile')

    try:
        start_drag(refresh=worktree)
        desk.send('mousemove', *point(tile(archive.name)['geometry']))
        wait(lambda: tile(archive.name)['dropTarget'], 'the first folder tile is highlighted')
        desk.send('mousemove', *point(tile(inbox.name)['geometry']))
        wait(lambda: tile(inbox.name)['dropTarget'] and not tile(archive.name)['dropTarget'],
             'horizontal motion retargets from one folder to its neighbor')
    finally:
        desk.send('mouseup', 1)
    copied = inbox/raw.name
    wait(copied.is_file, 'the neighboring folder receives the raw-byte filename')
    wait(lambda: not state()['task_busy'] and not ui()['fileDragActive'], 'the Files queue has settled')
    assert copied.read_bytes() == raw.read_bytes() and not (archive/raw.name).exists()
    record('dragging horizontally between adjacent folder icons copies into the second folder only')

    moved = workspace/'Previous Archive'
    batches = {batch['id'] for batch in state()['batches']}
    try:
        start_drag()
        target_x, target_y = point(tile(archive.name)['geometry'])
        desk.send('mousemove', target_x, target_y)
        wait(lambda: tile(archive.name)['dropTarget'], 'the original archive is the authorized target')
        generation = state()['generation']
        archive.rename(moved)
        archive.mkdir()
        wait(lambda: (current := state())['generation'] > generation and not current['busy'],
             'the listing refreshes after the target is replaced')
        desk.send('mousemove', target_x + 2, target_y)
        wait(lambda: not tile(archive.name)['dropTarget'], 'the replacement under the same tile is not highlighted')
    finally:
        desk.send('mouseup', 1)
    wait(lambda: not ui()['fileDragActive'] and not state()['task_busy'], 'the rejected drop settles')
    assert {batch['id'] for batch in state()['batches']} == batches
    assert not (archive/raw.name).exists() and not (moved/raw.name).exists()
    record('a folder replaced under a held grid drop does not receive the source file')

    if worktree:
        replacement = home/'replacement.txt'
        replacement.write_bytes(b'a different file')
        x, y = point(tile(raw_label)['geometry'])
        generation = state()['generation']
        try:
            desk.send('mousemove', x, y, 'mousedown', 1)
            wait(lambda: selection() == {raw_label}, 'the original drag source is selected')
            replacement.replace(raw)
            desk.send('key', 'F5')
            wait(lambda: (current := state())['generation'] > generation and not current['busy']
                 and raw_label not in selection(), 'the replacement invalidates the selection')
            desk.send('mousemove', x + 28, y, 'sleep', .15)
            assert not ui()['fileDragActive'] and raw_label not in selection()
        finally:
            desk.send('mouseup', 1)
        record('a held press cannot start a drag of a replacement with the same raw name')

        first, second = 'Meeting Notes.txt', 'Notes.txt'
        pair = {first, second}
        activate_box(tile(first)['geometry'])
        desk.send('key', 'shift+Right')
        wait(lambda: selection() == pair, 'two documents are selected for a single copy')
        def copy_pair(folder, *, refresh_on_hover=False):
            try:
                start_drag(first, refresh=not refresh_on_hover)
                desk.send('mousemove', *point(tile(folder.name)['geometry']))
                wait(lambda: tile(folder.name)['dropTarget'], 'the folder accepts the pair')
                if refresh_on_hover:
                    # A background download can refresh the grid under a stationary pointer.
                    generation = state()['generation']
                    arrival = workspace/'zz-background-download.txt'
                    arrival.touch()
                    wait(lambda: (current := state())['generation'] > generation and not current['busy']
                         and any(item['name'] == arrival.name for item in current['rows']),
                         'the folder refreshes underneath a stationary drag')
                    wait(lambda: ui()['fileDragActive'] and tile(folder.name)['dropTarget'],
                         'the original target regains its highlight without pointer motion', timeout=4)
            finally:
                desk.send('mouseup', 1)
            wait(lambda: all((folder/name).is_file() for name in pair) and not state()['task_busy']
                 and not ui()['fileDragActive'], 'both documents arrive after the refresh')
            assert set(folder.iterdir()) == {folder/name for name in pair}
            assert all((folder/name).read_bytes() == (workspace/name).read_bytes() for name in pair)

        copy_pair(archive)
        record('a refresh during the press preserves the entire copy selection')
        copy_pair(moved, refresh_on_hover=True)
        record('a second copy keeps the same drop target through a background refresh')

        def release_during_scan(*, replace=False):
            try:
                start_drag(first)
                x, y = point(tile(inbox.name)['geometry'])
                desk.send('mousemove', x, y)
                wait(lambda: tile(inbox.name)['dropTarget'], 'Inbox accepts the pair')
                generation = state()['generation']
                (workspace/'zz-new-arrival.txt').touch()
                # Stop only this window's new scanner, before it publishes its rows.
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    view = state()
                    if view['generation'] > generation and view['busy'] and view['worker_pid']:
                        break
                    time.sleep(.003)
                else:
                    raise AssertionError('did not observe an in-flight refresh')
                reader = view['worker_pid']
                assert int(Path(f'/proc/{reader}/stat').read_text().rsplit(') ', 1)[1].split()[1]) == window['pid']
                with paused_process(reader):
                    assert state()['busy']
                    assert tile(inbox.name)['dropTarget']
                    if replace:
                        inbox.rename(home/'Original Inbox')
                        inbox.mkdir()
                    desk.send('mousemove', x + 2, y, 'mouseup', 1)
                    wait(lambda: not ui()['fileDragActive'], 'the release finishes during the scan')
                    assert state()['busy']
            finally:
                if ui()['fileDragActive']:
                    desk.send('mouseup', 1)
            wait(lambda: not state()['busy'] and not state()['task_busy'], 'the scanner and queue settle')

        release_during_scan()
        wait(lambda: all((inbox/name).is_file() for name in pair), 'the pending scan does not cancel the copy', 4)
        assert all((inbox/name).read_bytes() == (workspace/name).read_bytes() for name in pair)
        record('releasing over a bound folder during a scan copies both documents')
        batches = {batch['id'] for batch in state()['batches']}
        release_during_scan(replace=True)
        wait(lambda: 'drop destination folder changed' in state()['task_message'].lower(), 'queue rejects replaced Inbox')
        assert not list(inbox.iterdir()) and {batch['id'] for batch in state()['batches']} == batches
        record('a replacement during the pending scan receives no documents')

        x, y = point(tile(first)['geometry'])
        try:
            desk.send('mousemove', x, y, 'mousedown', 1)
            wait(lambda: selection() == pair, 'both documents remain selected')
            generation = state()['generation']
            updated = (workspace/second).write_bytes(b'updated in place')
            desk.send('key', 'F5')
            # Finishing the preceding copy can also publish a new scan.
            wait(lambda: (current := state())['generation'] > generation and not current['busy']
                 and any(row['name'] == second and row['size'] == updated for row in current['rows']),
                 'the scanner observes the edited second document')
            desk.send('mousemove', x + 28, y, 'sleep', .15)
            assert not ui()['fileDragActive'] and selection() == pair
        finally:
            desk.send('mouseup', 1)
        record('changing an unpressed member of the selection cancels the entire held drag')

    desk.send('key', 'ctrl+n')
    second = wait(lambda: next((row for row in desk.state()['windows']
                                if row['app_id'] == FILES and row['id'] != window['id'] and row['active']), None),
                  'a new Files window takes focus')
    check_mode(True, 2)
    desk.send('key', 'ctrl+2')
    check_mode(False, 2)
    check_mode(False)
    desk.send('key', 'ctrl+1')
    check_mode(True, 2)
    check_mode(True)
    desk.send('key', 'ctrl+w')
    wait(lambda: not window_by_id(second['id']) and window_by_id(window['id'])['active'], 'the original window regains focus')
    record('changing the view updates open Files windows through one profile preference')

    if worktree and screenshot:
        folders = [home/('Quarterly financial reports for division 2026-' + suffix) for suffix in ('A', 'B')]
        for folder in folders:
            folder.mkdir()
            APP['navigate'](desk, folder)
            APP['expect_tabs'](desk.run, [folder], 0)
            activate_box(ui()['favoriteToggle'])
            wait(lambda: any(row['path'] == str(folder) for row in ui()['favoriteRows']), 'folder pinned')
        APP['navigate'](desk, home)
        APP['expect_tabs'](desk.run, [home], 0)
        desk.send('mousemove', 100, 100)

        def favorites():
            return [row for row in ui()['favoriteRows'] if row['path'] in map(str, folders)]

        def distinct_labels():
            rows = favorites()
            if len(rows) != 2 or not all(row['labelTruncated'] and not row['emphasized'] for row in rows):
                return False
            image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            masks = []
            for row in rows:
                box = row['open']
                x, y = point(box)
                half = int(box['width']/2)
                label = image.crop((x-half+6, y-9, x+half-4, y+9)).convert('L')
                masks.append([value < 130 for value in label.tobytes()])
            if min(map(sum, masks)) < 30:
                return False
            image.save(desk.run/'favorite-suffixes.png')
            return sum(a != b for a, b in zip(*masks)) >= 12

        wait(distinct_labels, 'truncated favorites show different text', 3)
        for folder in folders:
            activate_box(next(row['open'] for row in favorites() if row['path'] == str(folder)))
            APP['expect_tabs'](desk.run, [folder], 0)
            activate_box(ui()['favoriteToggle'])
            wait(lambda: all(row['path'] != str(folder) for row in favorites()), 'folder unpinned')
        APP['navigate'](desk, workspace)
        APP['expect_tabs'](desk.run, [workspace], 0)
        record('long favorite names retain distinct suffixes and open their own folders')

    subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '240'],
                   env=desk.env, check=True, timeout=5)
    wait(lambda: (layout := ui()).get('shortBrowser') and layout['columns'] < columns
         and layout['compactActionsButton']['enabled'], 'the open grid reflows into the short work area')
    if desk.remote and worktree:
        activate_box(ui()['compactPlacesButton'])
        sidebar = wait(lambda: (view := ui()).get('compactPlacesOpen') and view, 'Places drawer opens')
        activate_box(sidebar['favoriteToggle'])
        sidebar = wait(lambda: (view := ui()).get('favoriteRows') and view['placesLimit'] >= 12 and view,
                       'pinning a folder leaves a scrollable Locations list')
        start = sidebar['placesOffset']
        assert sidebar['placesLimit'] - start >= 12, (sidebar['placesLimit'], start)
        viewport = sidebar['places']
        place = next(row['geometry'] for row in sidebar['visiblePlaces']
                     if viewport['y'] <= row['geometry']['y'] and row['geometry']['y'] +
                     row['geometry']['height'] <= viewport['y'] + viewport['height'])
        hover_scroll(place, 'Places')
        desk.send('mousemove', *point(sidebar['places']))
        for delta in (12, -12):
            desk.remote.scroll_pixels(delta)
            expected = start + (12 if delta > 0 else 0)
            wait(lambda: abs(ui()['placesOffset'] - expected) <= 1, f'Places scroll to {expected}', 4)
            assert ui()['contentY'] == sidebar['contentY']
        desk.send('key', 'Escape')
        wait(lambda: not ui()['compactPlacesOpen'] and ui()['listingFocused'], 'Places drawer closes')
        record('small pixel scroll in Places does not move the file grid')
    activate_box(ui()['compactActionsButton'])
    menu = wait(lambda: (view := ui()).get('compactActionsOpen') and view, 'compact Actions opens')
    visited = set()
    while menu['compactActionsIndex'] not in visited:
        index = menu['compactActionsIndex']
        visited.add(index)
        if any(item['name'] == 'filesViewMode' and item['index'] == index for item in menu['compactActions']):
            wait(lambda: any(item['name'] == 'filesViewMode' and item['geometry']['focused'] and item['inView']
                             for item in ui()['compactActions']), 'view mode receives focus and scrolls into view')
            break
        desk.send('key', 'Down')
        menu = wait(lambda: (view := ui()).get('compactActionsOpen') and view['compactActionsIndex'] != index
                    and view, 'the compact Actions focus moves')
    else:
        raise AssertionError(('Show as List is not reachable in compact Actions', visited, menu['compactActions']))
    desk.send('key', 'Return')
    check_mode(False)
    desk.send('key', 'ctrl+1')
    check_mode(True)
    record('the compact layout reflows the grid and its Actions menu can restore the list')

    desk.send('key', 'ctrl+q')
    wait(lambda: not desk.window(FILES), 'Files closes before restarting')
    # Closing the last surface precedes process retirement. A cold launch
    # must not target the outgoing single-instance owner.
    wait(lambda: any(item.get('pid') == window['pid'] and item.get('state') == 'exited'
                     and item.get('exit_code') == 0
                     for item in HELPERS.read(desk.run/'shell-state.json').get('launches', [])),
         'Shell observes clean exit of the original Files process')
    reopened = desk.open_app('Files', FILES)
    assert reopened['pid'] != window['pid']
    check_mode(True)
    assert json.loads(config.read_text()) == {'view': 'icons'}
    record('a fresh Files process reads the saved icon view from the profile')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--screenshot', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-icon-view-', dir=ROOT/'.local/verification'))
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    home.mkdir()
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    result = dict(passed=False, remote_input=args.remote_input, checks=[])
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    paths = ((product, 'files/main.py'), (product, 'files/Files.qml'), (product, 'files/tasks.py'),
             (ROOT, 'scripts/verify-files-icon-view.py'))
    result['sources'] = {path: hashlib.sha256((directory/path).read_bytes()).hexdigest()
                         for directory, path in paths}

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        with launch(run, home, profile, remote=args.remote_input, demo=False,
                    extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            result['core'] = session['compositor_build']['sha256']
            if bundle:
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/bundle['profile']/'luma-compositor')
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(HELPERS.Desktop(run, session, control, remote), home,
                         profile/'config/luma/files-view.json', record, screenshot=args.screenshot, worktree=not bundle)
            finally:
                if remote:
                    remote.close(control)
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
