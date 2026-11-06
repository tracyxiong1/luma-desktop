"""Session worker for application discovery, launch requests and process state.

The compositor remains authoritative for windows. This service owns only launch
records and directly started processes. It does no desktop/session D-Bus calls.
"""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import secrets
import selectors
import socket
import struct
import subprocess
import time

from application_model import process_start
from application_process import OwnedApplicationProcess
from control_client import ControlClient
from desktop_catalog import EntryError, scan_catalog

MAX_MESSAGE = 16384
MAX_OUTPUT = 1048576
MAX_CLIENTS = 8
MAX_LAUNCHES = 64


@dataclass
class Peer:
    socket: socket.socket
    incoming: bytearray = field(default_factory=bytearray)
    outgoing: bytearray = field(default_factory=bytearray)
    authenticated: bool = False
    last_revision: int = -1
    deadline: float = field(default_factory=lambda: time.monotonic()+3)


class ApplicationService:
    def __init__(self, model, runtime, run, environment):
        self.model = model
        self.runtime, self.run = Path(runtime), Path(run)
        self.environment = dict(environment)
        self.environment.pop('LUMA_CONTROL_TOKEN', None)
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
        self.launches, self.peers = [], {}
        self.children = []
        self.selector = selectors.DefaultSelector()
        self.server = None
        self.core_state = {'applications': [], 'windows': []}
        self.control_status = 'connecting'
        self.previous = None

    def refresh(self):
        self.catalog, self.catalog_errors = scan_catalog(self.environment)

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
            if command == 'hello' and request.get('version') == 1 and isinstance(token, str) and secrets.compare_digest(token.encode(), self.token.encode()):
                peer.authenticated = True
                self.reply(peer, request, version=1)
            else:
                self.close_peer(peer)
            return
        if request.get('epoch') != self.epoch:
            self.reply(peer, request, False, 'Application service epoch changed'); return
        if command == 'refresh':
            self.refresh()
            self.reply(peer, request)
        elif command == 'launch':
            desktop_id = request.get('desktop_id')
            if not isinstance(desktop_id, str) or len(desktop_id) > 256:
                self.reply(peer, request, False, 'Invalid desktop file ID'); return
            try:
                instance = self.launch(desktop_id)
                self.reply(peer, request, instance=instance)
            except EntryError as error:
                self.reply(peer, request, False, str(error))
        else:
            self.reply(peer, request, False, 'Unknown application service command')

    def io(self, timeout):
        for key, events in self.selector.select(timeout):
            if key.data is None:
                connection, _ = self.server.accept()
                _, uid, _ = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != os.getuid() or len(self.peers) >= MAX_CLIENTS:
                    connection.close(); continue
                connection.setblocking(False)
                peer = Peer(connection)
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

    def launch(self, desktop_id):
        # Re-read before every launch: deletion, Hidden overrides and changed Exec
        # must not execute a stale command retained in the Shell's result list.
        self.refresh()
        entry = self.catalog.get(desktop_id)
        if entry is None:
            raise EntryError('This application is no longer in the application directory')
        existing = next((item for item in reversed(self.launches)
                         if item['desktop_id'] == desktop_id and item['process'] is not None
                         and item['process'].poll() is None), None)
        if existing:
            return existing['instance']
        if sum(item['process'] is not None and item['process'].poll() is None for item in self.launches) >= MAX_LAUNCHES:
            raise EntryError('The session has reached its 64 launched-application limit')
        self.launches = [item for item in self.launches if item['desktop_id'] != desktop_id
                         or (item['process'] is not None and item['process'].poll() is None)]
        while len(self.launches) >= MAX_LAUNCHES:
            finished = next((item for item in self.launches if item['process'] is None or item['process'].poll() is not None), None)
            if finished is None:
                raise EntryError('The session has reached its launch-history limit')
            self.launches.remove(finished)
        instance = secrets.token_hex(12)
        item = dict(desktop_id=desktop_id, instance=instance, name=entry.name,
                    state='starting', detail='Starting…', pid=None, start_ticks=None,
                    started=time.monotonic(), exit_code=None, process=None,
                    application_ids=[], window_ids=[])
        self.launches.append(item)
        try:
            argv = entry.argv(self.environment)
            directory = self.run/'applications'/instance
            directory.mkdir(parents=True, mode=0o700)
            environment = dict(self.environment, LUMA_APPLICATION_INSTANCE=instance,
                               LUMA_APPLICATION_STATE_DIR=str(directory),
                               LUMA_TEST_INPUT_LOG=str(directory/'input.txt'),
                               LUMA_IME_STATE_LOG=str(directory/'ime.json'))
            with (directory/'output.log').open('wb') as log:
                process = OwnedApplicationProcess(subprocess.Popen(argv, cwd=entry.directory or str(Path.home()),
                    env=environment, stdout=log, stderr=subprocess.STDOUT, start_new_session=True))
            self.children.append(process)
            item.update(process=process, pid=process.pid, start_ticks=process_start(process.pid))
            if item['start_ticks'] is not None and process.poll() is None:
                self.model.track(process, desktop_id, instance, entry.name, entry.app_ids)
            self.model.save(self.run/'application-launches.json')
        except (OSError, ValueError, RuntimeError) as error:
            item.update(state='failed', detail=str(error)[:256])
        return instance

    def lifecycle(self):
        for child in self.children:
            child.maintain()
        self.children = [child for child in self.children if not child.closed]
        for item in self.launches:
            process = item['process']
            if process is None:
                continue
            code = process.poll()
            item['application_ids'] = [app['id'] for app in self.core_state['applications']
                if app['desktop_id'] == item['desktop_id'] and app['instance'] == item['instance']]
            item['window_ids'] = [window['id'] for window in self.core_state['windows']
                if window['role'] == 'application' and window['mapped']
                and window['application'] in item['application_ids']]
            if code is not None:
                item.update(state='exited' if code == 0 else 'failed', exit_code=code,
                            detail='Exited' if code == 0 else f'Application exited with code {code}')
            elif item['window_ids']:
                item.update(state='running', detail='Running')
            elif time.monotonic()-item['started'] >= 2:
                item.update(state='running_no_window', detail='Running with no associated windows')
        exited = {(item['pid'], item['start_ticks']) for item in self.launches if item['process'] is not None and item['process'].poll() is not None}
        self.model.records = [record for record in self.model.records if (record.pid, record.start_ticks) not in exited and process_start(record.pid) == record.start_ticks]

    def snapshot(self):
        launches = [{key: value for key, value in item.items() if key not in ('process', 'started')}
                    for item in self.launches]
        entries = []
        for entry in sorted(self.catalog.values(), key=lambda value: (value.name.casefold(), value.desktop_id)):
            item = next((launch for launch in reversed(launches) if launch['desktop_id'] == entry.desktop_id), None)
            applications = [app for app in self.core_state['applications']
                            if app['desktop_id'] == entry.desktop_id and app['mapped_window_ids']]
            entries.append(dict(entry.public(), state=item['state'] if item else ('running' if applications else 'available'),
                detail=item['detail'] if item else ('Running' if applications else entry.unsupported),
                instance=item['instance'] if item else '',
                application_ids=item['application_ids'] if item else [app['id'] for app in applications]))
        # Budget the complete wire envelope, including every diagnostic and
        # launch record. Reserve the overflow explanation before adding rows.
        errors = list(self.catalog_errors)
        overflow = {'desktop_id': '', 'error': 'Application directory exceeds its message-size limit'}
        state = dict(catalog=[], launches=launches, catalog_errors=errors+[overflow],
                     control_status=self.control_status)
        envelope = dict(event='snapshot', epoch=self.epoch, revision=self.revision+1, state=state)
        budget = MAX_OUTPUT-8192-len((json.dumps(envelope, ensure_ascii=False)+'\n').encode())
        for entry in entries:
            size = len(json.dumps(entry, ensure_ascii=False).encode())+2
            if size > budget:
                break
            state['catalog'].append(entry)
            budget -= size
        if len(state['catalog']) == len(entries):
            state['catalog_errors'] = errors
        return state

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
        for peer in list(self.peers.values()):
            if peer.authenticated and peer.last_revision != self.revision:
                peer.last_revision = self.revision
                self.enqueue(peer, dict(event='snapshot', epoch=self.epoch, revision=self.revision, state=state))

    def serve(self, stopped):
        control = None
        try:
            self.refresh()
            self.server = socket.socket(socket.AF_UNIX)
            self.server.bind(str(self.runtime/'applications.sock'))
            os.chmod(self.runtime/'applications.sock', 0o600)
            self.server.listen(MAX_CLIENTS)
            self.server.setblocking(False)
            self.selector.register(self.server, selectors.EVENT_READ, None)
            next_update = 0
            while not stopped.is_set():
                self.io(.05)
                if time.monotonic() >= next_update:
                    try:
                        if control is None:
                            control = ControlClient(self.runtime)
                        self.core_state = self.model.update(control)
                        self.control_status = 'running'
                    except (OSError, RuntimeError, ValueError):
                        if control is not None:
                            control.close(); control = None
                        self.control_status = 'reconnecting'
                    next_update = time.monotonic()+.25
                self.publish()
        finally:
            if control is not None:
                control.close()
            self.shutdown()

    def shutdown(self):
        for peer in list(self.peers.values()):
            self.close_peer(peer)
        if self.server is not None:
            self.selector.unregister(self.server)
            self.server.close()
            self.server = None
        self.selector.close()
        (self.runtime/'applications.sock').unlink(missing_ok=True)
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
        self.children.clear()
        self.publish()
