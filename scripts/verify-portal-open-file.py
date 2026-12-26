#!/usr/bin/env python3
"""Send real file descriptors through OpenFile and verify the delivered document."""
import argparse
import asyncio
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import select as event_poll
import shlex
import subprocess
import tempfile
from uuid import uuid4

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from document_portal_validation import SandboxValidation, enter_namespace, reap_adopted
from session_profile import SessionProfile
from validation import (add_chooser_runtime_check, chooser_libraries, path_identity, paused_process, record_bundle_seal,
                        upstream_qt_mappings, verification_root, wait)
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
PORTAL = runpy.run_path(str(ROOT/'scripts/verify-screenshot-portal.py'))
HELPERS = PORTAL['HELPERS']
PROBE = ROOT/'tests/clients/portal_uri_probe.py'
APP_A, APP_B = 'org.luma.PortalFileA', 'org.luma.PortalFileB'
MIME = 'application/x-luma-open-file'
MIME_SINGLE = 'application/x-luma-open-one'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def profile_with_handlers(profile, output, *, product=ROOT):
    SessionProfile(profile).close()
    data = profile/'data'
    packages = data/'mime/packages'
    packages.mkdir(parents=True)
    (packages/'luma-open-file.xml').write_text(f'''<?xml version="1.0" encoding="UTF-8"?>
<mime-info xmlns="http://www.freedesktop.org/standards/shared-mime-info">
  <mime-type type="{MIME}"><glob pattern="*.luma-file"/></mime-type>
  <mime-type type="{MIME_SINGLE}"><glob pattern="*.luma-one"/></mime-type>
</mime-info>
''')
    env = dict(os.environ, XDG_DATA_HOME=str(data))
    subprocess.run(['/usr/bin/update-mime-database', str(data/'mime')], env=env, check=True,
                   capture_output=True, timeout=10)
    for app_id, types in ((APP_A, (MIME, MIME_SINGLE)), (APP_B, (MIME,))):
        entry = install_fixture_entry(data, app_id+'.desktop', 'File Handler '+app_id[-1],
            [product/'.local/venv/bin/python', PROBE, app_id, output],
            visible=True, app_ids=(app_id,), mime_types=types, file_argument=True)
        entry.write_text(entry.read_text().replace(' %f\n', ' %U\n', 1))
    (data/'applications/mimeinfo.cache').write_text(
        f'[MIME Cache]\n{MIME}={APP_A}.desktop;{APP_B}.desktop;\n{MIME_SINGLE}={APP_A}.desktop;\n')
    (profile/'config/mimeapps.list').write_text(
        f'[Default Applications]\n{MIME_SINGLE}={APP_A}.desktop;\n')


async def exercise(desk, source, output, sandbox, result, record, *, application_choice=False, qt_libraries=None,
                   late_lock=None, commands=None):
    Message, Kind, Variant = (PORTAL[name] for name in ('Message', 'MessageType', 'Variant'))
    bus = await PORTAL['MessageBus'](bus_address=desk.session['dbus_address'], negotiate_unix_fd=True).connect()
    caller = PORTAL['PortalClient'](bus)
    await caller.init()
    frontend, target = PORTAL['FRONTEND'], PORTAL['OBJECT']
    openuri = 'org.freedesktop.portal.OpenURI'
    documents = 'org.freedesktop.portal.Documents'
    document_path = '/org/freedesktop/portal/documents'
    document_mount = Path(desk.session.get('xdg_runtime_dir', desk.session['runtime']))/'doc'

    async def export(path):
        if not sandbox:
            return path, path, None
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        try:
            reply = await bus.call(Message(destination=documents, path=document_path, interface=documents,
                member='Add', signature='hbb', body=[0, False, False], unix_fds=[fd]))
            assert reply.message_type == Kind.METHOD_RETURN, reply.body
            document, = reply.body
        finally:
            os.close(fd)
        await caller.call(documents, document_path, documents, 'GrantPermissions', 'ssas',
                          [document, sandbox.a.app_id, ['read']])
        caller_path = document_mount/document/path.name
        # The original Portal resolves the export for an unsandboxed recipient.
        # The historical launch worker receives the caller-scoped document view.
        recipient_path = path if result['upstream_portal'] else document_mount/'by-app'/sandbox.a.app_id/document/path.name
        assert not sandbox.access(sandbox.a, 'digest', str(path))['allowed']
        assert sandbox.access(sandbox.a, 'digest', str(caller_path))['sha256'] == sha(path)
        assert not sandbox.access(sandbox.b, 'digest', str(caller_path))['allowed']
        return caller_path, recipient_path, document

    async def request(path, *, ask=False, writable=False):
        if sandbox:
            seq = sandbox.a.send('open-file', path=str(path), ask=ask, writable=writable)
            return sandbox.event(sandbox.a, 'request', seq)['handle']
        opened = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        try:
            reply = await bus.call(Message(destination=frontend, path=target, interface=openuri,
                member='OpenFile', signature='sha{sv}', unix_fds=[opened], body=[
                    '', 0, {'handle_token': Variant('s', 'file_'+uuid4().hex),
                            'ask': Variant('b', ask), 'writable': Variant('b', writable)}]))
            assert reply.message_type == Kind.METHOD_RETURN, reply.body
            return reply.body[0]
        finally:
            os.close(opened)

    async def response(handle, code):
        if sandbox:
            event = sandbox.event(sandbox.a, 'response', handle=handle)
            reply = [event['response'], event['results']]
        else:
            reply = await caller.response(handle)
        assert reply == [code, {}], reply

    def rows():
        return [json.loads(line) for line in output.read_text().splitlines(keepends=True)
                if line.endswith('\n')] if output.exists() else []

    def arrived(app_id, expected_path, digest):
        record = wait(lambda: next((row for row in rows() if row.get('file_path') == str(expected_path)), None),
                      'recipient opened exact file')
        assert record['app_id'] == app_id and record['file_sha256'] == digest
        window = wait(lambda: next((w for w in desk.state()['windows'] if w['pid'] == record['pid']
            and w['app_id'] == app_id and w['mapped'] and w['visible'] and w['buffer']), None), 'real recipient window')
        assert wait(lambda: any(app['desktop_id'] == app_id+'.desktop' and window['id'] in app['mapped_window_ids']
                                for app in desk.state()['applications']), 'recipient belongs to the application worker')

    def chooser():
        return wait(lambda: (window if (window := desk.window('org.luma.OpenLink'))
                             and window['title'] == 'Open File With' else None), 'real local file chooser')

    @contextmanager
    def chooser_access(handle):
        accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
        namespace = sandbox.a if sandbox and sandbox.flatpak_fixture else None
        access = accessibility(desk.session, desk.run, namespace=namespace)
        try:
            pid = wait(lambda: next((row['pid'] for row in HELPERS['read'](desk.run/'portal-state.json').get('requests', [])
                                     if row['handle'] == handle and row['pid']), None), 'original chooser process')
            if qt_libraries is not None:
                result.setdefault('chooser_qt', {})[pid] = upstream_qt_mappings(pid, qt_libraries)
            access.request('retarget', pid=pid)
            access.node('File location')
            if sandbox:
                access.node('Requested by '+sandbox.a.app_id)
            yield access, pid
        finally:
            access.close()

    def select(handle, window, name, *, by_name=False):
        with chooser_access(handle) as (access, pid):
            def click(label):
                bounds = access.node('Open File With')['rect']
                x, y, width, height = access.node(label)['rect']
                current = wait(lambda: next((row for row in desk.state()['windows']
                    if row['id'] == window['id'] and row['visible'] and not row.get('layout_pending')), None),
                    'actual chooser placement for '+label)
                box = dict(x=x-bounds[0], y=y-bounds[1], width=width, height=height)
                with (desk.run/'file-choice-clicks.jsonl').open('a') as log:
                    log.write(json.dumps(dict(label=label, window=current, box=box))+'\n')
                desk.click(current, box)
            if by_name:
                access.node('Cancel', 'push button', focused=True)
                desk.send('key', 'shift+Tab')
                desk.send('type', '--clearmodifiers', name.lower())
                access.node(name, 'list item', focused=True, selected=True)
            else:
                click(name)
                access.node(name, selected=True)
            wait(lambda: any(row['id'] == window['id'] and row['active'] for row in desk.state()['windows']),
                 'file chooser has actual focus')
            capture(desk.session['display'], desk.session['xauthority'],
                    desk.run/f'file-choice-{pid}.png', desk.session['host_window'])
            if by_name:
                desk.send('key', 'Tab')
                access.node('Cancel', 'push button', focused=True)
                desk.send('key', 'Tab')
                access.node('Open', 'push button', focused=True)
                desk.send('key', 'Return')
            else:
                click('Open')

    def holds_original(path):
        owner = 'portal_backend_pid' if result['upstream_portal'] else 'portal_frontend_pid'
        for fd in Path('/proc', str(desk.session[owner]), 'fd').iterdir():
            try:
                if fd.readlink() == path:
                    return True
            except FileNotFoundError:
                continue
        return False

    try:
        first = source/'report 中文 #%.luma-one'
        first.write_bytes(b'original first file\n')
        path, recipient, _ = await export(first)
        await response(await request(path), 0)
        arrived(APP_A, recipient, sha(first))
        assert not desk.window('org.luma.OpenLink')
        record('the sole handler receives the exact file and reads its original bytes in a real Wayland app')

        if not sandbox and result['upstream_portal']:
            # Force a change after the frontend has resolved the URI, while
            # the private backend still has both messages queued on its bus.
            early = source/'early.luma-file'
            early.write_bytes(b'original before the chooser\n')
            saved = source/'early-original'
            monitor = await PORTAL['MessageBus'](bus_address=desk.session['dbus_address']).connect()
            forwarded = asyncio.get_running_loop().create_future()
            chooser_interface = 'org.freedesktop.impl.portal.AppChooser'

            def observe(message):
                if (message.message_type == Kind.METHOD_CALL and message.interface == chooser_interface
                        and message.member == 'ChooseApplication'):
                    if not forwarded.done():
                        forwarded.set_result(message.body)
                    return True
                return False

            monitor.add_message_handler(observe)
            try:
                rule = (f"type='method_call',sender='{frontend}',path='{target}',"
                        f"interface='{chooser_interface}',member='ChooseApplication'")
                await PORTAL['PortalClient'](monitor).call('org.freedesktop.DBus', '/org/freedesktop/DBus',
                    'org.freedesktop.DBus.Monitoring', 'BecomeMonitor', 'asu', [[rule], 0])
                with paused_process(desk.session['portal_backend_pid']):
                    handle = await asyncio.wait_for(request(early, ask=True), 3)
                    call = await asyncio.wait_for(forwarded, 3)
                    assert call[0] == handle and call[-1]['uri'].value == early.as_uri()
                    early.rename(saved)
                    early.write_bytes(b'replacement before the chooser\n')
                    assert not early.samefile(saved)
            finally:
                monitor.disconnect()
            await response(handle, 2)
            assert not desk.window('org.luma.OpenLink') and len(rows()) == 1
            wait(lambda: not holds_original(saved), 'original descriptor released after early replacement')
            record('a replacement between URI resolution and backend dispatch is rejected before showing a chooser')

        second = source/'second.luma-file'
        second.write_bytes(b'original second file\n')
        path, recipient, _ = await export(second)
        handle = await request(path, ask=True)
        window = chooser()
        assert len(rows()) == 1
        if not sandbox:
            assert holds_original(second)
        select(handle, window, 'File Handler B', by_name=True)
        await response(handle, 0)
        arrived(APP_B, recipient, sha(second))
        if not sandbox:
            wait(lambda: not holds_original(second), 'original source descriptor is released')
        record('typing the handler name then pressing Return on Open delivers the selected file')

        if 'order' in result:
            from validation_portal_order import cancel_application
            for label in ('cancel_only', 'cancel_first'):
                document = source/(label+'.luma-file')
                document.write_bytes(b'private cancellation fixture\n')
                handle = await request(document, ask=True)
                window = chooser()
                assert holds_original(document)
                with chooser_access(handle) as (access, _):
                    with cancel_application(desk, access, window, 'File Handler B', result['order'], label) as evidence:
                        reply = await caller.response(handle)
                        evidence.update(status=reply[0], outputs=list(reply[1]))
                if reply[0] == 0:
                    arrived(APP_B, document, sha(document))
                evidence['launches'] = len(rows())-2
                assert reply == [1, {}] and len(rows()) == 2, evidence
                wait(lambda: not holds_original(document), 'ordered cancellation releases the original file')
                wait(lambda: not desk.window('org.luma.OpenLink'), 'cancelled file chooser retires')
            record('keyboard cancellation prevents a later click from delivering the file and releases its descriptor')

        stale = source/'replace.luma-file'
        stale.write_bytes(b'original stale test\n')
        path, _, document = await export(stale)
        handle = await request(path, ask=True)
        window = chooser()
        if sandbox:
            await caller.call(documents, document_path, documents, 'RevokePermissions', 'ssas',
                              [document, sandbox.a.app_id, ['read']])
            assert not sandbox.access(sandbox.a, 'digest', str(path))['allowed']
        else:
            assert holds_original(stale)
            stale.rename(source/'replaced-original')
            stale.write_bytes(b'this replacement must not be handed off\n')
        select(handle, window, 'File Handler B')
        await response(handle, 2)
        if not sandbox:
            wait(lambda: not holds_original(source/'replaced-original'), 'rejected choice releases its original descriptor')
        assert len(rows()) == 2
        record('a file replaced or revoked during the real chooser is rejected at execution')

        closed_file = source/'closed.luma-file'
        closed_file.write_bytes(b'closing the request must release this descriptor\n')
        path, _, _ = await export(closed_file)
        handle = await request(path, ask=True)
        chooser()
        if sandbox:
            sequence = sandbox.a.send('close', handle=handle)
            assert not sandbox.event(sandbox.a, 'closed', sequence)['error']
        else:
            assert holds_original(closed_file)
            await caller.call(frontend, handle, PORTAL['REQUEST'], 'Close')
            wait(lambda: not holds_original(closed_file), 'closed request releases its original descriptor')
        wait(lambda: not desk.window('org.luma.OpenLink'), 'closed file chooser is gone')
        assert len(rows()) == 2
        record('closing the original request dismisses file choice without an application launch')
        if late_lock:
            document = source/'late-lock.luma-file'
            document.write_bytes(b'private choice spanning a lock transition\n')
            handle = await request(document, ask=True)
            window = chooser()
            assert holds_original(document)
            pid = wait(lambda: next((r['pid'] for r in HELPERS['read'](desk.run/'portal-state.json')['requests']
                                     if r['handle'] == handle and r['pid']), None), 'chooser pid before lock')
            evidence = result['late_lock'] = dict(mode=late_lock, chooser=pid)
            # Pause only this fixture's own backend. The independent chooser
            # must have fully exited before the compositor locks the session.
            with os.fdopen(os.pidfd_open(pid), 'rb') as child, paused_process(desk.session['portal_backend_pid']):
                select(handle, window, 'File Handler B')
                wait(lambda: event_poll.select([child], [], [], 0)[0], 'the real chooser exits after approval')
                wait(lambda: not desk.window('org.luma.OpenLink'), 'chooser no longer owns a surface')
                assert handle not in caller.replies and len(rows()) == 2
                evidence['exited_before_lock'] = True
                if late_lock != 'control':
                    desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
                    wait(lambda: desk.control.request('metrics')['session_lock'] == 'locked', 'private desktop locked')
                if late_lock == 'round-trip':
                    (commands/'draw').touch()
                    wait(lambda: (commands/'keyboard').exists(), 'private locker receives the keyboard')
                    desk.send('key', 'a', 'Return')
                    wait(lambda: desk.control.request('metrics')['session_lock'] == 'unlocked',
                         'private desktop unlocked before the backend resumes')
                evidence['resume_state'] = desk.control.request('metrics')['session_lock']
            reply = await caller.response(handle)
            evidence.update(status=reply[0], outputs=list(reply[1]))
            if reply[0] == 0:
                wait(lambda: any(row.get('file_path') == str(document) and row['app_id'] == APP_B
                                 and row['file_sha256'] == sha(document) for row in rows()), 'recipient read the file')
            wait(lambda: not holds_original(document), 'the original descriptor is released after the lock transition')
            evidence['launches'] = len(rows())-2
            if late_lock == 'control':
                assert reply == [0, {}] and len(rows()) == 3, evidence
                arrived(APP_B, document, sha(document))
                record('without a lock the delayed choice opens the exact file once in the selected application')
                return
            assert reply == [2, {}] and len(rows()) == 2, evidence
            record('locking after the chooser exited invalidates its submitted choice before a file is delivered')
            if late_lock == 'round-trip':
                fresh = source/'fresh.luma-file'
                fresh.write_bytes(b'new selection after unlock\n')
                handle = await request(fresh, ask=True)
                select(handle, chooser(), 'File Handler B')
                await response(handle, 0)
                arrived(APP_B, fresh, sha(fresh))
                assert len(rows()) == 3
                record('after unlocking a new request and fresh approval open only the new file')
        if application_choice:
            return

        if sandbox:
            path, _, _ = await export(first)
            await response(await request(path, writable=True), 2)
            record('a read-only sandbox descriptor cannot be used for a writable request')
        else:
            raw = source/os.fsdecode(b'raw-\xff.luma-one')
            raw.write_bytes(b'raw filename bytes\n')
            await response(await request(raw), 0)
            arrived(APP_A, raw, sha(raw))
            record('the host handler receives an exact non-UTF-8 Linux filename')

        if result['upstream_portal'] and not sandbox:
            # Standard OpenFile also accepts a directory. It opens the folder
            # itself, unlike OpenDirectory which reveals it in its parent.
            folder = source/'Directory 中文 #%'
            folder.mkdir()
            marker = folder/'expected child'
            marker.touch()
            await response(await request(folder), 0)

            def opened_directory():
                state = HELPERS['read'](desk.run/'files-state.json')
                return (state.get('path') == str(folder) and not state.get('busy') and not state.get('error')
                        and [row['name'] for row in state['rows']] == [marker.name])

            wait(opened_directory, 'Files shows the directory passed to OpenFile')
            window = wait(lambda: desk.window('org.luma.Files'), 'the directory opens in a visible Files window')
            result['opened_directory'] = dict(path=str(folder), window=window['id'])
            record('the host directory descriptor opens its exact contents in Files')
        else:
            await response(await request(document_mount if sandbox else source), 2)
            record('the ungranted document mount or unsupported directory is rejected')
        assert len(rows()) == (2 if sandbox else 3)
        fd_error = ('org.freedesktop.portal.Error.InvalidArgument' if result['upstream_portal']
                    else 'org.freedesktop.DBus.Error.InvalidArgs')
        await caller.call(frontend, target, openuri, 'OpenFile', 'sha{sv}', ['', 0, {}],
                          error=fd_error)
        record('passing a handle without an attached descriptor returns a D-Bus error')

        lock_target = source/'lock.luma-file'
        lock_target.write_bytes(b'pending choice at lock time\n')
        path, _, _ = await export(lock_target)
        handle = await request(path, ask=True)
        chooser()
        desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        wait(lambda: desk.control.request('metrics')['session_lock'] == 'locked', 'real session locked')
        await response(handle, 2)
        wait(lambda: not HELPERS['read'](desk.run/'portal-state.json').get('requests'), 'locked chooser is retired')
        if not sandbox:
            wait(lambda: not holds_original(lock_target), 'lock releases the original file descriptor')
        assert len(rows()) == (2 if sandbox else 3)
        record('locking the desktop retires the actual pending file chooser')
    finally:
        bus.disconnect()
        result['delivered_files'] = rows()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sandbox', action='store_true')
    parser.add_argument('--flatpak-fixture', type=Path, metavar='DIR',
                        help='run the sandbox cases through the prepared original Flatpak installation')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--chooser-order', action='store_true',
                        help='check keyboard cancellation followed by a queued Open click over RFB')
    add_chooser_runtime_check(parser)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    runtime = parser.add_mutually_exclusive_group()
    runtime.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    runtime.add_argument('--upstream-portal-version', choices=('1.22.1',))
    parser.add_argument('--application-choice', action='store_true',
                        help='exercise desktop file handler launch, choice and cancellation')
    parser.add_argument('--late-lock', choices=('locked', 'round-trip', 'control'),
                        help='delay the private backend until after approval, optionally locking the desktop')
    args = parser.parse_args()
    if args.flatpak_fixture:
        args.flatpak_fixture = args.flatpak_fixture.resolve(strict=True)
        args.sandbox = True
    if args.application_choice and args.sandbox:
        parser.error('--application-choice uses a native file caller')
    if args.late_lock and (not args.application_choice or args.chooser_order):
        parser.error('--late-lock requires --application-choice without --chooser-order')
    if args.chooser_order and (args.sandbox or not args.remote_input):
        parser.error('--chooser-order requires --remote-input and the native file caller')
    if args.sandbox:
        enter_namespace(Path(__file__).resolve())
    base = Path(tempfile.mkdtemp(prefix='portal-open-file-', dir=verification_root(ROOT)))
    print(base, flush=True)
    home, profile, run, output = (base/name for name in ('home', 'profile', 'desktop', 'opened.jsonl'))
    home.mkdir(mode=0o700)
    locker, protocol = PORTAL['LOCK']['build_fixture'](base)
    commands = base/'lock-commands'
    commands.mkdir(mode=0o700)
    wrapper = base/'test-locker'
    wrapper.write_text('#!/bin/sh\nexec '+shlex.join([str(locker), str(commands)])+'\n')
    wrapper.chmod(0o700)
    names = ('scripts/application_service.py', 'scripts/application_exec_gate.py', 'scripts/application_content.py',
             'scripts/desktop_catalog.py', 'scripts/portal_open_uri.py', 'scripts/portal_backend.py',
             'scripts/portal_uri_chooser.py', 'scripts/filename_jump.py', 'ui/Luma/NameJump.qml',
             'scripts/document_portal_probe.py', 'scripts/portal_sandbox.py',
             'scripts/run-session.py', 'portal/OpenLink.qml', 'dependencies/portal/frontend-source.json',
             'scripts/portal_screenshot.py', 'crates/luma-compositor/src/screenshot.rs',
             'crates/luma-compositor/src/focus.rs', 'crates/luma-compositor/src/window_layout.rs',
             'crates/luma-compositor/src/window_owners.rs', 'crates/luma-compositor/src/workspaces.rs',
             'dependencies/portal/0003-openfile-bind-original-file.patch')
    sources = [Path(__file__), PROBE, ROOT/'scripts/validation.py', *(ROOT/name for name in names)]
    result = dict(passed=False, checks=[], sandbox=args.sandbox, remote_input=args.remote_input,
                  locker_sha256=sha(locker), lock_protocol_sha256=sha(protocol),
                  sources={str(path.relative_to(ROOT)): sha(path) for path in sources})
    if args.flatpak_fixture:
        from flatpak_document_client import fixture_digests

        result['flatpak_fixture'] = fixture_digests(args.flatpak_fixture)
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]

    def record(note):
        result['checks'].append(note)
        print(note, flush=True)

    product, bundle, launch = ROOT, None, HELPERS['launch']
    try:
        extra_args = ['--with-portal', '--session-locker', str(wrapper)]
        if args.flatpak_fixture:
            extra_args.append('--with-flatpak-document-portal')
        elif args.sandbox:
            extra_args.append('--with-document-portal')
        if args.installed_bundle:
            store, bundle_name = args.installed_bundle
            product, bundle, launch = HELPERS['installed_launch'](store, bundle_name)
            proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
            result['installed_bundle'] = bundle
        else:
            extra_args.extend(('--profile', args.profile))
            if args.upstream_portal_version:
                extra_args.extend(('--upstream-portal-version', args.upstream_portal_version))
        from portal_frontend import default_version

        portal_version = (bundle.get('portal', {}).get('version') if bundle
                          else args.upstream_portal_version or default_version())
        profile_with_handlers(profile, output, product=product)
        qt_libraries = chooser_libraries(args, product)
        if args.chooser_order:
            result['order'] = {}
            result['order_sources'] = {name: sha(ROOT/name) for name in (
                'scripts/validation_portal_order.py', 'scripts/validation_remote.py', 'scripts/verify-portal-open-file.py',
                'scripts/verify-shell-accessibility.py', 'tests/clients/atspi_probe.py')}
        result.update(recipient_fixture_sha256=sha(PROBE), application_choice_only=args.application_choice,
                      application_chooser_sha256=sha(product/'scripts/portal_open_uri.py'),
                      upstream_portal=bool(portal_version))
        result['chooser_sources'] = {name: sha(product/'scripts'/name) for name in (
            'portal_open_uri.py', 'portal_uri_chooser.py', 'portal_qt.py') if (product/'scripts'/name).is_file()}
        if (product/'scripts/portal_chooser_hints.py').is_file():
            result['chooser_hints_sha256'] = sha(product/'scripts/portal_chooser_hints.py')
        with launch(run, home, profile, demo=False, remote=args.remote_input, extra_args=extra_args,
                    extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (_, session):
            result['core'] = session['compositor_build']
            if bundle:
                proof['verify_compositor'](session, product, bundle)
                result['frontend_sha256'] = proof['verify_portal_frontend'](session, product)
            else:
                result['frontend_sha256'] = sha(Path('/proc', str(session['portal_frontend_pid']), 'exe'))
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    sandbox = SandboxValidation(session=session, run=base, result=result,
                                                flatpak_fixture=args.flatpak_fixture) if args.sandbox else None
                    try:
                        if sandbox:
                            sandbox.check_identities()
                            record('two filtered callers use their original read-only sandbox identities')
                        desk = HELPERS['Desktop'](run, session, control, remote)
                        if remote:
                            remote.configure_output(640, 480, 1.5)
                            wait(lambda: any(output['width'] == 640 and output['height'] == 480 and output['scale'] == 1.5
                                             for output in desk.state()['outputs']), 'actual 1.5x RFB output')
                        asyncio.run(exercise(desk, home, output, sandbox, result, record,
                                             application_choice=args.application_choice, qt_libraries=qt_libraries,
                                             late_lock=args.late_lock, commands=commands))
                        if qt_libraries is not None:
                            assert result.get('chooser_qt'), 'missing chooser runtime evidence'
                    finally:
                        if sandbox:
                            sandbox.close()
                finally:
                    if remote:
                        remote.close(control)
        if args.sandbox:
            result['adopted_children_reaped'] = reap_adopted()
        assert before == [path_identity(path) for path in refs]
        record('the isolated runtime retires without changing the reference display')
        result['passed'] = True
    finally:
        if bundle:
            record_bundle_seal(result, store, bundle_name, product, bundle)
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    if not result['passed']:
        raise SystemExit('OpenFile acceptance failed. See result.json.')


if __name__ == '__main__':
    main()
