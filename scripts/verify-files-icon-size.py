#!/usr/bin/env python3
"""Verify Files icon size and grid reflow with real native or authenticated RFB input."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import traceback

from PIL import Image

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APP['helpers'], APP['FILES']


def exercise(desk, home, profile, record, *, screenshot, picker_state):
    config = profile/'config/luma'
    config.mkdir(parents=True, exist_ok=True)
    view_path, size_path = (config/name for name in ('files-view.json', 'files-icon-size.json'))
    view_path.write_text('{"view":"icons"}\n')
    view_path.chmod(0o600)
    Image.new('RGB', (320, 160), (54, 113, 223)).save(home/'A Photo.png')
    for index in range(130):
        (home/f'Notes {index:03d}.txt').touch()

    window = desk.open_app('Files', FILES)
    APP['expect_tabs'](desk.run, [home], 0)

    def state(slot=1):
        return APP['files_state'](desk.run, slot)

    def view(slot=1):
        return state(slot).get('ui', {})

    def active_window():
        return next((row for row in desk.state()['windows'] if row['app_id'] == FILES and row['active']), None)

    def point(box):
        window_box = wait(active_window, 'Files accepts pointer input')
        offset = window_box['geometry_offset']
        scale = desk.state()['outputs'][0]['scale']
        return (round((window_box['x'] - offset['x'] + box['x'] + box['width'] / 2) * scale),
                round((window_box['y'] - offset['y'] + box['y'] + box['height'] / 2) * scale))

    def picture():
        return next((row['thumbnail'] for row in view().get('visibleRows', ())
                     if row['name'] == 'A Photo.png' and row['thumbnail']), None)

    def selection():
        return state().get('selected_rows')

    def icon_size(size, slot=1):
        return wait(lambda: (ui := view(slot)).get('iconSize') == size and ui, 'the new grid size is visible')

    def set_size(index, slot=1):
        button = wait(lambda: view(slot).get('iconSizeControl', {}).get('width') and view(slot)['iconSizeControl'],
                      'the icon size chooser is visible')
        desk.click(wait(active_window, 'Files accepts input'), button)
        wait(lambda: view(slot).get('iconSizePopup'), 'the size choices opened')
        desk.send('key', 'Home', *(['key', 'Down']*index), 'key', 'Return')
        return icon_size(index, slot)

    def check_margins(size):
        def margins():
            ui = view()
            area = ui['listing']
            last = ui['columns'] - 1
            tiles = {r['index']: r['geometry'] for r in ui['visibleRows']}
            if 0 not in tiles or last not in tiles or tiles[0]['y'] != tiles[last]['y']:
                return None
            left = tiles[0]['x'] - area['x']
            right = area['x'] + area['width'] - tiles[last]['x'] - tiles[last]['width']
            return left, right
        left, right = wait(margins, 'the first row of the icon grid is laid out')
        record(f'{size} grid margins are {left} and {right} logical pixels')
        assert abs(left - right) <= 1, (size, left, right)

    medium = icon_size(1)
    assert medium['iconView'] and not size_path.exists()
    middle_width = wait(picture, 'the medium thumbnail is ready')['paintedWidth']
    check_margins('medium')
    record('the original icon-view preference opens the grid at its default medium size')

    desk.send('key', 'Home', 'key', 'shift+Right')
    wait(lambda: selection() == [0, 1], 'two files are selected')
    large = set_size(2)
    big_width = wait(lambda: (box := picture()) and box['paintedWidth'] > middle_width and box['paintedWidth'],
                     'the thumbnail paints larger at Large size')
    check_margins('large')
    assert large['columns'] < medium['columns'] and large['rowHeight'] > medium['rowHeight']
    assert selection() == [0, 1] and json.loads(size_path.read_text()) == {'size': 'large'}
    if screenshot:
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-icon-size.png',
                desk.session['host_window'])
    small = set_size(0)
    small_width = wait(lambda: (box := picture()) and box['paintedWidth'] < middle_width and box['paintedWidth'],
                       'the smaller thumbnail has also repainted')
    check_margins('small')
    assert small_width < middle_width < big_width and small['columns'] > medium['columns']
    assert small['rowHeight'] < medium['rowHeight'] and selection() == [0, 1]
    record('the toolbar changes thumbnail dimensions and columns while preserving the selected range')

    # A wheel pulse over the viewport bypasses selection paging and preserves the selected row.
    desk.send('mousemove', *point(small['listing']), *(['click', 5]*7))
    # PixelScroll publishes intermediate positions without setting GridView.moving.
    # Read the anchor only once all seven 48 px wheel pulses have arrived.
    target = (7 * 48 // small['rowHeight']) * small['columns']
    anchor = wait(lambda: (ui := view()).get('firstVisibleIndex', 0) > 1
                  and ui['firstVisibleIndex'] == target
                  and not ui['listingMoving'] and ui['firstVisibleIndex'],
                  'the grid scrolls past the selected items')
    record(f'the top visible file before reflow is index {anchor}')
    assert selection() == [0, 1]
    set_size(2)
    wait(lambda: (ui := view())['firstVisibleIndex'] <= anchor < ui['endVisibleIndex'] and ui['firstVisibleIndex'] > 0,
         'the former top visible file remains in view after reflow')
    assert selection() == [0, 1]
    record('changing icon size keeps the scrolled location when the selection is outside the viewport')

    desk.send('key', 'ctrl+n')
    other = wait(lambda: (item := active_window()) and item['id'] != window['id'] and item,
                 'a second window has focus')
    icon_size(2, 2)
    set_size(1, 2)
    icon_size(1)
    assert selection() == [0, 1]
    desk.send('key', 'ctrl+w')
    wait(lambda: (item := active_window()) and item['id'] != other['id'] and item['id'] == window['id'],
         'the original Files window returns')
    record('the profile-wide icon size updates both open windows and preserves their separate selections')

    desk.send('key', 'ctrl+2')
    wait(lambda: (ui := view()) and not ui['iconView'] and ui['columns'] == 1 and not ui['iconSizeControl'],
         'the ordinary list has its own row geometry and omits the size control')
    assert selection() == [0, 1] and json.loads(size_path.read_text()) == {'size': 'medium'}
    desk.send('key', 'ctrl+1')
    wait(lambda: view().get('iconView') and view()['columns'] == medium['columns'], 'the grid restores medium')
    record('switching to list and back keeps the saved icon size and current selection')

    def resize_client(width, height=None):
        frame = view()['resizeFrame']
        name = 'right' if height is None else 'bottomRight'
        corner = next(handle for handle in frame['handles'] if handle['name'] == name)
        x, y = point(dict(x=frame['origin']['x'] + corner['x'], y=frame['origin']['y'] + corner['y'],
                          width=corner['w'], height=corner['h']))
        scale = desk.state()['outputs'][0]['scale']
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            wait(lambda: view()['resizeFrame']['lastRequest'] == {'edges': corner['edges'], 'sent': True},
                 'Files requests an interactive resize through the real window handle')
            wait(lambda: desk.control.request('metrics').get('pointer_resize_window') == window['id'],
                 'the compositor accepts the resize before pointer motion')
            desk.send('mousemove', x - round((frame['width'] - width) * scale),
                      y if height is None else y - round((frame['height'] - height) * scale))
            wait(lambda: abs(view()['resizeFrame']['width'] - width) <= 2, 'the real Files window reaches the requested width')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not desk.window(FILES)['layout_pending'], 'Files completes its resize')

    def resize_host(width, height):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                       env=desk.env, check=True, timeout=5)

    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: (ui := view()).get('scale') == 1.5 and ui['resizeFrame']['width'] <= 640
             and ui['resizeFrame']['height'] <= 480 and not desk.window(FILES)['layout_pending'],
             'the authenticated output reaches 1.5x scale')
        resize_client(624)
    else:
        resize_host(620, 600)
    narrow = wait(lambda: (ui := view()).get('iconSizeControl') and 620 <= ui['resizeFrame']['width'] <= 626 and ui,
                  'Files shows a full toolbar just above the compact breakpoint')
    frame_width = narrow['resizeFrame']['width']
    toolbar = [narrow[name] for name in ('sort', 'descending', 'hidden', 'iconSizeControl', 'changeView')]
    assert all(a['x'] + a['width'] <= b['x'] for a, b in zip(toolbar, toolbar[1:])), toolbar
    assert all(0 <= box['x'] < box['x'] + box['width'] <= frame_width for box in toolbar), (frame_width, toolbar)
    assert narrow['listing']['x'] + narrow['listing']['width'] <= frame_width
    # Keep the pointer on the opener while real keyboard input selects a size.
    # Retain the failing choice without adding polls to the repeated sequence.
    for _ in range(picker_state['cycles']):
        for index in (2, 1):
            picker_state['pending'] = index
            set_size(index)
            picker_state['selections'] += 1
            picker_state['pending'] = None
    record('all view controls fit and remain actionable just above the compact breakpoint')

    if desk.remote:
        resize_client(560, 240)
    else:
        resize_host(550, 320)
    compact = wait(lambda: (ui := view()).get('compactWidth') and not ui.get('iconSizeControl')
                   and ui['compactActionsButton']['enabled'] and not desk.window(FILES)['layout_pending'] and ui,
                   'the compact Actions menu replaces the wide chooser')
    if desk.remote:
        assert compact['scale'] == 1.5
    desk.click(desk.window(FILES), compact['compactActionsButton'])
    wait(lambda: view().get('compactActionsOpen'), 'compact actions are open')
    desk.send('key', 'End')
    for _ in range(35):
        now = view()
        if any(row['name'] == 'filesLargerIcons' and row['geometry']['focused'] and row['inView']
               for row in now['compactActions']):
            break
        before = now['compactActionsIndex']
        desk.send('key', 'Up')
        wait(lambda: view()['compactActionsIndex'] != before, 'the compact menu moves focus')
    else:
        raise AssertionError('Larger Icons is not reachable in compact Actions')
    desk.send('key', 'Return')
    icon_size(2)
    assert selection() == [0, 1]
    record('the compact Actions menu can enlarge icons by keyboard after the output reflows')

    desk.send('key', 'ctrl+q')
    wait(lambda: not desk.window(FILES), 'the original Files process closes')
    # Closing the last surface precedes process retirement. A cold launch
    # must not target the outgoing single-instance owner.
    wait(lambda: any(item.get('pid') == window['pid'] and item.get('state') == 'exited'
                     and item.get('exit_code') == 0
                     for item in HELPERS.read(desk.run/'shell-state.json').get('launches', [])),
         'Shell observes clean exit of the original Files process')
    reopened = desk.open_app('Files', FILES)
    assert reopened['pid'] != window['pid']
    icon_size(2)
    assert json.loads(size_path.read_text()) == {'size': 'large'} and json.loads(view_path.read_text()) == {'view': 'icons'}
    record('a fresh Files process restores Large and retains the legacy view record shape')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--screenshot', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--toolbar-cycles', type=int, default=1,
                        help='repeat Large and Medium with the pointer parked at the narrow toolbar')
    args = parser.parse_args()
    if args.toolbar_cycles < 1:
        parser.error('--toolbar-cycles must be positive')
    base = Path(tempfile.mkdtemp(prefix='files-icon-size-', dir=ROOT/'.local/verification'))
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    home.mkdir()
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    result = dict(passed=False, remote_input=args.remote_input, checks=[],
                  toolbar=dict(cycles=args.toolbar_cycles, selections=0, pending=None))
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    paths = [(product, name) for name in ('files/main.py', 'files/Files.qml', 'files/preview_worker.py',
                                          'files/thumbnails.py')]
    if (product/'files/ToolbarComboBox.qml').is_file():
        paths.append((product, 'files/ToolbarComboBox.qml'))
    paths.append((ROOT, 'scripts/verify-files-icon-size.py'))
    result['sources'] = {name: hashlib.sha256((directory/name).read_bytes()).hexdigest() for directory, name in paths}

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
                exercise(HELPERS.Desktop(run, session, control, remote), home, profile, record,
                         screenshot=args.screenshot, picker_state=result['toolbar'])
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
