#!/usr/bin/env python3
"""Exercise window layout shortcuts with real native and authenticated RFB input."""

import argparse
from contextlib import closing
from functools import partial
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from capture import capture
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]
ARRANGEMENT = runpy.run_path(str(ROOT / 'scripts/verify-window-arrangements.py'))
BASE = ARRANGEMENT['BASE']
SESSION = BASE['SESSION']
FRAME = BASE['FRAME']
frame, find_window, dock, expected_tile = (
    ARRANGEMENT[name] for name in ('frame', 'find_window', 'dock', 'expected_tile')
)
SUPER, CTRL, SHIFT = 'Super_L', 'Control_L', 'Shift_L'


def exercise(desk, client, record, *, inspect_menu):
    note = desk.open_app('Luma Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')
    identity = note['id']
    original = frame(note)
    workspace = note['workspace']
    xid = client.create('Luma layout shortcut companion')
    client.map(xid)
    companion = wait(lambda: find_window(desk, xid=xid), 'the actual XWayland window maps')
    other = companion['id']
    original_x11 = frame(companion)
    primary = desk.state()['outputs'][0]

    def window(target):
        return find_window(desk, identity=target)

    def idle_keys():
        status = desk.control.request('metrics')
        keys = status['system_keys']
        return (keys['physical_keys'] == keys['consumed_keys'] == keys['pending_prefix'] == 0
                and status['keyboard_pressed_count'] == status['keyboard_forwarded_pressed_count'] == 0)

    def chord(key, modifiers=(SUPER, CTRL)):
        down = [value for name in modifiers for value in ('keydown', name)]
        up = [value for name in reversed(modifiers) for value in ('keyup', name)]
        desk.send(*down, 'key', key, *up)
        wait(idle_keys, 'all original key presses and modifier releases settle')

    def layout(window_id, rect, *, tile=None, filled=False, fullscreen=False, output=primary):
        def committed():
            w = window(window_id)
            if (w and not w['layout_pending'] and w['tile'] == tile and w['maximized'] is filled
                    and w['fullscreen'] is fullscreen and frame(w) == rect):
                scale = output['scale'] if w['backend'] == 'wayland' else 1
                if all(abs(w['buffer'][axis] - value*scale) <= 1 for axis, value in zip(FRAME[2:], rect[2:])):
                    return w
        try:
            return wait(committed, f'the original window {window_id} draws its requested geometry {rect}')
        except AssertionError as error:
            raise AssertionError((rect, window(window_id))) from error

    dock(desk, identity, 'activate')
    directions = [('Left', 'left', (CTRL, SUPER)), ('Right', 'right', (SUPER, CTRL)),
                  ('Up', 'top', (CTRL, SUPER)), ('Down', 'bottom', (SUPER, CTRL))]
    for key, slot, order in directions:
        chord(key, order)
        settled = layout(identity, expected_tile(primary, slot), tile=slot)
        assert settled['workspace'] == workspace and frame(window(other)) == original_x11
        record(f'Ctrl+Super+{key} tiles only the active Wayland window', window=settled, modifier_order=order)

    chord('r')
    layout(identity, original)
    chord('c', (CTRL, SUPER))
    x, y, width, height = frame(primary['work_area'])
    w, h = original[2:]
    centered_rect = x + (width-w)//2, y + (height-h)//2, w, h
    center = layout(identity, centered_rect)
    chord('f')
    filled = layout(identity, frame(primary['work_area']), filled=True)
    chord('r', (CTRL, SUPER))
    layout(identity, centered_rect)
    record('center, fill and restore use the original window and its latest floating geometry',
           centered=center, filled=filled)

    pairings = [('Left', 'left', 'right', (SUPER, CTRL, SHIFT)),
                ('Right', 'right', 'left', (CTRL, SHIFT, SUPER)),
                ('Up', 'top', 'bottom', (SHIFT, CTRL, SUPER)),
                ('Down', 'bottom', 'top', (SUPER, SHIFT, CTRL))]
    for key, first, second, order in pairings:
        chord(key, order)
        own = layout(identity, expected_tile(primary, first), tile=first)
        partner = layout(other, expected_tile(primary, second), tile=second)
        assert own['active'] and not partner['active']
        record(f'Ctrl+Super+Shift+{key} arranges Wayland and XWayland in complementary tiles',
               first=own, second=partner, modifier_order=order)

    dock(desk, other, 'activate')
    chord('r')
    layout(other, original_x11)
    chord('Left', (CTRL, SUPER))
    placed = layout(other, expected_tile(primary, 'left'), tile='left')
    chord('r')
    layout(other, original_x11)
    client.keys(xid, 'q')
    # The newly buffered Ctrl must leave other Super combos on the ordinary route.
    chord('Tab')
    tab_code = client.x.XKeysymToKeycode(client.display, 0xff09)
    def tab_delivered():
        return any(event.type == 2 and event.key.window == xid and event.key.keycode == tab_code
                   for event in client.events())
    wait(tab_delivered, 'the original XWayland window receives the unrelated Ctrl+Super+Tab chord')
    assert not desk.state()['switcher']['active']
    desk.send('key', 'q')
    wait(lambda: client.keys(xid, 'q') == 1, 'ordinary typing still reaches XWayland after a layout chord')
    record('XWayland can tile and restore in place, while Ctrl+Super+Tab and typing stay with the app',
           tiled=placed)

    dock(desk, identity, 'activate')
    menu = desk.run / 'shell-state.json'
    def panel():
        return SESSION['read'](menu)['top_panel']
    previous = frame(window(identity))
    desk.send('keydown', SUPER, 'key', 'F2', 'keyup', SUPER)
    wait(lambda: panel()['desktop_focused'], 'Shell borrows keyboard focus')
    desk.send('key', 'Right')
    wait(lambda: panel()['window_focused'], 'the Window menu header is focused')
    desk.send('key', 'space')
    wait(lambda: panel()['menu']['visible'] and panel()['menu']['native_focused'], 'actual Window popup is live')
    if inspect_menu:
        accessibility = runpy.run_path(str(ROOT / 'scripts/verify-shell-accessibility.py'))['Accessibility']
        with closing(accessibility(desk.session, desk.run)) as actor:
            wait(lambda: actor.request('locate'), 'the Shell accessibility bus')
            descriptions = {}
            for key, first, second, _ in pairings:
                label = f'Arrange {first.title()} & {second.title()}'
                description = actor.node(label, 'push button')['description']
                descriptions[label] = description
                assert companion['title'] in description, descriptions
                assert 'Ctrl+Super+Shift+' + key in description, descriptions
            assert 'Ctrl+Super+R' in actor.node('Restore from Tile', 'push button')['description']
            assert 'Ctrl+Super' not in actor.node('Tile Top Left', 'push button')['description']
            if not desk.remote:
                capture(desk.session['display'], desk.session['xauthority'], desk.run/'arrangements.png',
                        desk.session['host_window'])
            record('AT-SPI pairs the four directions with the XWayland companion and omits corner chords',
                   descriptions=descriptions)
    chord('Left')
    assert frame(window(identity)) == previous and window(identity)['tile'] == 'bottom'
    desk.send('key', 'Escape')
    wait(lambda: not panel()['menu']['visible'], 'Escape closes the popup')
    if not window(identity)['active']:
        wait(lambda: panel()['native_focused'] or window(identity)['active'], 'keyboard focus returns from the popup')
        if not window(identity)['active']:
            desk.send('key', 'Escape')
    wait(lambda: window(identity)['active'], 'original application has keyboard focus again')
    record('a shortcut in the open Shell menu leaves the application layout untouched')

    if desk.remote:
        secondary = desk.state()['outputs'][1]
        assert secondary['scale'] == 1.5
        for window_id in (identity, other):
            dock(desk, window_id, 'move_to_other_display')
            wait(lambda: (w := window(window_id)) and not w['layout_pending']
                 and w['arrange_output'] == secondary['name'], 'the same window completes its display transfer')
        dock(desk, identity, 'activate')
        chord('Up', (CTRL, SUPER, SHIFT))
        record('paired shortcuts use the current 1.5× display and actual buffer sizes',
               first=layout(identity, expected_tile(secondary, 'top'), output=secondary, tile='top'),
               second=layout(other, expected_tile(secondary, 'bottom'), output=secondary, tile='bottom'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    target = Path(tempfile.mkdtemp(prefix='window-layout-shortcuts-', dir=ROOT / '.local/verification'))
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
        # The source run inspects menu descriptions through AT-SPI. The
        # isolated session does not start a screen reader on its own.
        product, manifest = ROOT, None
        launch = partial(SESSION['launch'], extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'})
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
                exercise(desk, client, record, inspect_menu=not args.installed_bundle)
            finally:
                client.close()
        if args.installed_bundle:
            assert SESSION['installed_launch'](*args.installed_bundle)[:2] == (product, manifest)
        result['passed'] = True
    finally:
        (target / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
