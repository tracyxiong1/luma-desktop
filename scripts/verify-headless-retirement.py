#!/usr/bin/env python3
"""Retire a direct RFB pull, damage the desktop and reconnect across a real lock."""
import argparse
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import runpy
import shlex
import tempfile
import time

from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput
from x11_test_client import X11Windows

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))


def exercise(base, profile, result):
    home, run, commands = base/'home', base/'run', base/'commands'
    home.mkdir(mode=0o700)
    commands.mkdir(mode=0o700)
    binary, _ = LOCK['build_fixture'](base)
    locker = base/'test-locker'
    locker.write_text('#!/bin/sh\nexec ' + shlex.join([str(binary), str(commands)]) + '\n')
    locker.chmod(0o700)
    flags = ['--profile', profile, '--direct-desktop', '--remote-fixed-size', '--with-xwayland',
             '--session-locker', str(locker)]
    with SESSION['launch'](run, home, None, extra_args=flags) as (process, session), \
            ControlClient(session['runtime']) as core, \
            closing(X11Windows(session['xwayland_display'], session['xwayland_authority'])) as x11:
        assert session['host_backend'] == 'headless' and session['session_pid'] == process.pid
        result['binaries'] = {key: hashlib.sha256(Path('/proc', str(pid), 'exe').read_bytes()).hexdigest()
                              for key, pid in [('core', session['compositor_pid']),
                                               ('exporter', session['remote_exporter']['pid'])]}
        wait(lambda: any(w['pid'] == session['demo_pid'] and w['mapped'] and w['buffer']
                         for w in core.state()['state']['windows']), 'the Notes window')
        cookie = None

        @contextmanager
        def connected(color=None):
            nonlocal cookie
            remote = RemoteInput(session, run, core, cookie=cookie)
            try:
                cookie = remote.cookie
                assert remote.active['lease_generation'] == len(result['frames']) + 1
                w, h = remote.handshake['width'], remote.handshake['height']
                extrema = LOCK['REMOTE_STRIP'](remote, 0, w, h).getextrema()
                if color is None:
                    assert any(low != high for low, high in extrema)
                else:
                    assert extrema == tuple((value, value) for value in color)
                result['frames'].append(dict(lease=remote.active['lease_generation'], area=w*h, color=color))
                yield SESSION['Desktop'](run, session, core, remote)
            finally:
                remote.close(core)

        def metrics():
            return core.request('metrics')

        def retired_damage(name, change):
            # Wait for the old RFB socket to close before provoking a new draw.
            time.sleep(0.3)
            assert core.request('trace_frames', enabled=True)['status'] == 'accepted'
            start = metrics()['rendered_frames']
            change()
            wait(lambda: metrics()['rendered_frames'] > start, 'detached desktop redraw')
            time.sleep(0.2)
            end = metrics()
            core.request('trace_frames', enabled=False)
            assert end['remote_input']['phase'] == 'fenced'
            samples = end['frame_trace']['samples']
            count = end['rendered_frames'] - start
            assert len(samples) >= count > 0
            result['retired'][name] = dict(draws=count, exports=sum('headless_export' in s for s in samples))

        xid = x11.create('Detached redraw')
        with connected():
            pass
        retired_damage('map', lambda: x11.map(xid))
        with connected():
            pass
        retired_damage('destroy', lambda: x11.destroy(xid))
        with connected() as desktop:
            desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
            wait(lambda: (commands/'locked').exists() and metrics()['session_lock'] == 'locked', 'real lock')
        with connected(LOCK['BLACK']):
            pass
        retired_damage('locker', lambda: (commands/'draw').touch())
        with connected(LOCK['LOCK_COLOR']) as desktop:
            desktop.send('key', 'a', 'Return')
            wait(lambda: metrics()['session_lock'] == 'unlocked', 'authorized unlock')
        with connected():
            pass
        live = SESSION['read'](run/'session.json')
        assert all(live[key] == session[key] for key in ('compositor_pid', 'demo_pid', 'shell_pid', 'remote_exporter'))
        assert not any(row['exports'] for row in result['retired'].values()), result['retired']
    assert process.returncode == 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    result = dict(passed=False, frames=[], retired={})
    try:
        with tempfile.TemporaryDirectory(prefix='retirement-') as temp:
            exercise(Path(temp), args.profile, result)
        result['passed'] = True
    finally:
        print(json.dumps(result))


if __name__ == '__main__':
    main()
