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
from functools import partial

from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APPLICATION = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APPLICATION['helpers'], APPLICATION['FILES']


def exercise(base, remote_input, launch, record, report):
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    home.mkdir(mode=0o700)
    browsing = home/'Browsing'
    browsing.mkdir()
    payload = browsing/'Dragged file.txt'
    payload.write_text('drag to the mounted directory')
    source, target = base/'source', base/os.fsdecode(b'Mounted volume-\xff')
    displayed_target = os.fsencode(target).decode('utf-8', 'replace')
    report['mountpoint_name_bytes'] = os.fsencode(target.name).hex()
    source.mkdir()
    target.mkdir()
    (source/'on-volume.txt').write_text('mounted contents')
    (target/'underlying.txt').write_text('underlying directory contents')
    file_mount = base/'Mounted regular file.txt'
    file_mount.touch()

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

    with launch(run, home, profile, demo=False, remote=remote_input) as (_, session):
        report['core_sha256'] = session['compositor_build']['sha256']
        with ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, run, control) if remote_input else None
            mounted = file_mounted = False
            try:
                desk = HELPERS.Desktop(run, session, control, remote)
                window = desk.open_app('Files', FILES)
                status = Path('/proc', str(window['pid']), 'status').read_text().splitlines()
                effective = int(next(line.split()[1] for line in status if line.startswith('CapEff:')), 16)
                assert effective & 0b110 == 0  # CAP_DAC_OVERRIDE and CAP_DAC_READ_SEARCH
                APPLICATION['expect_tabs'](run, [home], 0)
                APPLICATION['navigate'](desk, browsing)
                initial = APPLICATION['expect_tabs'](run, [browsing], 0)
                assert location() is None
                subprocess.run(['mount', '--bind', str(payload), str(file_mount)], check=True, timeout=5)
                file_mounted = True
                command('mount', '--bind', str(source))
                mounted = True
                loaded = wait(lambda: (entry := location()) and entry['mount'] and entry['available']
                              and not entry['read_only'] and state(),
                              'new writable volume appears in the original sidebar', 5)
                assert loaded['worker_pid'] == initial['worker_pid']
                assert loaded['generation'] == initial['generation'] and loaded['path'] == str(browsing)
                assert not any(item['path'] == str(file_mount) for item in loaded['places'])
                record('an unrelated mount appears in Locations without restarting the current reader')
                record('a mounted regular file stays out of Locations')

                def mounted_row():
                    return next((item for item in state()['ui']['visiblePlaces'] if item['path'] == displayed_target), None)

                def point(box):
                    window = desk.window(FILES)
                    offset = window['geometry_offset']
                    scale = desk.state()['outputs'][0]['scale']
                    return (round((window['x']-offset['x']+box['x']+box['width']/2)*scale),
                            round((window['y']-offset['y']+box['y']+box['height']/2)*scale))

                def drag_to_mount():
                    row = wait(lambda: next((item for item in state()['ui']['visibleRows']
                                             if item['name'] == payload.name), None), 'the fixture file row')
                    origin = point(row['geometry'])
                    destination = point(wait(mounted_row, 'the mounted sidebar row')['geometry'])
                    desk.send('mousemove', *origin, 'mousedown', 1)
                    desk.send('sleep', .06, 'mousemove', origin[0]+25, origin[1])
                    desk.send('sleep', .10, 'mousemove', *destination)
                    wait(lambda: mounted_row().get('mode') == 'copy', 'the actual file drag highlights the mounted row')
                    return destination

                destination = drag_to_mount()
                batches = {item['id'] for item in state()['batches']}
                mount_table = Path('/proc/self/mountinfo').read_bytes()
                try:
                    source.chmod(0o555)
                    try:
                        wait(lambda: location()['read_only'] and not mounted_row().get('mode'),
                             'mode-only changes on a mounted directory retire the held drop', 7)
                    finally:
                        report['permission_change'] = dict(mode=oct(source.stat().st_mode & 0o777),
                            sidebar_read_only=location()['read_only'], drop_mode=mounted_row().get('mode'),
                            same_mount_table=Path('/proc/self/mountinfo').read_bytes() == mount_table)
                    desk.send('mousemove', destination[0]+4, destination[1], 'mouseup', 1)
                    wait(lambda: not state()['ui']['fileDragActive'], 'the original drag ends')
                    assert {item['id'] for item in state()['batches']} == batches
                    assert not (source/payload.name).exists()
                finally:
                    source.chmod(0o755)
                wait(lambda: not location()['read_only'], 'restoring permission makes the mounted row writable', 7)
                assert Path('/proc/self/mountinfo').read_bytes() == mount_table
                assert state()['worker_pid'] == loaded['worker_pid'] and state()['generation'] == loaded['generation']
                record('changing mode on an existing mount withdraws a held drop without replacing the current reader')

                destination = drag_to_mount()
                if 'installed_bundle' not in report:
                    volume = next(item for item in state()['ui']['visiblePlaces'] if item.get('volumeHeading'))
                    box = volume['geometry']
                    heading = point(dict(box, y=box['y']-36, height=36))
                    desk.send('mousemove', *heading)
                    wait(lambda: not any(row['mode'] for row in state()['ui']['visiblePlaces']),
                         'the Volumes heading clears every drop highlight')
                    desk.send('mousemove', *destination)
                    wait(lambda: mounted_row().get('mode') == 'copy', 'moving back restores the mount target')
                    record('a drag crossing the Volumes heading leaves it inert and can return to the mount')
                desk.send('mouseup', 1)
                copied = source/payload.name
                wait(lambda: copied.is_file() and not state()['task_busy'], 'a new drag copies to the same mount')
                assert copied.read_bytes() == payload.read_bytes()
                copied.unlink()
                record('a new drag reaches the same mount after restoring write permission')

                box = wait(mounted_row, 'the actual mounted sidebar row')['geometry']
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
                if file_mounted:
                    subprocess.run(['umount', str(file_mount)], check=True, timeout=5)
                if remote:
                    remote.close(control)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--private-run', nargs=2, metavar=('PATH', 'HOST_NAMESPACE'), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.private_run:
        base = ROOT/'.local/verification'/f'files-mounts-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
        base.mkdir(mode=0o700, parents=True)
        namespace = Path('/proc/self/ns/mnt').stat().st_ino
        return subprocess.run(['unshare', '--user', '--map-root-user', '--mount', '--propagation', 'private',
                               '--', sys.executable, __file__, '--private-run', str(base), str(namespace),
                               *(['--remote-input'] if args.remote_input else []),
                               *(['--installed-bundle', *args.installed_bundle] if args.installed_bundle else [])]).returncode

    base, namespace = Path(args.private_run[0]), int(args.private_run[1])
    actual = Path('/proc/self/ns/mnt').stat().st_ino
    assert actual != namespace
    caps = ['setpriv', '--bounding-set=-dac_override,-dac_read_search', '--']
    product = ROOT
    if args.installed_bundle:
        product, manifest, launch = HELPERS.installed_launch(*args.installed_bundle, launcher_prefix=caps)
    else:
        launch = partial(HELPERS.launch, launcher=[*caps, str(ROOT/'scripts/run-session.sh')],
                         extra_args=('--profile', 'release'))
    sources = ('files/main.py', 'files/scan.py', 'files/Files.qml')
    report = dict(passed=False, remote_input=args.remote_input, checks=[], host_mount_namespace=namespace,
                  mount_namespace=actual,
                  source_sha256={name: hashlib.sha256((product/name).read_bytes()).hexdigest() for name in sources},
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    if args.installed_bundle:
        report['installed_bundle'] = {key: manifest[key] for key in ('name', 'commit', 'profile')}
    paths = tuple(map(Path, ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')))
    before = list(map(path_identity, paths))

    def record(name):
        report['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        exercise(base, args.remote_input, launch, record, report)
        if args.installed_bundle:
            executable = product/'target'/manifest['profile']/'luma-compositor'
            assert report['core_sha256'] == hashlib.sha256(executable.read_bytes()).hexdigest()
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
