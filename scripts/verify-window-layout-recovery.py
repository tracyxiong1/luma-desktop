#!/usr/bin/env python3
"""Recover committed Files layouts after actual compositor loss."""
import argparse
from contextlib import contextmanager, suppress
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
from validation_shell_supervision import presented_shell, send_owned


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('files_windows', ROOT/'scripts/verify-files-window-recovery.py')
files = importlib.util.module_from_spec(spec)
spec.loader.exec_module(files)
application, helpers = files.application, files.helpers


def sources():
    paths = (Path(__file__), ROOT/'scripts/validation_dock.py', ROOT/'scripts/validation_shell_supervision.py')
    return files.sources() | {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                              for path in paths}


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


@contextmanager
def pause_files(pid):
    fd = os.pidfd_open(pid)
    try:
        signal.pidfd_send_signal(fd, signal.SIGSTOP)
        wait(lambda: '\nState:\tT' in Path(f'/proc/{pid}/status').read_text(), 'owned Files client stopped')
        yield
    finally:
        try:
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(fd, signal.SIGCONT)
        finally:
            os.close(fd)


def untile_across_shell_replacement(desk, window, path, slot, floating):
    window_id, pid = window['id'], window['pid']
    tile = window['tile']
    committed = layout_record(path, slot)
    assert tile and committed['layout'] == {'base': {'tiled': tile}, 'fullscreen': False}
    original = wait(lambda: presented_shell(desk.control, desk.run), 'original Shell panels')
    previous = original[0]['shell_pid']
    epoch = desk.control.epoch
    geometry = files.placement.rect(window)

    def pending():
        current = files.by_id(desk.control, window_id)
        assert current['pid'] == pid and current['layout_pending'] and current['tile'] == tile, current
        assert files.placement.rect(current) == geometry and current['buffer'] == window['buffer'], current
        assert layout_record(path, slot) == committed

    with pause_files(pid):
        accepted = action(desk, window, 'untile')['window_action']
        assert accepted['action_state'] == 'submitted', accepted
        pending()
        send_owned(previous, signal.SIGKILL)
        replacement = wait(lambda: presented_shell(desk.control, desk.run, previous=previous),
                           'replacement Shell presents new Dock and menu bar', 12)
        assert desk.control.epoch == epoch and replacement[3] != original[3]
        details = replacement[0]
        assert details['compositor_pid'] == original[0]['compositor_pid']
        assert details['shell_last_exit']['pid'] == previous
        assert details['shell_last_exit']['exit_code'] == -signal.SIGKILL
        pending()

    restored = mode(desk, window_id, geometry=floating)
    assert restored['pid'] == pid
    checkpoint(desk, path, slot, None)
    files.activate(desk, restored)
    return dict(window=window_id, files_pid=pid, layout_before=geometry, layout_after=floating,
                old_shell=previous, new_shell=details['shell_pid'], submitted_action=accepted)


def crash_core_before_commit(desk, process, window, path, operation):
    window_id, pid = window['id'], window['pid']
    assert not window['layout_pending']
    saved = path.read_bytes()
    fields = ('id', 'pid', 'window_generation', 'workspace', 'tile', 'maximized', 'fullscreen',
              'x', 'y', 'width', 'height', 'buffer')
    committed = {field: window[field] for field in fields}
    with pause_files(pid):
        accepted = action(desk, window, operation)['window_action']
        assert accepted['action_state'] == 'submitted', accepted
        pending = files.by_id(desk.control, window_id)
        assert pending['layout_pending'] and {field: pending[field] for field in fields} == committed, pending
        assert path.read_bytes() == saved
        application.stop_core(process, desk.session)

    assert not Path('/proc', str(pid)).exists(), 'old Files process survived Core shutdown'
    assert path.read_bytes() == saved
    failure = helpers.read(desk.run/'session.json')['session_failure']
    assert failure['component'] == 'compositor' and failure['exit_code'] == -signal.SIGKILL
    assert failure['pid'] == desk.session['compositor_pid']
    return dict(window=committed, submitted_action=accepted, core_exit=failure, epoch=desk.control.epoch,
                placement_sha256=hashlib.sha256(saved).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    launch = helpers.launch
    product, bundle = ROOT, None
    if args.installed_bundle:
        product, bundle, launch = helpers.installed_launch(*args.installed_bundle)
    flags = () if bundle else ('--profile', args.profile)

    base = ROOT/'.local/verification'/f'window-layout-recovery-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    folders = [home/name for name in ('Tiled', 'Filled', 'Full')]
    for folder in folders:
        folder.mkdir()
        (folder/'marker.txt').write_text(folder.name+' contents\n')
    path = profile/'state/window-placements.json'
    tiled = dict(base={'tiled': 'top_left'}, fullscreen=False)
    filled = dict(base='maximized', fullscreen=False)
    full = dict(base='maximized', fullscreen=True)
    right_tile = dict(base={'tiled': 'right'}, fullscreen=False)
    full_over_tile = dict(base={'tiled': 'right'}, fullscreen=True)
    reference_paths = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original_refs = [path_identity(p) for p in reference_paths]
    result = dict(passed=False, checks=[], source_sha256=sources(), core_builds=[], gpu_validation=False)
    if bundle:
        result['installed_bundle'] = {field: bundle[field] for field in ('name', 'commit', 'profile')}
        result['installed_bundle']['payload_sha256'] = bundle['payload']['sha256']

    def record_build(session):
        digest = session['compositor_build']['sha256']
        if bundle:
            image = Path('/proc', str(session['compositor_pid']), 'exe')
            assert image.resolve(strict=True) == product/'target'/bundle['profile']/'luma-compositor'
            assert hashlib.sha256(image.read_bytes()).hexdigest() == digest
            for name in ('session_pid', 'shell_pid'):
                assert Path('/proc', str(session[name]), 'cwd').resolve(strict=True) == product
        result['core_builds'].append(digest)

    def record(name, **values):
        result['checks'].append(dict(name=name, passed=True, **values))
        print(name, flush=True)

    try:
        run = base/'original'
        with launch(run, home, profile, demo=False, extra_args=flags) as (process, session):
            record_build(session)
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
                quarter = [area[0], area[1], area[2]//2, area[3]//2]
                action(desk, a, 'tile_top_left')
                a = mode(desk, a['id'], tile='top_left', geometry=quarter)
                placed = checkpoint(desk, path, 1, tiled)
                assert files.placement.rect(placed) == floating[0]
                transaction = untile_across_shell_replacement(desk, a, path, 1, floating[0])
                record('native untile remains pending across Shell loss until the original client commits', **transaction)

                action(desk, a, 'tile_top_left')
                mode(desk, a['id'], tile='top_left', geometry=quarter)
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
                c = mode(desk, c['id'], maximized=True, fullscreen=True)
                info = checkpoint(desk, path, 3, full)
                assert info['workspace'] == 2 and files.placement.rect(info) == floating[2]
                assert helpers.read(path)['version'] == 3
                def saved_workspace():
                    workspace = desk.state()['workspaces']
                    return workspace['active'] == '2' and workspace['storage']['status'] == 'saved'

                wait(saved_workspace, 'the fullscreen workspace is durably active')
                record('tile, fill and fullscreen over fill store separate states together with the original floating rectangles')
                old_epoch = control.epoch
                interrupted = crash_core_before_commit(desk, process, c, path, 'unfullscreen')
                record('native exit from fullscreen is pending at Core loss and leaves the layout journal intact',
                       **interrupted)
        saved = helpers.read(path)

        plain = base/'plain-profile'
        shutil.copytree(profile, plain)
        run = base/'plain'
        with launch(run, home, plain, demo=False, extra_args=flags) as (_, session):
            record_build(session)
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                window = desk.open_app('Files', files.FILES)
                mode(desk, window['id'], geometry=floating[0])
                assert helpers.read(plain/'state'/path.name) == saved
                record('ordinary manual opening uses the stored floating rectangle without automatically applying the mode')

        run = base/'first-remote'
        with launch(run, home, profile, remote=True, restore_apps=True, demo=False, extra_args=flags) as (process, session):
            record_build(session)
            with ControlClient(session['runtime']) as control:
                assert control.epoch != old_epoch
                desk = helpers.Desktop(run, session, control, remote=True)
                a, b, c = [wait(lambda folder=folder: by_folder(control, folder.name), 'real restored Files root') for folder in folders]
                mode(desk, a['id'], tile='top_left', geometry=quarter)
                mode(desk, b['id'], maximized=True, geometry=area)
                output = desk.state()['outputs'][0]
                c = mode(desk, c['id'], maximized=True, fullscreen=True,
                         geometry=[0, 0, output['width'], output['height']])
                assert c['workspace'] == '2' and not desk.state()['launch_intents']['recent']
                assert c['pid'] != interrupted['window']['pid']
                assert hashlib.sha256(path.read_bytes()).hexdigest() == interrupted['placement_sha256']
                for slot, folder in enumerate(folders, 1):
                    assert [row['name'] for row in application.expect_tabs(run, [folder], 0, slot=slot)['rows']] == ['marker.txt']
                record('first authenticated restore commits all three modes and real file listings before any client input')
                record('after native Core loss, the uncommitted fullscreen exit was not restored',
                       restored_window=c['id'], restored_files_pid=c['pid'], workspace=c['workspace'])

                remote = RemoteInput(session, run, control)
                try:
                    def resize(width, height):
                        reply = remote.configure_output(width, height, 1.25)

                        def presented():
                            output = desk.state()['outputs'][0]
                            if output['presented_configuration_id'] == reply['configuration_id']:
                                assert (output['width'], output['height'], output['scale']) == (width, height, 1.25)
                                return output

                        return wait(presented, f'{width}x{height} fractional output is presented')

                    x, y, width, height = files.placement.rect(resize(900, 800)['work_area'])
                    mode(desk, a['id'], tile='top_left', geometry=[x, y, width//2, height//2])
                    assert helpers.read(path) == saved
                    record('900x800 still accommodates a quarter tile for compact Files',
                           work_area=[x, y, width, height])
                    smaller = resize(640, 480)['work_area']
                    mode(desk, a['id'])
                    mode(desk, c['id'], maximized=True, fullscreen=True, geometry=[0, 0, 640, 480])
                    assert helpers.read(path) == saved
                    record('640x480 falls back from a quarter tile without erasing the saved layout', work_area=smaller)
                finally:
                    remote.close(control)
                application.stop_core(process, session)

        run = base/'second-remote'
        with launch(run, home, profile, remote=True, restore_apps=True, demo=False, extra_args=flags) as (process, session):
            record_build(session)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, remote)
                    a, b, c = [wait(lambda folder=folder: by_folder(control, folder.name), 'reopened original Files root') for folder in folders]
                    a = mode(desk, a['id'], tile='top_left', geometry=quarter)
                    mode(desk, b['id'], maximized=True, geometry=area)
                    mode(desk, c['id'], maximized=True, fullscreen=True)
                    record('the next compatible output restores the original tile and fullscreen modes again')

                    def fullscreen_before_dock():
                        state = desk.state()
                        if state['workspaces']['active'] != '2':
                            return False
                        dock = next((w for w in state['windows'] if w['shell_panel']=='dock' and w['mapped']), None)
                        return dock and not dock['visible'] and c['id'] in control.request('metrics')['presented_windows']

                    wait(fullscreen_before_dock, 'restored fullscreen is presented before opening the hidden Dock')
                    files.activate(desk, c)
                    record('keyboard entry reaches the original fullscreen window from the hidden Dock')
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
                    transaction = untile_across_shell_replacement(desk, a, path, 1, floating[0])
                    record('authenticated RFB untile remains pending through Shell replacement and commits on resume',
                           **transaction)
                    record('real remote exit restores fill under fullscreen and all three original floating rectangles')

                    action(desk, b, 'tile_right')
                    mode(desk, b['id'], tile='right')
                    checkpoint(desk, path, 2, right_tile)
                    action(desk, b, 'fullscreen')
                    b = mode(desk, b['id'], fullscreen=True)
                    checkpoint(desk, path, 2, full_over_tile)
                    interrupted = crash_core_before_commit(desk, process, b, path, 'unfullscreen')
                    record('authenticated RFB exit from fullscreen over tile is pending at Core loss',
                           **interrupted)
                finally:
                    if process.poll() is None:
                        remote.close(control)
                    elif remote.socket:
                        remote.socket.close()

        run = base/'fullscreen-over-tile'
        with launch(run, home, profile, restore_apps=True, demo=False, extra_args=flags) as (_, session):
            record_build(session)
            with ControlClient(session['runtime']) as control:
                assert control.epoch != interrupted['epoch']
                desk = helpers.Desktop(run, session, control)
                b = wait(lambda: by_folder(control, 'Filled'), 'Files in fullscreen over its right tile')
                b = mode(desk, b['id'], fullscreen=True)
                assert b['pid'] != interrupted['window']['pid']
                assert hashlib.sha256(path.read_bytes()).hexdigest() == interrupted['placement_sha256']
                application.expect_tabs(run, [folders[1]], 0, slot=2)
                record('after RFB Core loss, the new Files window is fullscreen over the saved right tile',
                       restored_window=b['id'], restored_files_pid=b['pid'])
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
