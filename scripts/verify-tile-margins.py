#!/usr/bin/env python3
"""Check tile margins on real windows, drag previews and mixed-scale outputs."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import traceback

from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import path_identity, record_bundle_seal, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
FRAME = ('x', 'y', 'width', 'height')


def tile_rect(output, tile, margin):
    x, y, width, height = (output['work_area'][key] for key in FRAME)
    half = width // 2
    if tile == 'right':
        x += half
        width -= half
    else:
        width = half
    if tile == 'top_left':
        height //= 2
    return x + margin, y + margin, width - 2 * margin, height - 2 * margin


def exercise(desk, client, preference, restart, record):
    def state():
        return desk.state()

    def metrics():
        return desk.control.request('metrics')

    def window(identity):
        return next((w for w in state()['windows'] if w['id'] == identity), None)

    def rect(row):
        return tuple(row[key] for key in FRAME)

    def tiled(identity, kind, expected):
        return wait(lambda: (w := window(identity)) and w['tile'] == kind and not w['layout_pending']
                    and rect(w) == expected and rect(w)[2:] == (w['buffer']['width'], w['buffer']['height']),
                    'the same window and its buffer commit ' + str(expected))

    def activate(identity, operation='activate'):
        activate_window_menu(desk.control, desk.run, identity, desk.send, operation=operation)
        if state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
            wait(lambda: not state()['dock_keyboard']['active'], 'Dock focus is released')

    def x11_window():
        return next((w for w in state()['windows'] if w.get('x11_id') == xid and w['buffer'] and w['visible']), None)

    note_id = wait(lambda: next((w['id'] for w in state()['windows']
                                if w['pid'] == desk.session['demo_pid'] and w['buffer'] and w['visible']), None),
                   'the real Notes window appears')
    xid = client.create('Luma tile margin verification')
    client.map(xid)
    x11_id = wait(x11_window, 'the real X11 window appears')['id']
    original_note = rect(window(note_id))
    outputs = state()['outputs']
    primary = outputs[0]
    scale = primary['scale']

    def layout_pair(inset):
        tiled(note_id, 'left', tile_rect(primary, 'left', inset))
        tiled(x11_id, 'right', tile_rect(primary, 'right', inset))

    if restart:
        wait(lambda: state().get('tile_margins') is True, 'a new Shell applies the saved margin preference')
        activate(note_id, 'tile_left')
        activate(x11_id, 'tile_right')
        layout_pair(8)
        assert SESSION['read'](preference)['reduce_motion'] is True
        record('a new session applies saved margins to both actual window backends')
        return

    activate(note_id, 'tile_left')
    activate(x11_id, 'tile_right')
    layout_pair(0)
    assert 'tile_margins' not in SESSION['read'](preference)
    record('older profiles keep the exact adjacent half tiles on Wayland and XWayland')

    settings = desk.open_app('System Settings', 'org.luma.Settings')

    def ui():
        return SESSION['read'](desk.run / 'display-settings.json')['ui']

    def choose(enabled):
        if not window(settings['id'])['active']:
            activate(settings['id'])
        desk.send('key', 'ctrl+f')
        wait(lambda: ui()['finder']['field']['focused'], 'Settings search receives focus')
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', 'tiled window margins')
        wait(lambda: ui()['finder']['names'][:1] == ['Tiled window margins'], 'Settings finds the margin checkbox')
        desk.send('key', 'Return')
        wait(lambda: ui()['section'] == 'appearance' and ui()['tile_margins_control']['focused'],
             'search focuses the real margin checkbox')
        desk.send('key', 'space')
        wait(lambda: ui()['tile_margins'] is enabled and state()['tile_margins'] is enabled,
             'Settings and compositor apply the same saved preference')
        saved = SESSION['read'](preference)
        assert saved.get('tile_margins', False) is enabled and saved['reduce_motion'] is True

    choose(True)
    layout_pair(8)
    assert desk.control.request('set_tile_margins', enabled=False)['reason'] == 'shell_registration_required'
    activate(settings['id'], 'minimize')
    wait(lambda: window(settings['id'])['minimized'], 'the settings window moves out of the tile gap')
    # With X11 enabled, the session launcher also opens its own GTK probe.
    # Move this test surface out of the gap before checking the input regions.
    if desk.session['x11_pid']:
        probe_id = wait(lambda: next((w['id'] for w in state()['windows']
                                     if w['pid'] == desk.session['x11_pid'] and w['buffer']), None),
                        'the independent GTK launch probe is mapped')
        activate(probe_id, 'minimize')
        wait(lambda: window(probe_id)['minimized'], 'the GTK launch probe moves out of the tile gap')
    x, y, width, height = tile_rect(primary, 'left', 8)
    desk.send('mousemove', round((x + width / 2) * scale), round((y + height / 2) * scale))
    wait(lambda: metrics()['pointer_window'] == note_id, 'the pointer is over the original left tile')
    gap = round((x + width + 8) * scale), round((y + height / 2) * scale)
    desk.send('mousemove', *gap)
    try:
        wait(lambda: metrics()['pointer_window'] is None, 'the physical gap is free of both window input regions')
    except AssertionError as error:
        point = subprocess.check_output(['xdotool', 'getmouselocation', '--shell'], env=desk.env,
                                        text=True, timeout=5)
        hit = metrics()['pointer_window']
        error.add_note(f'gap={gap}; host pointer={point.splitlines()}; pointer window={hit}; row={window(hit)}')
        raise
    record('the existing two tiles reflow to eight-pixel margins and leave a real sixteen-pixel center gap')

    # The first output is 1× in both verification layouts.
    bare_right = tile_rect(primary, 'right', 0)
    client.set_size_hints(xid, minimum=(bare_right[2] - 4, 40))
    tiled(x11_id, 'right', bare_right)
    tiled(note_id, 'left', tile_rect(primary, 'left', 8))
    assert window(x11_id)['tile_right_refusal'] is None
    client.set_size_hints(xid, minimum=(60, 40))
    layout_pair(8)
    record('changing a real X11 minimum falls back to the flush tile and restores margins when it fits again')

    activate(note_id, 'untile')
    wait(lambda: window(note_id)['tile'] is None and not window(note_id)['layout_pending']
         and rect(window(note_id)) == original_note, 'untile returns the original floating rectangle')
    activate(note_id)
    chrome = wait(lambda: SESSION['read'](desk.run / 'qt-ime.json').get('chrome', {}).get('chrome', {}),
                  'the original Notes title bar is drawn')
    note = window(note_id)
    drag = chrome['drag']
    offset = note['geometry_offset']
    start_x = round((note['x'] - offset['x'] + drag['x'] + drag['width'] / 2) * scale)
    start_y = round((note['y'] - offset['y'] + drag['y'] + drag['height'] / 2) * scale)
    corner = tile_rect(primary, 'top_left', 8)
    desk.send('mousemove', start_x, start_y)
    wait(lambda: metrics()['pointer_window'] == note_id, 'the real pointer enters the floating title bar')
    desk.send('mousedown', 1, 'mousemove', start_x + 24, start_y + 8)
    wait(lambda: metrics()['pointer_move_window'] == note_id, 'the Qt window starts a real title drag')
    desk.send('mousemove', 3, 3)
    wait(lambda: (preview := state()['tile_preview']) and preview['window'] == note_id
         and preview['tile'] == 'top_left' and preview['refusal'] is None and rect(preview) == corner,
         'the actual quarter preview displays the inset target')
    desk.send('mouseup', 1)
    tiled(note_id, 'top_left', corner)
    record('a real pointer drag previews and commits the same inset quarter tile')

    desk.send('key', 'F11')
    wait(lambda: window(note_id)['fullscreen'] and not window(note_id)['layout_pending']
         and rect(window(note_id)) == rect(primary), 'fullscreen still uses the full output')
    desk.send('key', 'F11')
    tiled(note_id, 'top_left', corner)
    record('fullscreen occupies the entire output and exits back to the inset quarter')

    x11_output = primary
    if len(outputs) > 1:
        x11_output = outputs[1]
        assert x11_output['scale'] == 1.5
        activate(x11_id, 'move_to_other_display')
        tiled(x11_id, 'right', tile_rect(x11_output, 'right', 8))
        tiled(note_id, 'top_left', corner)
        record('a tiled X11 window keeps its inset on the 1.5× secondary and leaves the primary tile in place')

    activate(x11_id, 'minimize')
    wait(lambda: window(x11_id)['minimized'], 'the tiled X11 window is minimized to the Dock')
    choose(False)
    tiled(note_id, 'top_left', tile_rect(primary, 'top_left', 0))
    assert window(x11_id)['minimized']
    activate(x11_id)
    tiled(x11_id, 'right', tile_rect(x11_output, 'right', 0))
    record('turning margins off reflows the visible tile and applies the new geometry when Dock restores the hidden tile')
    choose(True)
    tiled(note_id, 'top_left', corner)
    tiled(x11_id, 'right', tile_rect(x11_output, 'right', 8))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--dual-output', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    args = parser.parse_args()
    target = Path(tempfile.mkdtemp(prefix='tile-margins-', dir=ROOT / '.local/verification'))
    print(target, flush=True)
    home, profile = target / 'home', target / 'profile'
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    preference = profile / 'config/luma/appearance.json'
    preference.parent.mkdir(mode=0o700)
    write_private_json(preference, dict(version=1, scheme='light', reduce_motion=True))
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
                    try:
                        desk = SESSION['Desktop'](run, session, control, remote)
                        exercise(desk, client, preference, phase == 'restart', record)
                    finally:
                        client.close()
                        if remote:
                            remote.close(control)
        assert [path_identity(path) for path in references] == before
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        raise
    finally:
        record_bundle_seal(result, *args.installed_bundle, product, manifest)
        (target / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    if not result['passed']:
        raise SystemExit(result.get('seal_error', 'The installed tile test bundle changed'))


if __name__ == '__main__':
    main()
