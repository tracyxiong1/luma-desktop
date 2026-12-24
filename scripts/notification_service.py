"""Session-owned Desktop Notifications and its private Shell connection."""
import asyncio
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import os
import secrets
import stat
import sys
import tempfile
import threading
from time import time_ns
from uuid import UUID

from portal_runtime import verify

INTERFACE = 'org.freedesktop.Notifications'
PATH = '/org/freedesktop/Notifications'
XML = f'''<node><interface name="{INTERFACE}">
<method name="GetCapabilities"><arg type="as" direction="out"/></method>
<method name="GetServerInformation"><arg type="s" direction="out"/><arg type="s" direction="out"/><arg type="s" direction="out"/><arg type="s" direction="out"/></method>
<method name="Notify"><arg type="s" direction="in"/><arg type="u" direction="in"/><arg type="s" direction="in"/>
<arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="as" direction="in"/>
<arg type="a{{sv}}" direction="in"/><arg type="i" direction="in"/><arg type="u" direction="out"/></method>
<method name="CloseNotification"><arg type="u" direction="in"/></method>
<signal name="NotificationClosed"><arg type="u"/><arg type="u"/></signal>
<signal name="ActionInvoked"><arg type="u"/><arg type="s"/></signal>
</interface></node>'''
MAX_QUEUE = 32
MAX_PER_SENDER = 8
MAX_HISTORY = 64
HOUR_MS = 60 * 60 * 1000
MAX_DEADLINE_MS = 9_999_999_999_999


def read_quiet(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('Unexpected preference file type')
        data = stream.read(21)
    if data in (b'1\n', b'0\n'):
        return data == b'1\n', 0
    if data.startswith(b'until ') and data.endswith(b'\n'):
        digits = data[6:-1]
        if digits.isdigit() and 0 < int(digits) <= MAX_DEADLINE_MS:
            return True, int(digits)
    raise ValueError('Unexpected preference value')


def save_quiet(path, enabled, until_ms):
    path.parent.mkdir(parents=True, exist_ok=True)
    value = f'until {until_ms}\n' if until_ms else f'{int(enabled)}\n'
    fd, temporary = tempfile.mkstemp(prefix='.notify-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(value.encode('ascii'))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


@dataclass(frozen=True)
class Notice:
    sender: str | None
    identity: int
    ticket: str
    application: str
    title: str
    body: str
    received_at_ms: int
    actions: tuple
    timeout: int
    transient: bool
    resident: bool
    critical: bool
    retained: bool = False
    trash_batch: str | None = None
    dock_files: bool = False

    def view(self):
        return dict(ticket=self.ticket, application=self.application, title=self.title, body=self.body,
                    critical=self.critical, dock_files=self.dock_files,
                    actions=[dict(key=key, label=label) for key, label in self.actions])


class NotificationService:
    """Serialize banner, history, and D-Bus changes on the bus loop."""

    def __init__(self, bus, dbus, publish, loop, preference):
        self.bus, self.dbus, self.publish, self.loop = bus, dbus, publish, loop
        self.active = {}
        self.pending = {}
        self.recent = {}
        self.history_groups = {}
        self.active_groups = {}
        self.preference = preference
        self.preference_error = ''
        self.quiet_revision = secrets.token_hex(16)
        self.quiet = False
        self.quiet_until_ms = 0
        self.quiet_timer = None
        try:
            self.quiet, self.quiet_until_ms = read_quiet(preference)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            self.preference_error = 'load_failed'
        self.next_id = secrets.randbelow(2**32-1) + 1
        self.expiry = {}
        self.check_quiet_deadline()

    def request(self, message):
        if message.message_type != self.dbus.MessageType.METHOD_CALL or message.path != PATH:
            return None
        if message.interface == 'org.freedesktop.DBus.Introspectable' and message.member == 'Introspect':
            return self.dbus.Message.new_method_return(message, 's', [XML])
        if message.interface != INTERFACE:
            return None
        if message.member == 'GetCapabilities' and not message.signature:
            return self.dbus.Message.new_method_return(message, 'as', [['body', 'actions']])
        if message.member == 'GetServerInformation' and not message.signature:
            return self.dbus.Message.new_method_return(message, 'ssss', ['Luma', 'Luma', '1', '1.3'])
        if message.member == 'Notify' and message.signature == 'susssasa{sv}i':
            return self.notify(message)
        if message.member == 'CloseNotification' and message.signature == 'u':
            identity, = message.body
            notice = self.active.get(identity)
            if notice is None or notice.sender != message.sender:
                return self.error(message, 'UnknownNotification')
            self.remove(notice, 3)
            return self.dbus.Message.new_method_return(message)
        return self.error(message, 'InvalidRequest')

    def error(self, message, reason):
        return self.dbus.Message.new_error(message, f'{INTERFACE}.Error.{reason}', reason)

    def notify(self, message):
        self.expire_quiet_if_due()
        app, identity, _, title, body, actions, hints, timeout = message.body
        if timeout < -1 or len(actions) % 2 or len(actions) > 6:
            return self.error(message, 'InvalidRequest')
        if len(app) > 256 or len(title) > 512 or len(body) > 4096:
            return self.error(message, 'LimitsExceeded')
        keys = actions[::2]
        if len(set(keys)) != len(keys) or any(not key or len(key) > 128 for key in keys):
            return self.error(message, 'InvalidRequest')
        if any(len(label) > 128 for label in actions[1::2]):
            return self.error(message, 'LimitsExceeded')
        replacing = identity != 0
        existing = None
        if replacing:
            existing = self.active.get(identity)
            if existing is None or existing.sender != message.sender:
                return self.error(message, 'UnknownNotification')
            self.cancel_timeout(identity)
            received_at_ms = existing.received_at_ms
        else:
            identity = self.allocate(message.sender)
            if identity is None:
                return self.error(message, 'LimitsExceeded')
            received_at_ms = time_ns() // 1_000_000
        transient = hints.get('transient')
        resident_hint = hints.get('resident')
        resident = bool(resident_hint and resident_hint.signature == 'b' and resident_hint.value)
        urgency_hint = hints.get('urgency')
        urgency = urgency_hint.value if urgency_hint and urgency_hint.signature == 'y' else 1
        critical = urgency == 2
        if critical:
            timeout = 0
        elif timeout == -1:
            timeout = 3000 if urgency == 0 else 6000
        notice = Notice(message.sender, identity, secrets.token_hex(16), app, title, body, received_at_ms,
                        tuple(zip(keys, actions[1::2])), timeout,
                        bool(transient and transient.signature == 'b' and transient.value),
                        resident, critical, retained=bool(resident and existing and existing.retained))
        self.post(notice, replacing=replacing)
        return self.dbus.Message.new_method_return(message, 'u', [identity])

    def allocate(self, sender):
        if (len(self.active) >= MAX_QUEUE
                or sum(n.sender == sender for n in self.active.values()) >= MAX_PER_SENDER):
            return None
        while self.next_id in self.recent:
            self.next_id = self.next_id % (2**32 - 1) + 1
        identity = self.next_id
        self.next_id = self.next_id % (2**32 - 1) + 1
        return identity

    def post_trash_notice(self, message):
        title, body, batch, label = (message.get(field) for field in ('title', 'body', 'batch', 'label'))
        if not (isinstance(title, str) and 0 < len(title) <= 512 and isinstance(body, str) and len(body) <= 512):
            return
        actions = ()
        if batch is not None:
            if not (isinstance(batch, str) and len(batch) == 36 and isinstance(label, str) and 0 < len(label) <= 128):
                return
            try:
                if str(UUID(batch)) != batch:
                    return
            except ValueError:
                return
            actions = (('undo', label),)
        identity = self.allocate(None)
        if identity is not None:
            # A second drop can otherwise replace the first Undo button just
            # as the pointer reaches it. Allow one extra interval per banner.
            current = self.current()
            if (batch and not self.quiet and current and current.trash_batch
                    and current.identity in self.expiry and len(self.pending) == 1):
                self.cancel_timeout(current.identity)
                self.start_timeout(current)
            self.post(Notice(None, identity, secrets.token_hex(16), 'Files', title, body, time_ns() // 1_000_000,
                             actions, 8000 if actions else 5000, False, False, False, trash_batch=batch, dock_files=True))

    def post(self, notice, *, replacing=False):
        identity = notice.identity
        self.active[identity] = notice
        # An update keeps its place in the banner queue. A suppressed ID
        # remains suppressed even if the sender updates it after Quiet ends.
        if not replacing and not self.quiet:
            self.pending[identity] = None
        if identity not in self.pending and not notice.retained:
            self.start_timeout(notice)
        self.recent.pop(identity, None)
        self.recent[identity] = notice
        self.update_view()

    def current(self):
        return self.active.get(next(iter(self.pending), None))

    def update_view(self):
        groups = {}
        closed = {}
        live = {}
        for identity, notice in reversed(self.recent.items()):
            active = identity in self.active
            row = notice.view()
            if active:
                live.setdefault(notice.application, []).append(notice)
            else:
                row['actions'] = []
                closed.setdefault(notice.application, []).append(notice)
            rows = groups.setdefault(notice.application, [])
            rows.append(dict(row, id=identity, heading=not rows, received_at_ms=notice.received_at_ms))
        self.history_groups = {}
        for application, notices in closed.items():
            # A press applies to the closed records it originally displayed.
            # Arrivals and replacements of live notices do not affect that set.
            ticket = sha256(''.join(notice.ticket for notice in notices).encode('ascii')).hexdigest()
            self.history_groups[ticket] = tuple(notice.identity for notice in notices)
            groups[application][0]['history_ticket'] = ticket
        self.active_groups = {}
        for application, notices in live.items():
            if len(notices) > 1:
                # Bind the action to the live versions displayed at the press.
                ticket = sha256(''.join(notice.ticket for notice in notices).encode('ascii')).hexdigest()
                self.active_groups[ticket] = tuple(notices)
                groups[application][0]['dismiss_ticket'] = ticket
        # The display name is supplied by clients. A mixed group must not
        # inherit the icon of a private Dock notice, even after filtering.
        for rows in groups.values():
            if not all(row['dock_files'] for row in rows):
                for row in rows:
                    row['dock_files'] = False
        history = [row for rows in groups.values() for row in rows]
        notice = self.current()
        self.publish(dict(banner=notice.view() if notice else None, history=history, quiet=self.quiet,
                          quiet_revision=self.quiet_revision, quiet_until_ms=self.quiet_until_ms,
                          has_history=len(self.recent) > len(self.active), preference_error=self.preference_error))

    def check_quiet_deadline(self):
        self.quiet_timer = None
        if self.quiet_until_ms:
            remaining = (self.quiet_until_ms - time_ns() // 1_000_000) / 1000
            if remaining <= 0:
                self.set_quiet(False)
            else:
                # Recheck wall time after suspend or a clock correction.
                self.quiet_timer = self.loop.call_later(min(remaining, 15), self.check_quiet_deadline)

    def expire_quiet_if_due(self):
        if self.quiet_until_ms and self.quiet_until_ms <= time_ns() // 1_000_000:
            self.set_quiet(False)

    def set_quiet(self, enabled, until_ms=0):
        if (enabled, until_ms) == (self.quiet, self.quiet_until_ms) and not self.preference_error:
            return 'unchanged'
        if self.quiet_timer is not None:
            self.quiet_timer.cancel()
            self.quiet_timer = None
        self.quiet, self.quiet_until_ms = enabled, until_ms
        if enabled:
            for identity in self.pending:
                self.start_timeout(self.active[identity])
            self.pending.clear()
        try:
            save_quiet(self.preference, enabled, until_ms)
            self.preference_error = ''
        except OSError:
            self.preference_error = 'save_failed'
        self.quiet_revision = secrets.token_hex(16)
        self.update_view()
        if until_ms:
            self.check_quiet_deadline()
        return self.preference_error or 'applied'

    def clear_history(self):
        self.recent = {identity: notice for identity, notice in self.recent.items() if identity in self.active}
        self.update_view()

    def clear_group_history(self, ticket):
        if identities := self.history_groups.get(ticket):
            for identity in identities:
                del self.recent[identity]
            self.update_view()

    def dismiss_group(self, ticket):
        if notices := self.active_groups.get(ticket):
            for notice in notices:
                del self.recent[notice.identity]
                self.remove(notice, 2, publish=False)
            self.update_view()

    def start_timeout(self, notice):
        if notice.timeout and notice.identity not in self.expiry:
            self.expiry[notice.identity] = self.loop.call_later(notice.timeout / 1000, self.remove, notice, 1)

    def cancel_timeout(self, identity):
        timer = self.expiry.pop(identity, None)
        if timer:
            timer.cancel()

    def presented(self, ticket):
        notice = self.current()
        if notice and ticket == notice.ticket:
            self.start_timeout(notice)

    def invoke(self, ticket, key):
        notice = self.current()
        if notice and notice.ticket == ticket:
            return self.act(notice, key)

    def act_from_center(self, ticket, key):
        notice = next((row for row in self.recent.values() if row.ticket == ticket), None)
        if notice:
            if key is not None:
                if self.active.get(notice.identity) is notice:
                    return self.act(notice, key)
            else:
                del self.recent[notice.identity]
                if self.active.get(notice.identity) is notice:
                    self.remove(notice, 2)
                else:
                    self.update_view()

    def act(self, notice, key):
        if key is not None:
            if not any(key == action for action, _ in notice.actions):
                return
            if notice.trash_batch is not None:
                self.remove(notice, 2)
                return dict(event='dock_trash_undo', id=notice.trash_batch)
            self.signal(notice, 'ActionInvoked', 'us', [notice.identity, key])
            if notice.resident:
                identity = notice.identity
                self.pending.pop(identity, None)
                self.cancel_timeout(identity)
                retained = replace(notice, retained=True, ticket=secrets.token_hex(16))
                self.active[identity] = self.recent[identity] = retained
                self.update_view()
                return
        self.remove(notice, 2)

    def remove(self, notice, reason, *, publish=True):
        identity = notice.identity
        if self.active.get(identity) is not notice:
            return
        del self.active[identity]
        self.pending.pop(identity, None)
        self.cancel_timeout(identity)
        if notice.transient:
            self.recent.pop(identity, None)
        # Keep all live rows and at most MAX_HISTORY closed notices, evicting
        # the oldest closed row by arrival or replacement time.
        if len(self.recent) - len(self.active) > MAX_HISTORY:
            oldest = next(identity for identity in self.recent if identity not in self.active)
            del self.recent[oldest]
        self.signal(notice, 'NotificationClosed', 'uu', [identity, reason])
        if publish:
            self.update_view()

    def signal(self, notice, member, signature, body):
        if notice.sender is not None:
            self.bus.send(self.dbus.Message(destination=notice.sender, path=PATH, interface=INTERFACE,
                                           member=member, message_type=self.dbus.MessageType.SIGNAL,
                                           signature=signature, body=body))


class NotificationBroker:
    """Keep the D-Bus owner alive across Shell generations."""

    def __init__(self, address, preference):
        self.address, self.preference = address, preference
        self.ready = threading.Event()
        self.stopping = threading.Event()
        self.loop = None
        self.stop = None
        self.shell = None
        self.changed = None
        self.snapshot = {}
        self.thread = threading.Thread(target=self.run, daemon=True, name='luma-notifications')
        self.thread.start()
        self.ready.wait(timeout=3)

    def run(self):
        try:
            sys.path.insert(0, str(verify()))
            asyncio.run(self.serve())
        except Exception as error:
            print(f'Luma notifications unavailable: {error}', file=sys.stderr)
        finally:
            self.ready.set()

    async def serve(self):
        import dbus_next as dbus
        from dbus_next.aio import MessageBus

        bus = await MessageBus(bus_address=self.address).connect()
        try:
            loop = asyncio.get_running_loop()
            service = NotificationService(bus, dbus, self.publish, loop, self.preference)
            bus.add_message_handler(service.request)
            if await bus.request_name(INTERFACE, dbus.NameFlag.DO_NOT_QUEUE) != dbus.RequestNameReply.PRIMARY_OWNER:
                raise RuntimeError('the notification name is already owned on the session bus')
            self.service, self.stop, self.loop = service, asyncio.Event(), loop
            service.update_view()
            self.ready.set()
            if not self.stopping.is_set():
                quitting = asyncio.create_task(self.stop.wait())
                disconnected = asyncio.create_task(bus.wait_for_disconnect())
                done, _ = await asyncio.wait((quitting, disconnected), return_when=asyncio.FIRST_COMPLETED)
                quitting.cancel()
                for task in done:
                    task.result()
        finally:
            self.loop = None
            if self.shell is not None:
                self.shell.cancel()
                await asyncio.gather(self.shell, return_exceptions=True)
            bus.disconnect()
            await bus.wait_for_disconnect()

    def close(self):
        self.stopping.set()
        loop = self.loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self.stop.set)
            except RuntimeError:
                pass
        self.thread.join(timeout=3)

    def attach(self, peer):
        loop = self.loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self.replace_shell, peer)
                return
            except RuntimeError:
                pass
        peer.close()

    def replace_shell(self, peer):
        if self.loop is None:
            peer.close()
            return
        if self.shell is not None:
            self.shell.cancel()
        self.changed = asyncio.Event()
        self.changed.set()
        self.shell = asyncio.create_task(self.serve_shell(peer, self.changed))
        self.shell.add_done_callback(lambda _completed: peer.close())

    def publish(self, snapshot):
        self.snapshot = snapshot
        if self.changed is not None:
            self.changed.set()

    async def send_views(self, writer, changed):
        while True:
            await changed.wait()
            changed.clear()
            wire = json.dumps(self.snapshot, ensure_ascii=False, separators=(',', ':')).encode() + b'\n'
            writer.write(wire)
            await writer.drain()

    async def serve_shell(self, peer, changed):
        writer = None
        sender = None
        try:
            reader, writer = await asyncio.open_connection(sock=peer, limit=4096)
            sender = asyncio.create_task(self.send_views(writer, changed))
            while line := await reader.readline():
                if asyncio.current_task() is not self.shell:
                    break
                reply = self.shell_request(json.loads(line))
                if reply is not None:
                    writer.write(json.dumps(reply).encode() + b'\n')
                    await writer.drain()
        except (ConnectionError, OSError, ValueError):
            pass
        finally:
            if sender is not None:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
            if writer is not None:
                writer.transport.abort()
                try:
                    await writer.wait_closed()
                except ConnectionError:
                    pass
            else:
                peer.close()
            if self.changed is changed:
                self.changed = None
                self.shell = None

    def shell_request(self, message):
        if not isinstance(message, dict):
            return
        self.service.expire_quiet_if_due()
        operation, ticket, key = (message.get(field) for field in ('operation', 'ticket', 'key'))
        if operation == 'set_quiet' and type(message.get('enabled')) is bool:
            self.service.set_quiet(message['enabled'])
        elif operation == 'quiet_hour':
            self.service.set_quiet(True, time_ns() // 1_000_000 + HOUR_MS)
        elif operation == 'set_quiet_if' and type(message.get('enabled')) is bool:
            identity = message.get('id')
            if not (isinstance(identity, str) and len(identity) == 32
                    and all(ch in '0123456789abcdef' for ch in identity)):
                return None
            enabled = message['enabled']
            deadline = message.get('until_ms', 0)
            if (message.get('revision') != self.service.quiet_revision or type(deadline) is not int
                    or (deadline != 0 and (not enabled or not time_ns() // 1_000_000 < deadline <= MAX_DEADLINE_MS))):
                return dict(event='quiet_result', id=identity, status='stale')
            previous, previous_deadline = self.service.quiet, self.service.quiet_until_ms
            status = self.service.set_quiet(enabled, deadline)
            return dict(event='quiet_result', id=identity, status=status,
                        previous=previous, previous_until_ms=previous_deadline, revision=self.service.quiet_revision)
        elif operation == 'clear_history':
            self.service.clear_history()
        elif operation == 'clear_group_history' and isinstance(ticket, str) and len(ticket) == 64:
            self.service.clear_group_history(ticket)
        elif operation == 'dismiss_group' and isinstance(ticket, str) and len(ticket) == 64:
            self.service.dismiss_group(ticket)
        elif operation == 'dock_trash_notice':
            self.service.post_trash_notice(message)
        elif isinstance(ticket, str) and len(ticket) == 32 and (key is None or isinstance(key, str)):
            if operation == 'presented':
                self.service.presented(ticket)
            elif operation == 'banner_action':
                return self.service.invoke(ticket, key)
            elif operation == 'center_action':
                return self.service.act_from_center(ticket, key)
