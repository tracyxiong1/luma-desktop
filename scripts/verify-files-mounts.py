#!/usr/bin/env python3
"""Exercise live Files locations in a private Linux mount namespace."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import time
import traceback

from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APPLICATION = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APPLICATION['helpers'], APPLICATION['FILES']


def exercise(base, remote_input, record, report):
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    home.mkdir(mode=0o700)
    browsing = home/'Browsing'
    browsing.mkdir()
    source, target = base/'source', base/os.fsdecode(b'Mounted volume-\xff')
    displayed_target = os.fsencode(target).decode('utf-8', 'replace')
    report['mountpoint_name_bytes'] = os.fsencode(target.name).hex()
    source.mkdir()
    target.mkdir()
    (source/'on-volume.txt').write_text('mounted contents')
    (target/'underlying.txt').write_text('underlying directory contents')

    def state():
        return APPLICATION['files_state'](run)

    def location():
        return next((item for item in state().get('places', []) if item['path'] == displayed_target), None)

    def command(*args):
        subprocess.run([*args, str(target)], check=True, timeout=5)

    def current(read_only, filename):
        snapshot = state()
        return (snapshot.get('path') == displayed_target and not snapshot.get('busy', True)
                and snapshot['read_only'] == read_only
                and [item['name'] for item in snapshot['rows']] == [filename] and snapshot)

    with HELPERS.launch(run, home, profile, demo=False, remote=remote_input,
                        extra_args=('--profile', 'release')) as (_, session):
        report['core_sha256'] = session['compositor_build']['sha256']
        with ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, run, control) if remote_input else None
            mounted = False
            try:
                desk = HELPERS.Desktop(run, session, control, remote)
                window = desk.open_app('Files', FILES)
                APPLICATION['expect_tabs'](run, [home], 0)
                APPLICATION['navigate'](desk, browsing)
                initial = APPLICATION['expect_tabs'](run, [browsing], 0)
                assert location() is None
                command('mount', '--bind', str(source))
                mounted = True
                loaded = wait(lambda: (entry := location()) and entry['mount'] and entry['available']
                              and not entry['read_only'] and state(),
                              'new writable volume appears in the original sidebar', 5)
                assert loaded['worker_pid'] == initial['worker_pid']
                assert loaded['generation'] == initial['generation'] and loaded['path'] == str(browsing)
                record('an unrelated mount appears in Locations without restarting the current reader')

                box = wait(lambda: next((item['geometry'] for item in state()['ui']['visiblePlaces']
                                         if item['path'] == displayed_target), None), 'the actual mounted sidebar row')
                desk.click(window, box)
                wait(lambda: current(False, 'on-volume.txt'), 'clicking the mounted location shows its contents')
                record('the Locations row opens a mountpoint containing a space and a raw filename byte')

                command('mount', '-o', 'remount,bind,ro')
                wait(lambda: (entry := location()) and entry['read_only']
                     and current(True, 'on-volume.txt'), 'the open tab and mount reflect read-only status')
                wait(lambda: not state()['ui']['newFolderTask']['enabled'], 'the read-only tab disables folder creation')
                record('read-only remount updates both the sidebar and the active folder capabilities')

                command('umount')
                mounted = False
                wait(lambda: location() is None and current(False, 'underlying.txt'),
                     'unmount removes Locations and refreshes the underlying folder')
                record('unmount withdraws the old location and clears the mounted contents from the active tab')

                command('mount', '--bind', str(source))
                mounted = True
                wait(lambda: (entry := location()) and not entry['read_only']
                     and current(False, 'on-volume.txt'), 'reattachment updates the existing tab without navigation')
                assert desk.window(FILES)['id'] == window['id']
                record('reattachment shows the new volume in the same Files tab and window')

                command('umount')
                mounted = False
                wait(lambda: location() is None and current(False, 'underlying.txt'),
                     'the second unmount returns the original directory')
                (target/'underlying.txt').unlink()
                target.rmdir()
                wait(lambda: state().get('error') and not state()['rows'],
                     'removing the mount point clears the open tab and shows its error')
                target.mkdir()
                command('mount', '--bind', str(source))
                mounted = True
                wait(lambda: location() and current(False, 'on-volume.txt') and not state()['error'],
                     'reattaching after a missing directory restores the original tab', 5)
                record('a vanished mount point clears stale rows and recovers when the volume returns')
            finally:
                if mounted:
                    command('umount')
                if remote:
                    remote.close(control)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--private-run', nargs=2, metavar=('PATH', 'HOST_NAMESPACE'), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.private_run:
        base = ROOT/'.local/verification'/f'files-mounts-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
        base.mkdir(mode=0o700, parents=True)
        namespace = Path('/proc/self/ns/mnt').stat().st_ino
        return subprocess.run(['unshare', '--user', '--map-root-user', '--mount', '--propagation', 'private',
                               '--', sys.executable, __file__, '--private-run', str(base), str(namespace),
                               *(['--remote-input'] if args.remote_input else [])]).returncode

    base, namespace = Path(args.private_run[0]), int(args.private_run[1])
    actual = Path('/proc/self/ns/mnt').stat().st_ino
    assert actual != namespace
    sources = ('files/main.py', 'files/scan.py', 'files/Files.qml', 'scripts/verify-files-mounts.py')
    report = dict(passed=False, remote_input=args.remote_input, checks=[], host_mount_namespace=namespace,
                  mount_namespace=actual,
                  source_sha256={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in sources})
    paths = tuple(map(Path, ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')))
    before = list(map(path_identity, paths))

    def record(name):
        report['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        exercise(base, args.remote_input, record, report)
        assert before == list(map(path_identity, paths))
        record('the private session closes and reference display paths keep their identities')
        report['passed'] = True
    except Exception:
        report['error'] = traceback.format_exc()
        print(report['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')
        print(base, flush=True)
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
