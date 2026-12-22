#!/usr/bin/env python3
"""Verify marquee selection on the actual Files icon grid."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import tempfile
import traceback

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APP['helpers'], APP['FILES']


def exercise(desk, home, record, *, screenshot=False):
    for index in range(96):
        (home/f'File {index:02d}.txt').touch()
    window = desk.open_app('Files', FILES)
    APP['expect_tabs'](desk.run, [home], 0)

    def state():
        return APP['files_state'](desk.run)

    def ui():
        return state().get('ui', {})

    def selection():
        data = state()
        return {data['rows'][i]['name'] for i in data['selected_rows']}

    def selected_index_set():
        return set(state()['selected_rows'])

    def expect_selection(names):
        return wait(lambda: selection() == set(names), f'Files selects exactly {names}')

    def row_boxes(first, last):
        def settled():
            view = ui()
            boxes = {row['index']: row['geometry'] for row in view.get('visibleRows', ())}
            a, b = boxes.get(first), boxes.get(last)
            if a and b and a['y'] == b['y'] and a['height'] < view['rowHeight']:
                return a, b, view['listing']
        return wait(settled, 'both tiles are laid out in the same visible grid row')

    def point(logical):
        current = desk.window(FILES)
        scale = desk.state()['outputs'][0]['scale']
        origin = current['geometry_offset']
        return (round((current['x'] - origin['x'] + logical[0]) * scale),
                round((current['y'] - origin['y'] + logical[1]) * scale))

    def rect(first, last):
        a, b, _ = row_boxes(first, last)
        return (a['x'] + 3, a['y'] + a['height'] + 4), (b['x'] + b['width'] - 3, b['y'] + 5)

    def begin(first, last):
        desk.send('mousemove', *point(first), 'mousedown', 1, 'sleep', .06, 'mousemove', *point(last))
        wait(lambda: ui().get('marqueeActive') and not ui()['fileDragActive'], 'the rectangle is active')

    def draw(first, last, modifier=None):
        if modifier:
            desk.send('keydown', modifier)
        try:
            begin(first, last)
        finally:
            desk.send('mouseup', 1)
            if modifier:
                desk.send('keyup', modifier)
        wait(lambda: not ui().get('marqueeActive'), 'releasing the mouse closes the rectangle')

    before = wait(lambda: view if (view := ui()).get('listingFocused') else None, 'initial listing is focused')
    desk.send('key', 'ctrl+1')
    wait(lambda: ui().get('iconView') and ui()['columns'] >= 4 and ui()['listingFocused'], 'a wide grid is ready')
    if before['sortColumns']:
        # Icon mode can be reported one layout pass before the header space is reclaimed.
        wait(lambda: ui()['listing']['y'] < before['listing']['y'], 'grid occupies the former column header')
    first, second, third, fourth = [row['name'] for row in state()['rows'][:4]]
    initial = selection()
    try:
        begin(*rect(0, 1))
        assert selection() == initial
        if screenshot:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-marquee.png',
                    desk.session['host_window'])
    finally:
        desk.send('mouseup', 1)
    expect_selection((first, second))
    assert ui()['listingFocused']
    record('dragging from a gap previews and commits exactly the intersected icon tiles')

    draw(*rect(1, 2), modifier='Control_L')
    expect_selection((first, third))
    draw(*rect(3, 3), modifier='Shift_L')
    expect_selection((first, third, fourth))
    record('Control toggles and Shift adds region hits to the original selection')

    previous = selection()
    try:
        begin(*rect(0, 1))
        desk.send('key', 'Escape')
        wait(lambda: not ui().get('marqueeActive'), 'Escape dismisses the rectangle before mouse release')
    finally:
        desk.send('mouseup', 1)
    expect_selection(previous)
    record('Escape cancels a held marquee and preserves selection')

    rows = ui()
    columns = rows['columns']
    viewport = rows['listing']
    a, _, _ = row_boxes(0, 0)
    start = (a['x'] + 2, a['y'] + a['height'] + 4)
    edge = (viewport['x'] + viewport['width'] - 12, viewport['y'] + viewport['height'] - 2)
    initial_offset = rows['contentY']
    try:
        begin(start, edge)
        wait(lambda: ui()['contentY'] > initial_offset + 2 * rows['rowHeight'], 'a held pointer scrolls the grid')
        assert selection() == previous
    finally:
        desk.send('mouseup', 1)
    wait(lambda: len(selected_index_set()) > 3 * columns and min(selected_index_set()) == columns,
         'offscreen hits are included and the unhit first row stays unselected')
    assert state()['selected'] == max(selected_index_set()) and ui()['contentY'] > initial_offset + rows['rowHeight']
    record('edge scrolling includes tiles passed during the drag without committing intermediate selections')

    desk.send('key', 'ctrl+Home')
    wait(lambda: not ui()['contentY'] and ui()['listingFocused'], 'the first row is visible again')
    original = selection()
    generation = state()['generation']
    try:
        begin(*rect(0, 1))
        (home/'A new file.txt').touch()
        wait(lambda: state()['generation'] > generation and not ui().get('marqueeActive'),
             'a directory refresh cancels the original coordinates')
    finally:
        desk.send('mouseup', 1)
    wait(lambda: not state()['busy'] and state()['generation'] == ui()['generation'], 'the replacement listing is ready')
    expect_selection(original)
    record('a directory refresh cancels the rectangle instead of selecting replacement rows')

    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: ui().get('scale') == 1.5 and not desk.window(FILES)['layout_pending']
             and ui()['columns'] >= 3, 'the fractional-scale window presents the grid')
        desk.send('key', 'ctrl+Home')
        wait(lambda: not ui()['contentY'], 'the scaled first row is in view')
        names = [row['name'] for row in state()['rows'][:2]]
        a, b, viewport = row_boxes(0, 1)
        draw((b['x'] + b['width'] + 4, min(b['y'] + b['height'] - 4, viewport['y'] + viewport['height'] - 8)),
             (a['x'] + 3, a['y'] + 5))
        expect_selection(names)
        assert desk.window(FILES)['id'] == window['id']
        record('the same rectangle hits the intended tiles on a 1.5x authenticated output')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--screenshot', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-grid-marquee-', dir=ROOT/'.local/verification'))
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    home.mkdir()
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    result = dict(passed=False, remote_input=args.remote_input, checks=[])
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    paths = [(product, name) for name in ('files/main.py', 'files/Files.qml', 'files/FileGridMarquee.qml')]
    paths.append((ROOT, 'scripts/verify-files-grid-marquee.py'))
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
                exercise(HELPERS.Desktop(run, session, control, remote), home, record, screenshot=args.screenshot)
            finally:
                if remote:
                    remote.close(control)
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')
        print(base, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
