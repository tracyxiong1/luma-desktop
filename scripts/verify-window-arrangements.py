#!/usr/bin/env python3
"""Arrange actual Wayland and XWayland windows with a single menu action."""

import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from capture import capture
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_top_window_menu, activate_window_menu, open_window_menu
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]
BASE = runpy.run_path(str(ROOT / 'scripts/verify-window-top-bottom.py'))
SESSION = BASE['SESSION']
FRAME = BASE['FRAME']
frame, find_window, dock = (BASE[name] for name in ('frame', 'find_window', 'dock'))


def expected_tile(output, slot):
    if slot in ('top', 'bottom'):
        return BASE['expected_tile'](output, slot)
    x, y, width, height = frame(output['work_area'])
    split = width // 2
    if slot == 'right':
        x += split
        width -= split
    else:
        assert slot == 'left'
        width = split
    return x + 8, y + 8, width - 16, height - 16


def exercise(desk, client, record):
    note = desk.open_app('Luma Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')
    original = frame(note)
    identity = note['id']
    primary = desk.state()['outputs'][0]

    def create(title):
        xid = client.create(title)
        client.map(xid)
        return wait(lambda: find_window(desk, xid=xid), 'actual XWayland helper window')

    first = create('Luma companion A')
    first_id = first['id']
    first_xid = first['x11_id']
    first_original = frame(first)

    def window(window_id):
        return find_window(desk, identity=window_id)

    def tiled(window_id, slot, output):
        rect = expected_tile(output, slot)

        def settled():
            row = window(window_id)
            if row and row['tile'] == slot and not row['layout_pending'] and frame(row) == rect:
                scale = output['scale'] if row['backend'] == 'wayland' else 1
                if all(abs(row['buffer'][axis] - value*scale) <= 1 for axis, value in zip(FRAME[2:], rect[2:])):
                    return row
        try:
            return wait(settled, f'original window {window_id} commits {slot} at {rect}')
        except AssertionError as error:
            raise AssertionError((rect, window(window_id))) from error

    def pair(first_slot, second_slot, output=primary, *, companion_id=first_id, panel=False, pointer=False):
        operation = f'arrange_{first_slot}_{second_slot}'
        if panel:
            dock(desk, identity, 'activate')
            label = f'Arrange {first_slot.title()} & {second_slot.title()}'
            reply = activate_top_window_menu(desk, identity, operation, label)
        elif pointer:
            response = activate_window_menu(desk.control, desk.run, identity, desk.send,
                                            operation=operation, pointer=True)
            reply = response['window_action']
            if desk.state()['dock_keyboard']['active']:
                desk.send('key', 'Escape')
                wait(lambda: not desk.state()['dock_keyboard']['active'], 'Dock releases keyboard focus')
        else:
            reply = dock(desk, identity, operation)
        assert reply['companion'] == str(companion_id) and reply['action_state'] == 'submitted', reply
        return dict(first=tiled(identity, first_slot, output), second=tiled(companion_id, second_slot, output),
                    receipt=reply, output=output)

    record('Window menu tiles the active Wayland and topmost XWayland windows side by side',
           **pair('left', 'right', panel=True))
    record('clicking the Dock action swaps the same two side-by-side windows',
           **pair('right', 'left', pointer=True))
    record('Dock stacks the windows into complementary halves', **pair('top', 'bottom'))
    record('Dock swaps the order of the same stacked windows', **pair('bottom', 'top'))

    for window_id, placement in ((identity, original), (first_id, first_original)):
        dock(desk, window_id, 'untile')
        wait(lambda: (w := window(window_id)) and not w['layout_pending']
             and w['tile'] is None and frame(w) == placement, 'individual restore returns each original float')
    record('the two original floating placements remain available to Restore from Tile')

    width = primary['work_area']['width']
    client.set_size_hints(first_xid, minimum=(width - width//2 + 1, 100))
    wait(lambda: window(first_id)['tile_refusals']['right'] == 'minimum_size', 'XWayland signals an incompatible size')
    menu, _, _ = open_window_menu(desk.control, desk.run, identity, desk.send)
    try:
        desk.send('key', 'Right')
        controls = wait(lambda: (m := menu()) and any(c['focused'] for c in m['state_controls'])
                        and m['state_controls'], 'arrangement choices are presented in the Dock')
        relevant = {c['operation']: c['geometry']['enabled'] for c in controls if c['operation'].startswith('arrange_')}
        assert relevant == dict(arrange_left_right=False, arrange_right_left=False,
                                arrange_top_bottom=True, arrange_bottom_top=True), relevant
    finally:
        desk.send('key', 'Escape')
        wait(lambda: menu() is None, 'Dock closes')
        if desk.state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
    record('a companion size restriction disables only the incompatible arrangements', controls=relevant)
    client.set_size_hints(first_xid)
    wait(lambda: window(first_id)['tile_refusals']['right'] is None, 'XWayland removes its limit')

    fallback = create('Luma companion B')
    eligible = [w for w in desk.state()['windows'] if w['id'] in (first_id, fallback['id'])]
    stale, remaining = eligible[-1], eligible[0]
    dock(desk, identity, 'activate')

    def change_companion():
        def press():
            return SESSION['read'](desk.run / 'shell-state.json')['window_actions']['pending'] == 1
        wait(press, 'the original arrangement press is bound')
        menu = SESSION['read'](desk.run / 'shell-state.json')['top_panel']['menu']
        pairs = [row for row in menu['actions'] if row['name'].startswith('Arrange ')]
        assert len(pairs) == 4 and all(row['visible'] for row in pairs), pairs
        boxes = [row['geometry'] for row in pairs]
        assert all(a['y'] == b['y'] and a['x'] + a['width'] <= b['x']
                   for a, b in zip(boxes, boxes[1:])), boxes
        capture(desk.session['display'], desk.session['xauthority'],
                desk.run/'arrangement-menu.png', desk.session['host_window'])
        client.destroy(stale['x11_id'])
        wait(lambda: window(stale['id']) is None, 'the selected companion is withdrawn during the held key')
        ui = SESSION['read'](desk.run / 'shell-state.json')
        assert ui['top_panel']['menu']['visible']

    held_frames = {i: frame(window(i)) for i in (identity, remaining['id'])}
    reply = activate_top_window_menu(desk, identity, 'arrange_left_right', 'Arrange Left & Right',
                                     before_release=change_companion, expected='failed')
    assert reply['companion'] == str(stale['id']), reply
    for window_id, placement in held_frames.items():
        same = window(window_id)
        assert not same['layout_pending'] and same['tile'] is None and frame(same) == placement, same
    desk.send('key', 'Escape')
    wait(lambda: not SESSION['read'](desk.run / 'shell-state.json')['top_panel']['menu']['visible'],
         'the declined menu can be closed normally')
    record('withdrawing the companion during a held selection never rearranges its replacement', receipt=reply)

    if desk.remote:
        secondary = desk.state()['outputs'][1]
        assert secondary['scale'] == 1.5
        def transfer(window_id):
            dock(desk, window_id, 'move_to_other_display')
            wait(lambda: (w := window(window_id)) and not w['layout_pending']
                 and w['arrange_output'] == secondary['name'], 'the original window transfers to the second output')
        transfer(identity)
        menu, _, _ = open_window_menu(desk.control, desk.run, identity, desk.send)
        try:
            desk.send('key', 'Right')
            controls = wait(lambda: (m := menu()) and any(c['focused'] for c in m['state_controls'])
                            and m['state_controls'], 'window controls are visible on the selected Dock entry')
            assert all(not c['visible'] for c in controls if c['operation'].startswith('arrange_'))
        finally:
            desk.send('key', 'Escape')
            wait(lambda: menu() is None, 'Dock closes')
            if desk.state()['dock_keyboard']['active']:
                desk.send('key', 'Escape')
        record('a window on another output is excluded from the arrangement choices')
        transfer(remaining['id'])
        record('a pair on the 1.5× display is arranged in that display’s work area',
               **pair('top', 'bottom', secondary, companion_id=remaining['id']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    target = Path(tempfile.mkdtemp(prefix='window-arrangements-', dir=ROOT / '.local/verification'))
    print(target, flush=True)
    home, profile = target / 'home', target / 'profile'
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    appearance = profile / 'config/luma/appearance.json'
    appearance.parent.mkdir(mode=0o700)
    write_private_json(appearance, dict(version=1, scheme='light', reduce_motion=True, tile_margins=True))
    if args.installed_bundle:
        product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
    else:
        product, manifest, launch = ROOT, None, SESSION['launch']
    result = dict(passed=False, remote_input=args.remote_input, bundle=manifest, builds=[], checks=[],
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())

    def record(label, **details):
        result['checks'].append(dict(name=label, **details))
        print(label, flush=True)

    try:
        with BASE['desktop'](launch, product, target / 'live', home, profile, args.remote_input,
                             builds=result['builds']) as desk:
            client = X11Windows(desk.session['xwayland_display'], desk.session['xwayland_authority'])
            try:
                exercise(desk, client, record)
            finally:
                client.close()
        if args.installed_bundle:
            assert SESSION['installed_launch'](*args.installed_bundle)[:2] == (product, manifest)
        result['passed'] = True
    finally:
        (target / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
