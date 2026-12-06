#!/usr/bin/env python3
"""Exercise top and bottom half tiling through the real Window menu and Dock."""

import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_top_window_menu, activate_window_menu
from validation_remote import RemoteInput
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
FRAME = ('x', 'y', 'width', 'height')


def frame(row):
    return tuple(row[key] for key in FRAME)


def expected_tile(output, slot, *, margin=8):
    x, y, w, h = frame(output['work_area'])
    top = h // 2
    if slot == 'top':
        h = top
    else:
        assert slot == 'bottom'
        y += top
        h -= top
    return (x + margin, y + margin, w - 2 * margin, h - 2 * margin)


def find_window(desk, *, identity=None, app=None, xid=None):
    return next((w for w in desk.state()['windows'] if w['role'] == 'application'
                 and (identity is None or w['id'] == identity)
                 and (app is None or w['app_id'] == app)
                 and (xid is None or w['x11_id'] == xid) and w['visible'] and w['buffer']), None)


def wait_tile(desk, identity, slot, output, *, margin=8):
    expected = expected_tile(output, slot, margin=margin)

    def drawn():
        window = find_window(desk, identity=identity)
        if (not window or window['layout_pending'] or window['tile'] != slot
                or window['fullscreen'] or window['maximized'] or frame(window) != expected):
            return None
        scale = output['scale'] if window['backend'] == 'wayland' else 1
        return window if all(abs(window['buffer'][axis] - length * scale) <= 1
                             for axis, length in zip(FRAME[2:], expected[2:])) else None

    try:
        return wait(drawn, f'{identity} has committed its {slot} tile {expected}')
    except AssertionError as error:
        raise AssertionError((expected, find_window(desk, identity=identity))) from error


def dock(desk, identity, operation):
    reply = activate_window_menu(desk.control, desk.run, identity, desk.send, operation=operation)['window_action']
    if desk.state()['dock_keyboard']['active']:
        desk.send('key', 'Escape')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'Dock releases keyboard focus')
    return reply


def exercise(desk, record):
    note = desk.open_app('Luma Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')
    identity = note['id']
    dock(desk, identity, 'activate')
    outputs = desk.state()['outputs']
    primary = outputs[0]
    assert len(outputs) == (2 if desk.remote else 1)
    assert primary['work_area']['x'] > primary['x'] and primary['work_area']['y'] > primary['y']
    assert desk.state()['tile_margins']
    floating = frame(note)
    receipt = activate_top_window_menu(desk, identity, 'tile_top', 'Tile Top')
    top = wait_tile(desk, identity, 'top', primary)
    record('Window menu tiles Notes in the upper half of the primary work area',
           floating=floating, top=top, receipt=receipt, output=primary)

    client = X11Windows(desk.session['xwayland_display'], desk.session['xwayland_authority'])
    try:
        xid = client.create('Luma stacked tile verification')
        client.map(xid)
        x11 = wait(lambda: find_window(desk, xid=xid), 'the real XWayland fixture is mapped')
        receipt = dock(desk, x11['id'], 'tile_bottom')
        bottom = wait_tile(desk, x11['id'], 'bottom', primary)
        assert top['y'] + top['height'] + 16 == bottom['y']
        assert top['height'] + bottom['height'] + 32 == primary['work_area']['height']
        record('Dock tiles XWayland in the lower half alongside the existing Wayland tile',
               bottom=bottom, receipt=receipt)

        _, _, _, cell_height = expected_tile(primary, 'bottom', margin=0)
        client.set_size_hints(xid, minimum=(100, cell_height))
        expanded = wait_tile(desk, x11['id'], 'bottom', primary, margin=0)
        record('a tile that just satisfies a client minimum uses the available full cell', window=expanded)
        client.set_size_hints(xid, minimum=(100, cell_height + 1))
        blocked = wait(lambda: (w := find_window(desk, xid=xid)) and not w['layout_pending']
                       and w['tile'] is None and w['tile_refusals']['bottom'] == 'minimum_size' and w,
                       'new X11 hints restore the window and report why it cannot tile')
        assert frame(wait_tile(desk, identity, 'top', primary)) == frame(top)
        record('an infeasible client minimum restores only that window and exposes the reason', window=blocked)
    finally:
        client.close()

    output = outputs[-1]
    if desk.remote:
        assert output['scale'] == 1.5 and primary['scale'] != output['scale']
        dock(desk, identity, 'move_to_other_display')
        moved = wait_tile(desk, identity, 'top', output)
        record('moving a top tile to the 1.5× output reflows its geometry and buffer', window=moved, output=output)
    dock(desk, identity, 'tile_bottom')
    bottom = wait_tile(desk, identity, 'bottom', output)
    return dict(floating=floating, bottom=bottom, output=output)


@contextmanager
def desktop(launch, product, run, home, profile, remote, *, restore=False, builds):
    flags = ['--with-x11']
    if remote:
        flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']
    with launch(run, home, profile, remote=remote, restore_apps=restore, demo=False, extra_args=flags) as (_, session):
        core = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
        assert core.is_relative_to(product)
        assert hashlib.sha256(core.read_bytes()).hexdigest() == session['compositor_build']['sha256']
        builds.append(session['compositor_build'])
        with ControlClient(session['runtime']) as control:
            lease = RemoteInput(session, run, control) if remote else None
            try:
                yield SESSION['Desktop'](run, session, control, lease)
            finally:
                if lease:
                    lease.close(control)


def reopen(desk):
    return wait(lambda: find_window(desk, app='org.luma.Probe'), 'Notes reopens from the saved session')['id']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    parser.add_argument('--rollback-bundle', metavar='NAME')
    args = parser.parse_args()
    target = Path(tempfile.mkdtemp(prefix='window-top-bottom-', dir=ROOT / '.local/verification'))
    print(target, flush=True)
    home, profile = target / 'home', target / 'profile'
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    preference = profile / 'config/luma/appearance.json'
    preference.parent.mkdir(mode=0o700)
    write_private_json(preference, dict(version=1, scheme='light', reduce_motion=True,
                                       dock_position='left', tile_margins=True))
    product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
    result = dict(passed=False, remote_input=args.remote_input, bundle=manifest, builds=[], checks=[],
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())

    def record(label, **data):
        result['checks'].append(dict(name=label, **data))
        print(label, flush=True)

    def start(name, *, restore=False, installation=(product, manifest, launch)):
        path, _, launcher = installation
        return desktop(launcher, path, target / name, home, profile, args.remote_input,
                       restore=restore, builds=result['builds'])

    try:
        with start('original') as desk:
            saved = exercise(desk, record)
        with start('restored', restore=True) as desk:
            identity = reopen(desk)
            output = desk.state()['outputs'][-1]
            restored = wait_tile(desk, identity, 'bottom', output)
            assert frame(restored) == frame(saved['bottom'])
            record('a new session restores Notes to its saved bottom tile', restored=restored)
        if args.rollback_bundle:
            older = SESSION['installed_launch'](args.installed_bundle[0], args.rollback_bundle)
            result['rollback_bundle'] = older[1]
            with start('rollback', restore=True, installation=older) as desk:
                identity = reopen(desk)
                fallback = wait(lambda: (w := find_window(desk, identity=identity))
                                and not w['layout_pending'] and frame(w) == saved['floating'] and w,
                                'older bundle reads the original floating rectangle')
                assert not fallback['maximized'] and not fallback['fullscreen'] and fallback['tile'] is None
                dock(desk, identity, 'tile_left')
                changed = wait(lambda: (w := find_window(desk, identity=identity)) and not w['layout_pending']
                               and w['tile'] == 'left' and w, 'older bundle updates window layout')
                record('rollback can load the floating fallback and save a different layout', window=changed)
            with start('upgraded', restore=True) as desk:
                identity = reopen(desk)
                current = wait(lambda: (w := find_window(desk, identity=identity)) and not w['layout_pending']
                               and w['tile'] == 'left' and w, 'new bundle honors the changed fallback')
                record('upgrade keeps the layout saved by the rollback version', window=current)
            assert SESSION['installed_launch'](args.installed_bundle[0], args.rollback_bundle)[:2] == older[:2]
        assert SESSION['installed_launch'](*args.installed_bundle)[:2] == (product, manifest)
        result['passed'] = True
    finally:
        (target / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
