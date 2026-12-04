#!/usr/bin/env python3
"""Observe an idle clock rollover, Dock focus, and live Notes input."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile

from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
RECOVERY = runpy.run_path(str(ROOT/'scripts/verify-recovery.py'))


def exercise(desk, result):
    control, run = desk.control, desk.run

    def trace():
        snapshot = control.request('metrics')['frame_trace']
        assert snapshot['enabled'] and snapshot['capacity'] == 128, snapshot
        return snapshot

    def reset():
        assert control.request('trace_frames', enabled=True)['status'] == 'accepted'

    def frames_with(source):
        def observed():
            samples = trace()['samples']
            if any(frame['surface_commits'].get(source) for frame in samples):
                return samples

        return wait(observed, f'the compositor traces a {source} commit')

    def clock():
        return SESSION['read'](run/'shell-state.json')['top_panel']['clock']

    output = desk.state()['outputs'][0]
    desk.send('mousemove', output['physical_width']-20, round(100*output['scale']), 'click', 1)
    wait(lambda: not any(w['active'] for w in desk.state()['windows']),
         'focus leaves all application windows on the idle desktop')
    clock_samples = result['stable_clock_samples'] = []
    RECOVERY['measure_idle_scene'](control, run, clock_samples)
    clock_before = clock()
    reset()
    clock_after = wait(lambda: current if (current := clock()) != clock_before else None,
                       'real menu bar minute rollover', 65)
    frames_with('menu_bar')
    RECOVERY['measure_idle_scene'](control, run, clock_samples)
    rollover = trace()
    result['rollover'] = dict(clock_before=clock_before, clock_after=clock_after, trace=rollover)
    assert rollover['overwritten'] == 0, rollover
    assert any(set(frame['surface_commits']) == {'menu_bar'} for frame in rollover['samples']), rollover

    reset()
    desk.send('key', 'Super_L+F6')
    wait(lambda: desk.state()['dock_keyboard']['active'], 'actual Dock keyboard focus')
    result['dock_frames'] = frames_with('dock')
    desk.send('key', 'Escape')
    wait(lambda: not desk.state()['dock_keyboard']['active'], 'Dock releases keyboard focus')

    note = wait(lambda: desk.window('org.luma.Probe'), 'real Notes window')
    desk.send('mousemove', round((note['x']+110)*output['scale']),
              round((note['y']+205)*output['scale']), 'click', 1)
    wait(lambda: (window := desk.window('org.luma.Probe')) and window['active'],
         'Notes regains focus through a real click')
    reset()
    desk.send('key', 'a')
    wait(lambda: SESSION['read'](run/'qt-ime.json').get('text') == 'a', 'Notes receives the real key')
    result['notes_frames'] = frames_with('application')

    for sample in (*rollover['samples'], *result['dock_frames'], *result['notes_frames']):
        assert sum(sample['surface_commits'].values()) == sample['pending_commits'], sample
    assert control.request('trace_frames', enabled=False)['status'] == 'accepted'
    disabled = control.request('metrics')['frame_trace']
    assert not disabled['enabled'] and not disabled['samples'], disabled


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, required=True, metavar=('STORE', 'NAME'))
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
    parent = ROOT/'.local/verification'
    parent.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='frame-commit-sources-', dir=parent))
    print(base, flush=True)
    home = base/'home'
    home.mkdir(mode=0o700)
    run = base/'session'
    result = dict(passed=False, remote=args.remote_input, bundle=product.name)
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(path) for path in reference]
    try:
        with launch(run, home, base/'profile', remote=args.remote_input) as (_, session):
            expected = product/'target'/manifest['profile']/'luma-compositor'
            assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == expected
            result['core'] = session['compositor_build']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), result)
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in reference] == identities
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
