#!/usr/bin/env python3
"""Recover committed Files layouts after actual compositor loss."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('files_windows', ROOT/'scripts/verify-files-window-recovery.py')
files = importlib.util.module_from_spec(spec)
spec.loader.exec_module(files)
application, helpers = files.application, files.helpers


def sources():
    return files.sources() | {
        str(Path(__file__).relative_to(ROOT)): hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }


def action(desk, window, name):
    return activate_window_menu(desk.control, desk.run, window['id'], desk.send, operation=name)


def mode(desk, id, *, tile=None, maximized=False, fullscreen=False, geometry=None):
    def matches():
        window = files.by_id(desk.control, id)
        if (window and not window['layout_pending'] and window['tile'] == tile
                and window['maximized'] == maximized and window['fullscreen'] == fullscreen
                and (geometry is None or files.placement.rect(window) == geometry)):
            return window
    return wait(matches, f'committed layout for window {id} ({tile}, {maximized}, {fullscreen})')


def layout_record(path, slot):
    value = helpers.read(path)
    if slot == 1:
        return value.get('windows', {}).get('files') or {}
    return value.get('files_windows', {}).get(str(slot), {}).get('placement') or {}


def checkpoint(desk, path, slot, expected):
    return wait(lambda: (value if (value := layout_record(path, slot))
                          and value.get('layout') == expected
                          and desk.state()['window_placement_storage']['status'] == 'saved' else None),
                f'durable layout for Files slot {slot}')


def by_folder(control, name):
    return next((w for w in files.windows(control) if w['title'] == name + ' — Files'), None)


def main():
    base = ROOT/'.local/verification'/f'window-layout-recovery-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    folders = [home/name for name in ('Tiled', 'Filled', 'Full')]
    for folder in folders:
        folder.mkdir()
        (folder/'marker.txt').write_text(folder.name+' contents\n')
    path = profile/'state/window-placements.json'
    tiled = dict(base={'tiled': 'left'}, fullscreen=False)
    filled = dict(base='maximized', fullscreen=False)
    full = dict(base='maximized', fullscreen=True)
    right_tile = dict(base={'tiled': 'right'}, fullscreen=False)
    full_over_tile = dict(base={'tiled': 'right'}, fullscreen=True)
    reference_paths = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original_refs = [path_identity(p) for p in reference_paths]
    result = dict(passed=False, checks=[], source_sha256=sources(), core_builds=[])

    def record(name, **values):
        result['checks'].append(dict(name=name, passed=True, **values))
        print(name, flush=True)

    try:
        run = base/'original'
        with helpers.launch(run, home, profile, demo=False) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                windows, floating = [], []
                for slot, folder in enumerate(folders, 1):
                    window = desk.open_app('Files', files.FILES) if slot == 1 else files.new_window(desk)
                    files.activate(desk, window)
                    application.navigate(desk, folder, slot=slot)
                    application.expect_tabs(run, [folder], 0, slot=slot)
                    current = files.by_id(control, window['id'])
                    windows.append(current)
                    floating.append(files.placement.rect(current))
                a, b, c = windows
                assert len({w['pid'] for w in windows}) == 1
                area = files.placement.rect(desk.state()['outputs'][0]['work_area'])
                half = [area[0], area[1], area[2]//2, area[3]]
                action(desk, a, 'tile_left')
                mode(desk, a['id'], tile='left', geometry=half)
                placed = checkpoint(desk, path, 1, tiled)
                assert files.placement.rect(placed) == floating[0]

                fd = os.pidfd_open(a['pid'])
                try:
                    signal.pidfd_send_signal(fd, signal.SIGSTOP)
                    wait(lambda: '\nState:\tT' in Path(f"/proc/{a['pid']}/status").read_text(),
                         'only the managed test Files process is stopped')
                    action(desk, a, 'untile')
                    pending = files.by_id(control, a['id'])
                    assert pending['layout_pending'] and pending['tile'] == 'left'
                    assert layout_record(path, 1) == placed
                finally:
                    signal.pidfd_send_signal(fd, signal.SIGCONT)
                    os.close(fd)
                mode(desk, a['id'], geometry=floating[0])
                checkpoint(desk, path, 1, None)
                record('an accepted but uncommitted untile leaves the previous saved mode until the client commits')

                action(desk, a, 'tile_left')
                mode(desk, a['id'], tile='left', geometry=half)
                checkpoint(desk, path, 1, tiled)
                action(desk, b, 'maximize')
                mode(desk, b['id'], maximized=True, geometry=area)
                assert files.placement.rect(checkpoint(desk, path, 2, filled)) == floating[1]

                application.choose_desktop(desk, 'New Desktop')
                application.choose_desktop(desk, 'Switch to Desktop 1')
                files.activate(desk, c)
                action(desk, c, 'maximize')
                mode(desk, c['id'], maximized=True, geometry=area)
                assert checkpoint(desk, path, 3, filled)['workspace'] == 1
                application.choose_desktop(desk, 'Send current window to Desktop 2')
                wait(lambda: files.by_id(control, c['id'])['workspace'] == '2', 'move filled window to another desktop')
                files.activate(desk, c)
                action(desk, c, 'fullscreen')
                mode(desk, c['id'], maximized=True, fullscreen=True)
                info = checkpoint(desk, path, 3, full)
                assert info['workspace'] == 2 and files.placement.rect(info) == floating[2]
                assert helpers.read(path)['version'] == 3
                record('tile, fill and fullscreen over fill store separate states together with the original floating rectangles')
                old_epoch = control.epoch
                application.stop_core(process, session)
        saved = helpers.read(path)

        plain = base/'plain-profile'
        shutil.copytree(profile, plain)
        run = base/'plain'
        with helpers.launch(run, home, plain, demo=False) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                window = desk.open_app('Files', files.FILES)
                mode(desk, window['id'], geometry=floating[0])
                assert helpers.read(plain/'state'/path.name) == saved
                record('ordinary manual opening uses the stored floating rectangle without automatically applying the mode')

        run = base/'first-remote'
        with helpers.launch(run, home, profile, remote=True, restore_apps=True, demo=False) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                assert control.epoch != old_epoch
                desk = helpers.Desktop(run, session, control, remote=True)
                a, b, c = [wait(lambda folder=folder: by_folder(control, folder.name), 'real restored Files root') for folder in folders]
                mode(desk, a['id'], tile='left', geometry=half)
                mode(desk, b['id'], maximized=True, geometry=area)
                output = desk.state()['outputs'][0]
                c = mode(desk, c['id'], maximized=True, fullscreen=True,
                         geometry=[0, 0, output['width'], output['height']])
                assert c['workspace'] == '2' and not desk.state()['launch_intents']['recent']
                assert helpers.read(path) == saved
                for slot, folder in enumerate(folders, 1):
                    assert [row['name'] for row in application.expect_tabs(run, [folder], 0, slot=slot)['rows']] == ['marker.txt']
                record('first authenticated restore commits all three modes and real file listings before any client input')

                remote = RemoteInput(session, run, control)
                try:
                    resize = remote.configure_output(900, 640, 1.25)
                    wait(lambda: desk.state()['outputs'][0]['configuration_id'] == resize['configuration_id'],
                         'actual reduced fractional output')
                    mode(desk, a['id'])
                    mode(desk, c['id'], maximized=True, fullscreen=True, geometry=[0, 0, 900, 640])
                    assert helpers.read(path) == saved
                    record('an incompatible smaller output falls back from tiling without erasing the saved layout')
                finally:
                    remote.close(control)
                application.stop_core(process, session)

        run = base/'second-remote'
        with helpers.launch(run, home, profile, remote=True, restore_apps=True, demo=False) as (process, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, remote)
                    a, b, c = [wait(lambda folder=folder: by_folder(control, folder.name), 'reopened original Files root') for folder in folders]
                    mode(desk, a['id'], tile='left', geometry=half)
                    mode(desk, b['id'], maximized=True, geometry=area)
                    mode(desk, c['id'], maximized=True, fullscreen=True)
                    record('the next compatible output restores the original tile and fullscreen modes again')

                    files.activate(desk, c)
                    action(desk, c, 'unfullscreen')
                    mode(desk, c['id'], maximized=True, geometry=area)
                    checkpoint(desk, path, 3, filled)
                    action(desk, c, 'unmaximize')
                    mode(desk, c['id'], geometry=floating[2])
                    checkpoint(desk, path, 3, None)
                    files.activate(desk, b)
                    action(desk, b, 'unmaximize')
                    mode(desk, b['id'], geometry=floating[1])
                    checkpoint(desk, path, 2, None)
                    action(desk, a, 'untile')
                    mode(desk, a['id'], geometry=floating[0])
                    checkpoint(desk, path, 1, None)
                    record('real remote exit restores fill under fullscreen and all three original floating rectangles')

                    action(desk, b, 'tile_right')
                    mode(desk, b['id'], tile='right')
                    checkpoint(desk, path, 2, right_tile)
                    action(desk, b, 'fullscreen')
                    mode(desk, b['id'], fullscreen=True)
                    checkpoint(desk, path, 2, full_over_tile)
                finally:
                    remote.close(control)
                application.stop_core(process, session)

        run = base/'fullscreen-over-tile'
        with helpers.launch(run, home, profile, restore_apps=True, demo=False) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                b = wait(lambda: by_folder(control, 'Filled'), 'Files in fullscreen over its right tile')
                mode(desk, b['id'], fullscreen=True)
                files.activate(desk, b)
                action(desk, b, 'unfullscreen')
                right = [area[0] + area[2]//2, area[1], area[2] - area[2]//2, area[3]]
                mode(desk, b['id'], tile='right', geometry=right)
                checkpoint(desk, path, 2, right_tile)
                action(desk, b, 'untile')
                mode(desk, b['id'], geometry=floating[1])
                checkpoint(desk, path, 2, None)
                record('fullscreen restored over a tile exits to the original tile and then to the floating rectangle')

        assert len(set(result['core_builds'])) == 1 and sources() == result['source_sha256']
        assert [path_identity(p) for p in reference_paths] == original_refs
        result['reference_unchanged'] = True
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
