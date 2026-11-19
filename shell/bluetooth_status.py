"""Read connected Bluetooth devices from BlueZ's ObjectManager."""
import asyncio
import sys
import threading

from PySide6.QtCore import Signal, Slot

from portal_runtime import verify
from system_service_status import SystemServiceStatus

# The locked D-Bus runtime is also used by the notification and portal services.
# PySide's QDBusArgument cannot read nested map entries in this Qt build.
sys.path.insert(0, str(verify()))
from dbus_next import BusType, Message, MessageFlag, MessageType
from dbus_next.aio import MessageBus
from dbus_next.errors import AuthError, InvalidAddressError, InvalidMessageError

SERVICE = 'org.bluez'
ADAPTER = f'{SERVICE}.Adapter1'
DEVICE = f'{SERVICE}.Device1'
MANAGER = 'org.freedesktop.DBus.ObjectManager'
OBJECTS_SIGNATURE = 'a{oa{sa{sv}}}'


def property_value(properties, name, signature):
    prop = properties.get(name)
    return prop.value if prop is not None and prop.signature == signature else None


def read_view(objects):
    adapters = {path: property_value(interfaces[ADAPTER], 'Powered', 'b')
                for path, interfaces in objects.items() if ADAPTER in interfaces}
    if not adapters:
        return dict(status='absent')
    powered = {path for path, enabled in adapters.items() if enabled is True}
    if not powered:
        return dict(status='unavailable' if None in adapters.values() else 'off')
    names = []
    for interfaces in objects.values():
        device = interfaces.get(DEVICE)
        if (device is None or property_value(device, 'Adapter', 'o') not in powered
                or property_value(device, 'Connected', 'b') is not True):
            continue
        name = property_value(device, 'Alias', 's') or property_value(device, 'Name', 's') or ''
        names.append(' '.join(name.split())[:128])
    names.sort(key=str.casefold)
    return dict(status='on', count=len(names), names=names[:3])


async def managed_objects(owner):
    bus = MessageBus(bus_type=BusType.SYSTEM)
    try:
        async with asyncio.timeout(1):
            await bus.connect()
            reply = await bus.call(Message(destination=owner, path='/', interface=MANAGER,
                                           member='GetManagedObjects', flags=MessageFlag.NO_AUTOSTART))
            if (reply.message_type == MessageType.METHOD_RETURN and reply.sender == owner
                    and reply.signature == OBJECTS_SIGNATURE):
                return read_view(reply.body[0])
            return dict(status='unavailable')
    finally:
        bus.disconnect()


class BluetoothStatus(SystemServiceStatus):
    completed = Signal(object, object)

    def __init__(self, parent):
        super().__init__(SERVICE, parent)
        self._generation = 0
        self._reading = False
        self.completed.connect(self._snapshot_finished)

    def _discard_pending(self):
        super()._discard_pending()
        self._generation += 1

    def _refresh(self):
        if not self._reading:
            super()._refresh()

    def refresh_service(self):
        self._reading = True
        threading.Thread(target=self._snapshot, args=(self._owner, self._generation),
                         daemon=True, name='luma-bluetooth').start()

    def _snapshot(self, owner, generation):
        try:
            view = asyncio.run(managed_objects(owner))
        except (OSError, EOFError, AuthError, InvalidAddressError, InvalidMessageError):
            view = dict(status='unavailable')
        self.completed.emit(generation, view)

    @Slot(object, object)
    def _snapshot_finished(self, generation, view):
        self._reading = False
        if generation == self._generation:
            self._publish(**view)
        else:
            self._refresh()
