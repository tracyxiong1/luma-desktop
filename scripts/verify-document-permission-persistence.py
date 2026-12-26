#!/usr/bin/env python3
"""Check durable grants, revocations and failed writes through real sandbox FUSE paths."""
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import signal
import sys
import tempfile

from control_client import ControlClient
from document_portal_control import documents, request, sender_pid, verify_permission_store, verify_documents_worker
from dbus_next import Message, MessageType
from dbus_next.aio import MessageBus
from document_portal_validation import SandboxValidation, enter_namespace, reap_adopted
from session_profile import SessionProfile
from validation import path_identity, verification_root, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
DOCUMENTS = 'org.freedesktop.portal.Documents'
DOCUMENTS_PATH = '/org/freedesktop/portal/documents'
STORE = 'org.freedesktop.impl.portal.PermissionStore'
STORE_PATH = '/org/freedesktop/impl/portal/PermissionStore'
NOT_FOUND = 'org.freedesktop.portal.Error.NotFound'
FAILED = 'org.freedesktop.portal.Error.Failed'


def store(session, member, signature, body):
    return asyncio.run(request(session['dbus_address'], STORE, STORE_PATH, STORE, member, signature, body))


def expect_error(name, method, *args):
    try:
        method(*args)
    except RuntimeError as error:
        assert error.args[0][0] == name, error
    else:
        raise AssertionError(f'{method.__name__} unexpectedly succeeded')


def add(session, paths, app_id, *, persistent=True):
    with ExitStack() as files:
        fds = []
        for path in paths:
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            files.callback(os.close, fd)
            fds.append(fd)
        reply = asyncio.run(request(session['dbus_address'], DOCUMENTS, DOCUMENTS_PATH, DOCUMENTS,
                                    'AddFull', 'ahusas',
                                    [list(range(len(fds))), 2 if persistent else 0, app_id, ['read']],
                                    unix_fds=fds))
    return reply[0]


def exported(session, document, path):
    runtime = Path(session.get('xdg_runtime_dir', session['runtime']))
    return str(runtime/'doc'/document/path.name)


def stock_store_child(bridge_pid, binary):
    children = Path('/proc', str(bridge_pid), 'task', str(bridge_pid), 'children').read_text().split()
    matches = []
    for pid in children:
        try:
            executable = Path('/proc', pid, 'exe').resolve(strict=True)
        except (FileNotFoundError, ProcessLookupError):
            # A failed writer can exit between the child list and the exe link.
            # The caller still needs to observe a distinct, live replacement.
            continue
        if executable == binary:
            matches.append(int(pid))
    assert len(matches) <= 1, matches
    return matches[0] if matches else None


def first_session(desk, actors, home, database, product, portal_bin, record, *, stock_worker_recovery,
                  store_recovery_only, stock_write_recovery, stock_batch_recovery, stock_restriction_recovery,
                  strict_batch, exit_before_recovery):
    session = desk.session
    a, b = actors.a, actors.b
    source, deleted, transient, extra_a, extra_b = [home/name for name in (
        'revoked.txt', 'deleted.txt', 'transient.txt', 'new-one.txt', 'new-two.txt')]
    original, removed = add(session, [source, deleted], a.app_id)
    ephemeral, = add(session, [transient], a.app_id, persistent=False)
    original_uri = exported(session, original, source)
    assert actors.access(a, 'digest', original_uri)['allowed']
    assert not actors.access(b, 'digest', original_uri)['allowed']
    entries, = store(session, 'List', 's', ['documents'])
    assert set(entries) == {original, removed}
    assert database.stat().st_mode & 0o777 == 0o600
    expect_error('org.freedesktop.portal.Error.NotAllowed', store, session, 'SetPermission', 'sbssas',
                 ['documents', False, original, b.app_id, ['read']])
    expect_error('org.freedesktop.portal.Error.InvalidArgument', store, session, 'List', 's', ['./documents'])
    record('the original persistent batch is committed and transient grants stay off disk')

    mount = session['portal_document_state']['mount']
    mountinfo = Path('/proc', str(session['portal_documents_pid']), 'mountinfo')
    assert mount['filesystem'] == 'fuse.portal' and mount['raw'] in mountinfo.read_text().splitlines()
    permission_pid = session['portal_permission_pid']
    store_binary = portal_bin/'xdg-permission-store'
    executable = verify_permission_store(session, permission_pid, product, store_binary)
    if stock_worker_recovery:
        assert executable != store_binary, 'Luma must own the public Permission Store name'
        paused_pid = permission_pid
        killed_pid = stock_store_child(permission_pid, store_binary)
        assert killed_pid is not None
    else:
        paused_pid = session['session_pid']
        killed_pid = permission_pid
    with ExitStack() as handles:
        paused, killed = os.pidfd_open(paused_pid), os.pidfd_open(killed_pid)
        handles.callback(os.close, paused)
        handles.callback(os.close, killed)
        signal.pidfd_send_signal(paused, signal.SIGSTOP)
        try:
            wait(lambda: Path('/proc', str(paused_pid), 'stat').read_text().rsplit(') ', 1)[1][0] == 'T',
                 'the owning process is paused', 2)
            signal.pidfd_send_signal(killed, signal.SIGKILL)

            def store_unavailable():
                if stock_worker_recovery:
                    return bool(select.select([killed], [], [], 0)[0]) and sender_pid(session, STORE) == permission_pid
                try:
                    sender_pid(session, STORE)
                except RuntimeError as error:
                    return error.args[0][0] == 'org.freedesktop.DBus.Error.NameHasNoOwner'
                return False

            wait(store_unavailable, 'the selected store process is absent', 2)
            actors.call('RevokePermissions', 'ssas', [original, a.app_id, ['read']])
            actors.call('Delete', 's', [removed])
            if stock_worker_recovery:
                # The bridge still owns its name but cannot acknowledge the
                # write while suspended. Check both live exports before
                # resuming it, then require the exact same IDs in the reply.
                pool = handles.enter_context(ThreadPoolExecutor(max_workers=1))
                pending = pool.submit(add, session, [extra_a, extra_b], b.app_id)

                def live_exports():
                    listing, = actors.call('List', 's', [''])
                    ids = {os.fsdecode(path.rstrip(b'\0')): doc for doc, path in listing.items()}
                    if str(extra_a) in ids and str(extra_b) in ids:
                        return ids[str(extra_a)], ids[str(extra_b)]
                    if pending.done():
                        raise AssertionError(f'premature export reply: {pending.result()}')

                new_one, new_two = wait(live_exports, 'both exports appear before the worker resumes', 3)
                assert actors.access(b, 'digest', exported(session, new_one, extra_a))['allowed']
            else:
                new_one, new_two = add(session, [extra_a, extra_b], b.app_id)
            assert not actors.access(a, 'digest', original_uri)['allowed']
            assert not actors.access(a, 'digest', exported(session, removed, deleted))['allowed']
            assert actors.access(b, 'digest', exported(session, new_two, extra_b))['allowed']
            assert store_unavailable()
            if stock_worker_recovery:
                assert not pending.done(), 'the paused bridge cannot have confirmed persistence'
        finally:
            signal.pidfd_send_signal(paused, signal.SIGCONT)
        if stock_worker_recovery:
            assert pending.result(timeout=5) == [new_one, new_two]
            record('the export waits for the paused bridge and returns the two original live IDs')
    record('revocation, deletion and a new batch take effect in the live document mount while the store is absent')

    def recovered():
        state = SESSION['read'](desk.run/'session.json')
        return state if state.get('portal_status') == 'running' and state['portal_permission_pid'] != permission_pid else None

    if stock_worker_recovery:
        new_worker = wait(lambda: stock_store_child(permission_pid, store_binary), 'the original bridge starts a new worker')
        assert new_worker != killed_pid
        actors.result['stock_worker_pids'] = dict(bridge=permission_pid, before=killed_pid, after=new_worker)
        replacement = SESSION['read'](desk.run/'session.json')
        assert replacement['portal_permission_pid'] == permission_pid
    else:
        replacement = wait(recovered, 'the original session restores the permission store')
    verify_permission_store(session, replacement['portal_permission_pid'], product, store_binary)
    assert mount['raw'] in mountinfo.read_text().splitlines()
    for field in ('portal_backend_pid', 'portal_documents_pid', 'portal_frontend_pid', 'compositor_pid', 'shell_pid'):
        assert replacement[field] == session[field]
    if desk.remote:
        lease = desk.control.request('remote_input_status')['remote_input']
        assert lease['phase'] == 'active' and lease['browser_lease'] == desk.remote.lease
    def persisted_permissions(document):
        try:
            return store(session, 'Lookup', 'ss', ['documents', document])[0]
        except RuntimeError as error:
            if error.args[0][0] == NOT_FOUND:
                return None
            raise

    expected_recovery = {
        'revoked': (original, {}),
        'deleted': (removed, None),
        'new_one': (new_one, {b.app_id: ['read']}),
        'new_two': (new_two, {b.app_id: ['read']}),
    }
    def mismatches():
        recovery = {name: dict(expected=expected, actual=persisted_permissions(document))
                    for name, (document, expected) in expected_recovery.items()}
        actors.result['permission_store_recovery'] = recovery
        return [name for name, check in recovery.items() if check['expected'] != check['actual']]

    if stock_worker_recovery:
        wait(lambda: not mismatches(), 'the original worker commits all queued document updates')
    else:
        differing = mismatches()
        assert not differing, f'Recovered database differs for: {", ".join(differing)}'
    record('the replacement store reads the changes with the original FUSE mount and session still live')

    expected = [(original, source, False, False), (removed, deleted, False, False),
                (ephemeral, transient, False, False), (new_one, extra_a, False, True), (new_two, extra_b, False, True)]
    if stock_restriction_recovery:
        verify_failed_restrictions(actors, database, session, store_binary, new_one, extra_a, new_two, extra_b,
                                   persisted_permissions, record, exit_before_recovery)
        expected[-1] = (new_two, extra_b, False, False)
    elif stock_batch_recovery:
        batch = []
        for upgrade in (True, False):
            batch.extend(verify_failed_batch(actors, database, session, [source, deleted], new_two,
                                             extra_b, record, desk.run/'portal-documents.log', upgrade=upgrade))
        expected.extend((doc, path, False, False) for doc, path in batch)
        healthy, = add(session, [deleted], a.app_id)
        wait(lambda: persisted_permissions(healthy) == {a.app_id: ['read']}, 'a fresh export after batch failure')
        assert all(persisted_permissions(doc) is None for doc, _ in batch)
        assert all(not actors.access(a, 'digest', exported(session, doc, path))['allowed'] for doc, path in batch)
        assert actors.access(a, 'digest', exported(session, healthy, deleted))['allowed']
        expected.append((healthy, deleted, True, False))
        record('a later successful export of the same file gets a fresh grant without reviving failed IDs')
    elif stock_write_recovery:
        path = home/'after-store-error.txt'
        path.write_text('A new document after store recovery\n')
        healthy = verify_stock_failed_write(actors, database, session, store_binary, original,
                                            original_uri, new_two, exported(session, new_two, extra_b), path, record)
        expected.append((healthy, path, False, True))
    elif not (stock_worker_recovery or store_recovery_only):
        verify_failed_write(actors, database, session, source, deleted, original, original_uri,
                            new_two, extra_b, record, strict_batch)
    return expected


@contextmanager
def observe_document_changes(session):
    changes = []

    def collect(message):
        if (message.message_type == MessageType.SIGNAL and message.path == STORE_PATH
                and message.interface == STORE and message.member == 'Changed'
                and message.signature == 'ssbva{sas}' and message.body[0] == 'documents'):
            changes.append(message.body[1])

    async def connect():
        return await asyncio.wait_for(MessageBus(bus_address=session['dbus_address']).connect(), 5)

    with asyncio.Runner() as runner:
        bus = runner.run(connect())
        try:
            bus.add_message_handler(collect)
            match = f"type='signal',sender='{STORE}',path='{STORE_PATH}',interface='{STORE}',member='Changed'"
            subscribe = Message(destination='org.freedesktop.DBus', path='/org/freedesktop/DBus',
                                interface='org.freedesktop.DBus', member='AddMatch', signature='s', body=[match])
            assert runner.run(asyncio.wait_for(bus.call(subscribe), 5)).message_type == MessageType.METHOD_RETURN

            def lookup(document):
                call = Message(destination=STORE, path=STORE_PATH, interface=STORE,
                               member='Lookup', signature='ss', body=['documents', document])
                reply = runner.run(asyncio.wait_for(bus.call(call), 5))
                assert reply.message_type == MessageType.METHOD_RETURN
                return reply.body[0]

            yield changes, lookup
        finally:
            bus.disconnect()
            runner.run(bus.wait_for_disconnect())


def failed_grant(actors, database, session, store_binary, document, app_id, permission):
    bridge = sender_pid(session, STORE)
    worker = stock_store_child(bridge, store_binary)
    assert worker is not None
    source_dir = database.parent
    saved_dir = source_dir.with_name(source_dir.name+'.saved')
    old_bytes = database.read_bytes()

    def replaced():
        current = stock_store_child(bridge, store_binary)
        return current if current is not None and current != worker else None

    source_dir.rename(saved_dir)
    try:
        source_dir.touch()
        expect_error(FAILED, actors.call, 'GrantPermissions', 'ssas', [document, app_id, [permission]])
        replacement = wait(replaced, 'the bridge retires the worker that failed to write', 5)
    finally:
        source_dir.unlink(missing_ok=True)
        saved_dir.rename(source_dir)
    assert database.read_bytes() == old_bytes and sender_pid(session, STORE) == bridge
    return dict(bridge=bridge, previous_worker=worker, current_worker=replacement, documents_response=FAILED)


def verify_stock_failed_write(actors, database, session, store_binary, original, original_uri,
                              existing, existing_uri, path, record):
    with observe_document_changes(session) as (changes, lookup):
        recovery = actors.result['stock_write_recovery'] = failed_grant(
            actors, database, session, store_binary, original, actors.a.app_id, 'read')
        assert lookup(original) == {} and original not in changes
        live_after_failure = actors.access(actors.a, 'digest', original_uri)['allowed']
        existing_after_failure = actors.access(actors.b, 'digest', existing_uri)['allowed']
        actors.result['stock_write_recovery']['live_after_failure'] = dict(
            failed_grant=live_after_failure, previous_grant=existing_after_failure)
        assert existing_after_failure
        record('a failed durable write retires the dirty worker without publishing the failed permission change')

        assert not actors.access(actors.b, 'writable', existing_uri)['allowed']
        recovery['upgrade'] = failed_grant(actors, database, session, store_binary,
                                           existing, actors.b.app_id, 'write')
        assert lookup(existing) == {actors.b.app_id: ['read']} and existing not in changes
        recovery['upgrade']['read'] = actors.access(actors.b, 'digest', existing_uri)['allowed']
        recovery['upgrade']['write'] = actors.access(actors.b, 'writable', existing_uri)['allowed']
        assert recovery['upgrade']['read']
        record('a failed upgrade leaves the original read grant on disk and readable on the live mount')

        healthy, = add(session, [path], actors.b.app_id)

        def healthy_grant():
            try:
                return store(session, 'Lookup', 'ss', ['documents', healthy])[0] == {actors.b.app_id: ['read']}
            except RuntimeError as error:
                if error.args[0][0] != NOT_FOUND:
                    raise
                return False

        wait(healthy_grant, 'the replacement worker saves the subsequent grant')
        assert lookup(original) == {} and original not in changes and healthy in changes
        actors.result['stock_write_recovery']['persisted_change_signals'] = changes
        actors.result['stock_write_recovery']['live_after_healthy_save'] = dict(
            failed_grant=actors.access(actors.a, 'digest', original_uri)['allowed'],
            previous_grant=actors.access(actors.b, 'digest', existing_uri)['allowed'],
            new_grant=actors.access(actors.b, 'digest', exported(session, healthy, path))['allowed'])
        assert actors.result['stock_write_recovery']['live_after_healthy_save']['previous_grant']
        assert actors.result['stock_write_recovery']['live_after_healthy_save']['new_grant']
        recovery['upgrade']['write_after_save'] = actors.access(actors.b, 'writable', existing_uri)['allowed']
        assert existing not in changes
        record('the next successful save publishes its own grant without committing the earlier failed grant')
    return healthy


def verify_failed_restrictions(actors, database, session, binary, first, first_path, second, second_path,
                               persisted, record, exit_before_recovery):
    a, b = actors.a, actors.b
    shared, deleted = exported(session, first, first_path), exported(session, second, second_path)
    actors.call('GrantPermissions', 'ssas', [first, a.app_id, ['read']])
    actors.call('GrantPermissions', 'ssas', [first, b.app_id, ['write']])
    wait(lambda: {app: set(bits) for app, bits in persisted(first).items()} ==
         {a.app_id: {'read'}, b.app_id: {'read', 'write'}}, 'two applications have distinct durable permissions')
    assert actors.access(a, 'digest', shared)['allowed'] and actors.access(b, 'writable', shared)['allowed']
    assert actors.access(b, 'digest', deleted)['allowed']
    before = database.read_bytes()
    directory = database.parent
    saved = directory.with_name(directory.name+'.saved')
    bridge = sender_pid(session, STORE)
    worker = stock_store_child(bridge, binary)
    assert worker is not None
    evidence = actors.result['restrictions'] = dict(shared=first, deleted=second)
    with observe_document_changes(session) as (changes, lookup):
        leave_offline = False
        directory.rename(saved)
        try:
            directory.touch()
            actors.call('RevokePermissions', 'ssas', [first, b.app_id, ['write']])
            wait(lambda: stock_store_child(bridge, binary) not in (None, worker), 'failed writer retired', 5)
            # The replacement cannot even read its table during this outage.
            actors.call('RevokePermissions', 'ssas', [first, a.app_id, ['read']])
            actors.call('Delete', 's', [second])
            expect_error(FAILED, store, session, 'Lookup', 'ss', ['documents', first])
            assert not actors.access(a, 'digest', shared)['allowed']
            assert actors.access(b, 'digest', shared)['allowed'] and not actors.access(b, 'writable', shared)['allowed']
            assert not actors.access(b, 'digest', deleted)['allowed']
            assert (saved/database.name).read_bytes() == before
            record('live write downgrade, read revocation and deletion hold throughout the storage outage')
            if exit_before_recovery:
                assert not changes, changes
                evidence['original_database'] = hashlib.sha256(before).hexdigest()
                leave_offline = True
                return
        finally:
            if not leave_offline:
                directory.unlink(missing_ok=True)
                saved.rename(directory)

        def committed():
            evidence.update(permissions=persisted(first), removed=persisted(second) is None)
            return evidence['permissions'] == {b.app_id: ['read']} and evidence['removed']

        # Even on timeout exercise both real clients after reopening. Check
        # persistence below, separately from access on the new FUSE mount.
        try:
            wait(committed, 'restrictions persist after recovery without another client write', 6)
        except AssertionError:
            evidence['committed'] = False
        else:
            evidence['committed'] = True
        evidence['stored'] = lookup(first)
        evidence['database_changed'] = database.read_bytes() != before
        assert sender_pid(session, STORE) == bridge
        assert sender_pid(session, DOCUMENTS) == session['portal_documents_pid']
        assert second not in actors.call('List', 's', [''])[0] and second_path.read_text() == second_path.name+'\n'
        evidence['changes'] = changes
        record('the original mount and bridge remain live and the source file is intact')


def verify_failed_batch(actors, database, session, paths, existing, existing_path, record, log, *, upgrade):
    before, = actors.call('List', 's', [''])
    original = database.read_bytes()
    directory = database.parent
    saved = directory.with_name(directory.name+'.saved')
    with observe_document_changes(session) as (changes, lookup):
        directory.rename(saved)
        try:
            directory.touch()
            if upgrade:
                expect_error(FAILED, actors.call, 'GrantPermissions', 'ssas', [existing, actors.b.app_id, ['write']])
            # Clients receive an error now. Recover the actual transient IDs
            # from the locked daemon's verbose log to probe both FUSE paths.
            offset = log.stat().st_size
            expect_error(FAILED, add, session, paths, actors.a.app_id)
            ids = [line.split()[-1] for line in log.read_bytes()[offset:].decode().splitlines()
                   if line.startswith('XDP: create_doc ')]
            assert len(set(ids)) == len(paths) and not set(ids).intersection(before)
            batch = list(zip(ids, paths, strict=True))
            evidence = dict(created_ids=ids, after_upgrade=upgrade)
            actors.result.setdefault('failed_batches', []).append(evidence)

            def retired():
                return documents(session, 'List', 's', [''])[0] == before

            try:
                wait(retired, 'all failed exports retire from the original document mount', 5)
            finally:
                evidence['still_listed'] = sorted(set(actors.call('List', 's', [''])[0]) - set(before))
                evidence['readable'] = [actors.access(actors.a, 'digest', exported(session, doc, path))['allowed']
                                        for doc, path in batch]
            assert not any(evidence['readable'])
            assert actors.access(actors.b, 'digest', exported(session, existing, existing_path))['allowed']
            assert not actors.access(actors.b, 'writable', exported(session, existing, existing_path))['allowed']
        finally:
            directory.unlink(missing_ok=True)
            saved.rename(directory)
        assert database.read_bytes() == original
        assert lookup(existing) == {actors.b.app_id: ['read']} and {existing, *ids}.isdisjoint(changes)
        assert session['portal_documents_pid'] == sender_pid(session, DOCUMENTS)
        assert all(path.read_text() == path.name+'\n' for path in paths)
        record('a batch following a failed write upgrade retires and the original grant remains read-only' if upgrade
               else 'an unsaved batch disappears from the same mount without changing source files or an unrelated grant')
        return batch


def verify_failed_write(actors, database, session, source, deleted, original, original_uri, new_two, extra_b, record, strict_batch):
    a, b = actors.a, actors.b
    source_dir = database.parent
    saved_dir = source_dir.with_name(source_dir.name+'.saved')
    old_bytes = database.read_bytes()
    source_dir.rename(saved_dir)
    try:
        source_dir.touch()
        if not strict_batch:
            expect_error(FAILED, actors.call, 'GrantPermissions', 'ssas', [original, a.app_id, ['read']])
        before, = actors.call('List', 's', [''])
        expect_error(FAILED, add, session, [source, deleted], a.app_id)
        after, = actors.call('List', 's', [''])
        assert before == after
        assert not actors.access(a, 'digest', original_uri)['allowed']
        assert actors.access(b, 'digest', exported(session, new_two, extra_b))['allowed']
    finally:
        source_dir.unlink(missing_ok=True)
        saved_dir.rename(source_dir)
    assert database.read_bytes() == old_bytes
    record('a failed durable write rolls back a grant and every entry in a batch')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), help='use a workspace compositor build')
    runtime = parser.add_mutually_exclusive_group()
    runtime.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    runtime.add_argument('--upstream-portal-version', choices=('1.22.1',))
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument('--strict-batch', action='store_true',
                          help='check the AddFull error independently of the GrantPermissions assertion')
    recovery.add_argument('--stock-worker-recovery', action='store_true',
                          help='test worker replacement behind the live Luma bridge with the original portal')
    recovery.add_argument('--store-recovery-only', action='store_true',
                          help='test public store recovery and persistence across a session reopen')
    recovery.add_argument('--stock-write-recovery', action='store_true',
                          help='verify the stock store rolls back its cache after a failed durable write')
    recovery.add_argument('--stock-batch-recovery', action='store_true',
                          help='check failed persistent AddFull exports on the original mount and after reopening')
    recovery.add_argument('--stock-restriction-recovery', action='store_true',
                          help='check that a failed revocation and deletion survive reopening after storage recovers')
    parser.add_argument('--exit-before-recovery', action='store_true',
                        help='keep the database inaccessible until the original session has stopped')
    parser.add_argument('--require-live-write-rollback', action='store_true',
                        help='also require the failed grant to stay denied in the existing mount')
    parser.add_argument('--flatpak-fixture', type=Path, metavar='DIR',
                        help='use the prepared original Flatpak installation for the sandbox clients')
    args = parser.parse_args()
    if args.exit_before_recovery and not args.stock_restriction_recovery:
        parser.error('--exit-before-recovery requires --stock-restriction-recovery')
    if args.profile and args.installed_bundle:
        parser.error('--profile selects a workspace build')
    if args.require_live_write_rollback and not args.stock_write_recovery:
        parser.error('--require-live-write-rollback requires --stock-write-recovery')
    if args.flatpak_fixture:
        args.flatpak_fixture = args.flatpak_fixture.resolve(strict=True)
    enter_namespace(Path(__file__).resolve())
    product, launcher, package = ROOT, None, None
    from portal_frontend import default_version

    portal_version = args.upstream_portal_version or default_version()
    flags = ['--with-flatpak-document-portal' if args.flatpak_fixture else '--with-document-portal']
    if args.profile:
        flags.extend(('--profile', args.profile))
    if args.installed_bundle:
        from releasectl import Releases
        releases = Releases(Path(args.installed_bundle[0]))
        package_name = args.installed_bundle[1]
        product, package = releases.validate(package_name)
        portal_version = package.get('portal', {}).get('version')
        launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', package_name, '--']
        proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
        portal_bin = proof['portal_frontend_path'](product)[0].parent
    elif portal_version:
        from portal_upstream_runtime import verify as verify_upstream

        if args.upstream_portal_version:
            flags.extend(('--upstream-portal-version', args.upstream_portal_version))
        portal_bin = verify_upstream()/'libexec'
    else:
        from portal_frontend_build import verify as verify_frontend

        portal_bin = verify_frontend().parent
    if (args.stock_worker_recovery or args.stock_write_recovery or args.stock_batch_recovery
            or args.stock_restriction_recovery) and not portal_version:
        parser.error('stock recovery requires the original Permission Store')
    base = Path(tempfile.mkdtemp(prefix='document-permission-persistence-', dir=verification_root(ROOT)))
    print(base, flush=True)
    home, profile = base/'home', base/'profile'
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    for name in ('revoked.txt', 'deleted.txt', 'transient.txt', 'new-one.txt', 'new-two.txt'):
        (home/name).write_text(name+'\n')
    database = profile/'data/flatpak/db/documents'
    reference = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = [path_identity(path) for path in reference]
    sources = ['scripts/run-session.py', 'scripts/portal_documents.py']
    if portal_version:
        sources.extend(('dependencies/portal/modern-source.json', 'scripts/portal_permission_bridge.py'))
        for module in ('scripts/document_restrictions.py', 'scripts/portal_document_receipts.py'):
            if (product/module).is_file():
                sources.append(module)
    else:
        sources.extend(('dependencies/portal/frontend-source.json',
                        'dependencies/portal/0006-persist-document-permissions-in-document-portal.patch'))
    result = dict(passed=False, remote=args.remote_input, checks=[], exit_before_recovery=args.exit_before_recovery,
                  require_live_write_rollback=args.require_live_write_rollback,
                  fault='stock worker exit' if args.stock_worker_recovery else 'public name owner exit',
                  scope='strict AddFull' if args.strict_batch else
                        'stock restriction recovery' if args.stock_restriction_recovery else
                        'stock batch write recovery' if args.stock_batch_recovery else
                        'stock worker write recovery' if args.stock_write_recovery else
                        'store recovery' if (args.stock_worker_recovery or args.store_recovery_only) else
                        'store recovery and durable write failure',
                  sources={path: hashlib.sha256((product/path).read_bytes()).hexdigest() for path in sources})
    result['sources']['scripts/verify-document-permission-persistence.py'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if args.flatpak_fixture:
        from flatpak_document_client import fixture_digests

        result['flatpak_fixture'] = fixture_digests(args.flatpak_fixture)

    def record(check):
        result['checks'].append(check)
        print(check, flush=True)

    try:
        with SESSION['launch'](base/'first'/'session', home, profile, demo=False, remote=args.remote_input,
                               extra_args=flags, launcher=launcher, session_root=product) as (_, session):
            if package:
                proof['verify_compositor'](session, product, package)
            binary = portal_bin/'xdg-document-portal'
            assert sender_pid(session, DOCUMENTS) == session['portal_documents_pid']
            exe = (verify_documents_worker(session, binary) if portal_version and
                   (product/'scripts/portal_document_receipts.py').exists() else
                   Path('/proc', str(session['portal_documents_pid']), 'exe')).resolve(strict=True)
            assert exe == portal_bin/'xdg-document-portal'
            result['document_portal_sha256'] = hashlib.sha256(exe.read_bytes()).hexdigest()
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, base/'first'/'session', control) if args.remote_input else None
                try:
                    desk = SESSION['Desktop'](base/'first'/'session', session, control, remote)
                    first = result['first_session'] = {}
                    actors = SandboxValidation(session=session, run=base/'first', result=first,
                                               flatpak_fixture=args.flatpak_fixture)
                    try:
                        actors.check_identities()
                        expected = first_session(desk, actors, home, database, product, portal_bin, record,
                                                 stock_worker_recovery=args.stock_worker_recovery,
                                                 store_recovery_only=args.store_recovery_only,
                                                 stock_write_recovery=args.stock_write_recovery,
                                                 stock_batch_recovery=args.stock_batch_recovery,
                                                 stock_restriction_recovery=args.stock_restriction_recovery,
                                                 strict_batch=args.strict_batch,
                                                 exit_before_recovery=args.exit_before_recovery)
                    finally:
                        actors.close()
                finally:
                    if remote:
                        remote.close(control)
        reap_adopted()
        if args.exit_before_recovery:
            directory = database.parent
            saved = directory.with_name(directory.name+'.saved')
            assert directory.is_file() and directory.stat().st_size == 0
            directory.unlink()
            saved.rename(directory)
            assert hashlib.sha256(database.read_bytes()).hexdigest() == first['restrictions']['original_database']
            record('the original session stopped before storage returned with its old grants intact')
        with SESSION['launch'](base/'second'/'session', home, profile, demo=False,
                               extra_args=flags, launcher=launcher, session_root=product) as (_, session):
            second = result['second_session'] = {}
            actors = SandboxValidation(session=session, run=base/'second', result=second,
                                       flatpak_fixture=args.flatpak_fixture)
            try:
                actors.check_identities()
                if args.stock_restriction_recovery:
                    fault = first['restrictions']
                    shared = exported(session, fault['shared'], home/'new-one.txt')
                    deleted = exported(session, fault['deleted'], home/'new-two.txt')
                    checks = {
                        'a_read': actors.access(actors.a, 'digest', shared),
                        'b_read': actors.access(actors.b, 'digest', shared),
                        'b_write': actors.access(actors.b, 'writable', shared),
                        'deleted_read': actors.access(actors.b, 'digest', deleted),
                    }
                    restored = second['restrictions'] = {key: event['allowed'] for key, event in checks.items()}
                    assert restored == dict(a_read=False, b_read=True, b_write=False, deleted_read=False), restored
                    # An unavailable FUSE service or I/O failure is not proof of revocation.
                    for key in ('a_read', 'deleted_read'):
                        assert checks[key]['errno'] in (errno.ENOENT, errno.EACCES, errno.EPERM), checks[key]
                    assert checks['b_write']['errno'] in (errno.EACCES, errno.EPERM, errno.EROFS), checks['b_write']
                    assert checks['b_read']['sha256'] == hashlib.sha256(b'new-one.txt\n').hexdigest()
                    for name in ('new-one.txt', 'new-two.txt'):
                        assert (home/name).read_bytes() == (name + '\n').encode()
                    info = actors.call('Info', 's', [fault['shared']])
                    assert os.fsdecode(bytes(info[0]).rstrip(b'\0')) == str(home/'new-one.txt'), info
                    assert info[1] == {actors.b.app_id: ['read']}, info
                    assert fault['deleted'] not in actors.call('List', 's', [''])[0]
                    record('the reopened mount exposes the original bytes and only the surviving read grant')
                    if args.exit_before_recovery:
                        assert store(session, 'Lookup', 'ss', ['documents', fault['shared']])[0] == {actors.b.app_id: ['read']}
                        expect_error(NOT_FOUND, store, session, 'Lookup', 'ss', ['documents', fault['deleted']])
                        record('restrictions survive logout before storage recovery and are durable on reopen')
                    else:
                        assert fault['committed'] and fault['database_changed']
                        assert fault['stored'] == {actors.b.app_id: ['read']}
                        assert fault['changes'].count(fault['shared']) == 2 and fault['changes'].count(fault['deleted']) == 1
                        record('only committed restrictions publish changes and reopening restores no removed access')
                for document, path, a_read, b_read in expected:
                    uri = exported(session, document, path)
                    assert actors.access(actors.a, 'digest', uri)['allowed'] == a_read
                    assert actors.access(actors.b, 'digest', uri)['allowed'] == b_read
            finally:
                actors.close()
        reap_adopted()
        record('a fresh session with the same profile keeps revocation, deletion and durable grants in force')
        assert before == [path_identity(path) for path in reference]
        for run in (base/'first'/'session', base/'second'/'session'):
            assert SESSION['read'](run/'document-cleanup.json')['unmounted']
        record('both test mounts retire and the reference display is intact')
        if package:
            assert releases.validate(package_name)[1] == package
            result['installed_bundle'] = dict(commit=package['commit'], sealed_after_run=True)
            record('the installed package seal remains valid after the permission tests')
        if args.require_live_write_rollback:
            live = first['stock_write_recovery']
            assert not (live['live_after_failure']['failed_grant'] or live['live_after_healthy_save']['failed_grant']), (
                'The grant whose durable write failed remains readable in the original mount')
            record('the original mount continues to deny the grant after the store recovers and writes again')
            assert not (live['upgrade']['write'] or live['upgrade']['write_after_save']), (
                'The read-only document remains writable after a failed permission upgrade')
            record('the original mount denies the failed write upgrade before and after a later save')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
