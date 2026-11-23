#!/usr/bin/env python3
"""Publish the built-in lock screen's public view state on the session AT-SPI bus."""
import asyncio
import locale
import socket
import sys

from portal_runtime import verify

sys.path.insert(0, str(verify()))
from dbus_next import Message, MessageType, Variant
from dbus_next.aio import MessageBus
from dbus_next.errors import AuthError, InvalidAddressError
from dbus_next.service import PropertyAccess, ServiceInterface, dbus_property, method

ATSPI = 'org.a11y.atspi.'
ROOT = '/org/a11y/atspi/accessible/root'
NULL = ['', '/org/a11y/atspi/null']
APP_NAME = 'Luma Lock Screen'
STATUS_MESSAGES = ('Press Enter to unlock', 'Checking password…',
                   'Couldn’t unlock. Try again.', 'Authentication is unavailable.',
                   'Authentication timed out. Try again.')
CHECKING = 1
STATE_BITS = dict(active=1, busy=3, editable=7, enabled=8, focusable=11,
                  focused=12, sensitive=24, showing=25, single_line=26, visible=30)


class Accessible(ServiceInterface):
    def __init__(self, screen, path, parent, index, role, role_name, name):
        super().__init__(ATSPI + 'Accessible')
        self.screen = screen
        self.path = path
        self.parent = parent
        self.index = index
        self.role = role
        self.role_name = role_name
        self.label = name
        self.children = []

    def reference(self):
        return [self.screen.bus.unique_name, self.path]

    @dbus_property(access=PropertyAccess.READ)
    def Name(self) -> 's':
        return STATUS_MESSAGES[self.screen.status] if self is self.screen.status_node else self.label

    @dbus_property(access=PropertyAccess.READ)
    def Description(self) -> 's':
        return 'Press Enter to unlock.' if self is self.screen.password else ''

    @dbus_property(access=PropertyAccess.READ)
    def Parent(self) -> '(so)':
        return self.parent.reference() if self.parent else self.screen.desktop

    @dbus_property(access=PropertyAccess.READ)
    def ChildCount(self) -> 'i':
        return len(self.children)

    @dbus_property(access=PropertyAccess.READ)
    def Locale(self) -> 's':
        return locale.setlocale(locale.LC_MESSAGES)

    @dbus_property(access=PropertyAccess.READ)
    def AccessibleId(self) -> 's':
        return self.path.rsplit('/', 1)[1]

    @method()
    def GetChildAtIndex(self, index: 'i') -> '(so)':
        return self.children[index].reference() if 0 <= index < len(self.children) else NULL

    @method()
    def GetChildren(self) -> 'a(so)':
        return [child.reference() for child in self.children]

    @method()
    def GetIndexInParent(self) -> 'i':
        return self.index

    @method()
    def GetRelationSet(self) -> 'a(ua(so))':
        return []

    @method()
    def GetRole(self) -> 'u':
        return self.role

    @method()
    def GetRoleName(self) -> 's':
        return self.role_name

    @method()
    def GetLocalizedRoleName(self) -> 's':
        return self.role_name

    @method()
    def GetState(self) -> 'au':
        states = ['visible', 'showing', 'enabled', 'sensitive']
        if self is self.screen.frame and self.screen.focused:
            states.append('active')
        if self is self.screen.password:
            states.extend(('focusable', 'single_line'))
            if self.screen.focused:
                states.append('focused')
            states.append('busy' if self.screen.status == CHECKING else 'editable')
        return [sum(1 << STATE_BITS[state] for state in states), 0]

    @method()
    def GetAttributes(self) -> 'a{ss}':
        return {}

    @method()
    def GetApplication(self) -> '(so)':
        return self.screen.root.reference()

    @method()
    def GetInterfaces(self) -> 'as':
        return [ATSPI + 'Accessible', ATSPI + 'Application'] if self.parent is None else [ATSPI + 'Accessible']


class Application(ServiceInterface):
    def __init__(self):
        super().__init__(ATSPI + 'Application')
        self.registration_id = 0

    @dbus_property(access=PropertyAccess.READ)
    def ToolkitName(self) -> 's':
        return 'Luma'

    @dbus_property(access=PropertyAccess.READ)
    def Version(self) -> 's':
        return '1'

    @dbus_property(access=PropertyAccess.READ)
    def AtspiVersion(self) -> 's':
        return '2.1'

    @dbus_property()
    def Id(self) -> 'i':
        return self.registration_id

    @Id.setter
    def Id(self, value: 'i'):
        self.registration_id = value


class LockScreen:
    def __init__(self):
        self.bus = None
        self.desktop = NULL
        self.focused = False
        self.status = 0
        self.embedded = False
        self.root = Accessible(self, ROOT, None, -1, 75, 'application', APP_NAME)
        self.frame = Accessible(self, ROOT + '/frame', self.root, 0, 23, 'frame', 'Screen Locked')
        self.password = Accessible(self, ROOT + '/password', self.frame, 0, 40, 'password text', 'Password')
        self.status_node = Accessible(self, ROOT + '/status', self.frame, 1, 101, 'notification', '')
        self.root.children = [self.frame]
        self.frame.children = [self.password, self.status_node]

    def signal(self, node, interface, member, detail='', detail1=0, value=None):
        self.bus.send(Message.new_signal(
            node.path, ATSPI + 'Event.' + interface, member, 'siiva{sv}',
            [detail, detail1, 0, value or Variant('s', ''), {}]))

    def focus_changed(self):
        self.signal(self.frame, 'Object', 'StateChanged', 'active', int(self.focused))
        self.signal(self.frame, 'Window', 'Activate' if self.focused else 'Deactivate')
        self.signal(self.password, 'Object', 'StateChanged', 'focused', int(self.focused))

    def update(self, focused, status):
        focus_changed = self.focused != focused
        status_changed = self.status != status
        busy_changed = (self.status == CHECKING) != (status == CHECKING)
        self.focused, self.status = focused, status
        if not self.embedded:
            return
        if focus_changed:
            self.focus_changed()
        if busy_changed:
            self.signal(self.password, 'Object', 'StateChanged', 'busy', int(status == CHECKING))
            self.signal(self.password, 'Object', 'StateChanged', 'editable', int(status != CHECKING))
        if status_changed:
            current = Variant('s', STATUS_MESSAGES[status])
            self.signal(self.status_node, 'Object', 'PropertyChange', 'accessible-name', value=current)
            # Orca also recognizes showing notifications on AT-SPI versions with no announcement support.
            if status:
                self.signal(self.status_node, 'Object', 'StateChanged', 'showing', 1)

    async def export(self, bus):
        self.bus = bus
        for node in (self.root, self.frame, self.password, self.status_node):
            bus.export(node.path, node)
        bus.export(ROOT, Application())
        self.desktop = await call(bus, 'org.a11y.atspi.Registry', ROOT, ATSPI + 'Socket',
                                  'Embed', '(so)', [self.root.reference()], '(so)')
        self.embedded = True
        if self.focused:
            self.focus_changed()
        if self.status:
            self.signal(self.status_node, 'Object', 'StateChanged', 'showing', 1)


async def call(bus, destination, path, interface, member, signature, body, expected):
    reply = await bus.call(Message(destination=destination, path=path, interface=interface,
                                  member=member, signature=signature, body=body))
    if reply.message_type != MessageType.METHOD_RETURN or reply.signature != expected:
        raise ConnectionError(f'{member} did not return {expected}')
    return reply.body[0]


async def receive(source, screen, ready):
    loop = asyncio.get_running_loop()
    while snapshot := await loop.sock_recv(source, 3):
        if len(snapshot) != 2 or snapshot[0] > 1 or snapshot[1] >= len(STATUS_MESSAGES):
            return
        screen.update(bool(snapshot[0]), snapshot[1])
        ready.set()


async def connect(address):
    bus = MessageBus(bus_address=address)
    try:
        return await asyncio.wait_for(bus.connect(), 3)
    except BaseException:
        bus.disconnect()
        raise


async def publish(session_address, screen, ready):
    await ready.wait()
    while True:
        session = access = None
        try:
            session = await connect(session_address)
            address = await asyncio.wait_for(call(session, 'org.a11y.Bus', '/org/a11y/bus',
                                                 'org.a11y.Bus', 'GetAddress', '', [], 's'), 3)
            access = await connect(address)
            await asyncio.wait_for(screen.export(access), 3)
            await asyncio.shield(access.wait_for_disconnect())
        except (OSError, AuthError, EOFError, InvalidAddressError):
            # The private session or accessibility bus can start after the first protected frame.
            pass
        finally:
            screen.embedded = False
            screen.desktop = NULL
            if access is not None:
                access.disconnect()
            if session is not None:
                session.disconnect()
        await asyncio.sleep(.5)


async def run(session_address):
    screen, ready = LockScreen(), asyncio.Event()
    with socket.socket(fileno=0) as source:
        reader = asyncio.create_task(receive(source, screen, ready))
        publisher = asyncio.create_task(publish(session_address, screen, ready))
        done, pending = await asyncio.wait((reader, publisher), return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            task.result()


if __name__ == '__main__':
    asyncio.run(run(sys.argv[1]))
