"""Keep the original Permission Store behind Luma's session-bus access policy."""
import argparse
import asyncio
from contextlib import suppress
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory

from portal_runtime import verify
from document_restrictions import Restrictions, export_identity, grant_identity
from desktop_catalog import scan_catalog
from mime_associations import Associations

sys.path.insert(0, str(verify()))
from dbus_next import Message, MessageFlag, MessageType, NameFlag, RequestNameReply, Variant
from dbus_next.aio import MessageBus


STORE = 'org.freedesktop.impl.portal.PermissionStore'
PATH = '/org/freedesktop/impl/portal/PermissionStore'
DOCUMENTS = 'org.freedesktop.portal.Documents'
DOCUMENTS_PATH = '/org/freedesktop/portal/documents'
FRONTEND = 'org.freedesktop.portal.Desktop'
BUS = 'org.freedesktop.DBus'
WRITE = {'Set': 'sbsa{sas}v', 'Delete': 'ss', 'SetValue': 'sbsv',
         'SetPermission': 'sbssas', 'DeletePermission': 'sss'}
READ = {'Lookup': 'ss', 'GetPermission': 'sss', 'List': 's'}
METHODS = READ | WRITE
TABLE = re.compile(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*')
PROPERTIES = 'org.freedesktop.DBus.Properties'
ERROR = 'org.freedesktop.portal.Error.'
CHANGED = f"type='signal',sender='{STORE}',path='{PATH}',interface='{STORE}',member='Changed'"
UNDELIVERED = {BUS+'.Error.NameHasNoOwner', BUS+'.Error.ServiceUnknown'}


def delegate_open(mime):
    if mime.startswith('x-scheme-handler/'):
        return True
    if mime == 'inode/directory':
        return False
    # A cold D-Bus Open can still be cancelled until the receiving app
    # obtains its bus name. Give the backend that lifetime for native apps.
    entries, _ = scan_catalog(os.environ, for_handlers=True)
    handlers = Associations(entries, os.environ, None).associated(mime)
    return any(entries[key].dbus_name and not entries[key].isolated for key in handlers)


async def bus_call(bus, member, signature, body):
    return await bus.call(Message(destination=BUS, path='/org/freedesktop/DBus',
                                  interface=BUS, member=member, signature=signature, body=body))


async def name_owner(bus, name):
    reply = await bus_call(bus, 'GetNameOwner', 's', [name])
    return reply.body[0] if reply.message_type == MessageType.METHOD_RETURN else None


class Bridge:
    def __init__(self, session, private, worker, worker_owner, documents_program, supervisor, journal=None):
        self.session = session
        self.private = private
        self.worker = worker
        self.worker_owner = worker_owner
        self.worker_changed = asyncio.Condition()
        self.documents_program = documents_program
        self.supervisor = supervisor
        self.pending = set()
        self.restrictions = {}
        self.journal = journal
        self.retry_ready = asyncio.Event()
        self.writes = asyncio.Lock()
        self.document_change = None
        self.recovery_documents = None

    async def document_writer(self, sender):
        if await name_owner(self.session, DOCUMENTS) != sender:
            return False
        reply = await bus_call(self.session, 'GetConnectionUnixProcessID', 's', [sender])
        if reply.message_type != MessageType.METHOD_RETURN:
            return False
        try:
            process = Path('/proc', str(reply.body[0]))
            state = (process/'stat').read_text().rsplit(') ', 1)[1].split()
            approved = (int(state[1]) == self.supervisor and
                        (process/'exe').resolve(strict=True) == Path(sys.executable).resolve() and
                        (process/'cwd').resolve(strict=True) == Path.cwd() and
                        (process/'cmdline').read_bytes().split(b'\0')[1:3] ==
                        [b'scripts/portal_document_receipts.py', os.fsencode(self.documents_program)])
            if approved:
                children = (process/'task'/process.name/'children').read_text().split()
                approved = len(children) == 1 and Path('/proc', children[0], 'exe').resolve() == self.documents_program
        except (OSError, ValueError, IndexError):
            return False
        return approved and await name_owner(self.session, DOCUMENTS) == sender

    def signal(self, message):
        if (message.message_type == MessageType.SIGNAL and message.sender == self.worker_owner
                and message.path == PATH and message.interface == STORE and message.member == 'Changed'
                and message.signature == 'ssbva{sas}'):
            if message.body[0] == 'documents':
                # The original worker signals the in-memory change before saving.
                self.document_change = message.body
            else:
                self.publish_change(message.body)

    def publish_change(self, body):
        self.session.send(Message.new_signal(PATH, STORE, 'Changed', 'ssbva{sas}', body))

    def call(self, message):
        if message.message_type != MessageType.METHOD_CALL or message.path != PATH:
            return False
        task = asyncio.create_task(self.reply(message))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)
        return True

    async def reply(self, message):
        try:
            async with asyncio.timeout(5):
                reply = await self.forward(message)
        except (OSError, TimeoutError, EOFError):
            reply = Message.new_error(message, ERROR+'Failed', 'The permission store is unavailable')
        if not message.flags & MessageFlag.NO_REPLY_EXPECTED:
            self.session.send(reply)

    async def forward(self, message):
        if message.interface == STORE:
            signature = METHODS.get(message.member)
            if signature is None or signature != message.signature or not TABLE.fullmatch(message.body[0]):
                return Message.new_error(message, ERROR+'InvalidArgument', 'Invalid permission store request')
            documents = message.body[0] == 'documents'
            writing = message.member in WRITE
            if writing or documents:
                async with self.writes:
                    if documents and writing and not await self.document_writer(message.sender):
                        return Message.new_error(message, ERROR+'NotAllowed', 'The document service owns that table')
                    if documents and writing:
                        return await self.write_document(message)
                    return await self.upstream(message)
        elif not ((message.interface == PROPERTIES and message.member in ('Get', 'GetAll'))
                  or (message.interface == 'org.freedesktop.DBus.Introspectable' and
                      message.member == 'Introspect')):
            return Message.new_error(message, BUS+'.Error.UnknownMethod', 'Unknown permission store request')
        return await self.upstream(message)

    async def write_document(self, message):
        # A newer operation supersedes a queued restriction on the same grant.
        member, body = message.member, message.body
        document = body[1] if member in ('Delete', 'DeletePermission') else body[2]
        app = body[3] if member == 'SetPermission' else body[2] if member == 'DeletePermission' else None
        for key in list(self.restrictions):
            if key[0] == document and (app is None or key[1] in (None, app)):
                del self.restrictions[key]
        reply = await self.upstream(message, document_write=True, recovery_key=(document, app))
        if self.journal and reply.message_type == MessageType.METHOD_RETURN:
            self.update_record(self.journal.committed, document, app)
        return reply

    @staticmethod
    def update_record(operation, *args):
        try:
            operation(*args)
        except (OSError, ValueError):
            # A second storage fault must not disable live compensation.
            print("Document recovery record unavailable", file=sys.stderr, flush=True)

    def queue_restriction(self, key, message):
        member, body = message.member, message.body
        if member in ('Delete', 'DeletePermission') or (member == 'SetPermission' and not body[1]):
            self.restrictions[key] = message
            self.retry_ready.set()
            if self.journal:
                self.update_record(self.journal.restrict, *key, body[4] if member == 'SetPermission' else [])

    async def restore_restrictions(self):
        # Run before publishing the public name or starting a new Documents mount.
        owner = self.worker_owner
        for (document, app), (expected, target) in list(self.journal.pending.items()):
            stored = await self.stored_document(owner, document)
            if stored.sender != owner:
                raise RuntimeError('The permission worker changed during recovery')
            if stored.message_type == MessageType.METHOD_RETURN and stored.signature == 'a{sas}v':
                grants, value = stored.body
                if expected == grant_identity(export_identity(value), grants, app):
                    if app is None:
                        member, body = 'Delete', ['documents', document]
                    elif set(target) < set(grants.get(app, ())):
                        member = 'SetPermission' if target else 'DeletePermission'
                        body = (['documents', False, document, app, target] if target else
                                ['documents', document, app])
                    else:
                        raise ValueError('Recovery cannot add document permissions')
                    reply = await self.private.call(Message(destination=owner, path=PATH, interface=STORE,
                        member=member, signature=WRITE[member], body=body))
                    if reply.sender != owner or reply.message_type != MessageType.METHOD_RETURN:
                        raise RuntimeError('The document restriction is not durable')
            elif stored.error_name != ERROR+'NotFound':
                raise RuntimeError('Could not verify the stored document')
            self.journal.committed(document, app)

    async def retry_restriction(self, document, app, message):
        owner = self.worker_owner
        if not owner:
            return False
        stored = await self.stored_document(owner, document)
        if stored.sender != owner or stored.signature != 'a{sas}v':
            return stored.sender == owner and stored.error_name == ERROR+'NotFound'
        # Never reconstruct an export or add rights, even when the original
        # worker could not read its table during the outage.
        target = set(message.body[4]) if message.member == 'SetPermission' else set()
        if app is not None and not target < set(stored.body[0].get(app, ())):
            return True
        if not await self.document_writer(message.sender):
            return False
        deleting = app is None
        info = await self.session.call(Message(destination=message.sender, path=DOCUMENTS_PATH,
            interface=DOCUMENTS, member='List' if deleting else 'Info', signature='s',
            body=['' if deleting else document]))
        if info.sender != message.sender or info.signature != ('a{say}' if deleting else 'aya{sas}'):
            return False
        if deleting:
            if document in info.body[0]:
                return True
        elif set(info.body[1].get(app, ())) != target:
            return True
        if self.worker_owner != owner or not await self.document_writer(message.sender):
            return False
        reply = await self.upstream(message, document_write=True)
        return reply.message_type == MessageType.METHOD_RETURN or reply.error_name == ERROR+'NotFound'

    async def recover_restrictions(self):
        delay = 0.1
        while True:
            await self.retry_ready.wait()
            self.retry_ready.clear()
            await asyncio.sleep(delay)
            for key in list(self.restrictions):
                async with self.writes:
                    message = self.restrictions.get(key)
                    if message is None:
                        continue
                    with suppress(OSError, EOFError, TimeoutError):
                        async with asyncio.timeout(2):
                            if await self.retry_restriction(*key, message):
                                del self.restrictions[key]
                                if self.journal:
                                    self.update_record(self.journal.committed, *key)
            if self.restrictions:
                self.retry_ready.set()
                delay = min(delay * 2, 1)
            else:
                delay = 0.1

    async def stored_document(self, owner, document):
        return await self.private.call(Message(destination=owner, path=PATH, interface=STORE,
            member='Lookup', signature='ss', body=['documents', document]))

    async def cache_document(self, owner, document):
        stored = await self.stored_document(owner, document)
        if (stored.sender == owner and stored.message_type == MessageType.METHOD_RETURN
                and stored.signature == 'a{sas}v'):
            self.journal.observe(document, *stored.body)

    async def remember_documents(self, owner, sender, affected):
        # A replacement worker may be unable to load the database at all
        # while storage is offline. Under the write lock the only ID missing
        # from the old table could be the one touched by a failed deletion.
        self.recovery_documents = None
        with suppress(TimeoutError, OSError, EOFError):
            async with asyncio.timeout(1):
                reply = await self.private.call(Message(destination=owner, path=PATH, interface=STORE,
                    member='List', signature='s', body=['documents']))
            if (reply.sender == owner and reply.message_type == MessageType.METHOD_RETURN
                    and reply.signature == 'as'):
                self.recovery_documents = sender, frozenset(reply.body[0]) | {affected}
                if self.journal:
                    async with asyncio.timeout(0.5):
                        for document in reply.body[0]:
                            if document != affected and document not in self.journal.known:
                                await self.cache_document(owner, document)

    async def is_new_export(self, owner, message):
        # Set(create=True) can also replace an existing entry. A lookup
        # failure alone is never evidence that the document is new.
        _, create, document, grants, _ = message.body
        if not create or grants:
            return False
        stored = await self.stored_document(owner, document)
        if stored.sender != owner or stored.message_type != MessageType.ERROR:
            return False
        if self.recovery_documents is not None:
            sender, known = self.recovery_documents
            if sender != message.sender or document in known:
                return False
            if stored.error_name == ERROR+'Failed':
                return True
        return stored.error_name == ERROR+'NotFound'

    async def retire_failed_export(self, message):
        # Delete only the new export from this same Documents instance.
        # Documents.Delete invalidates its FUSE paths, leaving host files intact.
        document = message.body[2]
        async with asyncio.timeout(1):
            reply = await self.session.call(Message(destination=message.sender, path=DOCUMENTS_PATH,
                interface=DOCUMENTS, member='Delete', signature='s', body=[document]))
            if reply.message_type != MessageType.METHOD_RETURN and reply.error_name != ERROR+'NotFound':
                print('Documents could not retire an unsaved export', file=sys.stderr, flush=True)

    async def revoke_failed_grant(self, message, changed, before):
        # Documents updates the live FUSE mount before the asynchronous save.
        # Use its public API on the same authenticated owner. Never regrant a
        # revoked permission or roll a different application back with it.
        table, _, document, app, permissions = message.body
        added = set(permissions) - before
        if (not added or changed[:3] != [table, document, False]
                or set(changed[4].get(app, ())) != set(permissions)):
            return
        async with asyncio.timeout(1):
            info = await self.session.call(Message(destination=message.sender, path=DOCUMENTS_PATH,
                interface=DOCUMENTS, member='Info', signature='s', body=[document]))
            if (info.message_type != MessageType.METHOD_RETURN or info.signature != 'aya{sas}'
                    or set(info.body[1].get(app, ())) != set(permissions)):
                return
            result = await self.session.call(Message(destination=message.sender, path=DOCUMENTS_PATH,
                interface=DOCUMENTS, member='RevokePermissions', signature='ssas',
                body=[document, app, sorted(added)]))
            if result.message_type != MessageType.METHOD_RETURN:
                print('Documents could not revoke a failed grant', file=sys.stderr, flush=True)

    async def upstream(self, message, *, document_write=False, recovery_key=None):
        previous = None
        while True:
            async with self.worker_changed:
                await self.worker_changed.wait_for(lambda: self.worker_owner and self.worker_owner != previous)
                owner = self.worker_owner
            before = None
            new_export = document_write and message.member == 'Set' and await self.is_new_export(owner, message)
            if self.journal and document_write and message.member in ('Delete', 'DeletePermission'):
                await self.cache_document(owner, message.body[1])
            if document_write and message.member == 'SetPermission' and not message.body[1]:
                stored = await self.stored_document(owner, message.body[2])
                if (stored.sender == owner and stored.message_type == MessageType.METHOD_RETURN
                        and stored.signature == 'a{sas}v'):
                    before = set(stored.body[0].get(message.body[3], ()))
                    if self.journal:
                        self.journal.observe(message.body[2], *stored.body)
                # RevokePermissions queues a SetPermission of its own. If it
                # restores exactly the durable state, there is nothing to save
                # or signal, even if the filesystem is still unavailable.
                if before == set(message.body[4]):
                    return Message.new_method_return(message)
            if document_write:
                self.document_change = None
            try:
                reply = await self.private.call(Message(destination=owner, path=PATH, interface=message.interface,
                                                        member=message.member, signature=message.signature, body=message.body))
            except (asyncio.CancelledError, OSError, EOFError):
                if document_write:
                    self.retire_worker(owner)
                raise
            if (reply.sender == owner and message.interface == STORE and message.body[0] == 'documents'
                    and reply.message_type == MessageType.METHOD_RETURN):
                self.recovery_documents = None
                if self.journal and message.member == 'Lookup' and reply.signature == 'a{sas}v':
                    self.journal.observe(message.body[1], *reply.body)
            failed_write = (document_write and reply.sender == owner and reply.message_type == MessageType.ERROR
                            and reply.error_name == ERROR+'Failed')
            if failed_write and recovery_key is not None:
                self.queue_restriction(recovery_key, message)
            if document_write and self.document_change is not None:
                changed, self.document_change = self.document_change, None
                if reply.message_type == MessageType.METHOD_RETURN:
                    if self.journal:
                        if changed[2]:
                            self.journal.known.pop(changed[1], None)
                        else:
                            self.journal.observe(changed[1], changed[4], changed[3])
                    self.publish_change(changed)
                else:
                    try:
                        if failed_write:
                            await self.remember_documents(owner, message.sender, changed[1])
                        if before is not None:
                            await self.revoke_failed_grant(message, changed, before)
                        elif failed_write and new_export and changed[:3] == ['documents', message.body[2], False]:
                            await self.retire_failed_export(message)
                    finally:
                        self.retire_worker(owner)
            elif failed_write and new_export:
                # An inaccessible table fails before publishing Changed.
                await self.retire_failed_export(message)
            if reply.message_type != MessageType.ERROR or reply.sender != BUS or reply.error_name not in UNDELIVERED:
                break
            # Only the broker can prove that a request never reached the old
            # process. A timeout after delivery is ambiguous and must not retry.
            previous = owner
        if reply.message_type == MessageType.ERROR:
            # Delegate application selection to Luma's AppChooser by default.
            # This is a session policy, never a write to the user's store.
            # Preserve explicit records and keep ordinary Lookup calls intact.
            if (message.interface == STORE and message.member == 'Lookup'
                    and message.body[0] == 'desktop-used-apps'
                    and reply.error_name == ERROR+'NotFound'
                    and message.sender == await name_owner(self.session, FRONTEND)
                    and await asyncio.to_thread(delegate_open, message.body[1])):
                policy = Variant('a{sv}', {'always-ask': Variant('b', True)})
                return Message.new_method_return(message, 'a{sas}v', [{}, policy])
            return Message.new_error(message, reply.error_name, reply.body[0] if reply.body else '')
        return Message.new_method_return(message, reply.signature, reply.body)

    def retire_worker(self, owner):
        if self.worker_owner == owner:
            # Reload the persisted tables before handling another request. A
            # later write must not save a change the worker failed to commit.
            self.worker_owner = None
            with suppress(ProcessLookupError):
                self.worker.kill()

    async def publish_worker(self, worker, owner):
        async with self.worker_changed:
            self.worker = worker
            self.worker_owner = owner
            self.worker_changed.notify_all()


async def run(program, runtime):
    supervisor = os.getppid()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    children = []
    connections = []
    tasks = []
    bridge = None

    async def spawn(*argv, **options):
        process = await asyncio.create_subprocess_exec('setpriv', '--pdeathsig', 'TERM', *argv, **options)
        children.append(process)
        return process

    async def start_worker():
        worker = await spawn(str(program), env=dict(os.environ, DBUS_SESSION_BUS_ADDRESS=address))
        while not (owner := await name_owner(private, STORE)):
            if worker.returncode is not None:
                raise RuntimeError('The original Permission Store exited during startup')
            await asyncio.sleep(.05)
        peer = await bus_call(private, 'GetConnectionUnixProcessID', 's', [owner])
        if peer.message_type != MessageType.METHOD_RETURN or peer.body != [worker.pid]:
            raise RuntimeError('The private Permission Store name belongs to another process')
        return worker, owner

    async def watch_worker(worker):
        restarts = []
        while True:
            await worker.wait()
            children.remove(worker)
            await bridge.publish_worker(None, None)
            now = loop.time()
            restarts = [when for when in restarts if now - when < 20]
            if len(restarts) >= 3:
                raise RuntimeError('The Permission Store worker restarted too often')
            restarts.append(now)
            await asyncio.sleep(.25)
            async with asyncio.timeout(4):
                worker, owner = await start_worker()
            await bridge.publish_worker(worker, owner)

    with TemporaryDirectory(prefix='permission-', dir=runtime) as directory:
        try:
            async with asyncio.timeout(5):
                daemon = await spawn('dbus-daemon', '--session', '--nofork', '--print-address=1',
                                     f'--address=unix:path={directory}/bus', stdout=subprocess.PIPE)
                address = (await daemon.stdout.readline()).decode().strip()
                private = await MessageBus(bus_address=address).connect()
                connections.append(private)
                worker, owner = await start_worker()
                match = await bus_call(private, 'AddMatch', 's', [CHANGED])
                if match.message_type != MessageType.METHOD_RETURN:
                    raise RuntimeError('Could not subscribe to Permission Store changes')
                session = await MessageBus().connect()
                connections.append(session)
                journal = Restrictions(Path(os.environ['XDG_STATE_HOME'])/'document-restrictions.json')
                bridge = Bridge(session, private, worker, owner, program.with_name('xdg-document-portal'), supervisor, journal)
                await bridge.restore_restrictions()
                session.add_message_handler(bridge.call)
                private.add_message_handler(bridge.signal)
                if await session.request_name(STORE, NameFlag.DO_NOT_QUEUE) != RequestNameReply.PRIMARY_OWNER:
                    raise RuntimeError('Could not own the session Permission Store name')
            tasks = [asyncio.create_task(wait) for wait in
                     (bridge.recover_restrictions(), stop.wait(), daemon.wait(), watch_worker(worker), session.wait_for_disconnect(), private.wait_for_disconnect())]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if not stop.is_set():
                for task in done:
                    task.result()
                raise RuntimeError('A Permission Store dependency exited')
        finally:
            if bridge:
                tasks.extend(bridge.pending)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for connection in connections:
                connection.disconnect()
            for child in reversed(children):
                if child.returncode is None:
                    with suppress(ProcessLookupError):
                        child.terminate()
            try:
                async with asyncio.timeout(3):
                    await asyncio.gather(*(child.wait() for child in children))
            except TimeoutError:
                for child in children:
                    if child.returncode is None:
                        with suppress(ProcessLookupError):
                            child.kill()
                await asyncio.gather(*(child.wait() for child in children))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('program', type=Path)
    parser.add_argument('runtime', type=Path)
    args = parser.parse_args()
    asyncio.run(run(args.program.resolve(strict=True), args.runtime))


if __name__ == '__main__':
    main()
