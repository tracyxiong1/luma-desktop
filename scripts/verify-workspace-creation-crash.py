#!/usr/bin/env python3
"""Verify placement persistence when creating its destination workspace cannot be saved."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import tempfile

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = runpy.run_path(str(ROOT/'scripts/verify-workspace-migration-crash.py'))
PLACEMENT, WORKSPACE, HELPERS = (MIGRATION[key] for key in ('placement', 'workspace', 'helpers'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--resume-writes', action='store_true')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    flags = ('--profile', bundle['profile'] if bundle else 'release')
    base = Path(tempfile.mkdtemp(prefix='workspace-creation-crash-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile = base/'home', base/'profile'
    home.mkdir(mode=0o700)
    layout = profile/'state/workspaces.json'
    positions = profile/'state/window-placements.json'
    obstacle = layout.with_name('.workspaces.json.tmp')
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference = [path_identity(path) for path in references]
    result = dict(passed=False, remote=args.remote_input, resume=args.resume_writes, checks=[], builds=[],
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    def record_build(session):
        result['builds'].append(session['compositor_build']['sha256'])
        if bundle:
            binary = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
            assert binary == product/'target'/bundle['profile']/'luma-compositor'

    try:
        run = base/'before'
        with launch(run, home, profile, remote=args.remote_input, demo=False, extra_args=flags) as (process, session):
            record_build(session)
            with ControlClient(session['runtime']) as control:
                first_epoch = control.epoch
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = HELPERS.Desktop(run, session, control, remote)
                    window = desk.open_app('Files', PLACEMENT.APP)
                    activate_window_menu(control, run, window['id'], desk.send)
                    title = wait(lambda: PLACEMENT.diagnostic(desk).get('chrome', {}).get('drag'),
                                 'Files has a real title bar')
                    PLACEMENT.drag(desk, title, 61, -12)
                    original = PLACEMENT.saved(desk, positions,
                                               lambda row: row['workspace'] == 1 and row['x'] == window['x'] + 61)
                    dimensions = {key: desk.state()['outputs'][0][key] for key in ('width', 'height', 'scale')}
                    MIGRATION['choose'](desk, 'New Desktop')
                    WORKSPACE.saved(desk, layout, [1, 2], 2, 3)
                    record('Files on Desktop 1 and the active Desktop 2 are durably saved')

                    obstacle.mkdir()
                    MIGRATION['choose'](desk, 'New Desktop')
                    wait(lambda: desk.state()['workspaces']['active'] == '3'
                         and desk.state()['workspaces']['storage']['status'] == 'write_failed',
                         'the new workspace exists in memory while storage is blocked')
                    activate_window_menu(control, run, window['id'], desk.send)
                    wait(lambda: desk.state()['workspaces']['active'] == '1', 'the original Files window is focused')
                    title = wait(lambda: PLACEMENT.diagnostic(desk).get('chrome', {}).get('drag'),
                                 'the original title bar is interactive')
                    x = original['x'] - 36
                    PLACEMENT.drag(desk, title, -36, 0)
                    original = PLACEMENT.saved(desk, positions, lambda row: row['workspace'] == 1 and row['x'] == x)
                    record('geometry on an existing workspace still saves while another workspace is blocked')
                    old_request = desk.state()['window_placement_storage']['requested_revision']
                    MIGRATION['choose'](desk, 'Send current window to Desktop 3')
                    wait(lambda: (current := PLACEMENT.current(desk, window['pid']))
                         and current['id'] == window['id'] and current['workspace'] == '3',
                         'the live window moves into the unsaved workspace')

                    def attempted():
                        state = desk.state()
                        pending = state['window_placement_storage']
                        if pending['requested_revision'] != old_request and pending['status'] in ('saved', 'write_failed'):
                            return state['workspaces']['storage'], pending

                    topology, pending = wait(attempted, 'the placement write attempts to save after the real move')
                    result['before_crash'] = dict(topology=HELPERS.read(layout),
                                                  placement=HELPERS.read(positions)['windows']['files'],
                                                  placement_status=pending['status'])
                    assert result['before_crash']['topology'] == dict(version=1, ids=[1, 2], active=2, next=3)
                    if args.resume_writes:
                        assert pending['status'] == 'write_failed' and result['before_crash']['placement'] == original
                        obstacle.rmdir()
                        WORKSPACE.saved(desk, layout, [1, 2, 3], 1, 4)
                        updated = PLACEMENT.saved(desk, positions, lambda row: row['workspace'] == 3)
                        assert updated == dict(original, workspace=3)
                        current_state = desk.state()
                        assert current_state['window_placement_storage']['saved_revision'] == pending['requested_revision']
                        assert current_state['workspaces']['storage']['saved_revision'] == topology['requested_revision']
                        record('clearing the obstacle saves both original revisions without input')
                    killed = os.pidfd_open(session['compositor_pid'])
                    try:
                        signal.pidfd_send_signal(killed, signal.SIGKILL)
                        assert process.wait(timeout=15) == 1
                    finally:
                        os.close(killed)
                finally:
                    if remote:
                        remote.socket.close()
                    if obstacle.is_dir():
                        obstacle.rmdir()

        run = base/'after'
        with launch(run, home, profile, remote=args.remote_input, demo=False, extra_args=flags) as (_, session):
            record_build(session)
            with ControlClient(session['runtime']) as control:
                assert control.epoch != first_epoch
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = HELPERS.Desktop(run, session, control, remote)
                    if remote:
                        requested = remote.configure_output(**dimensions)
                        wait(lambda: desk.state()['outputs'][0]['presented_configuration_id']
                             == requested['configuration_id'], 'the reopened display matches the original')
                    if args.resume_writes:
                        WORKSPACE.expected(desk, [1, 2, 3], 1, 'ready')
                    else:
                        WORKSPACE.expected(desk, [1, 2], 2, 'ready')
                    reopened = desk.open_app('Files', PLACEMENT.APP)
                    destination = 3 if args.resume_writes else 1
                    result['reopened'] = dict(workspace=reopened['workspace'], rect=PLACEMENT.rect(reopened))
                    assert reopened['pid'] != window['pid']
                    assert reopened['workspace'] == str(destination), result['reopened']
                    assert PLACEMENT.rect(reopened) == [original[key] for key in ('x', 'y', 'width', 'height')]
                    assert HELPERS.read(positions)['windows']['files'] == dict(original, workspace=destination)
                    record('reopened Files keeps its rectangle and uses the durable workspace')
                finally:
                    if remote:
                        remote.close(control)
        assert len(set(result['builds'])) == 1 and [path_identity(path) for path in references] == reference
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
