"""Desktop Notifications on the private session bus."""
import asyncio
from dataclasses import dataclass
import os
import secrets
import sys
import threading

from PySide6.QtCore import QObject, Property, Signal, Slot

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


@dataclass(frozen=True)
class Notice:
    sender: str
    identity: int
    ticket: str
    application: str
    title: str
    body: str
    actions: tuple
    timeout: int
    transient: bool

    def view(self):
        return dict(ticket=self.ticket, application=self.application, title=self.title, body=self.body,
                    actions=[dict(key=key, label=label) for key, label in self.actions])


class NotificationService:
    """Serialize banner, history, and D-Bus changes on the bus loop."""

    def __init__(self, bus, dbus, publish, loop):
        self.bus, self.dbus, self.publish, self.loop = bus, dbus, publish, loop
        self.active = {}
        self.pending = {}
        self.recent = {}
        self.quiet = False
        self.next_id = secrets.randbelow(2**32-1) + 1
        self.expiry = {}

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
        if replacing:
            existing = self.active.get(identity)
            if existing is None or existing.sender != message.sender:
                return self.error(message, 'UnknownNotification')
            self.cancel_timeout(identity)
        else:
            if (len(self.active) >= MAX_QUEUE
                    or sum(n.sender == message.sender for n in self.active.values()) >= MAX_PER_SENDER):
                return self.error(message, 'LimitsExceeded')
            while self.next_id in self.recent:
                self.next_id = self.next_id % (2**32 - 1) + 1
            identity = self.next_id
            self.next_id = self.next_id % (2**32 - 1) + 1
        transient = hints.get('transient')
        notice = Notice(message.sender, identity, secrets.token_hex(16), app, title, body,
                        tuple(zip(keys, actions[1::2])), 6000 if timeout == -1 else timeout,
                        bool(transient and transient.signature == 'b' and transient.value))
        self.active[identity] = notice
        # An update keeps its place in the banner queue. A suppressed ID
        # remains suppressed even if the sender updates it after Quiet ends.
        if not replacing and not self.quiet:
            self.pending[identity] = None
        if identity not in self.pending:
            self.start_timeout(notice)
        self.recent.pop(identity, None)
        self.recent[identity] = notice
        self.update_view()
        return self.dbus.Message.new_method_return(message, 'u', [identity])

    def current(self):
        return self.active.get(next(iter(self.pending), None))

    def update_view(self):
        groups = {}
        for identity, notice in reversed(self.recent.items()):
            active = identity in self.active
            row = notice.view()
            if not active:
                row['actions'] = []
            rows = groups.setdefault(notice.application, [])
            rows.append(dict(row, id=identity, heading=not rows))
        history = [row for rows in groups.values() for row in rows]
        self.publish((self.current(), history, self.quiet, len(self.recent) > len(self.active)))

    def set_quiet(self, enabled):
        if enabled == self.quiet:
            return
        self.quiet = enabled
        if enabled:
            for identity in self.pending:
                self.start_timeout(self.active[identity])
            self.pending.clear()
        self.update_view()

    def clear_history(self):
        self.recent = {identity: notice for identity, notice in self.recent.items() if identity in self.active}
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
            self.act(notice, key)

    def act_from_center(self, ticket, key):
        notice = next((row for row in self.recent.values() if row.ticket == ticket), None)
        if notice:
            if key is not None:
                if self.active.get(notice.identity) is notice:
                    self.act(notice, key)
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
            self.signal(notice, 'ActionInvoked', 'us', [notice.identity, key])
        self.remove(notice, 2)

    def remove(self, notice, reason):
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
        self.update_view()

    def signal(self, notice, member, signature, body):
        self.bus.send(self.dbus.Message(destination=notice.sender, path=PATH, interface=INTERFACE,
                                       member=member, message_type=self.dbus.MessageType.SIGNAL,
                                       signature=signature, body=body))


class Notifications(QObject):
    changed = Signal()
    centerChanged = Signal()
    viewReady = Signal()

    def __init__(self, desktop, history, parent=None):
        super().__init__(parent)
        self.desktop = desktop
        self.history = history
        self.current = None
        self.quiet = self.has_closed = self.available = False
        self.loop = None
        self.service = None
        self.stop_event = None
        self.stopping = threading.Event()
        self.view_lock = threading.Lock()
        self.pending_view = None
        self.view_queued = False
        self.viewReady.connect(self.set_view)
        self.thread = None
        self.started = False

    def start(self):
        if self.started:
            return
        self.started = True
        address = os.getenv('DBUS_SESSION_BUS_ADDRESS')
        if not address:
            return
        try:
            sys.path.insert(0, str(verify()))
        except (OSError, ValueError, RuntimeError) as error:
            print(f'Luma notifications unavailable: {error}', file=sys.stderr)
            return
        self.thread = threading.Thread(target=self.run, args=(address,), daemon=True, name='luma-notifications')
        self.thread.start()

    def run(self, address):
        try:
            asyncio.run(self.serve(address))
        except Exception as error:
            print(f'Luma notifications unavailable: {error}', file=sys.stderr)
        finally:
            self.queue_view(None)

    async def serve(self, address):
        import dbus_next as dbus
        from dbus_next.aio import MessageBus

        bus = await MessageBus(bus_address=address).connect()
        try:
            loop = asyncio.get_running_loop()
            stop = asyncio.Event()
            service = NotificationService(bus, dbus, self.queue_view, loop)
            bus.add_message_handler(service.request)
            if await bus.request_name(INTERFACE, dbus.NameFlag.DO_NOT_QUEUE) != dbus.RequestNameReply.PRIMARY_OWNER:
                raise RuntimeError('the notification name is already owned on the session bus')
            self.service, self.stop_event, self.loop = service, stop, loop
            service.update_view()
            if not self.stopping.is_set():
                quitting = asyncio.create_task(stop.wait())
                disconnected = asyncio.create_task(bus.wait_for_disconnect())
                done, pending = await asyncio.wait((quitting, disconnected), return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    # dbus-next shares the disconnect future with all waiters.
                    # Let it finish when we disconnect in the finally block.
                    if task is quitting:
                        task.cancel()
                for task in done:
                    task.result()
        finally:
            bus.disconnect()
            await bus.wait_for_disconnect()

    def close(self):
        self.stopping.set()
        if self.loop and not self.loop.is_closed():
            self.submit(self.stop_event.set)
        if self.thread:
            self.thread.join(timeout=1)

    def submit(self, callback, *args):
        if self.loop:
            try:
                self.loop.call_soon_threadsafe(callback, *args)
            except RuntimeError:
                pass  # Session bus loop has already exited.

    def queue_view(self, snapshot):
        # A rapid Notify/Close burst can supersede UI snapshots before Qt
        # handles them. The service keeps every active ID and close signal.
        with self.view_lock:
            self.pending_view = snapshot
            if self.view_queued:
                return
            self.view_queued = True
        self.viewReady.emit()

    @Slot()
    def set_view(self):
        with self.view_lock:
            snapshot = self.pending_view
            self.pending_view = None
            self.view_queued = False
        notice, history, quiet, has_closed = snapshot or (None, [], False, False)
        if notice is not self.current:
            self.current = notice
            self.changed.emit()
        self.history.update(history)
        state = (quiet, has_closed, snapshot is not None)
        if state != (self.quiet, self.has_closed, self.available):
            self.quiet, self.has_closed, self.available = state
            self.centerChanged.emit()

    @Property('QVariantMap', notify=changed)
    def banner(self):
        return self.current.view() if self.current else {}

    @Property(QObject, constant=True)
    def historyModel(self):
        return self.history

    @Property(bool, notify=centerChanged)
    def doNotDisturb(self):
        return self.quiet

    @Property(bool, notify=centerChanged)
    def hasHistory(self):
        return self.has_closed

    @Property(bool, notify=centerChanged)
    def centerAvailable(self):
        return self.available

    @Slot(str)
    def presented(self, ticket):
        if self.service:
            self.submit(self.service.presented, ticket)

    @Slot(str, str, bool, bool)
    def invoke(self, ticket, key, dismiss, accessible):
        if self.can_act(accessible):
            self.submit(self.service.invoke, ticket, None if dismiss else key)

    def can_act(self, accessible):
        if not self.available or not self.service or not self.desktop.ready:
            return False
        if accessible:
            return self.desktop._dock_actions.native_accessibility
        return bool(self.desktop.captureInput())

    @Slot(QObject, str, str, str, bool)
    def centerAction(self, popup, operation, ticket, key, accessible):
        if not self.can_act(accessible) or not self.desktop.windowMenuFocused(popup):
            return
        if operation in ('quiet', 'resume'):
            self.submit(self.service.set_quiet, operation == 'quiet')
        elif operation == 'clear':
            self.submit(self.service.clear_history)
        elif operation in ('dismiss', 'invoke'):
            self.submit(self.service.act_from_center, ticket, key if operation == 'invoke' else None)
