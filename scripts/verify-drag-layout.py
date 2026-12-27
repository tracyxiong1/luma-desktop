#!/usr/bin/env python3
"""Exercise side-edge tiles and top-edge work-area fill through real input."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time

from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
FRAME = ('x', 'y', 'width', 'height')
LABELS = dict(tile_by_dragging='Drag to side edges to tile', fill_by_dragging='Drag to top edge to fill',
              tile_with_alt='Hold Alt while dragging to tile')


def exercise(desk, client, preference, restart, record):
    def state():
        return desk.state()

    def metrics():
        return desk.control.request('metrics')

    def window(identity):
        return next((w for w in state()['windows'] if w['id'] == identity), None)

    def rect(row):
        return tuple(row[key] for key in FRAME)

    def frame(identity):
        return rect(window(identity))

    def activate(identity, operation='activate'):
        activate_window_menu(desk.control, desk.run, identity, desk.send, operation=operation)
        if state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
            wait(lambda: not state()['dock_keyboard']['active'], 'the real Dock releases keyboard focus')

    def create_x11(title, *, can_maximize=True):
        xid = client.create(title)
        env = dict(os.environ, DISPLAY=desk.session['xwayland_display'],
                   XAUTHORITY=desk.session['xwayland_authority'])
        functions = 1 if can_maximize else 1 | (1 << 4)
        subprocess.run(['xprop', '-id', str(xid), '-f', '_MOTIF_WM_HINTS', '32c',
                        '-set', '_MOTIF_WM_HINTS', f'3, {functions}, 1, 0, 0'],
                       env=env, check=True, timeout=5)
        client.map(xid)
        row = wait(lambda: next((w for w in state()['windows'] if w.get('x11_id') == xid
                                and w['visible'] and w['buffer']), None), 'the real decorated XWayland window is mapped')
        assert row['height'] == 230 and row['width'] == 300
        return row['id']

    outputs = state()['outputs']
    primary = outputs[0]
    output_width = primary['physical_width']
    top_center = output_width // 2, 2
    side = 3, primary['physical_height'] // 2
    corner = 3, 2
    near_bottom = output_width // 2, primary['physical_height'] - 42

    def pixel(x, y):
        offset = 0
        for output in outputs:
            if output['x'] <= x < output['x'] + output['width']:
                return offset + round((x - output['x']) * output['scale']), round(y * output['scale'])
            offset += output['physical_width']
        raise AssertionError((x, y, outputs))

    def title(identity):
        row = window(identity)
        if row.get('x11_id'):
            return pixel(row['x'] + 120, row['y'] + 15)
        drag = wait(lambda: SESSION['read'](desk.run / 'qt-ime.json').get('chrome', {}).get('chrome', {}).get('drag'),
                    'the shared Notes title drag region is drawn')
        offset = row['geometry_offset']
        return pixel(row['x'] - offset['x'] + drag['x'] + min(50, drag['width'] / 2),
                     row['y'] - offset['y'] + drag['y'] + drag['height'] / 2)

    def held_drag(identity, target, *, alt=False):
        activate(identity)
        x, y = title(identity)
        desk.send('mousemove', x, y)
        wait(lambda: metrics()['pointer_window'] == identity, 'the actual pointer hits the original title bar')
        if alt:
            desk.send('keydown', 'alt')
        desk.send('mousedown', 1, 'mousemove', x + 24, y + 8)
        wait(lambda: metrics()['pointer_move_window'] == identity, 'the title activates the real compositor move grab')
        desk.send('mousemove', *target)

    def preview(identity, action, expected, tile=None, refusal=None):
        return wait(lambda: (p := state()['tile_preview']) and p['window'] == identity
                    and p['action'] == action and p['tile'] == tile and p['refusal'] == refusal
                    and rect(p) == expected, 'the displayed drag preview matches the released work area or tile')

    def no_preview(identity):
        end = time.monotonic() + .28
        while time.monotonic() < end:
            assert state()['tile_preview'] is None and metrics()['pointer_move_window'] == identity
            time.sleep(.04)

    def release():
        desk.send('mouseup', 1)
        wait(lambda: metrics()['pointer_buttons_pressed'] == 0 and state()['tile_preview'] is None,
             'the matching release reaches the compositor and clears the preview')

    def filled(identity, area):
        return wait(lambda: (w := window(identity)) and w['maximized'] and not w['fullscreen']
                    and not w['layout_pending'] and rect(w) == area, 'the original window fills the chosen work area')

    def floating(identity, expected=None):
        def settled():
            w = window(identity)
            if (w and not w['maximized'] and not w['layout_pending'] and w['tile'] is None
                    and (expected is None or rect(w) == expected)):
                return w
            return None

        return wait(settled, 'the same floating window settles')

    def tiled(identity, kind, area):
        return wait(lambda: (w := window(identity)) and w['tile'] == kind and not w['layout_pending']
                    and rect(w) == area, 'the original window commits the same previewed tile')

    note_id = wait(lambda: next((w['id'] for w in state()['windows'] if w['pid'] == desk.session['demo_pid']
                                and w['buffer'] and w['visible']), None), 'the actual Notes window appears')
    original = frame(note_id)
    work = rect(primary['work_area'])
    x, y, width, height = work
    left = x + 8, y + 8, width // 2 - 16, height - 16
    quarter = x + 8, y + 8, width // 2 - 16, height // 2 - 16
    right = x + width // 2 + 8, y + 8, width - width // 2 - 16, height - 16
    upper = x + 8, y + 8, width - 16, height // 2 - 16
    lower = x + 8, y + height // 2 + 8, width - 16, height - height // 2 - 16

    if restart:
        wait(lambda: state()['fill_by_dragging'] and not state()['tile_by_dragging']
             and not state()['tile_with_alt'], 'the new Shell restores all three independent preferences')
        held_drag(note_id, near_bottom, alt=True)
        no_preview(note_id)
        desk.send('key', 'Escape')
        release()
        desk.send('keyup', 'alt')
        floating(note_id, original)
        held_drag(note_id, top_center)
        preview(note_id, 'fill', work)
        release()
        filled(note_id, work)
        assert SESSION['read'](preference)['tile_margins'] is True
        record('a new session keeps Alt tiling disabled and commits an ordinary top-edge fill')
        return

    assert state()['tile_by_dragging'] and not state()['fill_by_dragging'] and state()['tile_with_alt']
    held_drag(note_id, top_center)
    no_preview(note_id)
    desk.send('key', 'Escape')
    release()
    floating(note_id, original)
    held_drag(note_id, side)
    preview(note_id, 'tile', left, 'left')
    release()
    tiled(note_id, 'left', left)
    activate(note_id, 'untile')
    floating(note_id, original)
    record('older profiles retain side snapping and leave top-edge fill disabled')

    settings = desk.open_app('System Settings', 'org.luma.Settings')

    def ui():
        return SESSION['read'](desk.run / 'display-settings.json')['ui']

    def choose(key, enabled):
        if not window(settings['id'])['active']:
            activate(settings['id'])
        desk.send('key', 'ctrl+f')
        wait(lambda: ui()['finder']['field']['focused'], 'Settings search receives focus')
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', LABELS[key].lower())
        wait(lambda: ui()['finder']['names'][:1] == [LABELS[key]], 'Settings finds the real drag preference')
        desk.send('key', 'Return')
        wait(lambda: ui()['section'] == 'appearance' and ui()[key + '_control']['focused'],
             'search focuses the real drag checkbox')
        desk.send('key', 'space')
        wait(lambda: ui()[key] is enabled and state()[key] is enabled,
             'Settings and compositor apply the same saved drag preference')
        saved = SESSION['read'](preference)
        assert saved.get(key, key in ('tile_by_dragging', 'tile_with_alt')) is enabled
        assert saved['reduce_motion'] and saved['tile_margins']

    choose('fill_by_dragging', True)
    assert desk.control.request('set_drag_layout_preferences', tile=False, fill=False)['reason'] == 'shell_registration_required'
    held_drag(note_id, top_center)
    preview(note_id, 'fill', work)
    desk.send('key', 'Escape')
    release()
    floating(note_id, original)
    held_drag(note_id, top_center)
    preview(note_id, 'fill', work)
    release()
    filled(note_id, work)
    activate(note_id, 'unmaximize')
    floating(note_id, original)
    record('the top edge previews the full work area, Escape cancels, and a genuine drop fills and restores the same window')

    held_drag(note_id, corner)
    preview(note_id, 'tile', quarter, 'top_left')
    release()
    tiled(note_id, 'top_left', quarter)
    held_drag(note_id, top_center)
    preview(note_id, 'fill', work)
    release()
    filled(note_id, work)
    activate(note_id, 'unmaximize')
    floating(note_id, original)
    record('a corner keeps quarter tiling while a detached quarter can be dropped at the top and restore its original float')

    choose('tile_by_dragging', False)
    held_drag(note_id, side)
    no_preview(note_id)
    release()
    ordinary = rect(floating(note_id))
    assert ordinary[:2] != original[:2]
    activate(note_id, 'tile_right')
    tiled(note_id, 'right', right)
    activate(note_id, 'untile')
    assert rect(floating(note_id))[2:] == ordinary[2:]
    record('disabling side snap leaves title dragging floating and keeps the existing menu tiling action')

    choose('fill_by_dragging', False)
    before = frame(note_id)
    held_drag(note_id, top_center)
    no_preview(note_id)
    desk.send('key', 'Escape')
    release()
    floating(note_id, before)
    choose('fill_by_dragging', True)
    record('the separate top-edge switch disables and re-enables fill without changing the side preference')

    xid = create_x11('Luma X11 drag verification')
    x11_original = frame(xid)
    target_output = outputs[-1]
    x11_target = sum(o['physical_width'] for o in outputs[:-1]) + target_output['physical_width'] // 2, 2
    x11_area = rect(target_output['work_area'])
    held_drag(xid, x11_target)
    preview(xid, 'fill', x11_area)
    release()
    filled(xid, x11_area)
    activate(xid, 'unmaximize')
    assert rect(floating(xid))[2:] == x11_original[2:]
    record('the real XWayland caption uses the selected display’s work area and recovers the original floating size')

    blocked = create_x11('Luma X11 drag without maximize', can_maximize=False)
    before = frame(blocked)
    held_drag(blocked, x11_target)
    preview(blocked, 'fill', x11_area, refusal='maximize_disabled')
    release()
    floating(blocked, before)
    record('a Motif maximize restriction renders a refused preview and returns the original floating rectangle')

    before = frame(note_id)
    held_drag(note_id, top_center)
    preview(note_id, 'fill', work)
    desk.send('keydown', 'alt')
    preview(note_id, 'tile', upper, 'top')
    desk.send('keyup', 'alt')
    preview(note_id, 'fill', work)
    desk.send('key', 'Escape')
    release()
    floating(note_id, before)
    record('pressing and releasing left Alt under a stationary drag switches between the top half and ordinary fill')

    held_drag(note_id, near_bottom)
    no_preview(note_id)
    desk.send('keydown', 'alt')
    preview(note_id, 'tile', lower, 'bottom')
    desk.send('keydown', 'Control_L')
    # The remote input stream and the control socket can arrive out of order.
    # Start the full no-preview interval only after both modifiers reach Core.
    def both_modifiers_held():
        current = metrics()
        assert current['pointer_move_window'] == note_id
        return current['system_keys']['physical_keys'] == 2
    wait(both_modifiers_held, 'Control joins Alt during the original title drag')
    no_preview(note_id)
    desk.send('keyup', 'Control_L')
    preview(note_id, 'tile', lower, 'bottom')
    release()
    desk.send('keyup', 'alt')
    tiled(note_id, 'bottom', lower)
    activate(note_id, 'untile')
    floating(note_id, before)
    record('left Alt previews and commits the lower half inside the edge while Control plus Alt leaves it unarmed')

    ox, oy, ow, oh = x11_area
    top_right = ox + ow // 2 + 8, oy + 8, ow - ow // 2 - 16, oh // 2 - 16
    near_upper_right = pixel(target_output['x'] + target_output['width'] - 38, target_output['y'] + 40)
    held_drag(xid, near_upper_right, alt=True)
    preview(xid, 'tile', top_right, 'top_right')
    release()
    desk.send('keyup', 'alt')
    tiled(xid, 'top_right', top_right)
    activate(xid, 'untile')
    assert rect(floating(xid))[2:] == x11_original[2:]
    record('left Alt held before dragging an XWayland caption commits the nearer quarter on the selected display')

    if desk.remote:
        before = frame(note_id)
        held_drag(note_id, top_center)
        preview(note_id, 'fill', work)
        desk.remote.close(desk.control)
        desk.remote = None
        wait(lambda: not metrics()['pointer_buttons_pressed'] and state()['tile_preview'] is None,
             'the retired lease clears the held fill preview')
        floating(note_id, before)
        desk.remote = RemoteInput(desk.session, desk.run, desk.control)
        record('retiring a pressed authenticated lease cancels the top preview and restores the same floating window')
        held_drag(note_id, near_bottom, alt=True)
        preview(note_id, 'tile', lower, 'bottom')
        desk.remote.close(desk.control)
        desk.remote = None
        wait(lambda: not metrics()['pointer_buttons_pressed'] and not metrics()['system_keys']['physical_keys']
             and state()['tile_preview'] is None, 'the retired lease discards the move and Alt state')
        floating(note_id, before)
        desk.remote = RemoteInput(desk.session, desk.run, desk.control)
        held_drag(note_id, near_bottom)
        no_preview(note_id)
        desk.send('key', 'Escape')
        release()
        floating(note_id, before)
        record('the next RFB lease cannot inherit the previous Alt modifier or tile drop')

    choose('tile_with_alt', False)
    held_drag(note_id, near_bottom, alt=True)
    no_preview(note_id)
    desk.send('key', 'Escape')
    release()
    desk.send('keyup', 'alt')
    record('Settings search disables Alt tiling immediately with a real held key and drag')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--dual-output', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    args = parser.parse_args()
    target = Path(tempfile.mkdtemp(prefix='drag-layout-', dir=ROOT / '.local/verification'))
    print(target, flush=True)
    home, profile = target / 'home', target / 'profile'
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    preference = profile / 'config/luma/appearance.json'
    preference.parent.mkdir(mode=0o700)
    write_private_json(preference, dict(version=1, scheme='light', reduce_motion=True, tile_margins=True))
    product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
    result = dict(passed=False, remote_input=args.remote_input, dual_output=args.dual_output, bundle=manifest,
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), checks=[])
    flags = ['--profile', 'release', '--with-x11']
    if args.dual_output:
        flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    try:
        for phase in ('change', 'restart'):
            run = target / phase
            with launch(run, home, profile, remote=args.remote_input, extra_args=flags) as (_, session):
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve().is_relative_to(product)
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    client = X11Windows(session['xwayland_display'], session['xwayland_authority'])
                    desk = SESSION['Desktop'](run, session, control, remote)
                    try:
                        exercise(desk, client, preference, phase == 'restart', record)
                    finally:
                        client.close()
                        if desk.remote:
                            desk.remote.close(control)
        assert [path_identity(path) for path in references] == before
        assert SESSION['installed_launch'](*args.installed_bundle)[:2] == (product, manifest)
        result['passed'] = True
    finally:
        (target / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
