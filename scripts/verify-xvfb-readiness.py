#!/usr/bin/env python3
"""Exercise authenticated X11 readiness before the native or RFB session starts."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def hold_server(case, run):
    marker = case/'listening'
    try:
        fields = wait(lambda: marker.read_text().split() if marker.is_file() else None,
                      'actual Xvfb filesystem listener is held')
        backend = wait(lambda: SESSION['read'](run/'backend-display.json'), 'owned server paths')
        assert int(fields[0]) == backend['server_pid'] and fields[1] in backend['files']
        probe = run/'xvfb-protocol.log'
        wait(probe.is_file, 'the readiness probe starts')
        started = time.monotonic()
        time.sleep(3.5)
        assert probe.read_bytes() == b''
        assert not (run/'remote-keyboard.log').exists() and not (run/'session.json').exists()
        return backend, round(time.monotonic()-started, 3)
    finally:
        (case/'release').touch()


def exercise(case, shim, library, profile, remote):
    home, run = case/'home', case/'session'
    home.mkdir(mode=0o700, parents=True)
    environment = dict(PATH=str(shim)+os.pathsep+os.environ['PATH'],
                       LUMA_TEST_XVFB_GATE=str(case), LUMA_TEST_XVFB_PRELOAD=str(library))
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(hold_server, case, run)
        with SESSION['launch'](run, home, None, remote=remote, extra_env=environment,
                               extra_args=('--profile', profile)) as (process, state):
            backend, held_seconds = future.result()
            assert SESSION['read'](run/'backend-display.json') == backend
            assert (run/'xvfb-protocol.log').read_text().strip() == 'Authenticated X11 connection opened'
            if remote:
                assert (run/'remote-keyboard.log').read_text().endswith('Remote key mapping verified\n')
            else:
                assert not (run/'remote-keyboard.log').exists()
                assert SESSION['read'](run/'host-keyboard.json')['status'] == 'enabled'
            with ControlClient(state['runtime']) as control:
                peer = RemoteInput(state, run, control) if remote else None
                try:
                    desk = SESSION['Desktop'](run, state, control, peer)
                    notes = wait(lambda: desk.window('org.luma.Probe'), 'real Notes editor')
                    desk.send('mousemove', notes['x']+120, notes['y']+180, 'click', 1,
                              'key', 'a', 'b', 'c')
                    wait(lambda: SESSION['read'](run/'qt-ime.json').get('text') == 'abc', 'actual Notes text')
                finally:
                    if peer is not None:
                        assert peer.close(control)['phase'] == 'fenced'
        assert process.returncode == 0
    assert all(not Path(path).exists() for path in backend['files'])
    return dict(remote=remote, held_seconds=held_seconds, notes_text='abc',
                core_sha256=state['compositor_build']['sha256'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='release')
    args = parser.parse_args()
    parent = ROOT/'.local/verification'
    parent.mkdir(exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='xvfb-readiness-', dir=parent))
    print(base, flush=True)
    library = base/'listen-gate.so'
    fixture = ROOT/'tests/clients/xvfb_listen_gate.c'
    shim = base/'shim'
    shim.mkdir()
    wrapper = shim/'Xvfb'
    wrapper.write_text('#!/bin/sh\nexec env LD_PRELOAD="$LUMA_TEST_XVFB_PRELOAD" /usr/bin/Xvfb "$@"\n')
    wrapper.chmod(0o700)
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(path) for path in refs]
    sources = (fixture, Path(__file__).resolve(), ROOT/'scripts/run-session.py', ROOT/'remote/input_state.py')
    result = dict(passed=False, cases=[], sources={
        str(file.relative_to(ROOT)): hashlib.sha256(file.read_bytes()).hexdigest() for file in sources})
    try:
        subprocess.run(['cc', '-std=gnu11', '-O2', '-Wall', '-Wextra', '-Werror', '-fPIC', '-shared',
                        str(fixture), '-o', str(library), '-ldl'], check=True)
        for remote, name in ((True, 'rfb'), (False, 'native')):
            result['cases'].append(exercise(base/name, shim, library, args.profile, remote))
            print(name + ' waits for X11 protocol and delivers actual Notes input', flush=True)
        assert [path_identity(path) for path in refs] == identities
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
