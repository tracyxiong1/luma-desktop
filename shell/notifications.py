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

    def view(self):
        return dict(ticket=self.ticket, application=self.application, title=self.title, body=self.body,
                    actions=[dict(key=key, label=label) for key, label in self.actions])


class NotificationService:
    """All bus and queue operations execute on one asyncio loop."""

    def __init__(self, bus, dbus, publish, loop):
        self.bus, self.dbus, self.publish, self.loop = bus, dbus, publish, loop
        self.queue = {}
        self.next_id = secrets.randbelow(2**32-1) + 1
        self.expiry = None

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
            notice = self.queue.get(identity)
            if notice is None or notice.sender != message.sender:
                return self.error(message, 'UnknownNotification')
            self.remove(notice, 3)
            return self.dbus.Message.new_method_return(message)
        return self.error(message, 'InvalidRequest')

    def error(self, message, reason):
        return self.dbus.Message.new_error(message, f'{INTERFACE}.Error.{reason}', reason)

    def notify(self, message):
        app, identity, _, title, body, actions, _, timeout = message.body
        if timeout < -1 or len(actions) % 2 or len(actions) > 6:
            return self.error(message, 'InvalidRequest')
        if len(app) > 256 or len(title) > 512 or len(body) > 4096:
            return self.error(message, 'LimitsExceeded')
        keys = actions[::2]
        if len(set(keys)) != len(keys) or any(not key or len(key) > 128 for key in keys):
            return self.error(message, 'InvalidRequest')
        if any(len(label) > 128 for label in actions[1::2]):
            return self.error(message, 'LimitsExceeded')
        if identity:
            existing = self.queue.get(identity)
            if existing is None or existing.sender != message.sender:
                return self.error(message, 'UnknownNotification')
        else:
            if len(self.queue) >= MAX_QUEUE or sum(n.sender == message.sender for n in self.queue.values()) >= MAX_PER_SENDER:
                return self.error(message, 'LimitsExceeded')
            while self.next_id in self.queue:
                self.next_id = self.next_id % (2**32 - 1) + 1
            identity = self.next_id
            self.next_id = self.next_id % (2**32 - 1) + 1
        notice = Notice(message.sender, identity, secrets.token_hex(16), app, title, body,
                        tuple(zip(keys, actions[1::2])), 6000 if timeout == -1 else timeout)
        self.queue[identity] = notice
        if self.current() is notice:
            self.update_view()
        return self.dbus.Message.new_method_return(message, 'u', [identity])

    def current(self):
        return next(iter(self.queue.values()), None)

    def update_view(self):
        if self.expiry is not None:
            self.expiry.cancel()
            self.expiry = None
        self.publish(self.current())

    def presented(self, ticket):
        notice = self.current()
        if notice and ticket == notice.ticket and notice.timeout and self.expiry is None:
            self.expiry = self.loop.call_later(notice.timeout / 1000, self.remove, notice, 1)

    def invoke(self, ticket, key):
        notice = self.current()
        if not notice or notice.ticket != ticket:
            return
        if key is not None:
            if not any(key == action for action, _ in notice.actions):
                return
            self.signal(notice, 'ActionInvoked', 'us', [notice.identity, key])
        self.remove(notice, 2)

    def remove(self, notice, reason):
        if self.queue.get(notice.identity) is not notice:
            return
        visible = self.current() is notice
        del self.queue[notice.identity]
        self.signal(notice, 'NotificationClosed', 'uu', [notice.identity, reason])
        if visible:
            self.update_view()

    def signal(self, notice, member, signature, body):
        self.bus.send(self.dbus.Message(destination=notice.sender, path=PATH, interface=INTERFACE,
                                       member=member, message_type=self.dbus.MessageType.SIGNAL,
                                       signature=signature, body=body))


class Notifications(QObject):
    changed = Signal()
    noticeReceived = Signal(object)

    def __init__(self, desktop, parent=None):
        super().__init__(parent)
        self.desktop = desktop
        self.current = None
        self.loop = None
        self.service = None
        self.stop_event = None
        self.stopping = threading.Event()
        self.noticeReceived.connect(self.set_notice)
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
            self.noticeReceived.emit(None)

    async def serve(self, address):
        import dbus_next as dbus
        from dbus_next.aio import MessageBus

        bus = await MessageBus(bus_address=address).connect()
        try:
            loop = asyncio.get_running_loop()
            stop = asyncio.Event()
            service = NotificationService(bus, dbus, self.noticeReceived.emit, loop)
            bus.add_message_handler(service.request)
            if await bus.request_name(INTERFACE, dbus.NameFlag.DO_NOT_QUEUE) != dbus.RequestNameReply.PRIMARY_OWNER:
                raise RuntimeError('the notification name is already owned on the session bus')
            self.service, self.stop_event, self.loop = service, stop, loop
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

    @Slot(object)
    def set_notice(self, notice):
        self.current = notice
        self.changed.emit()

    @Property('QVariantMap', notify=changed)
    def banner(self):
        return self.current.view() if self.current else {}

    @Slot(str)
    def presented(self, ticket):
        if self.service:
            self.submit(self.service.presented, ticket)

    @Slot(str, str, bool, bool)
    def invoke(self, ticket, key, dismiss, accessible):
        if not self.service or not self.desktop.ready:
            return
        if accessible:
            if not self.desktop._dock_actions.native_accessibility:
                return
        elif not self.desktop.captureInput():
            return
        self.submit(self.service.invoke, ticket, None if dismiss else key)
