#!/usr/bin/env python3
"""Open the actual containing directory in Files from an original portal FD."""
import argparse
import asyncio
from contextlib import contextmanager, ExitStack, suppress
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import shlex
import signal
import tempfile
from uuid import uuid4

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from document_portal_validation import SandboxValidation, enter_namespace, reap_adopted
from releasectl import Releases
from validation import path_identity, portal_launch_is_queued, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
PORTAL = runpy.run_path(str(ROOT/'scripts/verify-screenshot-portal.py'))
HELPERS = PORTAL['HELPERS']
DOCUMENTS = 'org.freedesktop.portal.Documents'
DOC_PATH = '/org/freedesktop/portal/documents'
FILE_MANAGER = 'org.freedesktop.FileManager1'
FILE_MANAGER_PATH = '/org/freedesktop/FileManager1'
LOCKDOWN = 'org.freedesktop.impl.portal.Lockdown'
PROPERTIES = 'org.freedesktop.DBus.Properties'
HANDLERS_DISABLED = 'disable-application-handlers'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@contextmanager
def paused_process(pid):
    with os.fdopen(os.pidfd_open(pid), 'rb') as process:
        signal.pidfd_send_signal(process.fileno(), signal.SIGSTOP)
        try:
            wait(lambda: Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].startswith('T '),
                 'the private session process is stopped', 3)
            yield process.fileno()
        finally:
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(process.fileno(), signal.SIGCONT)


async def verify_lockdown(desk, bus, caller, path, commands, record, *, sandbox=None, scoped_path=None):
    Message, Kind, Variant = (PORTAL[name] for name in ('Message', 'MessageType', 'Variant'))
    changed = asyncio.Event()
    notices = []

    def observe(message):
        if (message.message_type == Kind.SIGNAL and message.interface == PROPERTIES
                and message.path == PORTAL['OBJECT'] and message.member == 'PropertiesChanged'):
            interface, values, _ = message.body
            if interface == LOCKDOWN and HANDLERS_DISABLED in values:
                notices.append(values[HANDLERS_DISABLED].value)
                changed.set()
        return False

    async def read_state():
        value, = await caller.call(PORTAL['BACKEND'], PORTAL['OBJECT'], PROPERTIES, 'Get',
                                   'ss', [LOCKDOWN, HANDLERS_DISABLED])
        return value.value

    async def await_change(expected):
        async with asyncio.timeout(6):
            while not notices or notices[-1] is not expected:
                await changed.wait()
                changed.clear()
        assert await read_state() is expected

    async def open_item(descriptor, method, token):
        return await asyncio.wait_for(bus.call(Message(
            destination=PORTAL['FRONTEND'], path=PORTAL['OBJECT'],
            interface='org.freedesktop.portal.OpenURI', member=method,
            signature='sha{sv}', body=['', 0, {'handle_token': Variant('s', token)}],
            unix_fds=[descriptor])), 6)

    async def lock_and_check(descriptor):
        desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        wait(lambda: desk.control.request('metrics')['session_lock'] == 'locked', 'the real locker confirms')
        await await_change(True)
        for method in ('OpenDirectory', 'OpenFile'):
            reply = await open_item(descriptor, method, 'locked_'+method)
            assert (reply.message_type == Kind.ERROR
                    and reply.error_name == 'org.freedesktop.portal.Error.NotAllowed'), reply.body
        await caller.call(PORTAL['FRONTEND'], PORTAL['OBJECT'], 'org.freedesktop.portal.OpenURI',
                          'OpenURI', 'ssa{sv}', ['', 'luma-validation:locked', {}],
                          error='org.freedesktop.portal.Error.NotAllowed')
        assert not desk.window('org.luma.Files')
        record('the original frontend rejects OpenDirectory, OpenFile, and OpenURI during the confirmed lock')
        if sandbox:
            sequence = sandbox.a.send('open-directory', path=str(scoped_path))
            denied = sandbox.event(sandbox.a, 'request-error', sequence)
            assert denied['error'] == 'org.freedesktop.portal.Error.NotAllowed', denied
            record('the same lock rejects the real Flatpak caller with an existing document grant')

    async def unlock():
        (commands/'draw').touch()
        wait(lambda: (commands/'keyboard').is_file(), 'the locker receives keyboard focus')
        desk.send('key', 'a', 'Return')
        wait(lambda: desk.control.request('metrics')['session_lock'] == 'unlocked', 'the locker approves unlock')
        await await_change(False)
        assert notices == [True, False], notices
        record('the compositor publishes the unlock before the paused application worker resumes')

    bus.add_message_handler(observe)
    try:
        rule = (f"type='signal',sender='{PORTAL['BACKEND']}',interface='{PROPERTIES}',"
                f"member='PropertiesChanged',arg0='{LOCKDOWN}'")
        dbus, dbus_path = 'org.freedesktop.DBus', '/org/freedesktop/DBus'
        await caller.call(dbus, dbus_path, dbus, 'AddMatch', 's', [rule])
        assert await read_state() is False
        await caller.call(PORTAL['BACKEND'], PORTAL['OBJECT'], PROPERTIES, 'Set', 'ssv',
                          [LOCKDOWN, HANDLERS_DISABLED, Variant('b', True)],
                          error='org.freedesktop.DBus.Error.PropertyReadOnly')

        session = desk.session
        frontend_pid, = await caller.call(dbus, dbus_path, dbus, 'GetConnectionUnixProcessID',
                                          's', [PORTAL['FRONTEND']])
        assert frontend_pid == session['portal_frontend_pid']
        executable = Path(f'/proc/{frontend_pid}/exe').resolve(strict=True)
        queued = portal_launch_is_queued(session['portal_backend_pid'])
        journal = desk.run/'application-authority.jsonl'
        before = journal.stat().st_size
        with ExitStack() as paused_portal, path.open('rb') as original:
            with paused_process(session['session_pid']):
                reply = await open_item(original.fileno(), 'OpenDirectory', 'before_lock')
                assert reply.message_type == Kind.METHOD_RETURN, reply.body
                wait(queued, 'the real reveal has reached the paused application worker', 3)
                await lock_and_check(original.fileno())
                frontend = paused_portal.enter_context(paused_process(frontend_pid))
                await unlock()

            def rejection():
                with journal.open('rb') as stream:
                    stream.seek(before)
                    return b'The original portal request closed before delivery' in stream.read()

            wait(rejection, 'the worker discards the old reveal after unlock', 4)
            assert not desk.window('org.luma.Files')
            poller = select.poll()
            poller.register(frontend, select.POLLIN)
            assert not poller.poll(0), 'the original frontend had already exited'
            record('the queued reveal stays revoked after unlock while its original frontend is still alive')
            # Keep the verification within the Luma-managed handoff. Retire the
            # private frontend before it can try a separate desktop handler.
            signal.pidfd_send_signal(frontend, signal.SIGKILL)
            assert poller.poll(3000), 'the private frontend did not exit'

        def replacement():
            state = HELPERS['read'](desk.run/'session.json')
            if state.get('portal_status') == 'running' and state['portal_frontend_pid'] != frontend_pid:
                return state
        ready = wait(replacement, 'the supervisor replaces the private frontend', 18)
        assert ready['portal_backend_pid'] == session['portal_backend_pid']
        assert Path('/proc', str(ready['portal_frontend_pid']), 'exe').resolve(strict=True) == executable
    finally:
        bus.remove_message_handler(observe)


async def verify_activation(desk, folder, reveal, verify_files, result, record):
    probe = runpy.run_path(str(ROOT/'scripts/verify-launch-token.py'))
    binary, protocols = probe['build_probe'](desk.run.parent/'activation-probe')
    result['activation_protocols'] = protocols

    def foreground():
        return next((row['id'] for row in desk.state()['windows'] if row['active']), None)

    def start(app_id):
        install_fixture_entry(desk.run/'data', app_id+'.desktop', app_id,
                              [binary, app_id, 'client-input'], visible=True)
        window = desk.open_app(app_id, app_id)

        def registered():
            for launch in HELPERS['read'](desk.run/'application-service-state.json').get('launches', []):
                if launch['pid'] == window['pid'] and launch['desktop_id'] == app_id+'.desktop':
                    directory = desk.run/'applications'/launch['instance']
                    if (directory/'ready').is_file():
                        return directory
        directory = wait(registered, 'the original Wayland activation source and its input seat are ready')
        wait(lambda: foreground() == window['id'], 'the activation source is the foreground window')
        return directory, window['id']

    source, source_window = start('org.luma.PortalActivationSource')

    def issue():
        key = source/'key-down'
        key.unlink(missing_ok=True)
        desk.send('key', 'a')
        wait(key.is_file, 'the foreground Wayland client receives a real input serial')
        return probe['issue_probe_token'](source, int(key.read_text()))

    async def check(name, focus, token=''):
        path = folder/name
        path.touch()
        await reveal(path, activation_token=token)
        verify_files(path, expected_focus=focus)

    await check('background.txt', source_window)
    token = issue()
    await check('authorized.txt', 'Files', token)
    record('a real input token travels through the original portal and focuses the Files window for the selected item')

    wait(lambda: foreground() == source_window, 'the issuing window returns to foreground when Files closes')
    await check('replayed.txt', source_window, token)
    record('reusing the consumed token still opens the requested item without shifting keyboard focus')

    stale = issue()
    _, other = start('org.luma.PortalActivationOther')
    await check('superseded.txt', other, stale)
    record('a token issued before a newer user choice leaves that choice in the foreground')
    trace = (desk.run/'application-authority.jsonl').read_text()
    assert token not in trace and stale not in trace


async def exercise(desk, home, sandbox, result, record, *, lock_commands=None):
    Message, Kind, Variant = (PORTAL[name] for name in ('Message', 'MessageType', 'Variant'))
    bus = await PORTAL['MessageBus'](bus_address=desk.session['dbus_address'], negotiate_unix_fd=True).connect()
    caller = PORTAL['PortalClient'](bus)
    await caller.init()
    document_mount = Path(desk.session.get('xdg_runtime_dir', desk.session['runtime']))/'doc'

    async def reveal(path=None, *, held=None, code=0, activation_token=''):
        if sandbox:
            command = dict(held_file=held) if held is not None else dict(path=str(path))
            seq = sandbox.a.send('open-directory', **command)
            handle = sandbox.event(sandbox.a, 'request', seq)['handle']
            event = sandbox.event(sandbox.a, 'response', handle=handle)
            reply = [event['response'], event['results']]
        else:
            fd = held if held is not None else os.open(path, os.O_RDONLY | os.O_CLOEXEC)
            try:
                options = {'handle_token': Variant('s', 'reveal_'+uuid4().hex)}
                if activation_token:
                    options['activation_token'] = Variant('s', activation_token)
                reply = await bus.call(Message(destination=PORTAL['FRONTEND'], path=PORTAL['OBJECT'],
                    interface='org.freedesktop.portal.OpenURI', member='OpenDirectory',
                    signature='sha{sv}', body=['', 0, options],
                    unix_fds=[fd]))
                assert reply.message_type == Kind.METHOD_RETURN, reply.body
            finally:
                if held is None:
                    os.close(fd)
            reply = await caller.response(reply.body[0])
        assert reply == [code, {}], reply

    async def grant(path, directory=False):
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        try:
            if directory:
                reply = await bus.call(Message(destination=DOCUMENTS, path=DOC_PATH, interface=DOCUMENTS,
                    member='AddFull', signature='ahusas', body=[[0], 8, sandbox.a.app_id, ['read']], unix_fds=[fd]))
                assert reply.message_type == Kind.METHOD_RETURN, reply.body
                document, = reply.body[0]
            else:
                reply = await bus.call(Message(destination=DOCUMENTS, path=DOC_PATH, interface=DOCUMENTS,
                    member='Add', signature='hbb', body=[0, False, False], unix_fds=[fd]))
                assert reply.message_type == Kind.METHOD_RETURN, reply.body
                document, = reply.body
                await caller.call(DOCUMENTS, DOC_PATH, DOCUMENTS, 'GrantPermissions', 'ssas',
                                  [document, sandbox.a.app_id, ['read']])
        finally:
            os.close(fd)
        return document_mount/document/path.name, document

    def verify_files(path, *, display_name=None, hidden=False, expected_focus=None):
        def selected():
            state = HELPERS['read'](desk.run/'files-state.json')
            if state.get('path') != str(path.parent) or state.get('busy') or state.get('error'):
                return None
            if not state.get('ui', {}).get('visibleRows'):
                return None
            rows = state['rows']
            selected = [rows[index]['name'] for index in state['selected_rows']]
            return state if selected == [display_name or path.name] else None

        state = wait(selected, 'Files highlights the original item in the real parent directory')
        assert state['hidden'] is hidden
        window = wait(lambda: desk.window('org.luma.Files'), 'the actual Files window is visible')
        assert wait(lambda: any(app['desktop_id'] == 'org.luma.Files.desktop'
                                and window['id'] in app['mapped_window_ids']
                                for app in desk.state()['applications']), 'Files process is registered by the worker')
        if expected_focus is not None:
            expected = window['id'] if expected_focus == 'Files' else expected_focus
            wait(lambda: any(row['id'] == expected and row['active'] for row in desk.state()['windows']),
                 'the expected application owns keyboard focus')
        evidence = desk.run/('reveal-'+str(window['id'])+'.png')
        capture(desk.session['display'], desk.session['xauthority'], evidence, desk.session['host_window'])
        result['revealed'].append(dict(path=state['path'], selected=[state['rows'][i]['name']
            for i in state['selected_rows']], window=window['id'], screenshot_sha256=sha(evidence)))
        fd = os.pidfd_open(window['pid'])
        try:
            signal.pidfd_send_signal(fd, signal.SIGTERM)
        finally:
            os.close(fd)
        wait(lambda: not desk.window('org.luma.Files'), 'first Files instance retired before the next reveal')

    try:
        await caller.call(PORTAL['BACKEND'], PORTAL['OBJECT'], 'org.luma.impl.portal.OpenURI', 'Reveal',
                          'oss(ttutxtxt)h', [PORTAL['OBJECT']+'/request/test/forged', 'file:///tmp/forged',
                                            '', [1, 1, 0o100644, 1, 1, 0, 1, 0], 0],
                          error='org.freedesktop.DBus.Error.AccessDenied')
        record('a regular bus client cannot call the private directory reveal method')

        folder = home/'project'
        folder.mkdir()
        first = folder/'z 研究.txt'
        (folder/'a different file.txt').write_text('unrelated\n')
        first.write_text('first original\n')
        if result['activation']:
            await verify_activation(desk, folder, reveal, verify_files, result, record)
        if sandbox:
            alias, _ = await grant(first)
        if lock_commands:
            await verify_lockdown(desk, bus, caller, first, lock_commands, record,
                                  sandbox=sandbox, scoped_path=alias if sandbox else None)
        if result['upstream_portal']:
            await caller.call(FILE_MANAGER, FILE_MANAGER_PATH, FILE_MANAGER, 'ShowItems', 'ass',
                              [[first.as_uri()], ''], error='org.freedesktop.DBus.Error.AccessDenied')
            record('an ordinary caller cannot use the original portal file manager handoff')
        if sandbox:
            assert not sandbox.access(sandbox.a, 'digest', str(first))['allowed']
            assert sandbox.access(sandbox.a, 'digest', str(alias))['sha256'] == sha(first)
            assert not sandbox.access(sandbox.b, 'digest', str(alias))['allowed']
            await reveal(alias)
        else:
            await reveal(first)
        verify_files(first)
        record('a real file descriptor reveals its original parent and highlights only the requested file')

        nested = folder/'nested'
        nested.mkdir()
        hidden = nested/('.private.txt' if sandbox else os.fsdecode(b'.raw-\xff.txt'))
        hidden.write_text('hidden item\n')
        (nested/'visible.txt').write_text('different item\n')
        if sandbox:
            exported, _ = await grant(folder, directory=True)
            alias = exported/hidden.relative_to(folder)
            assert sandbox.access(sandbox.a, 'digest', str(alias))['sha256'] == sha(hidden)
            await reveal(alias)
            verify_files(hidden, hidden=True)
            record('a file from an actual directory export reveals its original nested folder and hidden item')
        else:
            await reveal(hidden)
            verify_files(hidden, display_name='.raw-\ufffd.txt', hidden=True)
            record('Files reveals a hidden name with raw Linux bytes and selects the original row')

        if sandbox:
            alias, document = await grant(first)
            held = sandbox.a.send('hold-file', path=str(alias))
            sandbox.event(sandbox.a, 'held', held)
            await caller.call(DOCUMENTS, DOC_PATH, DOCUMENTS, 'RevokePermissions', 'ssas',
                              [document, sandbox.a.app_id, ['read']])
            await reveal(held=held, code=2)
            await reveal(document_mount, code=2)
            record('the original retained descriptor cannot reveal a revoked document and directory descriptors fail')
        else:
            fd = os.open(first, os.O_RDONLY | os.O_CLOEXEC)
            try:
                first.unlink()
                await reveal(held=fd, code=2)
            finally:
                os.close(fd)
            assert not desk.window('org.luma.Files')
            if result['upstream_portal']:
                record('a deleted source is rejected before Files launches')
                await reveal(folder)
                verify_files(folder)
                record('a directory descriptor highlights the directory in its actual parent without a fallback app')
            else:
                await reveal(folder, code=2)
                record('a deleted source and an actual directory descriptor both fail without opening Files')
        assert not desk.window('org.luma.Files')
    finally:
        bus.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sandbox', action='store_true')
    parser.add_argument('--flatpak-fixture', type=Path, metavar='DIR',
                        help='run the sandbox cases through the prepared original Flatpak installation')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'))
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    upstream = parser.add_mutually_exclusive_group()
    upstream.add_argument('--upstream-portal', action='store_true',
                          help='verify the unmodified 1.18.4 frontend in a workspace session')
    upstream.add_argument('--upstream-portal-version', choices=('1.22.1',))
    parser.add_argument('--lockdown', action='store_true', help='exercise the session lock with the unmodified frontend')
    parser.add_argument('--activation', action='store_true',
                        help='verify focus from real Wayland input through the unmodified frontend')
    args = parser.parse_args()
    if args.flatpak_fixture:
        args.flatpak_fixture = args.flatpak_fixture.resolve(strict=True)
        args.sandbox = True
    if args.upstream_portal_version:
        args.upstream_portal = True
    if args.installed_bundle and (args.upstream_portal or args.profile):
        parser.error('--upstream-portal and --profile require a workspace session')
    if args.sandbox:
        enter_namespace(Path(__file__).resolve())
    bundle, launch = None, HELPERS['launch']
    if args.installed_bundle:
        store, bundle_name = args.installed_bundle
        product, bundle, launch = HELPERS['installed_launch'](store, bundle_name)
        proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
        args.upstream_portal = 'portal' in bundle
    elif not args.upstream_portal:
        from portal_frontend import default_version

        args.upstream_portal_version = default_version()
        args.upstream_portal = bool(args.upstream_portal_version)
    if args.lockdown and not args.upstream_portal:
        parser.error('--lockdown requires an upstream Portal session')
    if args.activation and (not args.upstream_portal or args.sandbox):
        parser.error('--activation requires a native Wayland client in an upstream portal session')
    base = Path(tempfile.mkdtemp(prefix='portal-open-directory-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'desktop'
    home.mkdir(mode=0o700)
    files = [Path(__file__), *(ROOT/name for name in ('scripts/portal_open_uri.py', 'scripts/portal_backend.py',
        'scripts/application_content.py', 'scripts/application_service.py', 'scripts/application_exec_gate.py',
        'scripts/document_portal_probe.py', 'scripts/run-session.py', 'scripts/portal_lockdown.py',
        'scripts/portal_screenshot.py', 'scripts/validation.py', 'crates/luma-compositor/src/control.rs',
        'crates/luma-compositor/src/screenshot.rs', 'files/main.py', 'files/Files.qml',
        'files/scan.py', 'files/tab_session.py', 'dependencies/portal/frontend-source.json',
        'dependencies/portal/0004-open-directory-in-files.patch'))]
    if args.upstream_portal_version or (bundle and 'portal' in bundle):
        files.extend(ROOT/name for name in ('dependencies/portal/modern-source.json', 'scripts/portal_upstream_runtime.py'))
    if args.activation:
        files.extend(ROOT/name for name in ('scripts/verify-launch-token.py', 'tests/clients/launch_token_probe.c',
                                           'crates/luma-compositor/src/xdg_activation.rs'))
    result = dict(passed=False, sandbox=args.sandbox, remote_input=args.remote_input,
                  upstream_portal=args.upstream_portal, lockdown=args.lockdown, activation=args.activation,
                  checks=[], revealed=[],
                  sources={str(path.relative_to(ROOT)): sha(path) for path in files})
    if args.flatpak_fixture:
        from flatpak_document_client import fixture_digests

        result['flatpak_fixture'] = fixture_digests(args.flatpak_fixture)
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]

    def record(note):
        result['checks'].append(note)
        print(note, flush=True)

    try:
        if bundle:
            result['installed_bundle'] = bundle
        flags = ['--with-portal']
        if args.flatpak_fixture:
            flags.append('--with-flatpak-document-portal')
        elif args.sandbox:
            flags.append('--with-document-portal')
        if args.profile:
            flags.extend(('--profile', args.profile))
        if args.upstream_portal_version:
            flags.extend(('--upstream-portal-version', args.upstream_portal_version))
        elif args.upstream_portal and not bundle:
            flags.append('--with-upstream-portal')
        lock_commands = None
        if args.lockdown:
            lock_commands = base/'lock-commands'
            lock_commands.mkdir(mode=0o700)
            build_locker = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))['build_fixture']
            binary, _ = build_locker(base)
            locker = base/'locker'
            locker.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(lock_commands)])+'\n')
            locker.chmod(0o700)
            flags.extend(('--session-locker', str(locker)))
        with launch(run, home, None, demo=False, remote=args.remote_input, extra_args=flags) as (_, session):
            result['core'] = session['compositor_build']
            if bundle:
                proof['verify_compositor'](session, product, bundle)
                result['frontend_sha256'] = proof['verify_portal_frontend'](session, product)
            else:
                frontend = Path('/proc', str(session['portal_frontend_pid']), 'exe').resolve(strict=True)
                if args.upstream_portal_version:
                    from portal_upstream_runtime import verify as verify_upstream

                    assert frontend == verify_upstream()/'libexec/xdg-desktop-portal'
                else:
                    from portal_frontend_build import verify as verify_frontend

                    assert frontend == verify_frontend(upstream=args.upstream_portal).resolve(strict=True)
                result['frontend_sha256'] = sha(frontend)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    sandbox = SandboxValidation(session=session, run=base, result=result,
                                                flatpak_fixture=args.flatpak_fixture) if args.sandbox else None
                    try:
                        if sandbox:
                            sandbox.check_identities()
                            record('the private-root callers use their original filtered bus identities')
                        desk = HELPERS['Desktop'](run, session, control, remote)
                        if remote:
                            remote.configure_output(640, 480, 1.5)
                            wait(lambda: any(o['width'] == 640 and o['height'] == 480 and o['scale'] == 1.5
                                             for o in desk.state()['outputs']), 'actual scaled RFB scene')
                        asyncio.run(exercise(desk, home, sandbox, result, record, lock_commands=lock_commands))
                    finally:
                        if sandbox:
                            sandbox.close()
                finally:
                    if remote:
                        remote.close(control)
        if args.sandbox:
            result['adopted_children_reaped'] = reap_adopted()
        assert before == [path_identity(path) for path in refs]
        record('the isolated desktop stops and preserves the reference display')
        if bundle:
            assert Releases(Path(store)).validate(bundle_name) == (product, bundle)
            result['sealed_after_run'] = True
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
