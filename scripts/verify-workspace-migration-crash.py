#!/usr/bin/env python3
"""Interrupt either profile write during a real desktop closure, then reopen Files."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import signal
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    'placement_validation', ROOT/'scripts/verify-window-placement.py')
placement = importlib.util.module_from_spec(spec)
spec.loader.exec_module(placement)
workspace, helpers = placement.workspace, placement.helpers


def choose(desk, name, *, last=False):
    workspace.open_menu(desk)

    def menu():
        return workspace.ui(desk)['workspace_menu']

    wait(lambda: menu()['focused_action'] == 'New Desktop', 'the menu has its first action focused')
    if last:
        desk.send('key', 'End')
    else:
        for _ in menu()['actions']:
            focused = menu()['focused_action']
            if focused == name:
                break
            desk.send('key', 'Down')
            wait(lambda: (action := menu()['focused_action']) and action != focused,
                 'keyboard focus advances to the next desktop action')
    wait(lambda: menu()['focused_action'] == name and menu()['focused_visible'],
         'the original desktop action receives visible keyboard focus')
    desk.send('key', 'Return')
    wait(lambda: not menu()['visible'], 'the selected desktop action closes its menu')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('blocked_write', choices=('topology', 'placement'))
    parser.add_argument('--resume-writes', action='store_true',
                        help='verify the live session saves both records after clearing the block')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, bundle, launch = ROOT, None, helpers.launch
    if args.installed_bundle:
        product, bundle, launch = helpers.installed_launch(*args.installed_bundle)
    flags = ('--profile', bundle['profile'] if bundle else 'release')
    base = ROOT/'.local/verification'/f'workspace-migration-crash-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    layout = profile/'state/workspaces.json'
    positions = profile/'state/window-placements.json'
    blocked = layout if args.blocked_write == 'topology' else positions
    obstacle = blocked.with_name('.'+blocked.name+'.tmp')
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original_references = [path_identity(path) for path in references]
    result = dict(passed=False, blocked_write=args.blocked_write, checks=[], builds=[])
    if args.resume_writes:
        result['resume_writes'] = True
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    def record_core(session):
        result['builds'].append(session['compositor_build']['sha256'])
        if bundle:
            executable = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
            assert executable == product/'target'/bundle['profile']/'luma-compositor'

    try:
        run = base/'closing'
        with launch(run, home, profile, demo=False, extra_args=flags) as (process, session):
            record_core(session)
            with ControlClient(session['runtime']) as control:
                original_epoch = control.epoch
                desk = helpers.Desktop(run, session, control)
                output = desk.state()['outputs'][0]
                dimensions = {key: output[key] for key in ('width', 'height', 'scale')}
                workspace.choose(desk, 'New Desktop')
                workspace.saved(desk, layout, [1, 2], 2, 3)
                workspace.choose(desk, 'New Desktop')
                workspace.saved(desk, layout, [1, 2, 3], 3, 4)
                workspace.choose(desk, 'Switch to Desktop 2')
                workspace.saved(desk, layout, [1, 2, 3], 2, 4)
                original = desk.open_app('Files', placement.APP)
                activate_window_menu(control, run, original['id'], desk.send)
                title = wait(lambda: placement.diagnostic(desk).get('chrome', {}).get('drag'),
                             'the Files titlebar is interactive')
                placement.drag(desk, title, 65, -16)
                saved = placement.saved(desk, positions, lambda row: row['workspace'] == 2
                                        and row['x'] == original['x']+65 and row['y'] == original['y']-16)
                record('Files has a durable position on Desktop 2 before the interrupted closure',
                       placement=saved)
                old_request = desk.state()['window_placement_storage']['requested_revision']
                obstacle.mkdir()
                try:
                    choose(desk, 'Close current Desktop', last=True)
                    wait(lambda: (window := placement.current(desk, original['pid']))
                         and window['id'] == original['id'] and window['workspace'] == '1',
                         'the live Files window moves to Desktop 1')

                    def writes_settle():
                        state = desk.state()
                        topology = state['workspaces']['storage']
                        window = state['window_placement_storage']
                        if (topology['status'] in ('saved', 'write_failed')
                                and window['status'] in ('saved', 'write_failed')
                                and window['requested_revision'] != old_request):
                            return dict(topology=topology, placement=window)

                    writes = wait(writes_settle, 'both attempts settle with the configured write interruption')
                    if args.blocked_write == 'placement':
                        choose(desk, 'Switch to Desktop 3')
                        workspace.saved(desk, layout, [1, 3], 3, 4)
                    result['interrupted'] = dict(writes=writes, topology=helpers.read(layout),
                                                 placement=helpers.read(positions)['windows']['files'])
                    if args.resume_writes:
                        active = 1 if args.blocked_write == 'topology' else 3
                        if args.blocked_write == 'topology':
                            assert writes['topology']['status'] == writes['placement']['status'] == 'write_failed'
                            assert result['interrupted']['topology']['ids'] == [1, 2, 3]
                            workspace.open_menu(desk)
                            result['warning_before_retry'] = wait(
                                lambda: warning if 'could not be saved' in
                                (warning := workspace.ui(desk)['workspace_menu']['storage_error']) else None,
                                'the open menu reports the failed write')
                        else:
                            assert writes['topology']['status'] == 'saved'
                            assert writes['placement']['status'] == 'write_failed'
                            assert result['interrupted']['topology']['ids'] == [1, 3]
                        assert result['interrupted']['placement'] == saved
                        requested = desk.state()['workspaces']['storage']['requested_revision']
                        obstacle.rmdir()

                        def saved_after_retry():
                            state = desk.state()
                            topology = state['workspaces']['storage']
                            window = state['window_placement_storage']
                            if topology['status'] == window['status'] == 'saved':
                                return dict(topology=topology, placement=window)

                        recovered = wait(saved_after_retry, 'the same pending revisions save without new input',
                                         timeout=8)
                        assert recovered['topology']['saved_revision'] == requested
                        assert recovered['placement']['saved_revision'] == writes['placement']['requested_revision']
                        assert placement.current(desk, original['pid'])['id'] == original['id']
                        if args.blocked_write == 'topology':
                            wait(lambda: (menu := workspace.ui(desk)['workspace_menu'])['visible']
                                 and not menu['storage_error'], 'the open menu clears its saved warning')
                        topology = dict(version=1, ids=[1, 3], active=active, next=4)
                        assert helpers.read(layout) == topology
                        expected_placement = dict(saved, workspace=1)
                        assert helpers.read(positions)['windows']['files'] == expected_placement
                        result['recovered_live'] = dict(writes=recovered, topology=topology,
                                                        placement=expected_placement, active=active)
                        record('both pending records save in the original Core without more input',
                               blocked=args.blocked_write)
                    else:
                        record('the live window moves before an actual Core exit with an interrupted write',
                               blocked=args.blocked_write)
                    pinned = os.pidfd_open(session['compositor_pid'])
                    try:
                        signal.pidfd_send_signal(pinned, signal.SIGKILL)
                        assert process.wait(timeout=15) == 1
                    finally:
                        os.close(pinned)
                finally:
                    if obstacle.is_dir():
                        obstacle.rmdir()

        run = base/'reopened'
        with launch(run, home, profile, remote=True, demo=False, extra_args=flags) as (_, session):
            record_core(session)
            with ControlClient(session['runtime']) as control:
                assert control.epoch != original_epoch
                client = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, client)
                    configured = client.configure_output(**dimensions)
                    wait(lambda: desk.state()['outputs'][0]['presented_configuration_id']
                         == configured['configuration_id'], 'the reopened output matches the original size')
                    if args.resume_writes:
                        workspace.expected(desk, [1, 3], result['recovered_live']['active'], 'ready')
                        destination = 1
                    elif args.blocked_write == 'topology':
                        workspace.expected(desk, [1, 2, 3], 2, 'ready')
                        destination = 2
                    else:
                        workspace.expected(desk, [1, 3], 3, 'ready')
                        destination = 1
                    reopened = desk.open_app('Files', placement.APP)
                    result['reopened'] = dict(workspace=reopened['workspace'], rect=placement.rect(reopened))
                    assert reopened['pid'] != original['pid']
                    assert reopened['workspace'] == str(destination), result['reopened']
                    assert placement.rect(reopened) == [saved[key] for key in ('x', 'y', 'width', 'height')]
                    expected = dict(saved, workspace=destination)
                    wait(lambda: helpers.read(positions)['windows']['files'] == expected,
                         'the position file agrees with the recovered workspace')
                    record('reopening Files follows the durable topology and preserves its original rectangle',
                           workspace=destination, rect=placement.rect(reopened))
                finally:
                    client.close(control)
        assert len(set(result['builds'])) == 1
        assert [path_identity(path) for path in references] == original_references
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
