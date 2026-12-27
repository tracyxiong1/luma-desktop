#!/usr/bin/env python3
"""Prove compositor routing without a toolkit's own modal input filters."""
import argparse
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import traceback

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, verifier_session_env, wait
from validation_dock import activate_window_menu, open_window_menu
from validation_remote import RemoteInput
from validation_launch import build_fixture

ROOT = Path(__file__).resolve().parents[1]


def foreign_lifecycle(command, state, window, result, snapshot):
    """The cross-client test left three live guest windows and three revoked imports."""
    steps = result['foreign_lifecycle'] = []
    slots = (0, 1, 2)

    def admitted():
        frame = snapshot()
        rows = [window(i, frame) for i in slots]
        if all(w and w['visible'] and w['modal_hint'] == bool(i) for i, w in enumerate(rows)):
            return [w['id'] for w in rows]

    ids = wait(admitted, 'both guest dialogs and their local parent are visible')
    assert len(set(ids)) == 3
    live = set(slots)
    previous = state()['sequence']

    def step(line, attached=(), revoked=()):
        nonlocal previous
        command(line)
        # The client acknowledges only after wl_display_roundtrip. Do not
        # retry the command or wait for an expected relationship to appear.
        ack, frame = state(), snapshot()
        op, index, *_ = line.split()
        if op == 'drop_import':
            live.remove(int(index))
        elif op == 'import_ref':
            live.add(int(index))
        rows = [window(i, frame) for i in slots]
        assert all(rows), (line, frame['revision'])
        sample = dict(command=line, sequence=ack['sequence'], revision=frame['revision'],
                      ids=[w['id'] for w in rows], parents=[w['parent'] for w in rows],
                      blocked=[w['blocked_by'] for w in rows], visible=[w['visible'] for w in rows],
                      modal=[w['modal_hint'] for w in rows],
                      revoked=[i for i in sorted(live) if ack['windows'][i]['revoked']])
        steps.append(sample)
        assert ack['sequence'] == previous + 1 and sample['ids'] == ids, sample
        previous += 1
        assert all(sample['visible']) and sample['modal'] == [False, True, True], sample
        assert sample['parents'] == [ids[0] if i in attached else None for i in slots], sample
        blockers = {ids[i] for i in attached} or {None}
        assert sample['blocked'][0] in blockers and sample['blocked'][1:] == [None, None], sample
        assert sample['revoked'] == list(revoked), sample
        if op in ('export', 'export_as'):
            handles = [w['handle'] for w in ack['windows'] if w['handle']]
            assert ack['windows'][int(index)]['handle'] and len(handles) == len(set(handles)), sample
        if op == 'drop_export':
            assert not ack['windows'][int(index)]['handle'], sample

    step('drop_import 0', revoked=(1, 2))
    step('drop_import 1', revoked=(2,))
    step('drop_import 2')
    step('export 0')

    # A child's own idle export must survive changing its parent. Rebinding
    # through the original import after a native clear must remain revocable.
    step('export 1')
    step('import_ref 2 1')
    step('import_ref 1 0')
    step('bind_import 1 1', (1,))
    step('parent 1 -1')
    step('bind_import 1 1', (1,))
    step('bind_import 1 1', (1,))
    step('bind_import 1 2', (1, 2))
    step('drop_import 1')
    step('drop_export 1', revoked=(2,))
    step('drop_import 2')

    # A new import takes ownership even if the native parent was identical.
    step('parent 1 0', (1,))
    step('import_ref 1 0', (1,))
    step('bind_import 1 1', (1,))
    step('drop_import 1')

    # Both imports use the same handle. Only the first one's second child
    # is still its own when it retires.
    step('import_ref 1 0')
    step('import_ref 2 0')
    step('bind_import 1 1', (1,))
    step('bind_import 1 2', (1, 2))
    step('bind_import 2 1', (1, 2))
    step('drop_import 1', (1,))
    step('drop_import 2')

    # Export the same parent twice. Revoking its first handle invalidates
    # both its idle and active imports while the second handle stays valid.
    step('export_as 1 0')
    step('import_ref 1 0')
    step('import_ref 2 0')
    step('import_ref 0 1')
    step('bind_import 2 2', (2,))
    step('bind_import 2 1', (1, 2))
    step('bind_import 0 1', (1, 2))
    step('drop_export 0', (1,), (1, 2))
    step('drop_import 1', (1,), (2,))
    step('drop_import 2', (1,))
    step('drop_export 1', revoked=(0,))
    step('drop_import 0')


def foreign_rebind(command, state, window, result, snapshot):
    """The fixture completes a wl_display round trip before acknowledging each command."""
    steps = result['foreign_rebind'] = []
    parent_id = window(0)['id']
    command('create 3 -1 1')
    # A mapped buffer can precede workspace admission. Only an admitted
    # modal may block its parent. Wait before the first import, never after it.
    child_id = wait(lambda: (child := window(3)) and child['visible'] and child['modal_hint']
                    and child['id'], 'local modal enters the desktop')
    command('export 0')
    token = wait(lambda: state()['windows'][0]['handle'], 'local parent exports its own surface')

    def check(label, attached):
        frame = snapshot()
        parent, child = window(0, frame), window(3, frame)
        steps.append(dict(step=label, sequence=state()['sequence'], parent=parent['id'],
                          child=child['id'], relation=child['parent'], blocked=parent['blocked_by'],
                          revision=frame['revision'], visible=child['visible']))
        assert parent['visible'] and child['visible'], steps[-1]
        assert parent['id'] == parent_id and child['id'] == child_id and child['modal_hint']
        assert child['parent'] == (parent_id if attached else None), steps[-1]
        assert parent['blocked_by'] == (child_id if attached else None), steps[-1]
        # Check both roles from that same revision, including the unparented modal.
        for row in (parent, child):
            assert row['can_tile'] is (not attached), row
            if attached:
                assert row['can_center'] is False, row

    command(f'import 3 {token}')
    check('import', True)
    command('parent 3 -1')
    check('clear', False)
    command('parent 3 0')
    check('native', True)
    command('drop_import 3')
    check('retire_obsolete_import', True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--foreign-parent', action='store_true', help='exercise exports across two real clients')
    parser.add_argument('--foreign-lifecycle', action='store_true',
                        help='check independent export, import and parent lifetimes on the admitted guest')
    parser.add_argument('--foreign-rebind', action='store_true',
                        help='also verify a later native parent survives release of an old import')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.foreign_lifecycle and not args.foreign_parent:
        parser.error('--foreign-lifecycle requires --foreign-parent')
    if args.foreign_rebind and not args.foreign_parent:
        parser.error('--foreign-rebind requires --foreign-parent')
    run = ROOT / '.local/verification' / f"modal-protocol-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    temporary = tempfile.TemporaryDirectory(prefix='build-'+run.name, dir=ROOT/'.local')
    build = Path(temporary.name)
    result = {'scope': 'real xdg-dialog-v1 with an unfiltered native shm client',
              'remote_input': args.remote_input, 'foreign_parent': args.foreign_parent, 'checks': []}
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    host_identities = [path_identity(path) for path in references]
    process = fixture = session = None
    sources = [ROOT / 'tests/clients/modal_protocol.c', Path(__file__)]
    try:
        binary, protocol_hashes = build_fixture(build)
        sources.extend(ROOT/path for path in protocol_hashes)
        result['client_sha256'] = hashlib.sha256(binary.read_bytes()).hexdigest()
        flags = ['--with-remote'] if args.remote_input else []
        if args.foreign_parent:
            flags.append('--with-portal')
        launcher = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
        bundle = None
        if args.installed_bundle:
            store, name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle = releases.validate(name)
            launcher = ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                        'launch', '--bundle', name, '--']
            result['bundle_commit'] = bundle['commit']
        process = subprocess.Popen([*launcher, '--with-demo', '--output-dir', str(run), *flags],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=verifier_session_env(), start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run / 'session.json').exists()
        wait(ready, 'session', 30)
        session = json.loads((run / 'session.json').read_text())
        result['compositor_build'] = session['compositor_build']
        if bundle:
            executable = Path(f"/proc/{session['compositor_pid']}/exe").resolve(strict=True)
            assert executable == product/'target'/bundle['profile']/'luma-compositor'
            assert hashlib.sha256(executable.read_bytes()).hexdigest() == session['compositor_build']['sha256']
        # The session manifest precedes the independently launched demo's first
        # buffer. Finish setup before asserting focus transitions in this client.
        with ControlClient(session['runtime']) as control:
            wait(lambda: any(w['title'] == 'Luma Notes' and w['buffer'] and w['buffer']['width']
                             for w in control.state()['state']['windows']), 'demo mapped before focus scenario')
        with (run / 'client.log').open('wb') as log:
            fixture_environment = dict(os.environ, XDG_RUNTIME_DIR=session['runtime'],
                WAYLAND_DISPLAY=session['wayland_display'], LUMA_MODAL_PROTOCOL_LOG=str(run / 'client.json'))
            if os.environ.get('LUMA_MODAL_PROTOCOL_DEBUG'):
                fixture_environment['WAYLAND_DEBUG'] = 'client'
            fixture = subprocess.Popen([str(binary)], env=fixture_environment,
                stdin=subprocess.PIPE, stdout=log, stderr=log, start_new_session=True)
        sequence = 0
        def state():
            return json.loads((run / 'client.json').read_text())
        def command(line):
            nonlocal sequence
            sequence += 1
            fixture.stdin.write((line + '\n').encode()); fixture.stdin.flush()
            wait(lambda: state()['sequence'] == sequence, 'protocol command ' + line)
        def record(name, **details):
            result['checks'].append({'name': name, 'passed': True, **details})
            print(name, flush=True)
        with ControlClient(session['runtime']) as control, ExitStack() as input_stack:
            remote = RemoteInput(session, run, control) if args.remote_input else None
            if remote:
                input_stack.callback(remote.close, control)

            def ev(*events):
                if remote:
                    remote.input(*events)
                else:
                    subprocess.run(['xdotool', *map(str, events)], env=dict(os.environ, DISPLAY=session['display'],
                        XAUTHORITY=session['xauthority']), check=True, capture_output=True, timeout=5)

            def window(index):
                return next((w for w in control.state()['state']['windows'] if w['title'] == f'Luma Protocol {index}'
                             and w['buffer'] and w['buffer']['width']), None)

            def dock_activate(window_id, expected=None):
                return activate_window_menu(control, run, window_id, ev, expected_window_id=expected)

            def activate(index, target=None):
                expected = index if target is None else target
                dock_activate(window(index)['id'], window(expected)['id'])
                wait(lambda: state()['keyboard'] == expected and window(expected)['active'], 'protocol keyboard focus')

            def switch_application(window_id):
                def selection():
                    switcher = control.state()['state']['switcher']
                    return switcher if switcher['active'] and switcher['selected'] else None

                ev('keydown', 'Super_L', 'key', 'Tab')
                try:
                    preview = wait(selection, 'global switcher preview')
                    entries = {entry['window']: entry['id'] for entry in preview['entries']}
                    assert window_id in entries, 'switcher has the exact independent application'
                    for _ in entries:
                        previous = preview['selected']
                        if previous == entries[window_id]:
                            break
                        ev('key', 'Tab')
                        preview = wait(lambda: (s if (s := selection()) and s['selected'] != previous else None),
                                       'real switcher selection advances')
                    assert preview['selected'] == entries[window_id]
                finally:
                    ev('keyup', 'Super_L')
                wait(lambda: any(w['id'] == window_id and w['active']
                                 for w in control.state()['state']['windows']), 'confirmed switcher focus')

            def press(index, count):
                ev('key', 'a')
                wait(lambda: state()['windows'][index]['keys'] == count, 'unfiltered client key')
            def click(index):
                w = window(index)
                ev('mousemove', w['x'] + 16, w['y'] + 16, 'click', 1)

            def system_keys():
                return control.request('metrics')['system_keys']

            def dock_keyboard():
                return control.state()['state']['dock_keyboard']

            @contextmanager
            def held_super():
                ev('keydown', 'Super_L')
                try:
                    wait(lambda: system_keys()['pending_prefix'] == 1, 'real Super prefix still buffered')
                    yield
                finally:
                    ev('keyup', 'Super_L')
                    wait(lambda: not system_keys()['physical_keys'], 'real Super release processed')

            def modal_handoff():
                command('create 3 0 1')
                wait(lambda: window(3) and window(3)['active'] and state()['keyboard'] == 3,
                     'new modal takes keyboard focus between the shortcut edges')
                return system_keys()

            def key_counts():
                command('sync')
                return [(w['keys'], w['key_releases']) for w in state()['windows']]

            def dock_ready():
                path = run/'shell-state.json'
                if not path.is_file() or not json.loads(path.read_text()).get('application_service_ready'):
                    return False
                presented = control.request('metrics')['presented_windows']
                return any(w['shell_panel'] == 'dock' and w['id'] in presented
                           for w in control.state()['state']['windows'])

            wait(lambda: window(0), 'protocol parent')
            wait(dock_ready, 'the Dock registers and presents its first frame')
            if not remote:
                ev('windowfocus', '--sync', session['host_window'])
                wait(lambda: control.request('metrics')['native_host_keys']['focused'], 'actual host keyboard focus')
            if args.foreign_parent:
                command('create 3 -1 0')
                parent_id = wait(lambda: window(3), 'raw toplevel for export')['id']
                activate(3)
                command('export 3')
                token = wait(lambda: state()['windows'][3]['handle'], 'actual Wayland export handle')
                close_path, probe_state = run/'modeless-close', run/'modeless-probe.json'
                options = run/'modeless-options.json'
                options.write_text(json.dumps({'modal': False}))
                with (run/'modeless-probe.log').open('wb') as log:
                    probe = subprocess.Popen([sys.executable, str(ROOT/'scripts/portal_probe.py'),
                        '--parent-window', 'wayland:'+token, '--options', str(options),
                        '--state', str(probe_state), '--close-file', str(close_path)],
                        env=dict(os.environ, DBUS_SESSION_BUS_ADDRESS=session['dbus_address']), stdout=log,
                        stderr=subprocess.STDOUT)
                try:
                    def chooser():
                        return next((row for row in control.state()['state']['windows']
                                     if row['app_id'] == 'org.luma.FileChooser' and row['mapped']), None)

                    window_id = wait(lambda: (child := chooser()) and child['parent'] == parent_id and child['id'],
                                     'modeless portal request attaches to the real exported parent')
                    assert not chooser()['modal_hint'] and window(3)['blocked_by'] is None
                    result['modeless_portal'] = dict(parent=parent_id, child=window_id)
                    close_path.touch()
                    assert probe.wait(timeout=10) == 0 and json.loads(probe_state.read_bytes())['closed']
                    wait(lambda: not chooser(), 'the original modeless portal request retires')
                    record('a public modeless FileChooser request attaches without blocking its exported parent')
                finally:
                    if probe.poll() is None:
                        probe.terminate()
                        probe.wait(timeout=5)
                guest_status = run/'foreign-guest.json'
                environment = dict(fixture_environment, LUMA_MODAL_PROTOCOL_LOG=str(guest_status),
                                   LUMA_MODAL_PROTOCOL_TITLE='Luma Foreign Guest')
                with (run/'foreign-guest.log').open('wb') as log:
                    guest = subprocess.Popen([str(binary)], env=environment, stdin=subprocess.PIPE,
                                             stdout=log, stderr=log, start_new_session=True)
                try:
                    guest_sequence = 0

                    def guest_state():
                        return json.loads(guest_status.read_text())

                    def guest_command(line):
                        nonlocal guest_sequence
                        guest_sequence += 1
                        guest.stdin.write((line+'\n').encode())
                        guest.stdin.flush()
                        wait(lambda: guest_state()['sequence'] == guest_sequence, 'foreign guest command '+line.split()[0])

                    def guest_window(index, frame=None):
                        rows = (control.state() if frame is None else frame)['state']['windows']
                        return next((row for row in rows
                                     if row['pid'] == guest.pid and row['title'] == f'Luma Foreign Guest {index}'
                                     and row['mapped']), None)

                    root = wait(lambda: guest_status.exists() and guest_window(0), 'second Wayland client maps')
                    dock_activate(root['id'])
                    wait(lambda: guest_window(0)['active'] and guest_state()['keyboard'] == 0,
                         'real input admits the guest connection')
                    activate(3)
                    for index in (1, 2):
                        guest_command(f'create {index} -1 1')
                        wait(lambda: guest_window(index), 'raw guest dialog maps')
                        guest_command(f'import {index} {token}')
                    wait(lambda: all(guest_window(index)['parent'] == parent_id for index in (1, 2)),
                         'both foreign children attach to the exported parent')
                    wait(lambda: window(3)['blocked_by'] in {guest_window(index)['id'] for index in (1, 2)},
                         'a modal child blocks the exported parent')
                    assert guest_window(0)['blocked_by'] is None
                    record('one live export attaches two modal children across separate Wayland clients')

                    guest_command('drop_import 1')
                    wait(lambda: guest_window(1)['parent'] is None
                         and guest_window(2)['parent'] == parent_id
                         and window(3)['blocked_by'] == guest_window(2)['id'],
                         'only the destroyed import stops blocking the parent')
                    guest_command(f'import 1 {token}')
                    assert guest_window(1)['parent'] == parent_id
                    record('destroying one import leaves the other modal child and its parent relation active')

                    command('destroy 3')
                    wait(lambda: all(guest_state()['windows'][index]['revoked'] for index in (1, 2)),
                         'destroying the original toplevel revokes both imports')
                    assert all(guest_window(index)['parent'] is None for index in (1, 2))
                    guest_command(f'import 0 {token}')
                    assert guest_state()['windows'][0]['revoked'] and guest_window(0)['parent'] is None
                    record('destroying the exported toplevel detaches both children and a stale handle cannot attach a third')
                    if args.foreign_lifecycle:
                        foreign_lifecycle(guest_command, guest_state, guest_window, result, control.state)
                        record('repeated, shared and idle foreign bindings retire only their own relations')
                    if args.foreign_rebind:
                        foreign_rebind(guest_command, guest_state, guest_window, result, control.state)
                        record('a newer native parent survives destruction of an obsolete local import')
                except Exception:
                    result['foreign_failure_windows'] = [row for row in control.state()['state']['windows']
                                                         if row['pid'] in (fixture.pid, guest.pid)]
                    raise
                finally:
                    if guest.poll() is None:
                        guest.terminate()
                    guest.wait(timeout=5)
                    wait(lambda: not any(row['pid'] == guest.pid for row in control.state()['state']['windows']),
                         'guest Wayland connection retires')
            command('create 1 -1 0')
            wait(lambda: window(1), 'other root')
            activate(0)
            command('create 2 0 1')
            wait(lambda: window(2) and window(2)['active'] and state()['keyboard'] == 2,
                 'first modal maps and receives keyboard focus')
            activate(0, 2)
            press(2, 1)
            click(0)
            press(2, 2)
            assert state()['windows'][0]['keys'] == state()['windows'][0]['presses'] == 0
            assert state()['windows'][2]['presses'] == 0
            record('raw parent receives no key or pointer press while its modal child receives keys')

            activate(1)
            press(1, 1)
            click(1)
            wait(lambda: state()['windows'][1]['presses'] == state()['windows'][1]['releases'] == 1, 'independent pointer pair')
            record('unrelated toplevel receives both keyboard and paired pointer events')

            command('parent 2 -1')
            wait(lambda: window(2)['parent'] is None, 'parent removed')
            activate(0)
            press(0, 1)
            assert window(0)['blocked_by'] is None and window(2)['modal_hint']
            record('live parent removal releases blocking even while the dialog keeps its modal hint')

            command('parent 2 1')
            assert state()['keyboard'] == 0
            activate(1, 2)
            assert window(2)['parent'] == window(1)['id'] and window(0)['blocked_by'] is None
            record('live reparenting blocks only the new parent without taking unrelated focus')

            command('modal 2 0')
            assert not window(2)['modal_hint'] and window(1)['blocked_by'] is None
            activate(1)
            press(1, 2)
            command('modal 2 1')
            wait(lambda: state()['keyboard'] == 2, 'new hint redirects active parent')
            press(2, 3)
            record('unset and set modal update the active parent without remapping surfaces')

            command('drop_hint 2')
            activate(1)
            assert not window(2)['modal_hint'] and window(1)['blocked_by'] is None
            press(1, 3)
            record('destroying the dialog protocol object releases its effects while the window survives')

            command('parent 2 0')
            activate(2)
            identities = [window(i)['id'] for i in [0, 2]]
            command('minimize 2')
            wait(lambda: all(window(i)['minimized'] and not window(i)['visible'] for i in [0, 2])
                 and state()['keyboard'] == 1, 'transient group minimized')
            wait(lambda: not set(identities).intersection(control.request('metrics')['presented_windows']), 'group leaves render set')
            before = state()['windows'][2]['keys']
            press(1, state()['windows'][1]['keys'] + 1)
            assert state()['windows'][2]['keys'] == before
            assert all(window(i)['mapped'] and window(i)['buffer']['width'] for i in [0, 2])
            record('minimizing a transient hides its group while retaining mapped roles and routing keys elsewhere')

            command('create 3 2 1')
            wait(lambda: window(3) and window(3)['minimized'], 'new dialog of minimized parent')
            assert window(3)['parent'] == window(2)['id'] and state()['keyboard'] == 1
            command('minimize 0')
            assert state()['keyboard'] == 1 and all(window(i)['minimized'] for i in (0, 2, 3))
            record('a newly mapped dialog joins its minimized parent without taking focus; repeat minimize is idempotent')

            activate(2, 3)
            assert all(window(i)['visible'] and not window(i)['minimized'] for i in [0, 2, 3])
            assert [window(i)['id'] for i in [0, 2]] == identities
            press(3, state()['windows'][3]['keys'] + 1)
            command('destroy 3')
            activate(0)
            stack = [w['id'] for w in control.state()['state']['windows'] if w['visible']]
            assert stack.index(window(0)['id']) < stack.index(window(2)['id'])
            record('restoring preserves IDs, resolves modal focus and keeps non-modal children above their parent')

            command('minimize 0')
            command('hide 2')
            wait(lambda: window(2) is None, 'client unmap while minimized')
            activate(0)
            assert window(2) is None
            command('show 2 0 0')
            wait(lambda: window(2) and window(2)['active'], 'client remaps after minimized unmap')
            assert window(2)['id'] == identities[1] and not window(2)['minimized']
            command('create 3 -1 0')
            wait(lambda: window(3), 'temporary minimize target')
            temporary_id = window(3)['id']
            command('minimize 3'); command('destroy 3')
            assert all(w['id'] != temporary_id for w in control.state()['state']['windows'])
            record('client unmap and destruction while minimized remove the restore entry without resurrecting a window')

            command('parent 2 0')
            activate(2)
            hidden_id = window(2)['id']
            command('hide 2')
            wait(lambda: window(2) is None, 'null buffer is not visible')
            wait(lambda: state()['keyboard'] == 0 and window(0)['active'], 'unmapped dialog returns focus to parent')
            before = state()['windows'][2]['keys']
            press(0, 2)
            assert state()['windows'][2]['keys'] == before
            popup, menu, _ = open_window_menu(control, run, window(0)['id'], ev)
            assert all(item['window'] != str(hidden_id) for item in menu['items'])
            ev('key', 'Escape')
            wait(lambda: popup() is None, 'window menu closes before leaving Dock navigation')
            ev('key', 'Escape')
            wait(lambda: state()['keyboard'] == 0, 'Dock dismissal returns focus to the mapped parent')
            hidden = next(w for w in control.state()['state']['windows'] if w['id'] == hidden_id)
            assert not hidden['mapped'] and not hidden['active'] and not hidden['modal_hint']
            assert hidden['title'] == hidden['app_id'] == '' and hidden['parent'] is None
            configures = state()['windows'][2]['configures']
            command('sync')
            assert state()['windows'][2]['configures'] == configures
            command('show 2 0 1')
            wait(lambda: window(2) and state()['keyboard'] == 2, 'empty commit then configure remaps dialog')
            assert window(2)['id'] == hidden_id
            record('null-buffer unmap restores parent input, removes the Dock item and remaps the same window identity',
                   hidden=hidden, remapped_id=window(2)['id'])

            for cycle in range(6):
                command('hide 2')
                wait(lambda: state()['keyboard'] == 0, 'cycle unmap focus')
                press(0, state()['windows'][0]['keys'] + 1)
                command(f'show 2 0 {cycle % 2}')
                wait(lambda: window(2) and state()['keyboard'] == 2, 'cycle remap focus')
                assert window(2)['id'] == hidden_id and window(2)['mapped']
                assert window(2)['modal_hint'] == bool(cycle % 2)
                press(2, state()['windows'][2]['keys'] + 1)
            activate(1)
            command('hide 2')
            assert state()['keyboard'] == 1 and window(1)['active']
            command('show 2 0 1')
            wait(lambda: window(2), 'background remap')
            assert state()['keyboard'] == 1 and window(1)['active']
            press(1, state()['windows'][1]['keys'] + 1)
            record('six remap cycles preserve identity and input; background hide and remap preserve unrelated focus', cycles=6)

            activate(0, 2)
            command('create 3 2 1')
            wait(lambda: window(3) and state()['keyboard'] == 3, 'nested modal before parent unmap')
            command('hide 2')
            assert window(3)['parent'] == window(0)['id'] and state()['keyboard'] == 3
            activate(0, 3)
            command('show 2 0 0')
            wait(lambda: window(2), 'middle parent remapped')
            assert window(3)['parent'] == window(0)['id']
            command('hide 0')
            assert window(2)['parent'] is None and window(3)['parent'] is None
            assert state()['keyboard'] == 3
            command('parent 3 0')
            assert window(3)['parent'] is None
            command('show 0 -1 0')
            wait(lambda: window(0), 'root remapped')
            assert window(3)['parent'] is None and window(2)['parent'] is None
            activate(0)
            press(0, state()['windows'][0]['keys'] + 1)
            command('destroy 3')
            record('unmapped parents transfer children to mapped ancestors and remapping never revives old relations')

            command('parent 2 0')
            for operation in ['click', 'move', 'resize']:
                activate(2)
                w = window(2)
                pressed = state()['windows'][2]['presses']
                ev('mousemove', w['x'] + 16, w['y'] + 16, 'mousedown', 1)
                wait(lambda: state()['windows'][2]['presses'] == pressed + 1, 'real press before ' + operation)
                if operation != 'click':
                    command(operation + ' 2')
                    wait(lambda: state()['pointer'] == -1, 'interactive grab starts')
                    if operation == 'resize':
                        wait(lambda: state()['windows'][2]['resizing'], 'client observes resize state')
                        count = state()['windows'][2]['configures']
                        ev('mousemove', w['x'] + 36, w['y'] + 26)
                        wait(lambda: state()['windows'][2]['configures'] > count, 'resize motion configures client')
                    else:
                        ev('mousemove', w['x'] + 36, w['y'] + 26)
                        wait(lambda: window(2)['x'] == w['x'] + 20, 'move actually changes position')
                command('hide 2')
                wait(lambda: window(2) is None and state()['keyboard'] == 0, 'hide during ' + operation)
                command('show 2 0 0')
                wait(lambda: window(2), 'remap before button release')
                remapped = window(2)
                assert not state()['windows'][2]['resizing']
                parent = window(0)
                old_parent = state()['windows'][0].copy()
                ev('mousemove', parent['x'] + 16, parent['y'] + 16, 'mouseup', 1)
                click(0)
                wait(lambda: state()['windows'][0]['presses'] == old_parent['presses'] + 1
                     and state()['windows'][0]['releases'] >= old_parent['releases'] + 1, 'fresh paired click')
                assert state()['windows'][0]['releases'] == old_parent['releases'] + 1
                assert (window(2)['x'], window(2)['y']) == (remapped['x'], remapped['y'])
                assert not control.request('metrics')['pointer_grabbed']
                assert control.request('metrics')['pointer_buttons_pressed'] == 0
                record(operation + ' cancelled on unmap; remap before release does not resume or leak a release',
                       stable_location=[remapped['x'], remapped['y']], pointer_buttons_pressed=0, pointer_grabbed=False)

            # Destroy a role while its live move request is still holding BTN_LEFT.
            activate(1)
            w = window(1); destroyed_id = w['id']
            pressed = state()['windows'][1]['presses']
            ev('mousemove', w['x'] + 16, w['y'] + 16, 'mousedown', 1)
            wait(lambda: state()['windows'][1]['presses'] == pressed + 1, 'press before role destruction')
            command('move 1')
            wait(lambda: state()['pointer'] == -1, 'destroyed move starts')
            command('destroy 1')
            ev('mousemove', 60, 60, 'mouseup', 1)
            activate(0)
            click(0)
            press(0, state()['windows'][0]['keys'] + 1)
            assert all(w['id'] != destroyed_id for w in control.state()['state']['windows'])
            assert not control.request('metrics')['pointer_grabbed']
            record('destroying a dragged role cannot reinsert a ghost window; subsequent pointer and keys work')

            command('hide 2')
            assert state()['keyboard'] == 0

            activate(0)
            floating = {k:window(0)[k] for k in ['x','y','width','height']}
            command('hold 0');command('fullscreen 0');command('unfullscreen 0')
            assert not window(0)['fullscreen'] and window(0)['layout_pending']
            command('ack_first 0')
            wait(lambda:window(0)['fullscreen'],'older full configure actually committed')
            assert window(0)['layout_pending']
            assert [window(0)['x'],window(0)['y']] == [(1280-floating['width'])//2,(800-floating['height'])//2], window(0)
            command('ack_latest 0')
            wait(lambda:not window(0)['fullscreen'] and not window(0)['layout_pending'],'latest floating configure committed')
            assert {k:window(0)[k] for k in floating} == floating
            record('an older committed fullscreen configure gets correct geometry while the newer exit request stays pending')
            command('fullscreen 0')
            wait(lambda: window(0)['fullscreen'] and not window(0)['layout_pending'], 'raw fullscreen commit')
            assert [window(0)['x'],window(0)['y']] == [(1280-floating['width'])//2,(800-floating['height'])//2]
            wait(lambda: set(control.request('metrics')['presented_windows']) == {window(0)['id']}, 'isolated raw fullscreen')
            command('alpha 0 1')
            def alpha_frame():
                image = capture(session['display'], session['xauthority'], run/'fullscreen-alpha.png', session['host_window'])
                w=window(0)
                return image.getpixel((w['x']+10,w['y']+10)) == (16,32,48) and image
            image=wait(alpha_frame,'transparent fullscreen blends with black only')
            assert image.getpixel((640,740)) == (0,0,0) and image.getpixel((10,10)) == (0,0,0)
            count=state()['windows'][0]['keys']
            ev('mousemove',640,740,'click',1);ev('key','x');command('sync')
            assert state()['keyboard'] == -1 and state()['windows'][0]['keys'] == count
            assert window(0)['fullscreen'] and not any(w['active'] for w in control.state()['state']['windows'])
            record('undersized alpha fullscreen is centered on black; hidden Dock receives no pointer or keyboard input')

            note=next(w for w in control.state()['state']['windows'] if w['title']=='Luma Notes')
            switch_application(note['id'])
            wait(lambda:any(w['role']=='shell' and w['visible'] for w in control.state()['state']['windows']), 'another app reveals desktop')
            assert window(0)['fullscreen']
            activate(0)
            command('create 3 0 1');wait(lambda: window(3) and state()['keyboard']==3,'modal within fullscreen')
            wait(lambda: set(control.request('metrics')['presented_windows'])=={window(0)['id'],window(3)['id']}, 'fullscreen transient scene')
            press(3,state()['windows'][3]['keys']+1)
            command('destroy 3');wait(lambda:state()['keyboard']==0,'fullscreen parent after modal destruction')
            record('fullscreen transient receives real input; unrelated activation reveals desktop and reactivation restores fullscreen')

            command('alpha 0 0');command('unfullscreen 0')
            wait(lambda:not window(0)['fullscreen'] and not window(0)['layout_pending'], 'raw fullscreen exit')
            assert {k:window(0)[k] for k in floating} == floating
            command('fullscreen 0');wait(lambda:window(0)['fullscreen'],'fullscreen before unmap')
            root_id = window(0)['id']
            command('hide 0');wait(lambda:not window(0),'fullscreen client unmap')
            command('show 0 -1 0');wait(lambda:window(0), 'remapped floating role')
            assert window(0)['id'] == root_id
            assert not window(0)['fullscreen'] and not window(0)['maximized'] and not window(0)['active']
            assert next(w for w in control.state()['state']['windows'] if w['id'] == note['id'])['active']
            activate(0)
            press(0, state()['windows'][0]['keys'] + 1)
            record('fullscreen exit restores geometry; the remapped floating role leaves Notes focused until explicit activation')

            count = key_counts()
            generation = dock_keyboard()['generation']
            with held_super():
                crossed = modal_handoff()
                ev('key', 'F6')
            result['dock_prefix_after_modal'] = crossed
            def entered_dock():
                dock = dock_keyboard()
                shell = json.loads((run/'shell-state.json').read_text())
                notice = shell['dock_entry']['last'] or {}
                return (dock['active'] and int(dock['generation']) == int(generation) + 1
                        and dock['return_window'] == window(3)['id'] and shell['shell_root_focused']
                        and notice.get('entry_generation') == dock['generation'])
            wait(entered_dock, 'Super+F6 survives the verified modal handoff')
            ev('key', 'Escape')
            wait(lambda: window(3)['active'] and state()['keyboard'] == 3, 'Dock returns to the new modal')
            assert key_counts() == count, 'shortcut edges must stay outside both client surfaces'
            press(3, count[3][0] + 1)
            command('destroy 3')
            wait(lambda: state()['keyboard'] == 0, 'closing modal returns to original parent')
            record('fresh Super+F6 across a modal handoff opens the real Dock and restores focus to the modal',
                   keys_after_handoff=crossed)

            count = key_counts()
            with held_super():
                modal_handoff()
                ev('key', 'z')
            assert key_counts() == count, 'an ordinary chord must not move to the modal'
            press(3, count[3][0] + 1)
            command('destroy 3')
            wait(lambda: state()['keyboard'] == 0, 'ordinary chord cancellation leaves no held input')
            record('an ordinary chord split by modal focus delivers neither presses nor releases to the client')

            count = key_counts()
            with held_super():
                modal_handoff()
                ev('key', 'Tab')
                wait(lambda: control.state()['state']['switcher']['active'], 'real global switcher opens')
                ev('key', 'Escape')
                wait(lambda: not control.state()['state']['switcher']['active'], 'cancel the actual switcher')
            assert state()['keyboard'] == 3 and key_counts() == count
            command('destroy 3')
            wait(lambda: state()['keyboard'] == 0, 'modal closes after switcher cancellation')
            record('fresh Super+Tab across modal focus still enters the switcher without delivering client keys')

            generation = dock_keyboard()['generation']
            with held_super():
                command('hide 0')
                wait(lambda: any(w['id'] == note['id'] and w['active']
                                 for w in control.state()['state']['windows']), 'unrelated Notes takes focus')
                assert system_keys()['pending_prefix'] == 0
                ev('key', 'F6')
            assert dock_keyboard()['generation'] == generation and not dock_keyboard()['active']
            command('show 0 -1 0')
            wait(lambda: window(0), 'original client remaps for remaining checks')
            activate(0)
            record('focus fallback to a different application still cancels the unfinished shortcut')

            if remote:
                generation = dock_keyboard()['generation']
                ev('keydown', 'Super_L')
                wait(lambda: system_keys()['pending_prefix'] == 1, 'old lease has a buffered Super press')
                crossed = modal_handoff()
                assert crossed['shortcut_only_prefix']
                terminal = remote.close(control)
                assert terminal['phase'] == 'fenced'
                assert system_keys()['pending_prefix'] == 0 and system_keys()['physical_keys'] == 0
                retired_lease = remote.lease
                remote = RemoteInput(session, run, control)
                input_stack.callback(remote.close, control)
                assert remote.lease != retired_lease
                wait(lambda: window(3)['active'] and state()['keyboard'] == 3, 'new lease resumes the modal')
                before = state()['windows'][3]['keys']
                ev('key', 'F6')
                wait(lambda: state()['windows'][3]['keys'] == before + 1, 'new unmodified F6 reaches the modal')
                assert dock_keyboard()['generation'] == generation
                with held_super():
                    ev('key', 'F6')
                wait(entered_dock, 'fresh chord from the replacement lease enters Dock')
                ev('key', 'Escape')
                wait(lambda: state()['keyboard'] == 3, 'replacement lease restores focus to its modal')
                command('destroy 3')
                wait(lambda: state()['keyboard'] == 0, 'original parent keeps input after lease replacement')
                record('retiring a real RFB lease drops its modal prefix and the replacement requires a fresh chord')

            command('create 3 0 1')
            wait(lambda: window(3), 'second modal')
            activate(0, 3)
            fixture.stdin.write(b'parent 0 3\n'); fixture.stdin.flush()
            fixture.wait(timeout=5)
            assert fixture.returncode != 0
            assert 'invalid parent' in (run / 'client.log').read_text().lower()
            wait(lambda: not any(w['pid'] == fixture.pid for w in control.state()['state']['windows']), 'invalid client removed')
            note = next(w for w in control.state()['state']['windows'] if w['title'] == 'Luma Notes')
            dock_activate(note['id'])
            ev('mousemove', note['x'] + 100, note['y'] + 180, 'click', 1)
            ev('type', '--clearmodifiers', 'after-invalid-parent')
            note_text = run / 'input.txt'
            wait(lambda: note_text.is_file() and note_text.read_text() == 'after-invalid-parent', 'surviving input')
            record('cyclic parent request disconnects only the invalid client and leaves another app usable')
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
        if session:
            try:
                with ControlClient(session['runtime']) as control:
                    snapshot = control.state()['state']
                    result['failure_windows'] = snapshot['windows']
                    result['failure_dock_keyboard'] = snapshot['dock_keyboard']
                    result['failure_metrics'] = control.request('metrics')
            except Exception as snapshot_error:
                result['failure_snapshot_error'] = str(snapshot_error)
            if (run / 'client.json').exists():
                result['failure_client'] = json.loads((run / 'client.json').read_text())
    finally:
        if fixture and fixture.poll() is None:
            fixture.terminate(); fixture.wait(timeout=5)
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            process.communicate(timeout=20)
        temporary.cleanup()
        if session:
            result['cleanup'] = not Path(session['runtime']).exists() and all(not Path(f'/proc/{pid}').exists() for pid in
                [session['session_pid'], session['compositor_pid'], session['shell_pid'], session['demo_pid'],
                 *([fixture.pid] if fixture else [])])
            result['host_display_preserved'] = [path_identity(path) for path in references] == host_identities
            result['passed'] = result.get('passed', False) and result['cleanup'] and result['host_display_preserved']
        sources += [ROOT / 'shell/main.py', ROOT / 'scripts/validation_dock.py', ROOT / 'scripts/validation_remote.py',
                    ROOT / 'dependencies/smithay/source.json', ROOT / 'dependencies/smithay/0001-x11-modal-state.patch',
                    ROOT / 'dependencies/smithay/0045-track-foreign-toplevel-children.patch']
        if args.foreign_parent:
            sources += [ROOT/'files/chooser.py', ROOT/'scripts/portal_backend.py', ROOT/'scripts/portal_probe.py']
        sources += sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs'))
        result['source_sha256'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(run, flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'protocol validation or cleanup failed'))


if __name__ == '__main__':
    main()
