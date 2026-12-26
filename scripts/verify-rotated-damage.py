#!/usr/bin/env python3
"""Observe retained damage while exercising a real rotated secondary output."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import runpy
import shlex
import tempfile

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
ROTATION = runpy.run_path(str(ROOT/'scripts/verify-virtual-output-rotation.py'))
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
DUAL, HELPERS = ROTATION['dual'], ROTATION['helpers']
REMOTE_STRIP = LOCK['REMOTE_STRIP']
PAINTED = (36, 179, 92)


def exercise(desk, locker, record):
    control, session = desk.control, desk.session
    results = desk.run

    def frame(name):
        return capture(session['display'], session['xauthority'], results/(name+'.png'), session['host_window'])

    def sample(name, x, y, expected):
        wait(lambda: frame(name).getpixel((x, y)) == expected, 'host pixel '+name)
        if desk.remote:
            wait(lambda: REMOTE_STRIP(desk.remote, x, 1, 1, y=y).getpixel((0, 0)) == expected,
                 'decoded RFB pixel '+name)

    def target():
        outputs = desk.state()['outputs']
        assert len(outputs) == 2
        return outputs[1]

    def reset_trace():
        assert control.request('trace_frames', enabled=True)['status'] == 'accepted'

    def damage(check):
        return wait(lambda: next((row['rotated_damage'] for row in control.request('metrics')['frame_trace']['samples']
                                 if row.get('rotated_damage') and check(row['rotated_damage'])), None),
                    'measured rotated damage')

    def full():
        return damage(lambda row: row['damaged_pixels'] == row['target_pixels'] > 0)

    def remote_change(path, **fields):
        desk.remote.sequence += 1
        code, _, value = desk.remote.http(path, dict(lease=desk.remote.lease,
                                                    sequence=desk.remote.sequence, **fields))
        assert code == 202, value

    def rotate():
        if desk.remote:
            remote_change('/output/secondary/rotation', rotation=90)
        else:
            reply = control.request('configure_virtual_output', output=target()['name'], scale=1.25, rotation=90)
            assert reply['status'] == 'accepted', reply
        wait(lambda: target()['rotation'] == 90, 'rotated secondary ready')
        wait(lambda: not desk.window(DUAL.APP)['layout_pending'], 'right window settled after rotation')

    def set_secondary(connected):
        if desk.remote:
            remote_change('/output/secondary', connected=connected)
        else:
            reply = control.request('set_virtual_secondary_connected', connected=connected)
            assert reply['status'] == 'accepted', reply
        wait(lambda: desk.state()['virtual_secondary_connected'] is connected, 'committed output topology')

    probe = desk.open_app('Output Probe', DUAL.APP)
    note = wait(lambda: desk.window('org.luma.Probe'), 'original left Notes window')
    right = target()
    DUAL.drag(desk, probe, right['x'] + 240, 250)
    wait(lambda: desk.window(DUAL.APP)['x'] >= right['x'], 'probe moved to the secondary output')
    reset_trace()
    rotate()
    initial = full()
    assert initial['target_pixels'] == right['physical_width'] * right['physical_height']
    record('rotating the connected output initializes its whole retained target', **initial)

    def probe_center():
        w, right = desk.window(DUAL.APP), target()
        local_x = (w['x'] - right['x'] + w['width']/2) * right['scale']
        local_y = (w['y'] - right['y'] + w['height']/2) * right['scale']
        return (desk.state()['outputs'][0]['physical_width'] + round(right['physical_width'] - local_y),
                round(local_x))

    sample('unchanged-probe', *probe_center(), DUAL.COLOR)
    activate_window_menu(control, results, note['id'], desk.send)
    reset_trace()
    desk.send('type', '--clearmodifiers', '--', 'Primary output updates')
    wait(lambda: (results/'input.txt').read_text() == 'Primary output updates', 'actual primary output edit')
    unchanged = damage(lambda row: row['damaged_pixels'] == 0)
    sample('primary-edit', *probe_center(), DUAL.COLOR)
    record('real primary input redraws the host and skips the unchanged rotated target', **unchanged)

    activate_window_menu(control, results, probe['id'], desk.send)
    reset_trace()
    desk.send('key', 'F8')
    sample('right-damage', *probe_center(), PAINTED)
    changed = damage(lambda row: 0 < row['damaged_pixels'] < row['target_pixels'])
    record('a live Qt paint change updates a bounded region and the new color reaches the viewer', **changed)

    reset_trace()
    desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
    metric = lambda: control.request('metrics')['session_lock']
    wait(lambda: metric() == 'locked', 'protected session')
    wait(lambda: frame('rotated-lock').getextrema() == ((0, 0),)*3, 'black protected frame across both outputs')
    protected = full()
    (locker/'draw').touch()
    wait((locker/'keyboard').exists, 'trusted locker receives focus')
    reset_trace()
    desk.send('key', 'a', 'Return')
    wait(lambda: metric() == 'unlocked', 'session restored')
    reverted = full()
    sample('after-unlock', *probe_center(), PAINTED)
    record('lock and unlock repaint the complete target and restore the exact application pixels',
           lock=protected, unlock=reverted)

    reset_trace()
    set_secondary(False)
    wait(lambda: any('rotated_damage' not in row for row in control.request('metrics')['frame_trace']['samples']),
         'left-only host no longer traverses a rotated target')
    reset_trace()
    set_secondary(True)
    right = target()
    assert right['rotation'] == 90 and right['scale'] == 1.25
    restored = full()
    sample('rotated-reconnect', desk.state()['outputs'][0]['physical_width']+65, 65,
           ROTATION['QUADRANTS'][ROTATION['CORNER_ORDER'][90][0]])
    record('disconnect drops the retained target and reconnect paints the replacement before sampling', **restored)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='rotated-damage-', dir=ROOT/'.local/verification'))
    home, profile, run, locker = (base/name for name in ('home', 'profile', 'live', 'commands'))
    home.mkdir(mode=0o700)
    locker.mkdir(mode=0o700)
    binary, _ = LOCK['build_fixture'](base)
    wrapper = base/'locker'
    wrapper.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(locker)])+'\n')
    wrapper.chmod(0o700)
    lease = SessionProfile(profile)
    file = sha256(b'winit-right').hexdigest()
    ROTATION['quadrant_wallpaper'](profile/'config'/f'wallpaper-output-{file}.png')
    lease.close()
    sources = [Path(__file__).resolve(), *(ROOT/name for name in (
        'crates/luma-compositor/src/backend.rs', 'crates/luma-compositor/src/output.rs', 'crates/luma-compositor/src/render.rs',
        'crates/luma-compositor/src/frame_trace.rs', 'scripts/verify-dual-output.py',
        'scripts/verify-virtual-output-rotation.py', 'tests/clients/session-lock.c'))]
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        str(path.relative_to(ROOT)): sha256(path.read_bytes()).hexdigest() for path in sources})
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in refs]

    def record(name, **values):
        result['checks'].append(dict(name=name, **values))
        print(name, values, flush=True)

    try:
        flags = ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.25', '--session-locker', wrapper]
        with HELPERS.launch(run, home, profile, remote=args.remote_input, extra_args=flags) as (process, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            DUAL.install_probe(base, profile, run, paint_switch=True)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(HELPERS.Desktop(run, session, control, remote), locker, record)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in refs] == original
        record('isolated session retires without touching the reference desktop')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
