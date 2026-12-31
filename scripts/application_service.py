"""Session worker for application discovery, launch requests and process state.

The compositor remains authoritative for windows. This service owns directly
started processes and observes application owners on the private D-Bus.
"""
from array import array
from contextlib import closing
from dataclasses import dataclass, field
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from configparser import Error as ConfigError
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import select
import selectors
import socket
import sqlite3
import struct
import subprocess
import sys
from threading import Event
import time

from application_environment import adopts_components, application_environment
from application_model import Launch, process_start
from application_catalog_watch import CatalogWatch
from application_process import OwnedApplicationProcess
from application_dbus import BusInvocation, BusOwnerChanged, BusProcess, activate, bus_command, prepare_activation
from native_window_owners import NativeWindowOwners
from portal_launch_lifetime import (
    PortalRequestClosed, require_live_request, reveal_activation_token, validate_launch_request, validate_reader,
)
from application_journal import ApplicationJournal, JournalConflict, JournalError
from control_client import ControlClient, SnapshotPoller
from desktop_catalog import EntryError, desktop_paths, scan_catalog,read_entry,resolve_entry_path
from launcher_pinyin import catalog_forms
from application_content import FOLDER_HANDLER,TERMINAL_HANDLER,ContentIntent,ContentInput,create_sealed_content,entry_plan
from application_content import ContentSource, current_identity
from remote_files import FileError, FileTransfer, revision
from document_recovery import DocumentLaunch, FAILURE_MESSAGES
from font_profile import FILES_FONTS_ENV, verified_profile_fd
from usage_store import UsageStore, can_limit_launches

MAX_MESSAGE = 16384
MAX_OUTPUT = 1048576
MAX_CLIENTS = 8
MAX_LAUNCHES = 64
MAX_PLANS = 128
MAX_RECENT_LAUNCHES = 16
MAX_RECENT_CLOSED_APPS = 12
MAX_BUS_ACTIVATIONS = 4
MAX_WINDOW_OWNERS = 256
MAX_OWNER_PROCESSES = 128
MAX_PORTAL_MESSAGE = 66000
OWNER_PROOF_BUDGET = 2.0
OWNER_POLL_INTERVAL = .05
WORKER_PID = 'LUMA_APPLICATION_WORKER_PID'
WORKER_CAPABILITY = 'LUMA_APPLICATION_WORKER_CAPABILITY'


def decimal(value):
    return (isinstance(value, str) and 0 < len(value) <= 20 and value.isascii() and value.isdecimal()
            and value == str(int(value)) and 0 < int(value) < 2**64)


def hex_id(value):
    return isinstance(value, str) and len(value) == 32 and all(c in '0123456789abcdef' for c in value)


@dataclass
class ProcessIdentity:
    pid: int
    start_ticks: str
    generation: str
    fd: int

    def live(self):
        return (self.fd >= 0 and not select.select([self.fd], [], [], 0)[0]
                and process_start(self.pid) == self.start_ticks)

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


@dataclass(frozen=True)
class X11WindowOwner:
    window: str
    window_generation: str
    x11_id: int
    xwayland_generation: str
    worker_generation: str
    owner_binding: str
    process_key: tuple


@dataclass
class PendingX11WindowOwner:
    key: tuple
    pending_id: str
    process_key: tuple
    process_generation: str
    identity: ProcessIdentity = field(repr=False)
    deadline: float
    control: object = field(repr=False)
    core_epoch: str
    proof: dict = field(repr=False)
    next_poll: float = 0


@dataclass
class LaunchSlot:
    desktop_id: str
    instance: str
    name: str
    fingerprint: str = ''
    argv: tuple = ()
    cwd: str = ''
    app_ids: tuple = ()
    process: object = None
    identity: ProcessIdentity | None = None
    children: dict = field(default_factory=dict)
    successor: ProcessIdentity | None = None
    bind_deadline: float = 0
    instance_generation: str | None = None
    spawned: bool = False
    adopted: bool = False
    restored: bool = False
    retired: bool = False
    had_mapped_window: bool = False
    state: str = 'prepared'
    detail: str = 'Ready to start'
    execution_state: str = 'prepared'
    started: float = field(default_factory=time.monotonic)
    status_fd: int | None = None
    status_bytes: bytearray = field(default_factory=bytearray)
    last_status: str = ''
    application_ids: list = field(default_factory=list)
    window_ids: list = field(default_factory=list)
    bound_windows: set = field(default_factory=set)
    content: ContentIntent | None = None
    document: DocumentLaunch | None = None
    content_error: str = ''
    dbus_name: str = ''
    desktop_action: str = ''
    portal_sequence: int = 0
    portal_deadline_ns: int = 0
    reveal_choice: str | None = None

    def following(self):
        return (self.successor is not None and time.monotonic() < self.bind_deadline
                and self.process.owns_session_member(self.successor.pid) and self.successor.live())

    def exit_code(self):
        return None if self.following() else self.process.poll()

    def successor_window(self, window):
        if (not self.successor or not window['mapped'] or str(window['id']) not in self.bound_windows
                or window.get('launch_instance_generation') != self.instance_generation):
            return False
        owner = window.get('x11_owner') if window['backend'] == 'x11' else window
        return (owner or {}).get('pid') == self.successor.pid

    def close_identities(self):
        if self.identity:
            self.identity.close()
        if self.successor and self.children.get(self.successor.pid) is not self.successor:
            self.successor.close()
        for identity in self.children.values():
            identity.close()
        self.children.clear()
        self.successor = None

    def public(self):
        return dict(desktop_id=self.desktop_id, instance=self.instance, name=self.name,
                    state=self.state, detail=self.detail, execution_state=self.execution_state,
                    pid=self.identity.pid if self.identity else None,
                    start_ticks=self.identity.start_ticks if self.identity else None,
                    instance_generation=self.instance_generation,
                    exit_code=self.exit_code() if isinstance(self.process, OwnedApplicationProcess) else None,
                    application_ids=self.application_ids, window_ids=self.window_ids)


@dataclass
class PortalBusOpen:
    request: str
    slot: LaunchSlot
    content: ContentIntent
    fingerprint: str
    deadline: float
    lock_generation: str
    job: Future
    readers: tuple[int, ...]
    ready: Event = field(default_factory=Event)
    authorization: Future = field(default_factory=Future)
    delivering: bool = False

    def await_authorization(self):
        self.ready.set()
        self.authorization.result(timeout=max(0, self.deadline-time.monotonic()))

    def require_live_request(self):
        require_live_request(*self.readers)

    def close_readers(self):
        for reader in self.readers:
            os.close(reader)


@dataclass(frozen=True)
class LaunchPlan:
    request_id: str
    plan_id: str
    worker_generation: str
    instance: str
    desktop_id: str
    entry_fingerprint: str
    mode: str
    core_epoch: str
    shell_generation: str
    plan_sequence: str
    created: float = field(default_factory=time.monotonic)
    content: ContentIntent | None = None
    content_source: ContentInput | None = None
    dbus: bool = False
    desktop_action: str = ''

    def public(self):
        value = {key: getattr(self, key) for key in ('request_id', 'plan_id', 'worker_generation',
            'instance', 'desktop_id', 'entry_fingerprint', 'mode', 'core_epoch',
            'shell_generation', 'plan_sequence')}
        if self.content is not None:value['content_fingerprint']=self.content.digest
        if self.content_source is not None:value['content_source']=self.content_source.public()
        if self.dbus:value['transport']='dbus'
        if self.desktop_action:value['desktop_action']=self.desktop_action
        return value


@dataclass
class Peer:
    socket: socket.socket
    pid: int = 0
    incoming: bytearray = field(default_factory=bytearray)
    outgoing: bytearray = field(default_factory=bytearray)
    authenticated: bool = False
    scope: str = 'catalog'
    last_revision: int = -1
    deadline: float = field(default_factory=lambda: time.monotonic()+3)


class ApplicationService(NativeWindowOwners):
    def __init__(self, model, runtime, run, environment, *, bootstrap_capability=None,
                 owned_processes=(), recovery=None, document_recovery=None, portal_socket=None,
                 usage_state=None, files_fonts=None, file_reveals=None, with_ime=False, qt5_plugins=None,
                 notes_cache=None):
        self.model = model
        self.runtime, self.run = Path(runtime), Path(run)
        self.environment = dict(environment)
        self.with_ime = with_ime
        self.qt5_plugins = qt5_plugins
        self.browser_gtk_trial = self.environment.pop('LUMA_EXPERIMENTAL_BROWSER_GTK', '') == '1'
        self.environment.pop('LUMA_CONTROL_TOKEN', None)
        self.environment.pop(WORKER_PID, None)
        self.environment.pop(WORKER_CAPABILITY, None)
        self.environment.pop(FILES_FONTS_ENV, None)
        self.files_fonts = files_fonts
        self.notes_cache = notes_cache
        self.environment.pop('DISPLAY', None)
        self.environment.pop('XAUTHORITY', None)
        # Generic X11 applications may use only this session's private server.
        if environment.get('LUMA_XWAYLAND_DISPLAY'):
            self.environment['DISPLAY'] = ':'+environment['LUMA_XWAYLAND_DISPLAY']
            self.environment['XAUTHORITY'] = environment['LUMA_XWAYLAND_AUTH']
        self.epoch = secrets.token_hex(16)
        self.token = (self.runtime/'control.token').read_text()
        self.revision = 0
        self.catalog, self.catalog_errors = {}, []
        self.catalog_rows = []
        self.display_plans = {}
        self.watch_backoff = 0
        self.pronunciations = {}
        self.pronunciation_labels = {}
        self.catalog_rows_until = 0
        self.catalog_cache = None
        self.catalog_watch = CatalogWatch(self.environment)
        self.slots, self.plans, self.preparations, self.commits, self.peers = {}, {}, {}, {}, {}
        self.journal = None
        self.plan_queue = deque()
        self.recent_launches = deque(maxlen=MAX_RECENT_LAUNCHES)
        self.recent_closed_apps = {}
        self.next_reclaim = 0
        self.children = []
        self.bus_jobs = ThreadPoolExecutor(max_workers=MAX_BUS_ACTIVATIONS, thread_name_prefix='app-bus')
        self.bus_pending = {}
        self.service_activation = None
        self.last_service_launch = None
        self.bootstrap_capability = bootstrap_capability
        self.worker_control = None
        self.worker_generation = None
        self.worker_failed = False
        self.worker_status = 'connecting' if bootstrap_capability else 'unavailable'
        self.process_generation = 0
        self.audit_count = 0
        self.owned_processes = {process.pid: process for process in owned_processes}
        self.binding_failures = {}
        # These pidfds observe arbitrary same-UID X11 owners. They never own a
        # process and must not enter LaunchSlot/children or signal/reap a client.
        self.window_owners, self.owner_processes, self.owner_failures = {}, {}, {}
        self.pending_window_owner = None
        self.native_owners, self.native_owner_failures = {}, {}
        self.selector = selectors.DefaultSelector()
        self.server = None
        self.portal_socket = portal_socket
        self.file_reveals = file_reveals
        self.portal_sequence = 0
        self.portal_waiting = None
        self.portal_bus_open = None
        self.portal_presentations = {}
        self.core_state = {'applications': [], 'windows': []}
        self.control_status = 'connecting'
        self.previous = None
        self.recovery = recovery
        self.document_recovery = document_recovery
        self.usage_state = usage_state

    def require_launch_budget(self, desktop_id):
        if self.usage_state is None or not can_limit_launches(desktop_id):
            return
        try:
            with closing(UsageStore(self.usage_state)) as usage:
                blocked = usage.launch_blocked(desktop_id)
        except (OSError, ValueError, sqlite3.Error):
            # History availability cannot prevent opening applications or Settings.
            return
        if blocked:
            raise EntryError('Daily launch limit reached. Allow 15 minutes or the rest of today in Usage Time.')

    def refresh(self):
        directories = set()
        self.catalog, self.catalog_errors = scan_catalog(self.environment, observe_directory=directories.add)
        self.catalog_rows_until = 0
        self.display_plans.clear()
        self.catalog_watch.sync(directories)

    def audit(self, command, **values):
        # This is bounded diagnostic data, never an authorization source.
        if self.audit_count < 4096:
            with (self.run/'application-authority.jsonl').open('a') as stream:
                stream.write(json.dumps(dict(monotonic_ns=time.monotonic_ns(), command=command, **values))+'\n')
            self.audit_count += 1

    def fail_worker(self, reason, *, authority_control=None):
        self.worker_failed = True
        self.worker_status = 'unavailable'
        pending = self.pending_window_owner
        controls = (authority_control, pending.control if pending is not None else None,
                    self.worker_control)
        self.worker_control = None
        closed = set()
        for control in controls:
            if control is not None and id(control) not in closed:
                control.close()
                closed.add(id(control))
        self.clear_window_owners()
        self.audit('worker_unavailable', reason=str(reason)[:256])

    def clear_window_owners(self):
        self.clear_native_owners()
        # Do not release an observed process while an uncertain Core owner can
        # still exist. fail_worker closes the peer before taking this branch.
        if self.worker_control is not None and not self.worker_failed:
            if not self.cancel_pending_window_owner('owner_clear'):
                return
            for key in list(self.window_owners):
                if not self.retire_window_owner(key):
                    return
        identities = list(self.owner_processes.values())
        if self.pending_window_owner is not None:
            original = self.pending_window_owner.identity
            if not any(identity is original for identity in identities):
                identities.append(original)
        self.pending_window_owner = None
        for identity in identities:
            identity.close()
        self.window_owners.clear()
        self.owner_processes.clear()
        self.owner_failures.clear()

    def register_worker(self):
        if self.worker_generation or self.worker_failed or not self.bootstrap_capability:
            return
        # Never reconnect an authority connection. A lost registration ACK has
        # an unknown outcome, and a new peer must not reclaim its execution.
        try:
            self.worker_control = ControlClient(self.runtime)
            reply = self.worker_control.request('worker_register', core_epoch=self.worker_control.epoch,
                bootstrap_capability=self.bootstrap_capability, service_incarnation=self.epoch)
            if reply.get('status') != 'accepted' or not decimal(reply.get('worker_generation')):
                raise RuntimeError(reply.get('reason', 'Worker registration rejected'))
            self.worker_generation = reply['worker_generation']
            self.journal = ApplicationJournal(self.run/'application-authority'/'launch-journal.sqlite3',
                self.worker_control.epoch, self.worker_generation, self.epoch)
            self.worker_status = 'registered'
            self.audit('worker_register', worker_generation=self.worker_generation)
        except (OSError, RuntimeError, ValueError) as error:
            self.fail_worker(error)
        finally:
            self.bootstrap_capability = None

    def worker_request(self, command, **values):
        if self.worker_control is None or self.worker_failed:
            raise EntryError('The application execution worker is unavailable')
        try:
            reply = self.worker_control.request(command, worker_generation=self.worker_generation, **values)
            if not isinstance(reply, dict):
                raise ValueError('Invalid application execution reply')
        except (OSError, RuntimeError, ValueError, AttributeError, TypeError) as error:
            self.fail_worker(error)
            raise EntryError('The application execution worker connection was lost') from error
        diagnostic = {key: value for key, value in reply.items() if key not in ('activation_token', 'x11_startup_id')}
        self.audit(command, request=values, reply=diagnostic)
        if reply.get('status') != 'accepted':
            raise EntryError(str(reply.get('reason', 'Application execution request rejected'))[:256])
        return reply

    def journal_call(self, method, *args, **values):
        if self.journal is None:
            raise EntryError('The application journal is unavailable')
        try:
            return getattr(self.journal, method)(*args, **values)
        except JournalConflict as error:
            raise EntryError(str(error)) from error
        except JournalError as error:
            # The database is never replaced with a permissive in-memory cache.
            self.fail_worker(error)
            raise EntryError('The application journal is unavailable') from error

    def identity(self, pid):
        self.process_generation += 1
        if self.process_generation >= 2**64:
            raise EntryError('Application process identity counter exhausted')
        ticks = process_start(pid)
        if ticks is None:
            raise EntryError('Application process identity is unavailable')
        fd = os.pidfd_open(pid)
        identity = ProcessIdentity(pid, ticks, str(self.process_generation), fd)
        if not identity.live():
            identity.close()
            raise EntryError('Application process ended during identity capture')
        return identity

    def entry_plan(self, entry, content=None, *, desktop_action='', display_homes=None):
        return entry_plan(entry, self.environment, content, desktop_action=desktop_action, display_homes=display_homes,
                          display_plans=self.display_plans if display_homes is not None else None)

    def plan_entry(self, desktop_id, content):
        if content is None:return self.catalog.get(desktop_id)
        if content.terminal_folder:
            if desktop_id != TERMINAL_HANDLER:
                return None
        elif content.folder != (desktop_id == FOLDER_HANDLER):
            return None
        path=resolve_entry_path(desktop_id,self.environment)
        if path is None:return None
        try:return read_entry(desktop_id,path,self.environment,for_handlers=True)
        except(ConfigError,UnicodeError)as error:raise EntryError('The content application entry could not be read')from error

    def entry_fingerprint(self, entry):
        try:
            return self.entry_plan(entry)[0]
        except EntryError:
            return ''

    def close_peer(self, peer):
        self.peers.pop(peer.socket.fileno(), None)
        self.selector.unregister(peer.socket)
        peer.socket.close()

    def enqueue(self, peer, message):
        encoded = (json.dumps(message, ensure_ascii=False)+'\n').encode()
        if len(peer.outgoing)+len(encoded) > MAX_OUTPUT:
            self.close_peer(peer)
            return
        peer.outgoing.extend(encoded)
        self.selector.modify(peer.socket, selectors.EVENT_READ | selectors.EVENT_WRITE, peer)

    def reply(self, peer, request, accepted=True, reason='', **values):
        self.enqueue(peer, dict(event='reply', id=request.get('id'), epoch=self.epoch,
                                status='accepted' if accepted else 'rejected', reason=reason, **values))

    def request(self, peer, request):
        if not isinstance(request, dict) or type(request.get('id')) is not int:
            self.close_peer(peer); return
        command = request.get('command')
        if not peer.authenticated:
            token = request.get('token')
            scope = request.get('scope', 'catalog')
            if (command == 'hello' and request.get('version') == 1 and scope in ('catalog', 'recovery')
                    and isinstance(token, str) and secrets.compare_digest(token.encode(), self.token.encode())):
                peer.authenticated = True
                peer.scope = scope
                self.reply(peer, request, version=1)
            else:
                self.close_peer(peer)
            return
        if request.get('epoch') != self.epoch:
            self.reply(peer, request, False, 'Application service epoch changed'); return
        if peer.scope == 'recovery':
            self.reply(peer, request, False, 'This connection can only observe session recovery')
            return
        if command == 'refresh':
            self.refresh()
            self.reply(peer, request)
        elif command == 'launch':
            self.reply(peer, request, False, 'Launch requires a prepared plan and compositor acceptance')
        elif command == 'describe_content':
            try:
                content=ContentIntent.parse(request.get('content'))
                self.refresh();entry=self.plan_entry(request.get('desktop_id'),content)
                if entry is None:raise EntryError('This content application is no longer installed')
                expected = request.get('expected_catalog_fingerprint')
                if expected is not None and self.entry_fingerprint(entry) != expected:
                    raise EntryError('This Dock application changed. Drop the files again.')
                fingerprint,_,_=self.entry_plan(entry,content)
                self.reply(peer,request,desktop_id=entry.desktop_id,entry_fingerprint=fingerprint,
                    content_fingerprint=content.digest,mode='new')
            except(EntryError,OSError,RuntimeError)as error:self.reply(peer,request,False,str(error)[:256])
        elif command in ('prepare_launch', 'commit_launch'):
            try:
                values = self.prepare_launch(request) if command == 'prepare_launch' else self.commit_launch(request)
                if command == 'commit_launch':
                    if pending := self.bus_pending.get(values['plan_id']):
                        pending[1][peer.socket.fileno()] = (peer, request)
                        return
                    self.reply_commit(peer, request, values)
                else:
                    self.reply(peer, request, **values)
            except (EntryError, OSError, RuntimeError) as error:
                values = {key: request[key] for key in ('request_id', 'plan_id', 'instance', 'launch_id')
                          if isinstance(request.get(key), str) and len(request[key]) <= 128}
                if isinstance(request.get('desktop_id'), str) and len(request['desktop_id']) <= 256:
                    values['desktop_id'] = request['desktop_id']
                self.reply(peer, request, False, str(error)[:256], **values)
        else:
            self.reply(peer, request, False, 'Unknown application service command')

    def idle_catalog(self):
        # Keep the short poll while a child, process owner or asynchronous
        # activation can change independently of the server sockets.
        return not (self.slots or self.plans or self.children or self.model.records or
                    self.pending_window_owner or self.window_owners or self.owner_failures or
                    self.bus_pending or self.portal_waiting or self.portal_bus_open or
                    any(not peer.authenticated or peer.incoming or peer.outgoing for peer in self.peers.values()))

    def wait_for_work(self, next_update):
        watcher = self.catalog_watch
        if not next_update or watcher.fd < 0 or not self.idle_catalog():
            return self.io(.05)
        # Core snapshots, directory rescans and live executable checks keep
        # their existing deadlines. Incoming requests still wake immediately.
        now = time.monotonic()
        delay = min(next_update, watcher.next_scan, self.catalog_rows_until) - now
        if delay <= .05 or now < self.watch_backoff:
            return self.io(.05)
        try:
            self.selector.register(watcher.fd, selectors.EVENT_READ, watcher)
        except OSError:
            return self.io(.05)
        try:
            self.io(delay)
        finally:
            self.selector.unregister(watcher.fd)

    def io(self, timeout):
        for key, events in self.selector.select(timeout):
            if key.data == 'stop':
                return
            if key.data is self.catalog_watch:
                # changed() drains and filters notifications after this batch.
                # A busy parent directory must not turn the worker into a spin loop.
                self.watch_backoff = time.monotonic() + .25
                continue
            if key.data == 'portal':
                self.receive_portal_launch()
                continue
            if key.data == 'inbox':
                self.receive_inbox_reveal()
                continue
            if key.data is None:
                connection, _ = self.server.accept()
                pid, uid, _ = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != os.getuid() or len(self.peers) >= MAX_CLIENTS:
                    connection.close(); continue
                connection.setblocking(False)
                peer = Peer(connection, pid=pid)
                self.peers[connection.fileno()] = peer
                self.selector.register(connection, selectors.EVENT_READ, peer)
                continue
            peer = key.data
            try:
                if events & selectors.EVENT_READ:
                    data = peer.socket.recv(MAX_MESSAGE+1)
                    if not data:
                        self.close_peer(peer); continue
                    peer.incoming.extend(data)
                    if len(peer.incoming) > MAX_MESSAGE:
                        self.close_peer(peer); continue
                if peer.socket.fileno() < 0:
                    continue
                if events & selectors.EVENT_WRITE and peer.outgoing:
                    sent = peer.socket.send(peer.outgoing)
                    del peer.outgoing[:sent]
                    if not peer.outgoing:
                        self.selector.modify(peer.socket, selectors.EVENT_READ, peer)
            except BlockingIOError:
                pass
            except (OSError, ValueError, UnicodeError):
                if peer.socket.fileno() >= 0:
                    self.close_peer(peer)
        # Every loop drains an equal bounded batch from each peer, including
        # bytes already buffered on an earlier read. A complete queued request
        # must never require another byte from the client to become runnable.
        for peer in list(self.peers.values()):
            try:
                for _ in range(16):
                    if b'\n' not in peer.incoming or peer.socket.fileno() < 0:
                        break
                    line, _, peer.incoming = peer.incoming.partition(b'\n')
                    self.request(peer, json.loads(line))
            except (OSError, ValueError, UnicodeError, RecursionError):
                if peer.socket.fileno() >= 0:
                    self.close_peer(peer)
            if peer.socket.fileno() >= 0 and not peer.authenticated and time.monotonic() > peer.deadline:
                self.close_peer(peer)

    def adopt_owned(self):
        """Adopt only supervisor-held direct processes, never model claims alone."""
        for record in list(self.model.records):
            process = self.owned_processes.get(record.pid)
            if (process is None or record.instance in self.slots or process.poll() is not None
                    or process_start(record.pid) != record.start_ticks):
                continue
            if len(self.slots) >= MAX_LAUNCHES:
                break
            identity = None
            try:
                identity = self.identity(record.pid)
                if identity.start_ticks != record.start_ticks:
                    raise EntryError('Owned application identity changed')
                self.journal_call('adopt', record.instance, record.desktop_id, identity.pid,
                    identity.start_ticks, identity.generation)
                reply = self.worker_request('worker_adopt_instance', instance=record.instance,
                    desktop_id=record.desktop_id, pid=identity.pid, start_ticks=identity.start_ticks,
                    process_handle_generation=identity.generation)
                generation = reply.get('instance_generation')
                if not decimal(generation):
                    raise EntryError('Invalid adopted application generation')
                self.journal_call('update_instance', record.instance, 'executed',
                    instance_generation=generation)
                self.slots[record.instance] = LaunchSlot(record.desktop_id, record.instance, record.name,
                    app_ids=record.app_ids, process=process, identity=identity,
                    instance_generation=generation, spawned=True, adopted=True,
                    state='running_no_window', detail='Running with no associated windows',
                    execution_state='executed')
                identity = None
            except (EntryError, OSError, RuntimeError) as error:
                self.audit('adoption_failed', pid=record.pid, instance=record.instance, reason=str(error)[:256])
            finally:
                if identity is not None:
                    identity.close()

    def prepare_launch(self, request):
        desktop_id, request_id = request.get('desktop_id'), request.get('request_id')
        shell_generation = request.get('shell_generation')
        if (not isinstance(desktop_id, str) or len(desktop_id) > 256 or not hex_id(request_id)
                or not decimal(shell_generation)):
            raise EntryError('Invalid application prepare identity')
        if self.worker_control is None or self.worker_failed or self.journal is None:
            raise EntryError('The application execution worker is unavailable')
        if request.get('core_epoch') != self.journal.core_epoch:
            raise EntryError('Application prepare core epoch changed')
        content=ContentIntent.parse(request['content'])if'content'in request else None
        if content is not None and content.reveal is not None and not content.desktop_reveal:
            raise EntryError('Revealing a portal file requires the private portal channel')
        content_source=ContentInput.parse(request['content_source'])if'content_source'in request else None
        if content_source is not None and content is None:raise EntryError('Content input requires immutable file content')
        desktop_action = request.get('desktop_action', '')
        if 'desktop_action' in request and (
                not isinstance(desktop_action, str) or not desktop_action or content is not None):
            raise EntryError('Invalid desktop action request')
        previous = self.journal_call('action', shell_generation, request_id)
        if previous is not None:
            if (previous['desktop_id'] != desktop_id
                    or request.get('expected_entry_fingerprint', previous['entry_fingerprint']) != previous['entry_fingerprint']):
                raise EntryError('Application prepare identity conflicts with its original target')
            plan = self.plans.get(previous['plan_id'])
            if (previous['terminal'] or previous['worker_generation'] != self.worker_generation
                    or plan is None or previous['phase'] == 'prepare_failed'):
                raise EntryError('launch_plan_retired')
            if content!=plan.content:raise EntryError('Application content conflicts with its original prepared target')
            if content_source!=plan.content_source:raise EntryError('Application input conflicts with its original source')
            if desktop_action != plan.desktop_action:
                raise EntryError('Desktop action conflicts with its original prepared target')
            return plan.public()
        self.refresh()
        entry = self.plan_entry(desktop_id,content)
        if entry is None:
            raise EntryError('This application is no longer in the application directory')
        fingerprint, argv, cwd = self.entry_plan(entry, content, desktop_action=desktop_action)
        if request.get('expected_entry_fingerprint', fingerprint) != fingerprint:
            raise EntryError('This application entry changed; choose it again')
        self.require_launch_budget(desktop_id)
        if self.portal_bus_open and self.portal_bus_open.slot.desktop_id == desktop_id:
            raise EntryError('The D-Bus application has another active launch')
        bus_entry_fingerprint = self.entry_plan(entry)[0] if entry.dbus_name else None
        instance_fingerprint = bus_entry_fingerprint or fingerprint
        self.reclaim_plans(force=True)
        if len(self.plans) >= MAX_PLANS:
            raise EntryError('The session has reached its application-plan limit')
        self.adopt_owned()
        available = [slot for slot in self.slots.values() if slot.desktop_id == desktop_id
                     and not slot.retired and slot.execution_state != 'exec_failed'
                     and (not slot.desktop_action or slot.dbus_name)
                     and (slot.process is None or slot.exit_code() is None)]
        # Selection is among held process instances. Display membership cannot
        # introduce a new process or grant a window authority.
        available.sort(key=lambda slot: (bool(slot.bound_windows), slot.started), reverse=True)
        # Exec actions and documents invoke their own command each time.
        slot = available[0] if available and (entry.dbus_name or (content is None and not desktop_action)) else None
        if slot is None:
            if len(self.slots) >= MAX_LAUNCHES:
                raise EntryError('The session has reached its 64 application-instance limit')
        elif slot.fingerprint and slot.fingerprint != instance_fingerprint and not slot.spawned:
            raise EntryError('The reserved application entry changed; choose it after the pending plan retires')
        if entry.dbus_name and slot:
            if slot.dbus_name != entry.dbus_name or slot.fingerprint != instance_fingerprint:
                raise EntryError('The running D-Bus application entry changed. Close it before retrying.')
            if (bus_entry_fingerprint is not None and slot.process is None
                    or any(self.plans[key].instance == slot.instance for key in self.bus_pending)):
                raise EntryError('The D-Bus application has another active launch')
        mode = ('existing' if slot.instance_generation and slot.process else
                ('starting' if slot.spawned else 'new')) if slot else 'new'
        record, fresh = self.journal_call('reserve', shell_generation, request_id, desktop_id,
            fingerprint, slot.instance if slot else None, mode)
        if not fresh:
            raise EntryError('launch_plan_retired')
        if slot is None:
            slot = LaunchSlot(desktop_id, record['instance'], entry.name, instance_fingerprint, argv, cwd, entry.app_ids,
                              content=None if entry.dbus_name else content, dbus_name=entry.dbus_name,
                              desktop_action=desktop_action)
            self.slots[slot.instance] = slot
        plan = LaunchPlan(request_id, record['plan_id'], self.worker_generation, slot.instance,
            desktop_id, fingerprint, mode, self.journal.core_epoch, shell_generation, record['plan_sequence'],
            content=content, content_source=content_source, dbus=bool(entry.dbus_name), desktop_action=desktop_action)
        # Keep the exact reserved row hot even when the Core reply is lost. It
        # must not become a new preparation under a different sequence.
        self.plans[plan.plan_id] = plan
        self.preparations[(shell_generation, request_id)] = plan.plan_id
        self.plan_queue.append(plan.plan_id)
        fields = dict(plan_id=plan.plan_id, plan_sequence=plan.plan_sequence,
            shell_generation=shell_generation, action_id=request_id, instance=slot.instance,
            desktop_id=desktop_id, entry_fingerprint=fingerprint, mode=mode)
        if mode == 'existing':
            fields['trusted_existing_instance_generation'] = slot.instance_generation
        if bus_entry_fingerprint is not None:
            fields['bus_entry_fingerprint'] = bus_entry_fingerprint
        elif desktop_action:
            main_fingerprint = self.entry_fingerprint(entry)
            owners = [owner for owner in available if owner.instance_generation and owner.identity
                      and owner.identity.live() and main_fingerprint
                      and main_fingerprint == owner.fingerprint and owner.argv[:1] == argv[:1]]
            if len(owners) == 1:
                fields['exec_action_owner'] = owners[0].instance_generation
        elif content is not None and desktop_id == "org.luma.Chromium.desktop":
            # Both direct opens and confirmed Open With requests forward their
            # own activation token to the existing browser profile.
            # Recheck the original command with its own URI before naming that owner.
            owners = [owner for owner in available if owner.instance_generation and owner.identity
                      and owner.identity.live() and owner.argv[:1] == argv[:1]]
            if len(owners) == 1:
                owner = owners[0]
                try:
                    previous = self.entry_plan(entry, owner.content)[0]
                except EntryError:
                    previous = None
                if previous and previous == owner.fingerprint:
                    fields["exec_action_owner"] = owner.instance_generation
        if entry.startup_notify and not entry.terminal:
            fields['x11_startup_name'] = entry.name
        if content_source is not None:fields['content_source']=content_source.public()
        try:
            reply = self.worker_request('worker_prepare_plan', **fields)
        except EntryError:
            if not self.worker_failed:
                self.journal_call('update_plan', plan.plan_id, 'prepare_failed')
                self.journal_call('finish', plan.plan_id, None, dict(plan_id=plan.plan_id,
                    instance=plan.instance, execution_state='unaccepted'))
                self.drop_hot_plan(plan)
                self.reclaim_slots()
            raise
        if (not decimal(reply.get('instance_generation')) or reply.get('plan_id') != plan.plan_id
                or reply.get('plan_sequence') != plan.plan_sequence):
            self.fail_worker('Invalid prepared application acknowledgement')
            raise EntryError('Invalid prepared application acknowledgement')
        if slot.instance_generation and slot.instance_generation != reply['instance_generation']:
            raise EntryError('Prepared application instance generation changed')
        slot.instance_generation = reply['instance_generation']
        self.journal_call('update_instance', slot.instance, slot.execution_state,
            instance_generation=slot.instance_generation)
        self.journal_call('update_plan', plan.plan_id, 'prepared')
        return plan.public()

    def commit_launch(self, request):
        plan_id = request.get('plan_id')
        record = self.journal_call('plan', plan_id) if hex_id(plan_id) else None
        if (record and record['terminal'] and request.get('worker_generation') == record['worker_generation']
                and request.get('instance') == record['instance']
                and decimal(request.get('launch_id')) and request['launch_id'] == record['launch_id']):
            result = json.loads(record['result'])
            if result.get('launch_id') == request['launch_id']:
                return result
            raise EntryError('launch_plan_retired')
        plan = self.plans.get(plan_id) if isinstance(plan_id, str) else None
        if (plan is None or request.get('worker_generation') != plan.worker_generation
                or request.get('instance') != plan.instance or not decimal(request.get('launch_id'))):
            raise EntryError('Application commit does not match its original prepared plan')
        previous = self.commits.get(plan_id)
        if previous is not None:
            if previous['launch_id'] != request['launch_id']:
                raise EntryError('Application commit launch identity conflicts with its original result')
            return dict(previous, execution_state=self.slots[plan.instance].execution_state)
        # Shell's accepted ACK is only a notification. The persistent owning
        # worker connection independently asks the compositor for this plan.
        self.journal_call('update_plan', plan_id, 'claim_requested')
        try:
            claim = self.worker_request('worker_claim_launch', plan_id=plan_id)
        except EntryError:
            if not self.worker_failed:
                self.journal_call('update_plan', plan_id, 'prepared')
            raise
        slot = self.slots[plan.instance]
        token = claim.get('activation_token')
        startup_id = claim.get('x11_startup_id')
        startup_suffix = f"-{plan.request_id}-{claim.get('launch_id')}_TIME0"
        if (not decimal(claim.get('launch_id')) or claim.get('instance') != plan.instance
                or claim.get('instance_generation') != slot.instance_generation
                or (token is not None and (not isinstance(token, str) or len(token) != 32
                                           or not token.isascii() or not token.isalnum()))
                or (startup_id is not None and (not isinstance(startup_id, str) or not re.fullmatch(
                    r'luma-[1-9][0-9]{0,9}'+re.escape(startup_suffix), startup_id)))
                or not decimal(claim.get('claim_id')) or claim.get('execution_mode') not in ('spawn_once','reuse','existing')):
            self.fail_worker('Invalid compositor launch claim acknowledgement')
            raise EntryError('Compositor claim does not match the prepared application')
        self.journal_call('update_plan', plan_id, 'claim_granted', launch_id=claim['launch_id'],
            claim_id=claim['claim_id'], execution_mode=claim['execution_mode'])
        if claim['launch_id'] != request['launch_id']:
            raise EntryError('Application commit launch identity conflicts with the compositor claim')
        result = dict(plan_id=plan_id, instance=plan.instance, launch_id=claim['launch_id'])
        self.commits[plan_id] = result
        execution = claim.get('execution_mode')
        if execution == 'spawn_once':
            if slot.spawned:
                # Losing a reply must not manufacture another process. An exact
                # duplicate observes the already-owned slot's execution state.
                if slot.process is None:
                    raise EntryError('The original application spawn attempt cannot be retried')
            else:
                self.journal_call('spawn_attempt', plan_id)
                slot.spawned = True
                if not slot.dbus_name:
                    self.spawn(slot, plan, claim)
        elif execution not in ('reuse', 'existing'):
            raise EntryError('Unknown compositor application execution mode')
        if slot.dbus_name:
            self.start_bus_activation(slot, plan, claim)
        self.journal_call('update_plan', plan_id, 'committed',
            execution_state=slot.execution_state, result=json.dumps(dict(result, execution_state=slot.execution_state)))
        return dict(result, execution_state=slot.execution_state)

    def reply_commit(self, peer, request, result):
        fields = dict(result)
        error = fields.pop('activation_error', '')
        self.reply(peer, request, not error, error, **fields)

    def bus_failure(self, slot, plan, claim, error):
        self.commits[plan.plan_id]['activation_error'] = str(error)[:256]
        try:
            self.worker_request('worker_complete_bus_invocation', launch_id=claim['launch_id'],
                                claim_id=claim['claim_id'], succeeded=False)
        except EntryError:
            # The real D-Bus failure remains the result even if the worker was retired.
            pass
        if slot.process is None and claim['execution_mode'] == 'spawn_once':
            slot.state, slot.detail, slot.execution_state = 'failed', str(error)[:256], 'exec_failed'
            self.report_status(slot, 'exec_failed')
        elif isinstance(slot.process, BusProcess) and isinstance(error, BusOwnerChanged):
            slot.process.disconnected = True
        self.audit('bus_activation_failed', plan_id=plan.plan_id, reason=str(error)[:256])

    def start_bus_activation(self, slot, plan, claim):
        try:
            self.require_launch_budget(slot.desktop_id)
            if self.portal_bus_open and self.portal_bus_open.slot.desktop_id == slot.desktop_id:
                raise EntryError('The D-Bus application is busy. Choose it again.')
            if len(self.bus_pending) + int(self.portal_bus_open is not None) >= MAX_BUS_ACTIVATIONS or any(
                    self.plans[key].instance == slot.instance for key in self.bus_pending):
                raise EntryError('The D-Bus application is busy. Choose it again.')
            self.refresh()
            entry = self.plan_entry(slot.desktop_id, plan.content)
            if entry is None or self.entry_plan(entry, plan.content, desktop_action=plan.desktop_action)[0] != plan.entry_fingerprint:
                raise EntryError('The prepared D-Bus application changed before activation')
            owner = slot.process.owner if isinstance(slot.process, BusProcess) else None
            if slot.process is None:
                slot.state, slot.detail, slot.execution_state = 'starting', 'Starting…', 'exec_pending'
            future = self.bus_jobs.submit(activate, bus_command(self.environment), slot.dbus_name, owner,
                                          plan.content, plan.desktop_action, claim.get('activation_token'),
                                          claim.get('x11_startup_id'))
            self.bus_pending[plan.plan_id] = (future, {}, claim)
        except (EntryError, OSError, RuntimeError) as error:
            self.bus_failure(slot, plan, claim, error)

    def close_portal_socket(self):
        if self.portal_socket is not None:
            self.selector.unregister(self.portal_socket)
            self.portal_socket.close()
            self.portal_socket = None

    def portal_result(self, request, accepted):
        if self.portal_socket is not None:
            try:
                self.portal_socket.send(request.encode() + (b'1' if accepted else b'0'))
            except OSError:
                self.close_portal_socket()

    def observe_portal_launch(self, notice):
        # This record supplies Dock and switcher labels only. The Portal
        # process and its children remain outside the execution ledger.
        path, pid, start = (notice.get(key) for key in ('gio_desktop_file', 'pid', 'start_ticks'))
        if (not isinstance(path, str) or type(pid) is not int or not 0 < pid < 2**31
                or not decimal(start) or process_start(pid) != start):
            return
        self.portal_presentations = {key: record for key, record in self.portal_presentations.items()
                                     if process_start(record.pid) == record.start_ticks}
        if len(self.portal_presentations) >= MAX_LAUNCHES or (pid, start) in self.portal_presentations:
            return
        # NoDisplay entries can still handle links. Resolve only the winning
        # installed entry and check its advertised native app IDs at binding.
        try:
            installed = next(((desktop_id, entry_path) for desktop_id, entry_path in desktop_paths(self.environment)
                              if os.fspath(entry_path) == path), None)
            entry = read_entry(*installed, self.environment, for_handlers=True) if installed else None
        except (OSError, ValueError, ConfigError):
            return
        if entry is not None and not entry.unsupported and process_start(pid) == start:
            self.portal_presentations[pid, start] = Launch(pid, start, entry.desktop_id,
                f'gio-{pid}-{start}', entry.name, entry.app_ids)
            self.audit('portal_presentation_observed', desktop_id=entry.desktop_id, pid=pid)

    def receive_portal_launch(self):
        readers = array('i')
        try:
            data, ancillary, flags, _ = self.portal_socket.recvmsg(
                MAX_PORTAL_MESSAGE+1, socket.CMSG_SPACE(3*readers.itemsize), socket.MSG_CMSG_CLOEXEC)
        except BlockingIOError:
            return
        except OSError:
            self.close_portal_socket()
            return
        for level, kind, payload in ancillary:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                readers.frombytes(payload[:len(payload) - len(payload) % readers.itemsize])
        request = None
        try:
            if not data:
                self.close_portal_socket()
                return
            if (flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or len(data) > MAX_PORTAL_MESSAGE
                    or self.worker_control is None or self.worker_failed):
                raise EntryError('Portal application execution is unavailable')
            packet = json.loads(data)
            if isinstance(packet, dict) and not readers:
                self.observe_portal_launch(packet)
                return
            request, desktop_id, intent, expected, deadline, *extra = packet
            activation_token = extra[0] if extra else ''
            if (not hex_id(request) or not isinstance(desktop_id, str) or not desktop_id.endswith('.desktop')
                    or not isinstance(expected, str) or (expected and not re.fullmatch(r'[a-f0-9]{64}', expected))
                    or type(deadline) is not int or not 0 < deadline-time.monotonic_ns() <= 5_000_000_000):
                raise EntryError('Invalid or expired portal launch')
            if self.portal_waiting is not None or self.portal_bus_open is not None:
                raise EntryError('A portal launch is still executing')
            if len(readers) not in (2, 3):
                raise EntryError('Portal launch requires request and backend lifetime descriptors')
            synchronous_reveal = validate_launch_request(readers[0])
            if (synchronous_reveal or bool(expected)) != (len(readers) == 3):
                raise EntryError('File manager reveals and application choices require a compositor lifetime')
            if extra and (len(extra) != 1 or not synchronous_reveal or not activation_token
                          or activation_token != reveal_activation_token(activation_token)):
                raise EntryError('Invalid file manager activation token')
            for reader in readers[1:]:
                validate_reader(reader)
            require_live_request(*readers)
            content = ContentIntent.parse(intent)
            if (len(content.sources) != 1 or (content.folder and content.reveal is None)
                    or (content.desktop_reveal and not synchronous_reveal)
                    or (synchronous_reveal and (desktop_id != FOLDER_HANDLER or content.reveal is None))):
                raise EntryError('Invalid portal launch content')
            self.refresh()
            entry = self.plan_entry(desktop_id, content)
            if entry is None or (content.sources[0].own is not None and entry.isolated):
                raise EntryError('No executable application for this portal request')
            fingerprint, argv, cwd = self.entry_plan(entry, content)
            if expected and fingerprint != expected:
                raise EntryError('The portal application changed before launch')
            self.require_launch_budget(desktop_id)
            self.reclaim_slots()
            if entry.dbus_name:
                self.start_portal_bus_open(request, entry, content, fingerprint, deadline, tuple(readers))
                del readers[:]
                return
            self.spawn_portal(entry, content, (fingerprint, argv, cwd), deadline, tuple(readers),
                              lambda accepted: self.portal_result(request, accepted), activation_token)
        except (OSError, ValueError, TypeError, RuntimeError) as error:
            self.audit('portal_launch_rejected', reason=str(error)[:256])
            if hex_id(request):
                self.portal_result(request, False)
            else:
                self.close_portal_socket()
        finally:
            for reader in readers:
                os.close(reader)

    def receive_inbox_reveal(self):
        # Only the supervised file gateway receives the peer. It supplies
        # one Inbox leaf and a per-request lifetime, never a command or path.
        channel, command = self.file_reveals
        data, fds, flags, _ = socket.recv_fds(channel, 2048, 1, socket.MSG_CMSG_CLOEXEC)
        if not data:
            self.selector.unregister(channel)
        if len(fds) != 1 or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
            for fd in fds:
                os.close(fd)
            return
        reply = socket.socket(fileno=fds[0])

        def finish(accepted):
            with reply:
                try:
                    reply.send(b'1' if accepted else b'0', socket.MSG_DONTWAIT)
                except OSError:
                    pass

        try:
            name, expected, generation, deadline, choice = json.loads(data)
            if (self.portal_waiting or self.portal_bus_open or type(generation) is not int
                    or type(deadline) is not int or not 0 < deadline - time.monotonic_ns() <= 5_000_000_000
                    or not decimal(choice)):
                raise EntryError('File reveal is unavailable')
            store = FileTransfer(self.run/'remote-files')
            folder, item = store.inbox_entry(name)
            if revision(item) != expected:
                raise EntryError('The upload changed before reveal')
            path = store.path/'Inbox'
            parent, child = current_identity(folder), current_identity(item)
            intent = ContentIntent((ContentSource(path.as_uri(), parent, parent),),
                                   ContentSource((path/name).as_uri(), child, child), desktop_reveal=True)
            content = ContentIntent.parse(intent.public())
            entry = self.plan_entry(FOLDER_HANDLER, content)
            if entry is None or entry.dbus_name or self.entry_plan(entry)[1] != command:
                raise EntryError('The built-in file manager is unavailable')
            plan = self.entry_plan(entry, content)
            self.require_launch_budget(FOLDER_HANDLER)
            self.reclaim_slots()
            self.worker_request('worker_portal_lock_generation', lock_generation=str(generation))
            require_live_request(reply.fileno())
            self.spawn_portal(entry, content, plan, deadline, (reply.fileno(),), finish, reveal_choice=choice)
        except (FileError, OSError, ValueError, TypeError, RuntimeError) as error:
            self.audit('file_reveal_rejected', reason=str(error)[:256])
            finish(False)

    def spawn_portal(self, entry, content, plan, deadline, readers, finish, activation_token='', *, reveal_choice=None):
        if len(self.slots) >= MAX_LAUNCHES:
            raise EntryError('The session has reached its application-instance limit')
        self.portal_sequence += 1
        slot = LaunchSlot(entry.desktop_id, f'portal-{self.worker_generation}-{self.portal_sequence}',
                          entry.name, *plan, entry.app_ids, spawned=True,
                          content=content, portal_sequence=self.portal_sequence, portal_deadline_ns=deadline,
                          reveal_choice=reveal_choice)
        self.spawn(slot, None, None, portal_readers=readers, portal_activation_token=activation_token)
        if slot.process is not None:
            self.slots[slot.instance] = slot
        if slot.status_fd is None:
            raise EntryError('Portal launch did not reach the execution gate')
        self.portal_waiting = (finish, slot)

    def finish_portal_launch(self):
        if self.portal_waiting is None:
            return
        finish, slot = self.portal_waiting
        self.read_exec_status(slot)
        if slot.status_fd is not None and time.monotonic_ns() < slot.portal_deadline_ns:
            return
        self.portal_waiting = None
        if slot.status_fd is not None:
            slot.process.stop()
        finish(slot.execution_state == 'executed')

    def start_portal_bus_open(self, request, entry, content, fingerprint, deadline, readers):
        if len(self.bus_pending) >= MAX_BUS_ACTIVATIONS or any(
                self.plans[key].desktop_id == entry.desktop_id for key in self.bus_pending):
            raise EntryError('The D-Bus application is busy. Choose it again.')
        instance_fingerprint, argv, cwd = self.entry_plan(entry)
        slot = next((slot for slot in self.slots.values() if slot.desktop_id == entry.desktop_id
                     and not slot.retired and slot.execution_state != 'exec_failed'
                     and (slot.process is None or slot.process.poll() is None)), None)
        if slot is None:
            if len(self.slots) >= MAX_LAUNCHES:
                raise EntryError('The session has reached its application-instance limit')
            self.portal_sequence += 1
            slot = LaunchSlot(entry.desktop_id, f'portal-{self.worker_generation}-{self.portal_sequence}',
                              entry.name, instance_fingerprint, argv, cwd, entry.app_ids, spawned=True,
                              dbus_name=entry.dbus_name, portal_sequence=self.portal_sequence)
        elif (not isinstance(slot.process, BusProcess) or slot.dbus_name != entry.dbus_name
              or slot.fingerprint != instance_fingerprint):
            raise EntryError('The original D-Bus application is busy or has changed')
        reply = self.worker_request('worker_portal_lock_generation')
        generation = reply.get('lock_generation')
        if not decimal(generation):
            raise EntryError('Invalid portal lock generation')
        require_live_request(*readers)
        deadline = deadline / 1_000_000_000
        owner = slot.process.owner if slot.process is not None else None
        job = self.bus_jobs.submit(prepare_activation, bus_command(self.environment), entry.dbus_name,
                                   owner, content, deadline=deadline)
        self.portal_bus_open = PortalBusOpen(request, slot, content, fingerprint, deadline, generation, job, readers)

    def check_pending_portal(self, pending):
        try:
            pending.require_live_request()
        except PortalRequestClosed:
            # Preserve the caller/backend cancellation reason. If only the
            # Core lifetime ended, distinguish a lock from backend retirement.
            require_live_request(*pending.readers[:2])
            self.worker_request('worker_portal_lock_generation', lock_generation=pending.lock_generation)
            raise

    def validate_portal_bus_open(self, pending):
        self.check_pending_portal(pending)
        if self.portal_socket is None or time.monotonic() >= pending.deadline:
            raise EntryError('Portal D-Bus launch expired before delivery')
        entry = self.plan_entry(pending.slot.desktop_id, pending.content)
        if (entry is None or (pending.content.sources[0].own is not None and entry.isolated)
                or self.entry_plan(entry, pending.content)[0] != pending.fingerprint):
            raise EntryError('The portal application changed before delivery')
        self.require_launch_budget(pending.slot.desktop_id)
        self.worker_request('worker_portal_lock_generation', lock_generation=pending.lock_generation)

    def register_portal_bus(self, slot, invocation, lock_generation):
        identity = self.identity(invocation.pid)
        try:
            if identity.start_ticks != invocation.start:
                raise BusOwnerChanged('The D-Bus application process already closed')
            fields = dict(pid=identity.pid, start_ticks=identity.start_ticks,
                          process_handle_generation=identity.generation)
            self.journal_call('adopt', slot.instance, slot.desktop_id, **fields)
            try:
                reply = self.worker_request('worker_register_portal_instance', portal_sequence=str(slot.portal_sequence),
                    desktop_id=slot.desktop_id, bus_app_id=slot.dbus_name, bus_owner=invocation.owner,
                    lock_generation=lock_generation, **fields)
                if reply.get('registered') is not True or not decimal(reply.get('instance_generation')):
                    self.fail_worker('Invalid portal application registration acknowledgement')
                    raise EntryError('Invalid portal application registration acknowledgement')
            except EntryError:
                self.journal_call('retire_instance', slot.instance)
                raise
            slot.instance_generation = reply['instance_generation']
            slot.identity, identity = identity, None
            slot.process = BusProcess(slot.identity, invocation.owner)
            slot.state, slot.detail = 'starting', 'Starting…'
            slot.execution_state = 'executed'
            self.slots[slot.instance] = slot
            self.journal_call('update_instance', slot.instance, 'registered', instance_generation=slot.instance_generation)
            self.report_status(slot, 'executed')
            self.model.track(slot.process, slot.desktop_id, slot.instance, slot.name, (slot.dbus_name,),
                             x11_app_ids=slot.app_ids, x11_instance_generation=slot.instance_generation)
            self.model.save(self.run/'application-launches.json')
            for window in self.core_state['windows']:
                if self.bus_window_matches(slot, window):
                    self.binding_failures.pop(str(window['id']), None)
        finally:
            if identity is not None:
                identity.close()

    def finish_portal_bus_open(self):
        pending = self.portal_bus_open
        if pending is None:
            return
        slot = pending.slot
        if not pending.delivering:
            try:
                self.check_pending_portal(pending)
            except (PortalRequestClosed, EntryError) as error:
                pending.job.cancel()
                self.reject_closed_portal_bus_open(pending, error)
                return
        if pending.ready.is_set() and not pending.authorization.done():
            try:
                if not slot.identity.live() or slot.process.disconnected:
                    raise BusOwnerChanged('The original D-Bus application is unavailable')
                self.validate_portal_bus_open(pending)
            except (OSError, RuntimeError, ValueError) as error:
                pending.authorization.set_exception(error)
            else:
                pending.authorization.set_result(None)
        if not pending.job.done():
            return
        try:
            result = pending.job.result()
            if not pending.delivering:
                self.validate_portal_bus_open(pending)
                if slot.process is None:
                    self.register_portal_bus(slot, result, pending.lock_generation)
                elif (result.owner, result.pid, result.start) != (slot.process.owner, slot.identity.pid,
                                                                 slot.identity.start_ticks):
                    raise BusOwnerChanged('The original D-Bus application changed')
                pending.job = self.bus_jobs.submit(result.deliver, pending.content,
                    authorize=pending.await_authorization, check_request=pending.require_live_request)
                pending.delivering = True
                return
        except (OSError, RuntimeError, ValueError) as error:
            if isinstance(error, BusOwnerChanged) and slot.process is not None:
                slot.process.disconnected = True
            self.audit('portal_bus_open_rejected', reason=str(error)[:256])
            accepted = False
        else:
            self.audit('portal_bus_open_completed', instance=slot.instance, pid=slot.identity.pid)
            accepted = True
        self.portal_bus_open = None
        pending.close_readers()
        self.portal_result(pending.request, accepted)

    def reject_closed_portal_bus_open(self, pending, error):
        self.audit('portal_bus_open_rejected', reason=str(error))
        self.portal_bus_open = None
        pending.close_readers()
        self.portal_result(pending.request, False)

    def finish_bus_activations(self):
        for key, (future, receivers, claim) in list(self.bus_pending.items()):
            if not future.done():
                continue
            del self.bus_pending[key]
            plan = self.plans[key]
            slot = self.slots[plan.instance]
            identity = None
            try:
                owner, pid, start = future.result()
                if slot.process is None:
                    identity = self.identity(pid)
                    if identity.start_ticks != start:
                        raise BusOwnerChanged('The activated D-Bus application already closed')
                    process = dict(pid=pid, start_ticks=start, process_handle_generation=identity.generation)
                    self.journal_call('update_instance', slot.instance, 'gated', **process)
                    reply = self.worker_request('worker_register_instance', launch_id=claim['launch_id'],
                        claim_id=claim['claim_id'], instance=slot.instance, bus_app_id=slot.dbus_name,
                        bus_owner=owner, **process)
                    if reply.get('registered') is not True or reply.get('instance_generation') != slot.instance_generation:
                        raise EntryError('D-Bus application process registration failed')
                    slot.identity, identity = identity, None
                    slot.process = BusProcess(slot.identity, owner)
                    slot.execution_state = 'executed'
                    self.report_status(slot, 'executed')
                    self.model.track(slot.process, slot.desktop_id, slot.instance, slot.name, (slot.dbus_name,),
                                     x11_app_ids=slot.app_ids, x11_instance_generation=slot.instance_generation)
                    self.model.save(self.run/'application-launches.json')
                    for window in self.core_state['windows']:
                        if self.bus_window_matches(slot, window):
                            self.binding_failures.pop(str(window['id']), None)
                elif not slot.identity.live() or (pid, start, owner) != (slot.identity.pid, slot.identity.start_ticks, slot.process.owner):
                    raise BusOwnerChanged('The D-Bus application changed during activation. Choose it again.')
                reply = self.worker_request('worker_complete_bus_invocation', launch_id=claim['launch_id'],
                                            claim_id=claim['claim_id'])
                if reply.get('completed') is not True:
                    raise EntryError('D-Bus application acknowledgement failed')
                self.audit('bus_activation_completed', plan_id=key, pid=pid, owner=owner)
            except (ValueError, OSError, RuntimeError) as error:
                self.bus_failure(slot, plan, claim, error)
            finally:
                if identity is not None:
                    identity.close()
            result = dict(self.commits[key], execution_state=slot.execution_state)
            for peer, request in receivers.values():
                if self.peers.get(peer.socket.fileno()) is peer:
                    self.reply_commit(peer, request, result)

    def apply_notes_cache(self, slot, environment):
        # A session-specific path in the desktop command would change the
        # persisted document fingerprint. Only update the exact built-in child.
        if (self.notes_cache is None or slot.desktop_id != 'org.luma.Notes.desktop'
                or slot.content is not None or slot.desktop_action or slot.portal_sequence):
            return
        command, path = self.notes_cache
        if slot.argv == command:
            environment.setdefault('QML_DISK_CACHE_PATH', path)

    def files_font_record(self, slot):
        # A desktop ID alone does not establish which program will run.
        if (self.files_fonts is None or slot.desktop_id != FOLDER_HANDLER or slot.content is not None
                or slot.desktop_action or slot.portal_sequence):
            return None
        command, record = self.files_fonts
        return record if slot.argv == command else None

    def spawn(self, slot, plan, claim, *, portal_readers=(), portal_activation_token=''):
        go_read = go_write = status_read = status_write = None
        content_fd=None
        registered = False
        try:
            self.require_launch_budget(slot.desktop_id)
            self.refresh()
            entry = self.plan_entry(slot.desktop_id, slot.content)
            if (entry is None or (slot.portal_sequence and slot.content.sources[0].own is not None and entry.isolated)
                    or self.entry_plan(entry, slot.content, desktop_action=slot.desktop_action)[0] != slot.fingerprint):
                raise EntryError('The prepared application command changed before execution')
            if plan is not None and (slot.desktop_id != plan.desktop_id or slot.fingerprint != plan.entry_fingerprint):
                raise EntryError('The reserved application command no longer matches its plan')
            if plan is not None and slot.content != plan.content:
                raise EntryError('The reserved application content no longer matches its plan')
            if (plan is not None and self.document_recovery and slot.content and not slot.content.folder
                    and all(source.own is not None for source in slot.content.sources)):
                slot.document = DocumentLaunch(slot.desktop_id, slot.fingerprint, slot.content)
            directory = self.run/'applications'/slot.instance
            directory.mkdir(parents=True, mode=0o700)
            environment = application_environment(self.environment, entry, slot.argv[0],
                                                  browser_gtk=self.browser_gtk_trial, with_ime=self.with_ime,
                                                  qt5_plugins=self.qt5_plugins)
            self.apply_notes_cache(slot, environment)
            environment.update(LUMA_APPLICATION_INSTANCE=slot.instance,
                LUMA_APPLICATION_STATE_DIR=str(directory), LUMA_TEST_INPUT_LOG=str(directory/'input.txt'),
                LUMA_IME_STATE_LOG=str(directory/'ime.json'))
            environment.pop('XDG_ACTIVATION_TOKEN', None)
            environment.pop('DESKTOP_STARTUP_ID', None)
            token = claim.get('activation_token') if plan is not None else portal_activation_token
            if token:
                environment['XDG_ACTIVATION_TOKEN'] = token
            if plan is not None and (startup_id := claim.get('x11_startup_id')):
                environment['DESKTOP_STARTUP_ID'] = startup_id
            profile_app = {
                'org.luma.Files.desktop': 'LUMA_MANAGED_FILES_TABS',
                'org.luma.Notes.desktop': 'LUMA_MANAGED_NOTES',
            }.get(slot.desktop_id)
            profiled = (self.recovery and profile_app and slot.content is None and slot.desktop_id in self.recovery.entries
                        and self.recovery.matches_entry(slot.desktop_id, slot.argv, slot.app_ids))
            if profiled:
                environment[profile_app] = 'restore' if slot.restored else 'save'
            go_read, go_write = os.pipe2(os.O_CLOEXEC)
            status_read, status_write = os.pipe2(os.O_CLOEXEC)
            command = [sys.executable, str(Path(__file__).with_name('application_exec_gate.py')),
                       '--go-fd', str(go_read), '--status-fd', str(status_write)]
            if adopts_components(environment, slot.argv[0]):
                command.append('--adopt-components')
            if slot.content is not None:
                content_fd=create_sealed_content(slot.content,slot.argv);command.extend(['--content-fd',str(content_fd)])
            for reader in portal_readers:
                command.extend(['--portal-reader', str(reader)])
            command.extend(['--',*slot.argv])
            slot.execution_state = 'spawning'
            slot.state, slot.detail = 'starting', 'Starting…'
            with ((directory/'output.log').open('wb') as log,
                  verified_profile_fd(self.files_font_record(slot), files_environment=environment) as font_fd):
                slot.process = OwnedApplicationProcess(subprocess.Popen(command, cwd=slot.cwd,
                    env=environment, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                    pass_fds=tuple(fd for fd in (go_read, status_write, content_fd, font_fd, *portal_readers)
                                   if fd is not None)), reap_authorized=False)
            self.children.append(slot.process)
            os.close(go_read); go_read = None
            os.close(status_write); status_write = None
            slot.identity = self.identity(slot.process.pid)
            process_fields = dict(pid=slot.identity.pid, start_ticks=slot.identity.start_ticks,
                                  process_handle_generation=slot.identity.generation)
            placement_fields = {'profile_window_slots': True} if profiled else {}
            if (slot.document is not None and self.document_recovery.available and 1 <= len(slot.app_ids) <= 8):
                placement_fields['document_placement'] = dict(fingerprint=slot.fingerprint, app_ids=slot.app_ids)
            if slot.portal_sequence:
                self.journal_call('adopt', slot.instance, slot.desktop_id, **process_fields)
                if slot.reveal_choice:
                    process_fields['reveal_choice'] = slot.reveal_choice
                reply = self.worker_request('worker_register_portal_instance',
                    portal_sequence=str(slot.portal_sequence), desktop_id=slot.desktop_id, **process_fields)
                if not decimal(reply.get('instance_generation')) or reply.get('registered') is not True:
                    self.fail_worker('Invalid portal application registration acknowledgement')
                    raise EntryError('Invalid portal application registration acknowledgement')
                slot.instance_generation = reply['instance_generation']
            elif slot.restored:
                self.journal_call('adopt', slot.instance, slot.desktop_id, **process_fields)
                reply = self.worker_request('worker_adopt_instance', instance=slot.instance,
                                            desktop_id=slot.desktop_id,
                                            restore_layout=slot.document is None or 'document_placement' in placement_fields,
                                            **process_fields, **placement_fields)
                if not decimal(reply.get('instance_generation')):
                    raise EntryError('Invalid restored application generation')
                slot.instance_generation = reply['instance_generation']
            else:
                self.journal_call('update_instance', slot.instance, 'gated', **process_fields)
                reply = self.worker_request('worker_register_instance', launch_id=claim['launch_id'],
                    claim_id=claim['claim_id'], instance=slot.instance, **process_fields, **placement_fields)
            if (reply.get('registered') is not True
                    or reply.get('instance_generation') != slot.instance_generation):
                raise EntryError('Application instance registration was not acknowledged')
            registered = True
            self.journal_call('update_instance', slot.instance, 'registered', instance_generation=slot.instance_generation)
            # No authority token or display connection is created by the gate.
            # Remote foreground retirement does not revoke accepted execution.
            self.journal_call('update_instance', slot.instance, 'go_requested')
            if slot.portal_sequence and time.monotonic_ns() >= slot.portal_deadline_ns:
                raise EntryError('Portal launch expired before execution')
            if portal_readers:
                require_live_request(*portal_readers)
            self.require_launch_budget(slot.desktop_id)
            os.write(go_write, b'GO\n')
            os.close(go_write); go_write = None
            os.set_blocking(status_read, False)
            slot.status_fd, status_read = status_read, None
            slot.execution_state = 'exec_pending'
            self.journal_call('update_instance', slot.instance, 'exec_pending')
            if slot.document is not None:
                self.model.track(slot.process, slot.desktop_id, slot.instance, slot.name, slot.app_ids,
                                 x11_app_ids=slot.app_ids, x11_instance_generation=slot.instance_generation)
            else:
                self.model.track(slot.process, slot.desktop_id, slot.instance, slot.name, slot.app_ids)
            self.model.save(self.run/'application-launches.json')
        except (OSError, ValueError, RuntimeError) as error:
            slot.state, slot.detail, slot.execution_state = 'failed', str(error)[:256], 'exec_failed'
            self.audit('spawn_failed', plan_id=plan.plan_id if plan is not None else None, instance=slot.instance,
                       registered=registered, reason=slot.detail)
            self.report_status(slot, 'exec_failed')
            if slot.process is not None:
                slot.process.stop()
                # A lost register reply is unknown, not permission to release PID.
                if self.worker_control is not None:
                    if slot.portal_sequence and slot.instance_generation is None:
                        self.journal_call('retire_instance', slot.instance)
                        slot.process.reap_authorized = True
                        slot.retired = True
                        if slot.identity is not None:
                            slot.identity.close()
                    else:
                        self.retire(slot)
        finally:
            for fd in (go_read, go_write, status_read, status_write,content_fd):
                if fd is not None:
                    os.close(fd)

    def restore_applications(self):
        if not self.recovery:
            return
        recovery = self.recovery
        try:
            recovery.load()
        except (OSError, ValueError) as error:
            recovery.available = False
            recovery.error = str(error)[:256]
            return
        if not recovery.restore:
            return
        for desktop in sorted(recovery.saved):
            if any(slot.desktop_id == desktop and slot.identity and slot.identity.live()
                   for slot in self.slots.values()):
                recovery.outcomes[desktop] = {'state': 'already_running'}
                continue
            try:
                entry = self.catalog.get(desktop)
                if entry is None:
                    raise EntryError('Built-in desktop entry is unavailable')
                fingerprint, argv, cwd = self.entry_plan(entry)
                if not recovery.matches_entry(desktop, argv, entry.app_ids) or entry.directory:
                    raise EntryError('Built-in desktop entry does not match the session command')
                if self.worker_control is None or self.worker_failed:
                    raise EntryError('The application execution worker is unavailable')
                slot = LaunchSlot(desktop, 'restore-'+secrets.token_hex(16), entry.name, fingerprint,
                                  argv, cwd, entry.app_ids, spawned=True, restored=True)
                self.spawn(slot, None, None)
                if slot.process is not None:
                    self.slots[slot.instance] = slot
                if slot.execution_state == 'exec_failed':
                    raise EntryError(slot.detail)
                recovery.outcomes[desktop] = {'state': 'starting'}
            except (OSError, ValueError, RuntimeError) as error:
                recovery.outcomes[desktop] = {'state': 'failed', 'reason': str(error)[:256]}

    def restore_documents(self):
        recovery = self.document_recovery
        if recovery is None:
            return
        recovery.load()
        recovery.requested = dict(recovery.saved)
        for key, document in recovery.saved.items():
            failure = 'application_unavailable'
            try:
                if self.worker_control is None or self.worker_failed:
                    failure = 'service_unavailable'
                    raise EntryError('The application execution worker is unavailable')
                entry = self.plan_entry(document.desktop_id, document.content)
                if entry is None:
                    raise EntryError('The saved document application is unavailable')
                fingerprint, argv, cwd = self.entry_plan(entry, document.content)
                if fingerprint != document.fingerprint:
                    failure = 'application_changed'
                    raise EntryError('The saved document application has changed')
                failure = 'application_failed'
                slot = LaunchSlot(document.desktop_id, 'restore-'+secrets.token_hex(16), entry.name,
                                  fingerprint, argv, cwd, entry.app_ids, spawned=True, restored=True,
                                  content=document.content, document=document)
                self.spawn(slot, None, None)
                if slot.process is not None:
                    self.slots[slot.instance] = slot
                if slot.execution_state == 'exec_failed':
                    raise EntryError(slot.detail)
                recovery.outcomes[key] = {'state': 'starting'}
            except (OSError, ValueError, RuntimeError) as error:
                recovery.outcomes[key] = {'state': 'failed', 'reason': str(error)[:256]}
                recovery.failure_codes[key] = failure

    def record_recovery(self):
        builtins, documents = self.recovery, self.document_recovery
        if self.worker_control is None or not any(record and record.available for record in (builtins, documents)):
            return
        # Only a fresh Core snapshot can establish that a particular managed
        # application was visible or closed. A dead Core cannot clear the file.
        slots = {slot.instance: slot for slot in self.slots.values()
                 if slot.spawned and not slot.adopted and slot.identity is not None and not slot.retired}
        apps = {app['id']: slot for app in self.core_state['applications']
                if app['identity_source'] == 'session_launch'
                and (slot := slots.get(app['instance'])) and slot.desktop_id == app['desktop_id']}
        mapped = set()
        mapped_documents = set()
        for window in self.core_state['windows']:
            slot = apps.get(window['application'])
            if not slot or window['role'] != 'application' or not window['mapped']:
                continue
            if window['backend'] == 'x11':
                # Iconified X11 windows stay mapped in Core but release their buffer.
                if (slot.document and window.get('x11_document_root')
                        and (window['minimized'] or (window['buffer'] or {}).get('width'))):
                    mapped_documents.add(slot.instance)
                continue
            if not window['buffer'] or window['pid'] != slot.identity.pid or window.get('parent'):
                continue
            if slot.document and window['app_id'] in slot.app_ids:
                mapped_documents.add(slot.instance)
            if (builtins and builtins.available and slot.content is None and slot.desktop_id in builtins.entries
                    and (slot.argv, window['app_id']) == builtins.entries[slot.desktop_id]):
                mapped.add(slot.desktop_id)
        if builtins and builtins.available:
            builtins.observe(mapped)
        if documents and documents.available:
            documents.observe({slot.document.key: slot.document for instance, slot in slots.items()
                               if instance in mapped_documents})

    def report_status(self, slot, status, *, exit_code=None):
        if slot.instance_generation is None or slot.last_status == status or self.worker_control is None:
            return
        try:
            if not slot.retired:
                self.journal_call('update_instance', slot.instance, status)
            fields = {'exit_code': exit_code} if exit_code is not None else {}
            self.worker_request('worker_instance_status', instance_generation=slot.instance_generation,
                                status=status, bounded_detail=slot.detail[:256], **fields)
            slot.last_status = status
        except EntryError:
            pass

    def retire(self, slot):
        if slot.retired:
            return True
        if slot.instance_generation is None or slot.identity is None or self.worker_control is None:
            return False
        try:
            reply = self.worker_request('retire_instance', instance_generation=slot.instance_generation,
                pid=slot.identity.pid, start_ticks=slot.identity.start_ticks)
            if reply.get('retired_generation') != slot.instance_generation:
                return False
            self.journal_call('retire_instance', slot.instance)
        except EntryError:
            return False
        slot.retired = True
        if isinstance(slot.process, BusProcess):
            slot.process.closed = True
        else:
            slot.process.reap_authorized = True
        slot.close_identities()
        return True

    def drop_hot_plan(self, plan):
        self.plans.pop(plan.plan_id, None)
        self.preparations.pop((plan.shell_generation, plan.request_id), None)
        self.commits.pop(plan.plan_id, None)
        try:
            self.plan_queue.remove(plan.plan_id)
        except ValueError:
            pass

    def reclaim_slots(self):
        referenced = {plan.instance for plan in self.plans.values()}
        for instance, slot in list(self.slots.items()):
            if instance in referenced or slot.status_fd is not None:
                continue
            if slot.process is not None and (not slot.retired or not slot.process.closed):
                continue
            if slot.process is None and slot.identity is not None:
                continue
            # No-PID reservations are safe only after every exact plan's Core
            # terminal acknowledgement (or explicit preparation rejection).
            if slot.process is None:
                self.journal_call('retire_instance', instance)
            if slot.spawned:
                self.recent_launches.append(slot.public())
            del self.slots[instance]

    def reclaim_plans(self, *, force=False):
        if self.worker_control is None or self.worker_failed or self.journal is None:
            return
        if not force and time.monotonic() < self.next_reclaim:
            return
        self.next_reclaim = time.monotonic()+.25
        # Rotate rather than stop at the oldest unresolved action. Sequence 1
        # may remain pending while arbitrarily many later plans settle.
        for _ in range(min(8, len(self.plan_queue))):
            plan_id = self.plan_queue.popleft()
            plan = self.plans.get(plan_id)
            if plan is None:
                continue
            self.plan_queue.append(plan_id)
            if plan_id in self.bus_pending:
                continue
            record = self.journal_call('plan', plan_id)
            slot = self.slots[plan.instance]
            accepted = record['launch_id'] is not None
            execution = 'unaccepted'
            if accepted:
                if record['execution_mode'] in ('reuse','existing'):
                    execution = 'reused'
                elif slot.execution_state in ('executed','exited','exec_failed'):
                    # The status path reports the eventual process exit to
                    # Core, while the UI preserves an earlier exec error.
                    execution = 'exited' if slot.retired else slot.execution_state
                else:
                    continue
            values = dict(plan_id=plan_id, plan_sequence=plan.plan_sequence, execution_state=execution)
            if accepted:
                values['launch_id'] = record['launch_id']
            try:
                reply = self.worker_request('worker_finish_plan', **values)
            except EntryError:
                if self.worker_failed:
                    return
                continue
            if (reply.get('plan_id') != plan_id or reply.get('plan_sequence') != plan.plan_sequence
                    or type(reply.get('retired')) is not bool or type(reply.get('already_retired')) is not bool
                    or reply.get('state') not in ('retired','prepared','accepted_unclaimed',
                                                'execution_pending','foreground_pending','settled')
                    or (accepted and reply.get('launch_id') not in (None, record['launch_id']))):
                self.fail_worker('Invalid application plan retirement acknowledgement')
                return
            if not reply['retired']:
                continue
            if not accepted and reply.get('launch_id') is not None:
                self.fail_worker('Unclaimed application execution was unexpectedly retired')
                return
            result = dict(plan_id=plan_id, instance=plan.instance,
                          execution_state=slot.execution_state if accepted else 'unaccepted')
            if error := self.commits.get(plan_id, {}).get('activation_error'):
                result['activation_error'] = error
            if accepted:
                result['launch_id'] = record['launch_id']
            self.journal_call('finish', plan_id, record['launch_id'], result)
            self.audit('plan_reclaimed', plan_id=plan_id, plan_sequence=plan.plan_sequence,
                       instance=plan.instance, execution_state=execution)
            self.drop_hot_plan(plan)
        self.reclaim_slots()

    def read_exec_status(self, slot):
        if slot.status_fd is None:
            return
        try:
            data = os.read(slot.status_fd, 1025)
        except BlockingIOError:
            return
        slot.status_bytes.extend(data)
        if data and len(slot.status_bytes) <= 1024 and b'\n' not in slot.status_bytes:
            return
        os.close(slot.status_fd)
        slot.status_fd = None
        if slot.status_bytes:
            try:
                error = json.loads(slot.status_bytes)
                slot.detail = str(error.get('detail', 'Application exec failed'))[:256]
                content_error = error.get('content_error')
                if isinstance(content_error, str) and content_error in FAILURE_MESSAGES:
                    slot.content_error = content_error
            except (ValueError, AttributeError):
                slot.detail = 'Invalid application exec status'
            slot.state, slot.execution_state = 'failed', 'exec_failed'
            self.report_status(slot, 'exec_failed')
        elif slot.exit_code() is None:
            slot.execution_state = 'executed'
            self.report_status(slot, 'executed')
        else:
            # CLOEXEC EOF and an already-dead process cannot prove user code ran.
            slot.execution_state = 'exited'

    def retire_children(self, slot):
        for pid, identity in list(slot.children.items()):
            if identity.live():
                continue
            try:
                self.worker_request('worker_retire_process', instance_generation=slot.instance_generation,
                    pid=pid, start_ticks=identity.start_ticks, process_handle_generation=identity.generation)
            except EntryError:
                continue
            identity.close()
            del slot.children[pid]

    def follow_window_process(self, slot):
        """Pin a single GUI successor before retiring a short-lived launcher.

        This never changes the registered leader, grants focus or admits
        new descendants. An unbound candidate must prove a window promptly.
        """
        process = slot.process
        if (not isinstance(process, OwnedApplicationProcess) or process.poll() != 0
                or process.closed or process.reap_authorized or process.stop_deadline is not None
                or slot.retired or slot.successor or not slot.spawned or slot.adopted
                or slot.dbus_name or slot.desktop_action or slot.portal_sequence
                or slot.state in ('failed', 'exited') or not slot.instance_generation
                or not slot.identity or process.pid != slot.identity.pid
                or process_start(process.pid) != slot.identity.start_ticks):
            return
        try:
            if slot.had_mapped_window:
                # A normal GUI exit must not promote leftover background work.
                bound = {(w.get('x11_owner') or w).get('pid') for w in self.core_state['windows']
                         if w['mapped'] and str(w['id']) in slot.bound_windows}
                if len(bound) != 1 or (pid := bound.pop()) not in slot.children:
                    return
            else:
                pid = process.sole_session_member()
            if not pid or not process.owns_session_member(pid):
                return
            successor = slot.children.get(pid) or self.identity(pid)
            if not process.owns_session_member(pid) or not successor.live():
                if pid not in slot.children:
                    successor.close()
                return
            slot.successor = successor
            slot.bind_deadline = float('inf') if slot.had_mapped_window else time.monotonic()+OWNER_PROOF_BUDGET
        except (OSError, EntryError):
            return

    def descendant_identity(self, slot, pid):
        existing = slot.children.get(pid)
        if existing is not None:
            return existing if existing.live() else None
        if slot.identity is None or not slot.identity.live() or len(slot.children) >= 128:
            return None
        chain = []
        identity = None
        try:
            identity = self.identity(pid)
            current = pid
            for _ in range(32):
                data = Path('/proc', str(current), 'stat').read_text().rsplit(') ', 1)[1].split()
                parent, ticks = int(data[1]), data[19]
                if current == slot.identity.pid:
                    if ticks != slot.identity.start_ticks or not slot.identity.live():
                        return None
                    break
                if parent <= 1:
                    # spawn() uses start_new_session. Only descendants can
                    # inherit the live leader's session, even after a double
                    # fork. A process group alone is not this proof. Never
                    # infer a shared service's clients from its session.
                    if (slot.spawned and not slot.adopted and not slot.dbus_name
                            and os.getsid(pid) == slot.identity.pid
                            and os.getsid(slot.identity.pid) == slot.identity.pid
                            and slot.identity.live()):
                        break
                    return None
                if current in [value[0] for value in chain]:
                    return None
                fd = os.pidfd_open(current)
                chain.append((current, parent, ticks, fd))
                current = parent
            else:
                return None
            # Recheck the complete observed chain while all pidfds are held.
            # Neither app_id nor pgrp can substitute for these checks.
            for child, parent, ticks, fd in chain:
                data = Path('/proc', str(child), 'stat').read_text().rsplit(') ', 1)[1].split()
                if select.select([fd], [], [], 0)[0] or data[19] != ticks or int(data[1]) != parent:
                    return None
            if not identity.live():
                return None
            self.worker_request('worker_register_process', instance_generation=slot.instance_generation,
                pid=pid, start_ticks=identity.start_ticks, process_handle_generation=identity.generation)
            slot.children[pid] = identity
            result, identity = identity, None
            return result
        except (OSError, ValueError, IndexError, EntryError):
            return None
        finally:
            if identity is not None:
                identity.close()
            for _, _, _, fd in chain:
                os.close(fd)

    @staticmethod
    def bus_window_matches(slot, window):
        return (bool(slot.dbus_name) and slot.identity.pid == window.get('pid')
                and not slot.process.disconnected
                and (window.get('app_id') == slot.dbus_name or window.get('gtk_application') == {
                    'id': slot.dbus_name, 'owner': slot.process.owner}))

    def match_process(self, pid, ticks=None, app_id=None, *, gtk_application=None):
        if type(pid) is not int or pid <= 0:
            return None
        candidates = [slot for slot in self.slots.values()
            if not slot.retired and slot.instance_generation and slot.identity and slot.identity.live()]
        if app_id or gtk_application:
            window = dict(pid=pid, app_id=app_id, gtk_application=gtk_application)
            matches = [slot for slot in candidates if self.bus_window_matches(slot, window)
                       and (ticks is None or slot.identity.start_ticks == ticks)]
            if len(matches) > 1:
                raise EntryError('Window has conflicting D-Bus application identities')
            if matches:
                return matches[0], matches[0].identity
        candidates = [slot for slot in candidates if not slot.dbus_name]
        for slot in candidates:
            identity = slot.identity if slot.identity.pid == pid else slot.children.get(pid)
            if identity and identity.live() and (ticks is None or identity.start_ticks == ticks):
                return slot, identity
        for slot in candidates:
            identity = self.descendant_identity(slot, pid)
            if identity and (ticks is None or identity.start_ticks == ticks):
                return slot, identity
        for slot in self.slots.values():
            if slot.retired or slot.dbus_name or not slot.successor or slot.successor.pid != pid:
                continue
            identity = slot.successor
            if (ticks is not None and identity.start_ticks != ticks) or not slot.following():
                continue
            if pid not in slot.children:
                self.worker_request('worker_register_process', instance_generation=slot.instance_generation,
                    pid=pid, start_ticks=identity.start_ticks, process_handle_generation=identity.generation)
                slot.children[pid] = identity
            return slot, identity
        return None

    def match_x11_process(self, pid, start, deadline):
        # XRes supplies the process identity. X11 class and title cannot
        # identify which D-Bus service owns a window in a shared process.
        candidates = [slot for slot in self.slots.values()
            if slot.dbus_name and not slot.retired and slot.instance_generation
            and slot.identity and (slot.identity.pid, slot.identity.start_ticks) == (pid, start)
            and not slot.process.disconnected and slot.identity.live()]
        if not candidates:
            return self.match_process(pid, start)
        if len(candidates) != 1:
            raise EntryError('X11 window process belongs to multiple D-Bus applications')
        slot = candidates[0]
        invocation = BusInvocation(bus_command(self.environment), slot.dbus_name,
                                   slot.process.owner, pid, start, deadline)
        try:
            invocation.check_owner()
        except BusOwnerChanged:
            slot.process.disconnected = True
            raise
        return slot, slot.identity

    def owner_window_key(self, window):
        if window.get('backend') != 'x11' or not decimal(self.worker_generation):
            return None
        wid = str(window.get('id', ''))
        generation = window.get('window_generation')
        xwayland = window.get('xwayland_generation')
        xid = window.get('x11_id')
        if (not decimal(wid) or not decimal(generation) or not decimal(xwayland)
                or type(xid) is not int or not 0 < xid <= 0xffffffff):
            return None
        return self.worker_generation, wid, generation, xid, xwayland

    @staticmethod
    def owner_process_live(identity):
        try:
            return identity is not None and identity.live()
        except (OSError, ValueError):
            return False

    def retire_window_owner(self, key):
        if self.pending_window_owner is not None and self.pending_window_owner.key == key:
            if not self.cancel_pending_window_owner('window_retired'):
                return False
        owner = self.window_owners.get(key)
        if owner is None:
            return True
        try:
            # An accepted retired=false means Core already removed this exact
            # binding. It is not permission to retire a replacement by PID/XID.
            self.worker_request('worker_retire_window_owner', window=owner.window,
                window_generation=owner.window_generation, owner_binding=owner.owner_binding)
        except (OSError, RuntimeError, ValueError) as error:
            # A lost/rejected retirement must not leave unknown authority live.
            # Closing the owning peer revokes all Core owners and challenges.
            if not self.worker_failed:
                self.fail_worker(error)
            return False
        self.window_owners.pop(key, None)
        for slot in self.slots.values():
            slot.bound_windows.discard(owner.window)
        self.release_owner_process(owner.process_key)
        return True

    def release_owner_process(self, process_key):
        pending = self.pending_window_owner
        if ((pending is not None and pending.process_key == process_key)
                or any(owner.process_key == process_key for owner in self.window_owners.values())):
            return
        identity = self.owner_processes.pop(process_key, None)
        if identity is not None:
            identity.close()

    def owner_binding_failed(self, key, reason):
        failures, _ = self.owner_failures.get(key, (0, 0))
        self.owner_failures[key] = (failures+1, time.monotonic()+.25*2**min(failures, 4))
        self.audit('window_owner_unavailable', window=key[1], reason=str(reason)[:256])

    def cancel_pending_window_owner(self, reason, *, failed=False):
        pending = self.pending_window_owner
        if pending is None:
            return True
        if (self.worker_control is not pending.control or self.worker_failed
                or self.worker_generation != pending.key[0]
                or self.worker_control.epoch != pending.core_epoch
                or self.owner_processes.get(pending.process_key) is not pending.identity):
            self.fail_worker('X11 owner pending peer identity changed')
            return False
        try:
            reply = self.worker_request('worker_cancel_window_owner_pending',
                                        pending_id=pending.pending_id)
            if (reply.get('cancelled') is not True
                    or reply.get('pending_id', pending.pending_id) != pending.pending_id):
                raise EntryError('X11 owner pending cancellation was not confirmed')
            if (self.worker_control is not pending.control or self.worker_failed
                    or self.worker_generation != pending.key[0]
                    or pending.control.epoch != pending.core_epoch):
                raise EntryError('X11 owner pending peer identity changed during cancel')
        except (OSError, RuntimeError, ValueError) as error:
            if not self.worker_failed:
                self.fail_worker(error)
            return False
        self.pending_window_owner = None
        self.release_owner_process(pending.process_key)
        self.audit('window_owner_pending_cancelled', pending_id=pending.pending_id,
                   window=pending.key[1], reason=str(reason)[:256])
        if failed:
            self.owner_binding_failed(pending.key, reason)
        return True

    def pending_owner_invalid(self, pending, live_keys):
        if (self.worker_control is not pending.control or self.worker_failed
                or self.worker_generation != pending.key[0]
                or pending.control.epoch != pending.core_epoch):
            return 'X11 owner pending peer identity changed'
        if time.monotonic() >= pending.deadline:
            return 'X11 owner proof deadline expired'
        if pending.key not in live_keys:
            return 'X11 owner original window retired'
        identity = self.owner_processes.get(pending.process_key)
        if (identity is not pending.identity or identity.generation != pending.process_generation
                or not self.owner_process_live(identity)):
            return 'X11 owner original process ended'
        return None

    def poll_pending_window_owner(self):
        pending = self.pending_window_owner
        if pending is None:
            return
        if (self.worker_control is not pending.control or self.worker_failed
                or self.worker_generation != pending.key[0]
                or self.worker_control.epoch != pending.core_epoch):
            self.fail_worker('X11 owner pending peer identity changed')
            return
        if reason := self.pending_owner_invalid(pending, self.live_owner_keys()):
            self.cancel_pending_window_owner(reason, failed=True)
            return
        if time.monotonic() < pending.next_poll:
            return
        pending.next_poll = time.monotonic()+OWNER_POLL_INTERVAL
        try:
            reply = self.worker_request('worker_poll_window_owner', pending_id=pending.pending_id)
        except (OSError, RuntimeError, ValueError) as error:
            if not self.worker_failed:
                self.cancel_pending_window_owner(error, failed=True)
            return
        state = reply.get('binding_state')
        if (reply.get('pending_id', pending.pending_id) != pending.pending_id
                or state not in ('pending', 'bound', 'failed')
                or (state != 'bound' and reply.get('owner_binding') is not None)
                or (state == 'bound' and not decimal(reply.get('owner_binding')))
                or (state == 'failed' and (not isinstance(reply.get('reason'), str)
                                          or not reply['reason']))):
            self.cancel_pending_window_owner('Invalid X11 owner pending acknowledgement', failed=True)
            return
        # A synchronous reply can cross the original deadline or process exit.
        # Keep the original pending ID so any already-installed binding can be
        # precisely cancelled; never replace it with a fresh snapshot/proof.
        if reason := self.pending_owner_invalid(pending, self.live_owner_keys()):
            self.cancel_pending_window_owner(reason, failed=True)
            return
        if state == 'failed':
            self.cancel_pending_window_owner(reply['reason'], failed=True)
            return
        if state == 'pending':
            return
        worker, wid, generation, xid, xwayland = pending.key
        self.window_owners[pending.key] = X11WindowOwner(wid, generation, xid, xwayland,
            worker, reply['owner_binding'], pending.process_key)
        self.pending_window_owner = None
        self.owner_failures.pop(pending.key, None)
        self.binding_failures.pop(wid, None)
        self.audit('window_owner_bound', pending_id=pending.pending_id, window=wid,
                   owner_binding=reply['owner_binding'])

    def live_owner_keys(self):
        return {key for window in self.core_state['windows']
                if (key := self.owner_window_key(window)) is not None}

    def reconcile_window_owners(self):
        if self.worker_control is None or self.worker_failed:
            self.clear_window_owners()
            return
        self.poll_pending_window_owner()
        if self.worker_control is None or self.worker_failed:
            return
        # Discovery still runs in bind_x11_window_owners. Only scan for
        # retirements when there is an owner or retry to reconcile.
        if not self.window_owners and not self.owner_failures:
            return
        live_keys = self.live_owner_keys()
        self.owner_failures = {key: value for key, value in self.owner_failures.items() if key in live_keys}
        for key, owner in list(self.window_owners.items()):
            if (key not in live_keys
                    or not self.owner_process_live(self.owner_processes.get(owner.process_key))):
                if not self.retire_window_owner(key):
                    return

    def bind_x11_window_owner(self, key):
        from x11_client_identity import query_x11_client_identity
        worker, wid, generation, xid, xwayland = key
        if worker != self.worker_generation or self.worker_failed or self.worker_control is None:
            raise EntryError('X11 owner worker identity changed')
        if self.pending_window_owner is not None:
            raise EntryError('X11 owner proof is already pending')
        if key in self.window_owners:
            raise EntryError('X11 window owner is already held')
        if len(self.window_owners) >= MAX_WINDOW_OWNERS:
            raise EntryError('X11 window owner capacity reached')
        control, core_epoch = self.worker_control, self.worker_control.epoch
        # Earlier than the Core challenge creation; never extend its two-second
        # budget while querying or waiting for the ordered XWM fence.
        deadline = time.monotonic()+OWNER_PROOF_BUDGET
        challenge = self.worker_request('worker_window_owner_challenge', window=wid,
            window_generation=generation, x11_id=xid, xwayland_generation=xwayland).get('challenge')
        if not decimal(challenge):
            raise EntryError('X11 owner challenge is unavailable')
        remaining = deadline-time.monotonic()
        if remaining <= 0:
            raise EntryError('X11 owner proof deadline expired before query')
        proof = query_x11_client_identity(self.environment.get('DISPLAY'),
            self.environment.get('XAUTHORITY'), window_id=xid, window_generation=generation,
            xwayland_generation=xwayland, challenge=challenge, timeout=remaining)
        if (proof.get('window_id'), proof.get('window_generation'),
                proof.get('xwayland_generation'), proof.get('challenge')) != (xid, generation, xwayland, challenge):
            raise EntryError('X11 owner proof does not match its query')
        self.audit('xres_window_identity', proof=proof)
        if (self.worker_control is not control or self.worker_failed
                or self.worker_generation != worker or self.worker_control.epoch != core_epoch):
            self.fail_worker('X11 owner proof peer identity changed', authority_control=control)
            raise EntryError('X11 owner worker identity changed')
        if time.monotonic() >= deadline:
            raise EntryError('X11 owner proof deadline expired after query')
        process_key = proof['pid'], proof['start_ticks']
        identity = self.owner_processes.get(process_key)
        temporary = None
        try:
            if identity is None:
                if len(self.owner_processes) >= MAX_OWNER_PROCESSES:
                    raise EntryError('X11 owner process capacity reached')
                temporary = identity = self.identity(proof['pid'])
            if identity.start_ticks != proof['start_ticks'] or not self.owner_process_live(identity):
                raise EntryError('X11 owner process ended before binding')
            matched = self.match_x11_process(identity.pid, identity.start_ticks, deadline)
            placement = {}
            if matched is None:
                # Activate may map an X11 window before the bus job returns
                # its owner PID. Wait for registration before admitting a
                # new owner as unmanaged.
                if (any(self.slots[self.plans[plan].instance].process is None for plan in self.bus_pending)
                        or (self.portal_bus_open is not None and self.portal_bus_open.slot.process is None)):
                    return
                self.prove_native_unmanaged(identity)
            else:
                slot, held = matched
                if slot.retired or not held.live():
                    raise EntryError('X11 managed process ended before owner binding')
                placement['instance_generation'] = slot.instance_generation
            if time.monotonic() >= deadline or key not in self.live_owner_keys():
                raise EntryError('X11 owner original proof expired before binding')
            if (self.worker_control is not control or self.worker_failed
                    or self.worker_generation != worker or control.epoch != core_epoch):
                self.fail_worker('X11 owner proof peer identity changed', authority_control=control)
                raise EntryError('X11 owner worker identity changed')
            reply = self.worker_request('worker_bind_window_owner', window=wid,
                window_generation=generation, x11_id=xid, xwayland_generation=xwayland,
                challenge=challenge, client_resource_base=proof['client_resource_base'],
                pid=identity.pid, start_ticks=identity.start_ticks,
                process_handle_generation=identity.generation, **placement)
            if (self.worker_control is not control or self.worker_failed
                    or self.worker_generation != worker or control.epoch != core_epoch):
                self.fail_worker('X11 owner pending peer identity changed', authority_control=control)
                raise EntryError('X11 owner worker identity changed')
            pending_id = reply.get('pending_id')
            if (reply.get('binding_state') != 'pending' or not decimal(pending_id)
                    or reply.get('owner_binding') is not None):
                # Without the exact pending ID its eventual authority cannot
                # be cancelled. Close the original peer before releasing fd.
                self.fail_worker('Invalid X11 window owner acknowledgement')
                raise EntryError('X11 owner pending acknowledgement is unavailable')
            self.owner_processes[process_key] = identity
            temporary = None
            self.pending_window_owner = PendingX11WindowOwner(key, pending_id, process_key,
                identity.generation, identity, deadline, control, core_epoch, dict(proof))
            if reason := self.pending_owner_invalid(self.pending_window_owner, self.live_owner_keys()):
                self.cancel_pending_window_owner(reason, failed=True)
            return None
        finally:
            if temporary is not None:
                temporary.close()

    def bind_x11_window_owners(self):
        self.reconcile_window_owners()
        if self.worker_control is None or self.worker_failed:
            return
        if self.pending_window_owner is not None:
            return
        attempted = 0
        # This pass is independent of role, LaunchSlot and launch-bound caches.
        # Override-redirect and ordinary unmanaged clients need the same proof.
        for window in self.core_state['windows']:
            key = self.owner_window_key(window)
            if key is None or key in self.window_owners:
                continue
            if key not in self.owner_failures and len(self.owner_failures) >= MAX_WINDOW_OWNERS:
                continue
            failures, retry = self.owner_failures.get(key, (0, 0))
            if failures >= 8 or retry > time.monotonic() or attempted >= 2:
                continue
            attempted += 1
            try:
                self.bind_x11_window_owner(key)
            except (OSError, ValueError, RuntimeError) as error:
                if self.worker_failed:
                    return
                self.owner_binding_failed(key, error)
            if self.pending_window_owner is not None:
                return
            # A bounded XRes child can wait up to two seconds. Recheck already
            # held pidfds between queries, not only at the next catalog tick.
            self.reconcile_window_owners()
            if self.worker_control is None or self.worker_failed:
                return

    def bind_windows(self):
        if self.worker_control is None:
            return
        self.bind_native_window_owners()
        if self.worker_control is None:return
        self.bind_x11_window_owners()
        if self.worker_control is None:
            return
        attempted = 0
        live_ids = {str(w['id']) for w in self.core_state['windows']}
        for slot in self.slots.values():
            slot.bound_windows.intersection_update(live_ids)
        self.binding_failures = {key: value for key, value in self.binding_failures.items() if key in live_ids}
        for window in self.core_state['windows']:
            wid = str(window['id'])
            if (window.get('role') != 'application' or not decimal(wid)
                    or any(wid in slot.bound_windows for slot in self.slots.values())):
                continue
            owner = None
            if window.get('backend') == 'x11':
                owner = self.window_owners.get(self.owner_window_key(window))
                if owner is None or not self.owner_process_live(self.owner_processes.get(owner.process_key)):
                    continue
            failures, retry = self.binding_failures.get(wid, (0, 0))
            if failures >= 8 or retry > time.monotonic() or attempted >= 2:
                continue
            attempted += 1
            try:
                fields = dict(window=wid)
                if window.get('backend') == 'x11':
                    matched = self.match_x11_process(*owner.process_key,
                                                     deadline=time.monotonic()+OWNER_PROOF_BUDGET)
                    fields['owner_binding'] = owner.owner_binding
                else:
                    generation = window.get('client_generation')
                    if not decimal(generation):
                        raise EntryError('Wayland connection identity is unavailable')
                    matched = self.match_process(window.get('pid'), app_id=window.get('app_id'),
                                                 gtk_application=window.get('gtk_application'))
                    fields['client_generation'] = generation
                if matched is None:
                    raise EntryError('Window process is not a held application instance')
                slot, identity = matched
                if not identity.live() or slot.retired:
                    raise EntryError('Window process identity ended before binding')
                self.worker_request('worker_bind_window', instance_generation=slot.instance_generation,
                    pid=identity.pid, start_ticks=identity.start_ticks, **fields)
                slot.bound_windows.add(wid)
                if identity is slot.successor and window['mapped']:
                    slot.bind_deadline = float('inf')
                slot.had_mapped_window |= bool(window['mapped'])
                self.binding_failures.pop(wid, None)
            except (OSError, ValueError, RuntimeError) as error:
                self.binding_failures[wid] = (failures+1, time.monotonic()+.25*2**min(failures, 4))
                self.audit('window_binding_unavailable', window=wid, reason=str(error)[:256])

    def lifecycle(self):
        self.finish_portal_launch()
        self.finish_portal_bus_open()
        self.finish_bus_activations()
        self.reconcile_window_owners()
        for slot in self.slots.values():
            process = slot.process
            if process is None:
                continue
            self.read_exec_status(slot)
            code = process.poll()
            if code == 0 and isinstance(process, OwnedApplicationProcess):
                self.follow_window_process(slot)
                if slot.following():
                    code = None
                    if slot.execution_state == 'exited':
                        slot.execution_state = 'executed'
                        self.report_status(slot, 'executed')
            slot.application_ids = [app['id'] for app in self.core_state['applications']
                if app['desktop_id'] == slot.desktop_id and app['instance'] == slot.instance]
            # An undeclared setup window or a successor's X11 class may
            # differ from the desktop ID. Count a verified binding for
            # lifecycle purposes without changing its presentation group.
            # A surface can bind before its first buffer. A never-mapped
            # surface must not keep the process group alive indefinitely.
            successor_ids = ()
            if slot.successor and code is None:
                successor_ids = {w['id'] for w in self.core_state['windows'] if slot.successor_window(w)}
                if successor_ids:
                    slot.bind_deadline = float('inf')
            slot.window_ids = [window['id'] for window in self.core_state['windows']
                if window['role'] == 'application' and window['mapped']
                and (window['application'] in slot.application_ids
                     or window['id'] in successor_ids
                     or (slot.instance_generation and window['backend'] == 'wayland'
                         and window['app_id'] == '' and not window['app_id_truncated']
                         and window.get('launch_instance_generation') == slot.instance_generation))]
            slot.had_mapped_window |= bool(slot.window_ids)
            if code is not None:
                if slot.execution_state == 'exec_failed':
                    # Keep the gate's actionable failure after its process exits.
                    slot.state = 'failed'
                else:
                    if code == 0:
                        if slot.state != 'exited' and slot.had_mapped_window:
                            self.recent_closed_apps.pop(slot.desktop_id, None)
                            self.recent_closed_apps[slot.desktop_id] = None
                            if len(self.recent_closed_apps) > MAX_RECENT_CLOSED_APPS:
                                del self.recent_closed_apps[next(iter(self.recent_closed_apps))]
                        slot.state, slot.detail = 'exited', 'Exited'
                    elif (code == 28 and slot.desktop_id == 'google-chrome.desktop'
                          and slot.argv[:1] == ('/usr/bin/google-chrome-stable',)):
                        # Chrome RESULT_CODE_EULA_REFUSED ends the setup attempt.
                        slot.state, slot.detail = 'exited', 'Chrome setup was not completed'
                    else:
                        slot.state, slot.detail = 'failed', f'Application exited with code {code}'
                    slot.execution_state = 'exited'
                self.report_status(slot, 'exited', exit_code=code)
                if isinstance(process, OwnedApplicationProcess):
                    process.stop()
                self.retire(slot)
            elif slot.window_ids:
                slot.state, slot.detail = 'running', 'Running'
                self.report_status(slot, 'running')
            elif time.monotonic()-slot.started >= 2:
                slot.state, slot.detail = 'running_no_window', 'Running with no associated windows'
            recovery = self.document_recovery if slot.document is not None else self.recovery
            key = slot.document.key if slot.restored and slot.document is not None else slot.desktop_id
            if slot.restored and recovery.outcomes.get(key, {}).get('state') in ('starting', 'no_window'):
                if slot.execution_state in ('exited', 'exec_failed'):
                    recovery.outcomes[key] = {'state': 'failed', 'reason': slot.detail}
                    if slot.document is not None and slot.content_error:
                        recovery.failure_codes[key] = slot.content_error
                elif slot.state == 'running_no_window':
                    recovery.outcomes[key] = {'state': 'no_window'}
            self.retire_children(slot)
        # This order matters: maintain may reap, so retirement ACK is above it.
        for child in self.children:
            child.maintain()
        self.children = [child for child in self.children if not child.closed]
        exited = {(slot.identity.pid, slot.identity.start_ticks) for slot in self.slots.values()
                  if slot.identity and slot.process and slot.state in ('failed', 'exited')
                  and slot.process.poll() is not None}
        self.model.records = [record for record in self.model.records
            if (record.pid, record.start_ticks) not in exited and process_start(record.pid) == record.start_ticks]
        try:
            self.reclaim_plans()
        except EntryError as error:
            # An uncertain/durable retirement stays hot. journal_call has
            # already closed the authority connection on storage failure.
            self.audit('plan_reclamation_unavailable', reason=str(error)[:256])

    def display_catalog(self):
        # Only cache display metadata. Executable permissions and working
        # directories can change outside watched XDG roots. Launch requests
        # always resolve their plans independently of these rows.
        now = time.monotonic()
        if now < self.catalog_rows_until:
            return self.catalog_rows
        rows = []
        display_homes = {}
        labels = dict.fromkeys(name for entry in self.catalog.values() for name in (entry.name, *entry.chinese_names))
        if labels != self.pronunciation_labels:
            self.pronunciations = catalog_forms(labels, self.pronunciations)
            self.pronunciation_labels = labels
        for entry in sorted(self.catalog.values(), key=lambda value: (value.name.casefold(), value.desktop_id)):
            try:
                fingerprint, _, _ = self.entry_plan(entry, display_homes=display_homes)
                launch_error = ''
            except EntryError as error:
                fingerprint, launch_error = '', str(error)[:256]
            public = entry.public()
            if entry.actions:
                actions = []
                for action in entry.actions:
                    try:
                        action_fingerprint, _, _ = self.entry_plan(
                            entry, desktop_action=action.id, display_homes=display_homes)
                        reason = ''
                    except EntryError as error:
                        action_fingerprint, reason = '', str(error)[:256]
                    actions.append(dict(desktop_action=action.id, name=action.name, entry_fingerprint=action_fingerprint,
                                        launch_blocked=bool(reason), detail=reason))
                public['actions'] = actions
            pronunciation = tuple(dict.fromkeys(form for name in (entry.name, *entry.chinese_names)
                                                if (form := self.pronunciations.get(name)) is not None))
            if pronunciation:
                public['pronunciation'] = pronunciation
            rows.append((entry.desktop_id, public, fingerprint, launch_error))
        # Compare fresh metadata once per refresh, not on every worker tick.
        if rows != self.catalog_rows:
            self.catalog_rows = rows
        self.catalog_rows_until = now + 1
        return self.catalog_rows

    def snapshot_catalog(self, launches, budget):
        # Keep lifecycle and display checks live. Only reuse the published rows
        # if all visible inputs and the remaining wire budget still match.
        rows = self.display_catalog()
        mapped = {}
        for app in self.core_state['applications']:
            if app['mapped_window_ids']:
                mapped.setdefault(app['desktop_id'], []).append(app['id'])
        latest = {item['desktop_id']: (item['state'], item['detail'], item['instance'],
                                       tuple(item['application_ids'])) for item in launches}
        key = rows, mapped, latest, budget
        if self.catalog_cache is not None and self.catalog_cache[0] == key:
            return self.catalog_cache[1]

        entries = []
        for desktop_id, public, fingerprint, launch_error in rows:
            if desktop_id in latest:
                state, detail, instance, ids = latest[desktop_id]
            else:
                ids = mapped.get(desktop_id, ())
                state = 'running' if ids else 'unavailable' if launch_error else 'available'
                detail = 'Running' if ids else ''
                instance = ''
            entry = dict(public, entry_fingerprint=fingerprint, launch_blocked=bool(launch_error),
                         state=state, detail=launch_error or detail, instance=instance, application_ids=list(ids))
            size = len(json.dumps(entry, ensure_ascii=False).encode())+2
            if size > budget:
                break
            entries.append(entry)
            budget -= size
        self.catalog_cache = key, (entries, len(entries) == len(rows))
        return self.catalog_cache[1]

    def snapshot(self):
        launches = [*self.recent_launches, *[slot.public() for slot in self.slots.values() if slot.spawned]]
        # Budget the complete wire envelope, including every diagnostic and
        # launch record. Reserve the overflow explanation before adding rows.
        errors = list(self.catalog_errors)
        overflow = {'desktop_id': '', 'error': 'Application directory exceeds its message-size limit'}
        state = dict(catalog=[], launches=launches, recent_closed_apps=list(reversed(self.recent_closed_apps)),
                     catalog_errors=errors+[overflow],
                     control_status=self.control_status, worker_status=self.worker_status)
        if self.recovery:
            state['application_restore'] = self.recovery.snapshot()
        if self.document_recovery:
            state['document_restore'] = self.document_recovery.snapshot()
        state['launch_ledger'] = dict(status='unavailable' if self.worker_failed or self.journal is None else 'ready',
            plans=len(self.plans), preparations=len(self.preparations), commits=len(self.commits),
            slots=len(self.slots), children=len(self.children), recent_launches=len(self.recent_launches),
            limits=dict(plans=MAX_PLANS, preparations=MAX_PLANS, commits=MAX_PLANS,
                        slots=MAX_LAUNCHES, children=MAX_LAUNCHES, recent_launches=MAX_RECENT_LAUNCHES),
            **(self.journal.stats if self.journal else {}))
        envelope = dict(event='snapshot', epoch=self.epoch, revision=self.revision+1, state=state)
        budget = MAX_OUTPUT-8192-len((json.dumps(envelope, ensure_ascii=False)+'\n').encode())
        state['catalog'], complete = self.snapshot_catalog(launches, budget)
        if complete:
            state['catalog_errors'] = errors
        return state

    def recovery_report(self):
        applications = dict(enabled=False, available=True, rows=[])
        if self.recovery is not None:
            applications.update(enabled=self.recovery.restore, available=self.recovery.error is None)
            names = {
                'org.luma.Files.desktop': 'Files',
                'org.luma.Notes.desktop': 'Luma Notes',
                'org.luma.Settings.desktop': 'System Settings',
            }
            for desktop, outcome in self.recovery.outcomes.items():
                status = outcome['state']
                applications['rows'].append(dict(title=names.get(desktop, desktop), state=status,
                                                  detail='The application could not be reopened.' if status == 'failed' else ''))
        documents = (self.document_recovery.report() if self.document_recovery is not None
                     else dict(enabled=False, available=True, rows=[]))
        return dict(profile=self.recovery is not None, applications=applications, documents=documents)

    def publish(self):
        self.lifecycle()
        state = self.snapshot()
        if state != self.previous:
            self.revision += 1
            self.previous = state
            path = self.run/'application-service-state.json'
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(dict(epoch=self.epoch, revision=self.revision, **state), indent=2)+'\n')
            temporary.replace(path)
        report = None
        for peer in list(self.peers.values()):
            if peer.authenticated and peer.last_revision != self.revision:
                peer.last_revision = self.revision
                if peer.scope == 'recovery':
                    if report is None:
                        report = self.recovery_report()
                    self.enqueue(peer, dict(event='recovery', epoch=self.epoch, revision=self.revision, report=report))
                else:
                    self.enqueue(peer, dict(event='snapshot', epoch=self.epoch, revision=self.revision, state=state))

    def serve(self, stopped, wake=None):
        control = None
        try:
            self.refresh()
            self.register_worker()
            if self.worker_control is not None:
                self.adopt_owned()
            self.restore_applications()
            self.restore_documents()
            self.server = socket.socket(socket.AF_UNIX)
            self.server.bind(str(self.runtime/'applications.sock'))
            os.chmod(self.runtime/'applications.sock', 0o600)
            self.server.listen(MAX_CLIENTS)
            self.server.setblocking(False)
            self.selector.register(self.server, selectors.EVENT_READ, None)
            if self.file_reveals:
                self.selector.register(self.file_reveals[0], selectors.EVENT_READ, 'inbox')
            if self.portal_socket is not None:
                self.portal_socket.setblocking(False)
                self.selector.register(self.portal_socket, selectors.EVENT_READ, 'portal')
            if wake is not None:
                self.selector.register(wake, selectors.EVENT_READ, 'stop')
            next_update = 0
            while not stopped.is_set():
                self.wait_for_work(next_update if wake is not None else None)
                if stopped.is_set():
                    break
                if self.catalog_watch.changed():
                    self.refresh()
                self.reconcile_window_owners()
                if time.monotonic() >= next_update:
                    try:
                        if control is None:
                            control = SnapshotPoller(self.runtime)
                        successors = {s.instance: (s.successor.pid, s.instance_generation) for s in self.slots.values()
                                      if s.following()}
                        self.core_state = self.model.update(control, metadata_request=self.worker_request,
                            successors=successors,
                            portal_presentations=self.portal_presentations.values())
                        if self.worker_control is not None:
                            self.adopt_owned()
                            self.bind_windows()
                            if self.worker_control is not None:
                                self.confirm_service_activation(OWNER_PROOF_BUDGET)
                        if not stopped.is_set():
                            self.record_recovery()
                        self.control_status = 'running'
                    except (OSError, RuntimeError, ValueError):
                        if control is not None:
                            control.close(); control = None
                        self.control_status = 'reconnecting'
                    next_update = time.monotonic()+.25
                self.publish()
        finally:
            if wake is not None:
                wake.close()
            if control is not None:
                control.close()
            self.shutdown()

    def shutdown(self):
        if (pending := self.portal_bus_open) and not pending.authorization.done():
            pending.authorization.set_exception(EntryError('The application worker is stopping'))
        self.bus_jobs.shutdown(wait=True, cancel_futures=True)
        if self.portal_bus_open is not None:
            self.portal_bus_open.close_readers()
            self.portal_bus_open = None
        self.catalog_watch.close()
        for peer in list(self.peers.values()):
            self.close_peer(peer)
        if self.server is not None:
            self.selector.unregister(self.server)
            self.server.close()
            self.server = None
        if self.portal_socket is not None:
            # Startup can fail before the selector registers this peer.
            if self.portal_socket.fileno() in self.selector.get_map():
                self.close_portal_socket()
            else:
                self.portal_socket.close()
                self.portal_socket = None
        if self.file_reveals:
            self.file_reveals[0].close()
        if self.portal_waiting:
            self.portal_waiting[0](False)
            self.portal_waiting = None
        self.selector.close()
        (self.runtime/'applications.sock').unlink(missing_ok=True)
        for key in list(self.window_owners):
            if not self.retire_window_owner(key):
                break
        self.clear_window_owners()
        # Retire registered PID matching while the owning connection is still
        # alive. On a lost ACK, leaders remain reserved for supervisor cleanup
        # after that compositor has actually exited.
        for slot in self.slots.values():
            if slot.process is not None:
                self.retire(slot)
        # Each leader remains unreaped until its full original group has been
        # signalled. This also covers leaders that exit before their children.
        for child in self.children:
            child.stop(grace=2)
        deadline = time.monotonic()+2
        while self.children and time.monotonic() < deadline:
            for child in self.children:
                child.maintain()
            self.children = [child for child in self.children if not child.closed]
            if self.children:
                time.sleep(.02)
        for child in self.children:
            child.finish()
        self.children = [child for child in self.children if not child.closed]
        if self.worker_control is not None:
            self.worker_control.close()
            self.worker_control = None
        self.worker_status = 'stopped'
        for slot in self.slots.values():
            if slot.status_fd is not None:
                os.close(slot.status_fd)
                slot.status_fd = None
        self.publish()
        if self.journal is not None:
            self.journal.close()

    def compositor_exited(self):
        """Supervisor calls this only after wait() for this session's core."""
        for slot in self.slots.values():
            if slot.process is not None:
                slot.process.reap_authorized = True
            slot.close_identities()
        for child in self.children:
            child.finish()
        self.children.clear()
