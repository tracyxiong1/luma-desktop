#!/usr/bin/env python3
"""Verify wide Files column sorting and its compact fallback with desktop input."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import traceback

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APP['helpers'], APP['FILES']
Accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']


def exercise(desk, home, profile, record, screenshot, worktree):
    saved = profile/'config/luma/files-columns.json'
    saved.parent.mkdir(parents=True, exist_ok=True)
    invalid = '{"widths":[true,154,82]}'
    saved.write_text(invalid)
    saved.chmod(0o600)
    directory = home/'Column Sort'
    directory.mkdir()
    folder, alpha, beta, gamma = 'Project Files', 'Alpha notes.txt', 'Beta artwork.png', 'Gamma brief.pdf'
    (directory/folder).mkdir()
    names = [f'item-{i:02}.txt' for i in range(40)] + ['z-' + 'W'*29 + '.txt']
    for name in names:
        (directory/folder/name).touch()
    (directory/'.hidden.txt').write_text('hidden')
    for name, size, seconds in ((alpha, 10, 300), (beta, 3, 200), (gamma, 32, 100)):
        path = directory/name
        path.write_bytes(b'x'*size)
        os.utime(path, (1700000000+seconds, 1700000000+seconds))
    window = desk.open_app('Files', FILES)
    APP['navigate'](desk, directory)
    APP['expect_tabs'](desk.run, [directory], 0)

    def state():
        return APP['files_state'](desk.run)

    def view():
        return state()['ui']

    def click(box):
        desk.click(desk.window(FILES), box)

    def key(*keys):
        desk.send('key', *keys)

    def ready(index, descending, order):
        def expected():
            snapshot = state()
            ui = snapshot.get('ui', {})
            if (not snapshot['busy'] and snapshot['sort'] == index and snapshot['descending'] == descending
                    and snapshot['generation'] == ui.get('generation')
                    and tuple(row['name'] for row in snapshot['rows']) == order):
                return snapshot

        return wait(expected, f'field {index} in displayed order {order}')

    def columns():
        return view().get('sortColumns', [])

    def column(field):
        return wait(lambda: next((button for button in columns() if button['field'] == field), None),
                    f'column heading {field} is visible')

    def select_column(field):
        click(column(field)['geometry'])

    def selected(snapshot):
        return [snapshot['rows'][index]['name'] for index in snapshot['selected_rows']]

    def reader(snapshot):
        return next(event['pid'] for event in reversed(snapshot['events']) if event['event'] == 'reader_started')

    name_order = (folder, alpha, beta, gamma)
    ready(0, False, name_order)
    headings = wait(lambda: columns() if len(columns()) == 4 else None, 'all four sort headings are laid out')
    wide = view()
    assert wide['viewWarning'] == 'Could not read the Files column widths.'
    assert [item['geometry']['width'] for item in headings[1:]] == [142, 154, 82]
    record('invalid column widths fall back to defaults with a warning')
    area = wide['listing']
    assert area['height'] >= 10 * wide['rowHeight'], area
    location = wide['locationButton'] if wide.get('singleToolbar') else wide['address']
    assert location['x'] + location['width'] <= wide['sort']['x']
    assert abs(wide['sort']['y'] - location['y']) <= 2
    assert wide['crumbs'] and all(crumb['geometry']['y'] >= area['y'] + area['height']
                                  for crumb in wide['crumbs'])
    record('wide Files combines address and view tools, fits ten rows and keeps the path below the list')
    assert [item['field'] for item in headings] == [0, 3, 2, 1]
    assert [item['mark'] for item in headings] == ['↑', '', '', '']
    cells = wait(lambda: next((row['detailCells'] for row in view()['visibleRows']
                              if row['name'] == beta and row['detailCells']), None),
                 'the wide list paints all four metadata cells')
    assert all(abs(cells[index]['x'] - headings[index]['geometry']['x']) <= 1 for index in range(1, 4))
    assert cells[0]['x'] > headings[0]['geometry']['x'] and cells[0]['x'] < headings[1]['geometry']['x']
    assert all(cells[index]['width'] == headings[index]['geometry']['width'] for index in range(1, 4))
    record('Name, Kind, Modified and Size headings line up with the displayed type, date and size cells')

    row = next(row for row in view()['visibleRows'] if row['name'] == beta)
    click(row['geometry'])
    wait(lambda: selected(state()) == [beta], 'the original file is selected through its row')
    for index, delta in [(1, 24), (2, -18), (3, 16)]:
        before = columns()
        left, right = [item['geometry'] for item in before[index-1:index+1]]
        edge = (left['x'] + left['width'] + right['x']) / 2
        x, y = desk.hit_point(desk.window(FILES), dict(right, x=edge, width=0))
        scale = desk.state()['outputs'][0]['scale']
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            if index == 1:
                desk.send('mousemove', x + round(140*scale), y)
                wait(lambda: column(3)['geometry']['width'] == 76, 'Kind stops at its minimum width')
                assert saved.read_text() == invalid
            if index == 2 and worktree:
                full = next(r['modifiedLabel'] for r in view()['visibleRows'] if r['name'] == beta)
                desk.send('mousemove', x + round(140*scale), y)
                wait(lambda: columns()[2]['geometry']['width'] == 94, 'Modified stops at minimum width')
                compact = next(r for r in view()['visibleRows'] if r['name'] == beta)
                assert not compact['modifiedTruncated'] and full.startswith(compact['modifiedLabel'] + ' '), (
                    compact['modifiedLabel'], full, compact['modifiedTruncated'])
                if screenshot:
                    capture(desk.session['display'], desk.session['xauthority'], desk.run/'compact-date.png',
                            desk.session['host_window'])
                desk.send('mouseup', 1)
                desk.send('mousemove', *desk.hit_point(window, compact['detailCells'][2]))
                wait(lambda: view()['detailHintText'] == full, 'hover restores the time in a compact date')
                if screenshot:
                    capture(desk.session['display'], desk.session['xauthority'], desk.run/'date-hint.png',
                            desk.session['host_window'])
                narrowed = columns()[2]['geometry']
                edge = dict(narrowed, x=narrowed['x']-5, width=0)
                desk.send('mousemove', *desk.hit_point(window, edge), 'mousedown', 1)
                wait(lambda: not view()['detailHintText'], 'leaving the compact date clears its hint')
                record('the compact Modified cell reveals its full timestamp on hover')
            desk.send('mousemove', x + round(delta*scale), y)
            wait(lambda: abs(columns()[index]['geometry']['x'] - right['x'] - delta) <= 1,
                 f'divider {index} follows the pointer')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not view()['viewWarning'], 'successful resize clears the warning')
        updated = view()
        if index == 2 and worktree:
            assert next(r['modifiedLabel'] for r in updated['visibleRows'] if r['name'] == beta) == full
            record('Modified shows the date without clipping and restores the time as the column expands')
        after = updated['sortColumns']
        cells = next(row['detailCells'] for row in updated['visibleRows'] if row['name'] == beta)
        for j, item in enumerate(after):
            box = item['geometry']
            assert box['y'] == before[j]['geometry']['y'], ('heading moved after drag', before, after)
            shift = delta if j == index-1 else -delta if j == index else 0
            assert abs(box['width'] - before[j]['geometry']['width'] - shift) <= 1, after
            if j:
                assert all(abs(cells[j][k] - box[k]) <= 1 for k in ('x', 'width')), (cells, after)
        assert selected(ready(0, False, name_order)) == [beta]
    resized = [item['geometry']['width'] for item in columns()]
    wait(lambda: json.loads(saved.read_text()) == {'widths': resized[1:]}, 'released widths saved')
    assert saved.stat().st_mode & 0o777 == 0o600
    record('dragging all three dividers resizes adjacent columns without sorting or losing selection')

    wait(lambda: view()['listing']['height'] > area['height'],
         'the listing reclaims the warning space')
    assert [item['geometry']['y'] for item in columns()] == [item['geometry']['y'] for item in headings]
    assert view()['listing']['y'] == area['y']
    record('clearing the width warning keeps all dividers and the list origin in place')
    if worktree:
        clipped = next(r for r in view()['visibleRows'] if r['name'] == alpha)
        assert clipped['typeTruncated']
        desk.send('mousemove', *desk.hit_point(window, clipped['detailCells'][1]))
        wait(lambda: view()['detailHintText'] == clipped['typeLabel'], 'hover reveals the complete file kind')
        if screenshot:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'kind-hint.png',
                    desk.session['host_window'])
        desk.send('mousemove', *desk.hit_point(window, clipped['detailCells'][2]))
        wait(lambda: not view()['detailHintText'], 'unclipped date clears the file kind hint')
        assert selected(state()) == [beta]
        record('a clipped Kind cell reveals its complete label without selecting the row')
        desk.send('mousemove', *desk.hit_point(window, clipped['detailCells'][1]))
        wait(lambda: view()['detailHintText'] == clipped['typeLabel'], 'hover restores the file kind hint')
        desk.send('click', 3)
        wait(lambda: view()['contextVisible'] and not view()['detailHintText'], 'file menu replaces the hint')
        key('Escape')
        wait(lambda: not view()['contextVisible'], 'the file menu closes')
        # Wait past the 500 ms tooltip delay without moving the pointer.
        desk.send('sleep', 0.8)
        assert not view()['detailHintText'], 'the dismissed hint returned after Escape'
        desk.send('mousemove', *desk.hit_point(window, clipped['detailCells'][2]))
        wait(lambda: not view()['detailHintText'], 'unclipped date clears the file kind hint')
        desk.send('mousemove', *desk.hit_point(window, clipped['detailCells'][1]))
        wait(lambda: view()['detailHintText'] == clipped['typeLabel'], 'hover restores the hint')
        desk.send('click', 1)
        wait(lambda: not view()['detailHintText'] and selected(state()) == [alpha],
             'clicking the clipped cell clears the hint and selects its row')
        desk.send('sleep', 0.8)
        assert not view()['detailHintText'], 'the dismissed hint returned after clicking'
        record('file hints stay dismissed after Escape and selection until the pointer re-enters')
        click(row['geometry'])
        wait(lambda: selected(state()) == [beta], 'restore the selected file')
    select_column(1)
    by_size = ready(1, False, (folder, beta, alpha, gamma))
    assert selected(by_size) == [beta]
    assert column(1)['mark'] == '↑' and not column(0)['mark']
    select_column(1)
    largest = ready(1, True, (folder, gamma, alpha, beta))
    assert selected(largest) == [beta] and reader(largest) == reader(by_size) and column(1)['mark'] == '↓'
    record('Size sorts the real listing and toggles direction without restarting its watcher or changing the selection')

    actor = Accessibility(desk.session, desk.run)
    try:
        wait(lambda: actor.request('retarget', pid=desk.window(FILES)['pid']), 'the original Files AT-SPI application')
        assert actor.node('Sort by Size')['description'] == 'Sorted descending'
        if screenshot:
            frame = capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-sort-columns.png',
                            desk.session['host_window'])
            if worktree and desk.state()['outputs'][0]['scale'] == 1:
                size = column(1)['geometry']
                left, y = desk.hit_point(desk.window(FILES), dict(size, width=0))
                right = left + round(size['width'])
                heading = frame.crop((left, y-8, right, y+8)).convert('L')
                ink = [x for x in range(heading.width)
                       if min(heading.getpixel((x, row)) for row in range(heading.height)) < 160]
                assert ink and min(ink) < 4 and max(ink) >= heading.width - 2, ink
                assert not any(12 <= x < 16 for x in ink), ink
                record('Size keeps its right edge aligned with file sizes and the sort arrow sits on the left')
        target = actor.node('Sort by Modified')
        assert actor.request('focus', path=target['path'])
        wait(lambda: column(2)['geometry']['focused'], 'AT-SPI focuses the real Modified button')
        key('space')
        oldest = ready(2, False, (folder, gamma, beta, alpha))
        assert selected(oldest) == [beta]
        assert actor.node('Sort by Modified')['description'] == 'Sorted ascending'
        assert not actor.node('Sort by Size')['description']
        record('a focused column sorts on Space and exposes the active direction through AT-SPI')
    finally:
        actor.close()

    select_column(3)
    kind_order = (folder, gamma, alpha, beta)
    ready(3, False, kind_order)
    assert column(3)['mark'] == '↑' and not column(2)['mark']
    record('Kind sorts the visible platform file descriptions and preserves the tracked file')

    key('ctrl+1')
    wait(lambda: view().get('iconView') and not columns(), 'icon view hides the list headings')
    assert selected(ready(3, False, kind_order)) == [beta]
    key('ctrl+2')
    wait(lambda: not view().get('iconView') and len(columns()) == 4, 'returning to list restores the headings')
    assert column(3)['mark'] == '↑'
    assert [item['geometry']['width'] for item in columns()] == resized
    key('ctrl+t')
    APP['expect_tabs'](desk.run, [directory, directory], 1)
    ready(3, False, kind_order)
    APP['navigate'](desk, directory/folder)
    ready(0, False, tuple(names))
    first = wait(lambda: next((r for r in view()['visibleRows'] if r['name'] == names[0]), None),
                 'first file in the nested folder')
    click(first['geometry'])
    wait(lambda: selected(state()) == [names[0]], 'first file selected')
    assert names[-1] not in [r['name'] for r in view()['visibleRows']]
    if worktree:
        key('ctrl+End')
        for icons in (False, True):
            if icons:
                key('ctrl+1')
                wait(lambda: view()['iconView'], 'icon view for the long name')
            def clipped_name():
                ui = view()
                area = ui['listing']
                if ui['listingMoving'] or ui['iconView'] != icons:
                    return None
                for r in ui['visibleRows']:
                    if r['name'] != names[-1] or not r['nameTruncated']:
                        continue
                    # The model switches before the grid lays out its last row.
                    tile = r['geometry']
                    label = r['nameBox']
                    if (abs(tile['y'] + ui['rowHeight'] - area['y'] - area['height']) <= 1
                            and tile['x'] <= label['x'] < tile['x'] + tile['width']
                            and (not icons or label['y'] > tile['y'] + tile['height']/2)):
                        return r
            row = wait(clipped_name, 'long name is visible and abbreviated')
            cx, cy = desk.hit_point(window, row['nameBox'])
            desk.send('mousemove', cx, cy)
            wait(lambda: view()['detailHintText'] == names[-1], 'hover reveals the full filename')
            if screenshot:
                def painted_name():
                    frame = capture(desk.session['display'], desk.session['xauthority'], None,
                                    desk.session['host_window'])
                    # This final-row hint flips above the label. Its repeated W glyphs
                    # form a dense line that the short filenames behind it cannot fill.
                    area = frame.crop((cx-125, cy-64, cx+125, cy-23)).convert('L')
                    for y in range(area.height):
                        if sum(area.crop((0, y, area.width, y+1)).histogram()[:155]) > 75:
                            return frame
                wait(painted_name, 'filename hint painted above the last row').save(
                    desk.run/('icon-name.png' if icons else 'list-name.png'))
            desk.send('mousemove', *desk.hit_point(window, view()['fileActionsButton']))
            wait(lambda: not view()['detailHintText'], 'leaving the name hides its hint')
            assert selected(state()) == [names[0]]
        key('ctrl+2')
        wait(lambda: not view()['iconView'] and len(columns()) == 4, 'restore the Name column')
        key('ctrl+Home')
        wait(lambda: selected(state()) == [names[0]] and names[-1] not in
             [r['name'] for r in view()['visibleRows']], 'return to the original row')
        record('clipped list and icon names reveal the entire filename without changing selection')
    right = column(3)['geometry']
    x, y = desk.hit_point(desk.window(FILES), dict(right, x=right['x']-5, width=0))
    desk.send('mousemove', x, y, 'click', 1, 'sleep', .06, 'click', 1)
    wait(lambda: column(3)['geometry']['x'] > right['x'], 'offscreen filename expands Name')
    assert selected(ready(0, False, tuple(names))) == [names[0]]
    key('ctrl+End')
    wait(lambda: any(r['name'] == names[-1] and not r['nameTruncated'] for r in view()['visibleRows']),
         'last filename fits without elision')
    record('double-click fits the offscreen filename without changing selection or sorting')
    key('alt+Left')
    APP['expect_tabs'](desk.run, [directory, directory], 1)
    ready(3, False, kind_order)
    key('ctrl+shift+Tab')
    APP['expect_tabs'](desk.run, [directory, directory], 0)
    assert selected(ready(3, False, kind_order)) == [beta] and column(3)['mark'] == '↑'
    record('view changes preserve sorting and each tab restores its own sort field, direction and selection')

    def fit_column(index):
        before = columns()
        right = before[index + 1]['geometry']
        x, y = desk.hit_point(desk.window(FILES), dict(right, x=right['x']-5, width=0))
        desk.send('mousemove', x, y, 'click', 1, 'sleep', .06, 'click', 1)
        wait(lambda: columns()[index]['geometry']['width'] != before[index]['geometry']['width'],
             f'column {index} adjusts to its content')

    for index, attr in [(1, 'typeTruncated'), (2, 'modifiedTruncated')]:
        fit_column(index)
        assert not any(r[attr] for r in view()['visibleRows'])
        assert selected(ready(3, False, kind_order)) == [beta] and column(3)['mark'] == '↑'
    record('double-click fits Kind and Modified with selection and ordering intact')
    fitted = [item['geometry']['width'] for item in columns()[1:]]
    assert fitted != resized[1:] and json.loads(saved.read_text()) == {'widths': fitted}
    key('ctrl+n')
    other = wait(lambda: next((row for row in desk.state()['windows'] if row['app_id'] == FILES
                               and row['id'] != window['id'] and row['active']), None),
                 'a second window has focus')

    def second_columns():
        return APP['files_state'](desk.run, 2).get('ui', {}).get('sortColumns', [])

    def widths(headings):
        return [item['geometry']['width'] for item in headings[1:]]

    def widen_kind():
        right = second_columns()[1]['geometry']
        x, y = desk.hit_point(other, dict(right, x=right['x']-5, width=0))
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            desk.send('mousemove', x-round(16*scale), y)
            wait(lambda: widths(second_columns()) == changed, 'drag preview in the second window')
            assert widths(columns()) == fitted
        finally:
            desk.send('mouseup', 1)

    wait(lambda: widths(second_columns()) == fitted, 'a second window inherits the auto-fitted widths')
    changed = [fitted[0]+16, *fitted[1:]]
    backup = saved.with_suffix('.backup')
    heading_y = second_columns()[0]['geometry']['y']
    tabbed_area = view()['listing']
    saved.rename(backup)
    saved.mkdir()
    try:
        widen_kind()
        wait(lambda: view()['viewWarning'] == 'Could not save the Files column widths.'
             and widths(second_columns()) == fitted, 'failed save restores the committed widths')
        wait(lambda: view()['listing']['height'] < tabbed_area['height'], 'failed write warning occupies list space')
        assert second_columns()[0]['geometry']['y'] == heading_y
        assert view()['listing']['y'] == tabbed_area['y']
        assert json.loads(backup.read_text()) == {'widths': fitted}
    finally:
        saved.rmdir()
        backup.rename(saved)
    widen_kind()
    wait(lambda: not view()['viewWarning'] and widths(columns()) == changed,
         'retry updates the first window and clears the warning')
    key('ctrl+w')
    wait(lambda: desk.window(FILES)['id'] == window['id'] and desk.window(FILES)['active'],
         'focus returns to the first Files window')
    assert selected(ready(3, False, kind_order)) == [beta]
    record('new windows inherit fitted widths, failed writes roll back and retry updates both windows')

    subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '680', '680'],
                   env=desk.env, check=True, timeout=5)
    wait(lambda: (ui := view())['resizeFrame']['width'] < 760 and not ui['shortBrowser']
         and not ui['sortColumns'] and not desk.window(FILES)['layout_pending'], 'the narrower window uses its compact list')
    click(view()['sort'])
    wait(lambda: view()['sortPopupVisible'], 'the narrow sort picker is usable')
    key('Home', 'Return')
    assert selected(ready(0, False, name_order)) == [beta]
    record('the narrower list uses the existing sort picker and keeps the selected file')

    click(view()['hidden'])
    wait(lambda: (snap := state())['hidden'] and not snap['busy']
         and any(row['name'] == '.hidden.txt' for row in snap['rows']), 'show hidden file')
    key('ctrl+h')
    assert not ready(0, False, name_order)['hidden']
    click(view()['descending'])
    assert selected(ready(0, True, (folder, gamma, beta, alpha))) == [beta]
    record('the eye button reveals a hidden file, Ctrl+H hides it and the direction button reverses names')

    assert json.loads(saved.read_text()) == {'widths': changed}
    key('ctrl+q')
    wait(lambda: not desk.window(FILES), 'Files closes')
    wait(lambda: any(item.get('pid') == window['pid'] and item.get('state') == 'exited'
                     and item.get('exit_code') == 0
                     for item in HELPERS.read(desk.run/'shell-state.json').get('launches', [])),
         'Shell observes a clean exit')
    subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '1280', '800'],
                   env=desk.env, check=True, timeout=5)
    wait(lambda: desk.state()['outputs'][0]['width'] == 1280, 'wide output restored')
    reopened = desk.open_app('Files', FILES)
    assert reopened['pid'] != window['pid']
    wait(lambda: widths(columns()) == changed,
         'fresh process restores the last widths')
    APP['navigate'](desk, directory)
    ready(0, True, (folder, gamma, beta, alpha))
    orders = saved.with_name('files-sort.json')
    assert orders.stat().st_mode & 0o777 == 0o600
    assert json.loads(orders.read_text()) == {hashlib.sha256(os.fsencode(directory)).hexdigest(): [0, True]}
    APP['navigate'](desk, directory/folder)
    ready(0, False, tuple(names))
    record('new tabs, history and a fresh process restore folder-specific sort without storing raw paths')
    record('narrow layout preserves the stored widths across a clean Files restart')
    key('ctrl+End')
    wait(lambda: view()['firstVisibleIndex'] > 0 and
         any(r['name'] == names[-1] for r in view()['visibleRows']), 'scroll to the final item')
    right = columns()[2]['geometry']
    x, y = desk.hit_point(desk.window(FILES), dict(right, x=right['x']-5, width=0))
    desk.send('mousemove', x, y, 'sleep', .08, 'mousedown', 1, 'mousemove', x-round(30*scale), y, 'sleep', .08, 'mouseup', 1)
    wait(lambda: columns()[2]['geometry']['x'] < right['x'], 'expand Modified before fitting')
    position = view()['contentY']
    fit_column(2)
    assert view()['contentY'] == position and view()['firstVisibleIndex'] > 0
    assert not any(r['modifiedTruncated'] for r in view()['visibleRows'])
    record('fitting Modified at the end of a scrolled list keeps its vertical position')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--screenshot', action='store_true')
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    source.add_argument('--worktree', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-sort-columns-run-', dir=ROOT/'.local/verification'))
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    home.mkdir()
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    sources = (product/'files/Files.qml', product/'files/main.py', Path(__file__))
    if args.worktree:
        sources += (product/'files/FileDate.qml', product/'files/menu_translations.py')
    result = dict(passed=False, remote_input=args.remote_input, checks=[],
                  bundle={**{key: bundle[key] for key in ('name', 'commit', 'profile')},
                          'payload_sha256': bundle['payload']['sha256']} if bundle else None,
                  sources={path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        with launch(run, home, profile, remote=args.remote_input, demo=False, extra_args=('--profile', 'release'),
                    extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (_, session), ControlClient(session['runtime']) as control:
            assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                product/'target'/(bundle['profile'] if bundle else 'release')/'luma-compositor')
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(HELPERS.Desktop(run, session, control, remote), home, profile, record, args.screenshot, args.worktree)
            finally:
                if remote:
                    remote.close(control)
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(base, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
