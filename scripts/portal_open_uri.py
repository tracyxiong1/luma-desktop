"""Finish standard AppChooser requests and forward confirmed launches to the worker."""
import asyncio
from configparser import Error as ConfigError
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import socket
import stat
import time

from dbus_next import Message, MessageType, Variant

from application_content import FIELDS, FOLDER_HANDLER, ContentIntent, ContentSource, current_identity, entry_plan
from application_model import process_start
from desktop_catalog import data_roots, desktop_paths, normalize_uri, read_entry, resolve_entry_path, scan_catalog
from mime_associations import Associations
from mime_preferences import config_path, read_preferences
from portal_launch_lifetime import PortalRequestClosed, require_live_request, reveal_activation_token, validate_reader
from session_bus_services import has_inotify

INTERFACE = 'org.freedesktop.impl.portal.AppChooser'
LAUNCH = 'org.luma.impl.portal.OpenURI'
FILE_IDENTITY = '(ttutxtxt)'
LAUNCH_SIGNATURE = 'ossba'+FILE_IDENTITY+'h'
REVEAL_SIGNATURE = 'oss'+FILE_IDENTITY+'h'
SCHEME_HANDLERS = 'GetSchemeHandlers'
GIO_LAUNCHED = 'org.gtk.gio.DesktopAppInfo'
GIO_LAUNCHED_PATH = '/org/gtk/gio/DesktopAppInfo'
GIO_LAUNCHED_RULE = ("type='signal',sender='org.freedesktop.portal.Desktop',"
                     f"path='{GIO_LAUNCHED_PATH}',interface='{GIO_LAUNCHED}',member='Launched'")
MANAGED_SCHEMES = ('http', 'https', 'mailto')
DEFAULT_SCHEMES = (*MANAGED_SCHEMES, 'ftp', 'webcal', 'calendar')
PERMISSIONS = 'org.freedesktop.impl.portal.PermissionStore'
DOCUMENTS = 'org.freedesktop.portal.Documents'
FILE_MANAGER = 'org.freedesktop.FileManager1'
FILE_MANAGER_PATH = '/org/freedesktop/FileManager1'
FILE_MANAGER_XML = f'''<node><interface name="{FILE_MANAGER}">
<method name="ShowItems"><arg name="URIs" type="as" direction="in"/>
<arg name="StartupId" type="s" direction="in"/></method></interface></node>'''
XML = f'''<interface name="{INTERFACE}">
<method name="ChooseApplication"><arg type="o" direction="in"/><arg type="s" direction="in"/>
<arg type="s" direction="in"/><arg type="as" direction="in"/><arg type="a{{sv}}" direction="in"/>
<arg type="u" direction="out"/><arg type="a{{sv}}" direction="out"/></method>
<method name="UpdateChoices"><arg type="o" direction="in"/><arg type="as" direction="in"/></method>
</interface><interface name="{LAUNCH}">
<method name="{SCHEME_HANDLERS}"><arg type="s" direction="in"/><arg type="s" direction="out"/>
<arg type="as" direction="out"/></method>
<method name="Launch"><arg type="o" direction="in"/><arg type="s" direction="in"/>
<arg type="s" direction="in"/><arg type="b" direction="in"/><arg type="a{FILE_IDENTITY}" direction="in"/>
<arg type="h" direction="in"/><arg type="b" direction="out"/></method>
<method name="Reveal"><arg type="o" direction="in"/><arg type="s" direction="in"/>
<arg type="s" direction="in"/><arg type="{FILE_IDENTITY}" direction="in"/>
<arg type="h" direction="in"/><arg type="b" direction="out"/></method></interface>'''
ROOT = Path(__file__).resolve().parents[1]
MAX_CHOICES = 128


def choice_paths(choices, environment):
    # Resolve the whole offer in one pass. desktop_paths yields the first
    # path for each ID even when a hidden or broken override masks a valid one.
    wanted = {choice+'.desktop' for choice in choices if '/' not in choice}
    found = {}
    if wanted:
        try:
            for name, path in desktop_paths(environment):
                if name in wanted:
                    found[name] = path
                    wanted.remove(name)
                    if not wanted:
                        break
        except (OSError, ValueError):
            # A directory limit cannot qualify any of the remaining IDs.
            pass
    return found


def chooser_entry(desktop_id, path, content, file_identity, environment):
    entry = read_entry(desktop_id, path, environment, for_handlers=True) if path else None
    if entry is None or (file_identity and entry.isolated):
        raise ValueError('Unavailable application choice')
    fingerprint, _, _ = entry_plan(entry, environment, content, check_interpreter=True)
    return entry, fingerprint


def chooser_entries(choices, content, file_identity, environment):
    rows, fingerprints = [], {}
    unique = dict.fromkeys(choices)
    paths = choice_paths(unique, environment)
    for choice in unique:
        desktop_id = choice+'.desktop'
        try:
            entry, fingerprint = chooser_entry(desktop_id, paths.get(desktop_id), content, file_identity, environment)
        except (OSError, ValueError, ConfigError):
            continue
        rows.append(dict(name=entry.name, choice=choice))
        fingerprints[choice] = fingerprint
    return rows, fingerprints


def refused_handlers(environment, mime):
    # The generic user file precedes system associations. As in Associations,
    # an explicit addition at this same level wins over a removal.
    config, _ = read_preferences(environment)
    removed = set(Associations.ids(config, 'Removed Associations', mime))
    return removed.difference(Associations.ids(config, 'Added Associations', mime))


def watched_paths(environment, fingerprints):
    # Editing an existing desktop file need not change its parent directory.
    # Resolve the winning paths once per frontend offer, including nested IDs.
    paths = [config_path(environment), *(root/'applications' for root in data_roots(environment))]
    paths.extend(choice_paths(fingerprints, environment).values())
    return paths


def profile_stamp(paths):
    result = []
    for path in paths:
        try:
            result.append(current_identity(path.lstat()))
        except FileNotFoundError:
            result.append(None)
    return tuple(result)


def remaining_choices(environment, mime, content, fingerprints):
    # Recheck only the displayed IDs. A local change can retire an offer,
    # never introduce a new ID or silently substitute a different executable.
    rejected = refused_handlers(environment, mime)
    eligible = (choice for choice in fingerprints if choice+'.desktop' not in rejected)
    _, current = chooser_entries(eligible, content, False, environment)
    return {choice: fingerprint for choice, fingerprint in current.items() if fingerprint == fingerprints[choice]}


def scheme_handlers(scheme, environment):
    if scheme not in MANAGED_SCHEMES:
        raise ValueError('Unsupported managed link scheme')
    entries, _ = scan_catalog(environment, for_handlers=True)
    # URI schemes have no MIME ancestors. This reads the same ordered
    # association files as Settings without waiting for a GIO monitor.
    choices, default = Associations(entries, environment, None).resolve('x-scheme-handler/'+scheme)
    return [default.removesuffix('.desktop') if default else '',
            [choice.removesuffix('.desktop') for choice in choices]]


def portal_content(uri, identity=None):
    item = dict(uri=uri)
    if identity is not None:
        dev, ino, mode, size, mt_sec, mt_ns, ct_sec, ct_ns = identity
        if not 0 <= mt_ns < 1_000_000_000 or not 0 <= ct_ns < 1_000_000_000:
            raise ValueError('Invalid file descriptor timestamps')
        snapshot = dict(dev=dev, ino=ino, mode=mode, size=size,
                        mtime=mt_sec*1_000_000_000+mt_ns, ctime=ct_sec*1_000_000_000+ct_ns)
        item.update(identity=snapshot, target_identity=snapshot)
    return ContentIntent.parse(dict(version=1, sources=[item]))


def pin_choice_file(handles, uri, path, source=None):
    if source is None:
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        snapshot = None
    else:
        fd, snapshot = source
    handles.callback(os.close, fd)
    target = current_identity(os.fstat(fd))
    if snapshot is not None and target != snapshot:
        raise ValueError('The originally selected file changed')
    if stat.S_ISDIR(target[2]):
        return None
    if not stat.S_ISREG(target[2]):
        raise ValueError('Application choice requires a regular file')
    proof = ContentIntent((ContentSource(uri, current_identity(os.lstat(path)), target),))
    proof.validate_files()
    return proof


def choice_file_unchanged(proof):
    try:
        proof.validate_files()
        return True
    except (OSError, ValueError):
        return False


def scoped_choice_file(runtime, app_id, path, original, grants, source):
    """Match the caller's descriptor to its own already readable document.

    The stock frontend supplied a host path, but a Flatpak OpenFile descriptor
    is on the Documents FUSE mount. Only pass the exact caller-scoped URI to
    the worker. Its normal pre-delivery checks then cover grant revocation.
    """
    fd, snapshot = source
    if current_identity(os.fstat(fd)) != snapshot or not stat.S_ISREG(snapshot[2]):
        raise ValueError('The original document descriptor changed')
    for _, document, root, identity in grants:
        if identity != original.sources[0].target:
            continue
        # Grants came from application_choice_grants, which verifies the
        # application, document and path components against Documents.Info.
        relative = Path(path).relative_to(root)
        scoped = Path(runtime)/'doc'/'by-app'/app_id/document/root.name/relative
        if current_identity(scoped.lstat()) == snapshot:
            proof = ContentIntent((ContentSource(scoped.as_uri(), snapshot, snapshot),))
            proof.validate_files()
            return proof
    raise ValueError('The original descriptor does not match a readable document')


def prepare_reveal(proof, source, document=None, *, desktop_reveal=False):
    # The original scoped FUSE path remains an independent gate on the
    # launch, even when the native browser displays the original location.
    proof.validate_files()
    original = proof.sources[0]
    if document is None:
        revealed, path = original, source
    else:
        root, relative = document
        root = root.resolve(strict=True)
        path = root.joinpath(*relative).resolve(strict=True)
        if not path.is_relative_to(root):
            raise ValueError('The original file is outside the exported document')
        identity = current_identity(path.lstat())
        if not stat.S_ISREG(identity[2]) or identity[3:] != original.target[3:]:
            raise ValueError('The backing document changed before it could be revealed')
        revealed = ContentSource(path.as_uri(), identity, identity)
    folder = path.parent
    identity = current_identity(folder.lstat())
    directory = ContentSource(folder.as_uri(), identity, identity)
    return ContentIntent.parse(ContentIntent((directory,), revealed,
        original if document is not None else None, desktop_reveal=desktop_reveal).public())


def prepare_file_manager_reveal(uri, document_mount):
    canonical, local = normalize_uri(uri)
    if local is None or local == '/' or any(part in ('.', '..') for part in local.split('/')):
        raise ValueError('The file manager requires an absolute local item')
    source = Path(local)
    # The stock portal resolves a document export before invoking ShowItems.
    # This call carries no sandbox app identity to resolve a scoped URI here.
    if source.is_relative_to(document_mount) or source.resolve(strict=True).is_relative_to(document_mount):
        raise ValueError('The portal did not resolve the document export')
    identity = current_identity(source.lstat())
    proof = ContentIntent((ContentSource(canonical, identity, identity),))
    return prepare_reveal(proof, source, desktop_reveal=stat.S_ISDIR(identity[2]))


class OpenURI:
    def __init__(self, backend, fd, frontend, lifetime):
        self.backend = backend
        self.frontend = frontend.resolve(strict=True)
        self.supervisor = os.getppid()
        self.lifetime = lifetime
        self.channel = socket.socket(fileno=fd)
        self.channel.set_inheritable(False)
        self.channel.setblocking(False)
        self.lock = asyncio.Lock()
        self.approved = {}
        self.pending_observations = 0

    async def supervised_frontend(self, sender, expected_pid=None):
        reply = await self.backend.bus.call(Message(destination='org.freedesktop.DBus',
            path='/org/freedesktop/DBus', interface='org.freedesktop.DBus',
            member='GetConnectionUnixProcessID', signature='s', body=[sender]))
        if (reply.message_type != MessageType.METHOD_RETURN
                or (expected_pid is not None and reply.body != [expected_pid])):
            return False
        try:
            proc = Path('/proc', str(reply.body[0]))
            parent = int((proc/'stat').read_text().rsplit(') ', 1)[1].split()[1])
            return parent == self.supervisor and (proc/'exe').resolve(strict=True) == self.frontend
        except (OSError, ValueError, IndexError):
            return False

    def queue_observation(self, message):
        if self.pending_observations >= 16 or self.backend.stopping:
            return
        path, _, pid, uris, attributes = message.body
        origin = attributes.get('origin-pid')
        if (not uris or not 0 < pid < 2**31 or origin is None or origin.signature != 'x'
                or not 0 < origin.value < 2**31 or not 1 < len(path) <= 4097
                or not path.startswith(b'/') or not path.endswith(b'.desktop\0') or b'\0' in path[:-1]):
            return
        start = process_start(pid)
        if start is None:
            return
        self.pending_observations += 1
        self.backend.spawn(self.observe_launch(message, pid, path[:-1], origin.value, start))

    async def observe_launch(self, message, pid, path, origin_pid, start):
        try:
            async with asyncio.timeout(1):
                if not await self.backend.authorized(message, expected_pid=origin_pid):
                    return
            if process_start(pid) != start:
                return
            self.channel.send(json.dumps(dict(gio_desktop_file=os.fsdecode(path), pid=pid, start_ticks=start)).encode())
        except (OSError, TimeoutError):
            # A process which exits before observation needs no Dock identity.
            pass
        finally:
            self.pending_observations -= 1

    def reap_approvals(self):
        now = time.monotonic()
        self.approved = {key: grant for key, grant in self.approved.items() if grant[0] > now}

    def revoke(self, sender):
        self.approved = {key: grant for key, grant in self.approved.items() if key[0] != sender}

    async def handle(self, message):
        if message.interface == FILE_MANAGER:
            uris, startup_id = message.body
            if len(uris) != 1:
                raise ValueError('A portal reveal must name exactly one file')
            await self.show_item(message, uris[0], reveal_activation_token(startup_id))
            return Message.new_method_return(message)
        if message.interface == LAUNCH:
            if message.member == SCHEME_HANDLERS:
                result = await asyncio.to_thread(scheme_handlers, message.body[0], self.backend.environment)
                return Message.new_method_return(message, 'sas', result)
            *arguments, index = message.body
            if index != 0 or len(message.unix_fds) != 1:
                raise ValueError('Portal launch requires one lifetime descriptor')
            reader = message.unix_fds[0]
            validate_reader(reader)
            if message.member == 'Launch':
                handled = await self.launch(message.sender, *arguments, reader)
            else:
                handled = await self.reveal(*arguments, reader)
            return Message.new_method_return(message, 'b', [handled])
        if message.member == 'UpdateChoices':
            handle, choices = message.body
            value = self.backend.active.get(handle)
            if value and value['sender'] == message.sender and not value['cancelled'] and 'offer' in value:
                await self.update_choices(value, choices)
            return Message.new_method_return(message)
        return await self.choose(message)

    async def update_choices(self, value, choices):
        if len(choices) > MAX_CHOICES:
            await self.backend.stop_request(value)
            return
        rows, fingerprints = chooser_entries(choices, value['content'], value['file_identity'], self.backend.environment)
        await self.publish_choices(value, rows, fingerprints)

    async def publish_choices(self, value, rows, fingerprints):
        previous = value['offer']
        if rows == previous['choices'] and fingerprints == value['fingerprints']:
            return
        offer = dict(generation=previous['generation']+1, choices=rows)
        value.update(offer=offer, fingerprints=fingerprints)
        packet = json.dumps(offer).encode()
        try:
            if value['updates'].send(packet) == len(packet):
                return
        except OSError:
            pass
        await self.backend.stop_request(value)

    async def watch_withdrawals(self, value):
        # Only a live native URI dialog needs this fallback. A healthy frontend
        # publishes its own UpdateChoices; the final denial check runs either way.
        environment = self.backend.environment
        try:
            pid = await asyncio.wait_for(self.backend.caller_pid(value['sender']), 1)
            if not pid or await asyncio.to_thread(has_inotify, pid):
                return
            previous = stamp = None
            while not self.backend.stopping and not value['cancelled']:
                offer = value['offer']
                fingerprints = value['fingerprints']
                if previous is not offer:
                    paths = await asyncio.to_thread(watched_paths, environment, fingerprints)
                current = await asyncio.to_thread(profile_stamp, paths)
                if current != stamp or previous is not offer:
                    accepted = await asyncio.to_thread(remaining_choices, environment,
                        value['uri_mime'], value['content'], fingerprints)
                    if value['cancelled'] or self.backend.stopping:
                        return
                    # A real UpdateChoices may have superseded this observation.
                    if value['offer'] is offer:
                        rows = [row for row in offer['choices'] if row['choice'] in accepted]
                        await self.publish_choices(value, rows, accepted)
                        previous, stamp = value['offer'], current
                await asyncio.sleep(.5)
        except (OSError, ValueError, ConfigError, TimeoutError):
            # A failed observation cannot authorize a launch.
            return

    async def launch(self, sender, handle, desktop_id, uri, chosen, identities, reader):
        if len(identities) > 1:
            return False
        content = portal_content(uri, identities[0] if identities else None)
        self.reap_approvals()
        fingerprint = ''
        if chosen:
            grant = self.approved.pop((sender, handle), None)
            if grant is None or grant[1:3] != (desktop_id, content):
                return False
            fingerprint = grant[3]
        if self.backend.stopping or self.channel.fileno() < 0 or self.lock.locked():
            return False
        async with self.lock:
            with ExitStack() as handles:
                lock_reader = None
                if chosen:
                    try:
                        generation, lock_reader = await self.backend.screenshot.begin_choice(handles)
                    except (OSError, TimeoutError):
                        return False
                    if generation != grant[4] or time.monotonic() >= grant[0] or self.backend.stopping:
                        return False
                return await self.dispatch_launch(desktop_id, content, fingerprint, reader, lock_reader=lock_reader)

    async def reveal(self, handle, uri, app_id, identity, reader):
        if self.backend.stopping or self.channel.fileno() < 0 or self.lock.locked():
            return False
        if not handle.startswith('/org/freedesktop/portal/desktop/request/'):
            return False
        async with self.lock:
            try:
                async with asyncio.timeout(2):
                    proof = portal_content(uri, identity)
                    source = Path(normalize_uri(proof.uris[0])[1])
                    document = await self.original_document(source, app_id)
                    content = await asyncio.to_thread(prepare_reveal, proof, source, document)
            except (OSError, ValueError, RuntimeError):
                return False
            return await self.dispatch_launch(FOLDER_HANDLER, content, '', reader)

    async def show_item(self, message, uri, activation_token):
        if self.backend.stopping or self.lock.locked():
            raise ValueError('The portal application worker is busy')
        async with self.lock, self.backend.screenshot.reveal_lifetime() as lifetime:
            with ExitStack() as descriptors:
                async with asyncio.timeout(2):
                    pid = await self.backend.caller_pid(message.sender)
                    if pid is None:
                        raise ValueError('The portal frontend has disconnected')
                    frontend = os.pidfd_open(pid)
                    descriptors.callback(os.close, frontend)
                    mount = Path(self.backend.environment['XDG_RUNTIME_DIR'])/'doc'
                    content = await asyncio.to_thread(prepare_file_manager_reveal, uri, mount)
                    if not await self.backend.authorized(message):
                        raise ValueError('The portal frontend no longer owns the request')
                if not await self.dispatch_launch(FOLDER_HANDLER, content, '', frontend,
                                                  lock_reader=lifetime, activation_token=activation_token):
                    raise ValueError('The file manager could not reveal the selected item')

    async def original_document(self, path, app_id):
        mount = Path(self.backend.environment['XDG_RUNTIME_DIR'])/'doc'
        if not path.is_relative_to(mount):
            return None
        parts = path.relative_to(mount).parts
        scoped = ''
        if len(parts) >= 4 and parts[0] == 'by-app':
            scoped, document, name, *relative = parts[1:]
            if app_id and scoped != app_id:
                raise ValueError('The document view belongs to another application')
        elif len(parts) >= 2 and parts[0] != 'by-app' and not app_id:
            document, name, *relative = parts
        else:
            raise ValueError('Invalid original document view')
        reply = await self.backend.bus.call(Message(destination=DOCUMENTS,
            path='/org/freedesktop/portal/documents', interface=DOCUMENTS, member='Info',
            signature='s', body=[document]))
        if reply.message_type != MessageType.METHOD_RETURN or reply.signature != 'aya{sas}':
            raise ValueError('The original document grant is unavailable')
        raw, permissions = reply.body
        if scoped and 'read' not in permissions.get(scoped, ()):
            raise ValueError('The application cannot read the original document')
        if not raw.endswith(b'\0') or b'\0' in raw[:-1] or not raw.startswith(b'/'):
            raise ValueError('Invalid original document path')
        original = Path(os.fsdecode(raw[:-1]))
        if original.name != name or any(part == '..' for part in (*original.parts, *relative)):
            raise ValueError('The source path does not match the document grant')
        return original, relative

    async def dispatch_launch(self, desktop_id, content, fingerprint, reader, *,
                              lock_reader=None, activation_token=''):
        loop = asyncio.get_running_loop()
        request = secrets.token_hex(16)
        payload = [request, desktop_id, content.public(), fingerprint, time.monotonic_ns()+5_000_000_000]
        if activation_token:
            payload.append(activation_token)
        packet = json.dumps(payload).encode()
        readers = (reader, self.lifetime)
        if lock_reader is not None:
            readers += (lock_reader,)
        try:
            require_live_request(*readers)
            if socket.send_fds(self.channel, [packet], readers) != len(packet):
                raise OSError('Incomplete portal launch packet')
            async with asyncio.timeout(6):
                while True:
                    reply = await loop.sock_recv(self.channel, 34)
                    if len(reply) != 33:
                        raise OSError('Invalid portal launch reply')
                    if reply[:-1] == request.encode():
                        return reply[-1:] == b'1'
        except (TimeoutError, BlockingIOError, PortalRequestClosed):
            return False
        except OSError:
            self.channel.close()
            return False

    async def default_handler(self, message, uri, choices, options, *, default_file=False):
        scheme = uri.partition(':')[0].lower()
        mime = options.get('content_type')
        if not mime or mime.signature != 's' or (scheme not in DEFAULT_SCHEMES and len(choices) != 1):
            return None
        if not default_file and (mime.value != 'x-scheme-handler/'+scheme
                or not await self.backend.chooser_hints.default_requested(message, uri)):
            return None
        # Only a missing record has the session's default delegation policy.
        # An explicit user policy, an uncertain origin or a lookup failure
        # must never turn an interactive choice into an implicit launch.
        try:
            async with asyncio.timeout(2):
                reply = await self.backend.bus.call(Message(destination=PERMISSIONS,
                    path='/org/freedesktop/impl/portal/PermissionStore', interface=PERMISSIONS,
                    member='Lookup', signature='ss', body=['desktop-used-apps', mime.value]))
        except (OSError, EOFError, TimeoutError):
            return None
        if reply.message_type != MessageType.ERROR or reply.error_name != 'org.freedesktop.portal.Error.NotFound':
            return None
        # The frontend's GIO monitor may still have the handler from before
        # Settings saved the association. Never expand its offered choices.
        if scheme in MANAGED_SCHEMES and not default_file:
            try:
                current, _ = await asyncio.to_thread(scheme_handlers, scheme, self.backend.environment)
            except (OSError, ValueError, ConfigError):
                return None
            return current if current and current in choices else None
        initial = options.get('last_choice')
        if initial and initial.signature == 's' and initial.value in choices:
            return initial.value
        return choices[0] if len(choices) == 1 and not initial else None

    async def open_choice(self, message, value, choice, generation, *, bound_file=None, scoped=None):
        if generation != value['offer']['generation']:
            return 1, {}
        fingerprint = value['fingerprints'].get(choice)
        if (not fingerprint or self.backend.stopping or self.lock.locked()
                or not await self.backend.authorized(message) or value['cancelled']):
            return 2, {}
        # Check explicit withdrawals after authorization, even if the frontend
        # has not seen the edit yet or this request needs no chooser.
        if mime := value.get('uri_mime'):
            try:
                rejected = await asyncio.wait_for(asyncio.to_thread(
                    refused_handlers, self.backend.environment, mime), 1)
            except (OSError, ValueError, ConfigError, TimeoutError):
                return 2, {}
            if choice+'.desktop' in rejected or self.lock.locked():
                return 2, {}
        async with self.lock:
            if value['cancelled'] or self.backend.stopping or generation != value['offer']['generation']:
                return 1, {}
            content = value['content']
            try:
                desktop_id = choice+'.desktop'
                path = resolve_entry_path(desktop_id, self.backend.environment)
                entry, current = chooser_entry(desktop_id, path, content, False, self.backend.environment)
                if current != fingerprint:
                    return 2, {}
                if bound_file is not None:
                    # Only a descriptor-bound file can authorize a native
                    # D-Bus Open. Leave other exports to the frontend.
                    if entry.isolated or not entry.dbus_name:
                        require_live_request(value['lock_reader'])
                        return 0, {'choice': Variant('s', choice)}
                    if scoped is not None:
                        bound_file = await asyncio.to_thread(scoped_choice_file, *scoped)
                        if value['cancelled'] or self.backend.stopping or generation != value['offer']['generation']:
                            return 1, {}
                        require_live_request(value['lock_reader'])
                    else:
                        bound_file.validate_files()
                    content = bound_file
                    fingerprint, _, _ = entry_plan(entry, self.backend.environment, content)
            except (OSError, ValueError, ConfigError):
                return 2, {}
            reader, writer = os.pipe2(os.O_CLOEXEC)
            with os.fdopen(reader, 'rb') as lifetime, os.fdopen(writer, 'wb') as guard:
                value['launch_writer'] = guard
                handled = await self.dispatch_launch(choice+'.desktop', content, fingerprint, lifetime.fileno(),
                                                     lock_reader=value['lock_reader'])
        # The request is already handled. Returning a choice would ask the
        # stock frontend to launch this URI a second time through GIO.
        return (0 if handled else 2), {}

    async def choose(self, message):
        backend = self.backend
        handle, app_id, _, choices, options = message.body
        response, results = 2, {}
        if (backend.stopping or len(backend.active) >= 8
                or not handle.startswith('/org/freedesktop/portal/desktop/request/')
                or handle in backend.active or not 1 <= len(choices) <= MAX_CHOICES or len(app_id) > 256):
            return Message.new_method_return(message, 'ua{sv}', [response, results])
        uri = options.get('uri')
        if uri is None or uri.signature != 's':
            return Message.new_method_return(message, 'ua{sv}', [response, results])
        identity = options.get('luma-file-identity')
        if identity is not None and identity.signature != FILE_IDENTITY:
            return Message.new_method_return(message, 'ua{sv}', [response, results])
        canonical, local_path = normalize_uri(uri.value)
        # Standard file choices return an app ID to the Portal, which owns the
        # launch. Only descriptor-bound file choices can authorize a Luma launch.
        content = None if local_path is not None and identity is None else portal_content(
            canonical, identity.value if identity is not None else None)
        rows, fingerprints = chooser_entries(choices, content, identity is not None, backend.environment)
        if not rows:
            return Message.new_method_return(message, 'ua{sv}', [response, results])

        updates, update_reader = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        updates.setblocking(False)
        offer = dict(generation=0, choices=rows)
        value = dict(sender=message.sender, cancelled=False, offer=offer, fingerprints=fingerprints,
                     content=content, file_identity=identity is not None, updates=updates)
        backend.active[handle] = value
        backend.record()
        handles = ExitStack()
        try:
            try:
                value['lock_generation'], value['lock_reader'] = await backend.screenshot.begin_choice(handles)
            except (OSError, TimeoutError):
                return Message.new_method_return(message, 'ua{sv}', [2, {}])
            require_live_request(value['lock_reader'])
            if value['cancelled']:
                return Message.new_method_return(message, 'ua{sv}', [1, {}])
            managed = local_path is None and backend.chooser_hints is not None
            # A native default can be withdrawn while the frontend is being
            # reauthorized, even when no chooser window is needed.
            mime = options.get('content_type')
            if (managed and not app_id and mime and mime.signature == 's'
                    and mime.value == 'x-scheme-handler/'+canonical.partition(':')[0].lower()):
                value['uri_mime'] = mime.value
            if managed:
                default = await self.default_handler(message, uri.value, choices, options)
                if default and value['offer'] is offer:
                    response, results = await self.open_choice(message, value, default, offer['generation'])
                    return Message.new_method_return(message, 'ua{sv}', [response, results])
            grants = set()
            original = None
            bound_file = None
            scoped = None
            if local_path is not None and identity is None:
                # The caller's original FD and the conveyed native path must
                # refer to the same file. Sandbox FD identities use a separate
                # FUSE view and are checked through the caller's document grants.
                try:
                    source, default_file = None, False
                    if not app_id and backend.chooser_hints:
                        source, default_file = await backend.chooser_hints.take_file(message)
                    original = pin_choice_file(handles, canonical, local_path, source)
                    if source is not None:
                        bound_file = original
                except (OSError, ValueError):
                    return Message.new_method_return(message, 'ua{sv}', [2, {}])
                if app_id and backend.with_document_portal:
                    grants = await backend.application_choice_grants(app_id, local_path)
                    if grants and original is not None and backend.chooser_hints:
                        scoped_source, _ = await backend.chooser_hints.take_file(message)
                        if scoped_source is not None:
                            handles.callback(os.close, scoped_source[0])
                            bound_file = original
                            scoped = (backend.environment['XDG_RUNTIME_DIR'], app_id, local_path,
                                      original, grants, scoped_source)
                if bound_file is not None and default_file:
                    default = await self.default_handler(message, uri.value, choices, options, default_file=True)
                    if default and value['offer'] is offer:
                        response, results = await self.open_choice(
                            message, value, default, offer['generation'], bound_file=bound_file)
                        return Message.new_method_return(message, 'ua{sv}', [response, results])
            if value['cancelled']:
                return Message.new_method_return(message, 'ua{sv}', [1, {}])
            initial = options.get('last_choice')
            request = dict(value['offer'], uri=canonical, app_id=app_id, local_file=local_path is not None,
                           last_choice=initial.value if initial and initial.signature == 's' else '')
            server, wayland = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            with server, wayland, update_reader:
                require_live_request(value['lock_reader'])
                try:
                    await backend.screenshot.attach_application_chooser(server, value['lock_generation'])
                except (OSError, TimeoutError):
                    return Message.new_method_return(message, 'ua{sv}', [2, {}])
                require_live_request(value['lock_reader'])
                if value['cancelled']:
                    return Message.new_method_return(message, 'ua{sv}', [1, {}])
                # This decision grants a launch and, for OpenFile, access to a
                # document. Keep the same ordered input path as capture consent.
                environment = backend.environment.copy()
                environment.update(WAYLAND_SOCKET=str(wayland.fileno()),
                                   LUMA_CHOOSER_UPDATE_FD=str(update_reader.fileno()))
                child = await asyncio.create_subprocess_exec(str(ROOT/'.local/venv/bin/python'),
                    str(ROOT/'scripts/portal_uri_chooser.py'), stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, env=environment,
                    pass_fds=(wayland.fileno(), update_reader.fileno()))
            value['process'] = child
            backend.record()
            if not value['cancelled']:
                watcher = None
                if 'uri_mime' in value:
                    watcher = asyncio.create_task(self.watch_withdrawals(value))
                try:
                    output, _ = await asyncio.wait_for(child.communicate(json.dumps(request).encode()+b'\n'), 90)
                finally:
                    if watcher:
                        watcher.cancel()
                        await asyncio.gather(watcher, return_exceptions=True)
                if not value['cancelled'] and child.returncode == 0:
                    submitted = json.loads(output)
                    choice = submitted['choice']
                    if choice is None:
                        response = 1
                    elif await backend.authorized(message) and not value['cancelled']:
                        unchanged = original is None or await asyncio.to_thread(choice_file_unchanged, original)
                        if unchanged and grants and not value['cancelled']:
                            unchanged = grants <= await backend.application_choice_grants(app_id, local_path)
                        if unchanged and not value['cancelled'] and not backend.stopping:
                            require_live_request(value['lock_reader'])
                            if managed or bound_file is not None:
                                response, results = await self.open_choice(
                                    message, value, choice, submitted['generation'], bound_file=bound_file,
                                    scoped=scoped)
                            else:
                                response, results = self.confirm_choice(message.sender, handle, submitted, value)
            if value['cancelled']:
                response = 1
        except PortalRequestClosed:
            response, results = (1 if value['cancelled'] else 2), {}
        finally:
            handles.close()
            updates.close()
            update_reader.close()
            if (process := value.get('process')) is not None and process.returncode is None:
                await backend.stop_request(value)
            backend.active.pop(handle, None)
            backend.record()
        return Message.new_method_return(message, 'ua{sv}', [response, results])

    def confirm_choice(self, sender, handle, submitted, value):
        choice = submitted['choice']
        expected = value['fingerprints'].get(choice)
        if submitted['generation'] != value['offer']['generation'] or expected is None:
            return 1, {}
        _, current = chooser_entries([choice], value['content'], value['file_identity'], self.backend.environment)
        if current.get(choice) != expected:
            return 2, {}
        require_live_request(value['lock_reader'])
        if value['content'] is None:
            return 0, {'choice': Variant('s', choice)}
        self.reap_approvals()
        if len(self.approved) >= MAX_CHOICES:
            return 2, {}
        self.approved[(sender, handle)] = (time.monotonic()+8, choice+'.desktop', value['content'], expected,
                                           value['lock_generation'])
        return 0, {'choice': Variant('s', choice)}

    def close(self):
        self.channel.close()
