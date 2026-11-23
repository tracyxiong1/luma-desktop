"""Observe BlueZ and change a selected adapter's power state."""
import asyncio
from dataclasses import dataclass
import os
import threading

from PySide6.QtCore import QObject, Property, Signal, Slot

from system_bus import BUS_ERRORS, call, system_bus
from system_service_status import DBUS, SystemServiceStatus

from dbus_next import MessageType, Variant

SERVICE = 'org.bluez'
ADAPTER = f'{SERVICE}.Adapter1'
DEVICE = f'{SERVICE}.Device1'
MANAGER = 'org.freedesktop.DBus.ObjectManager'
OBJECTS_SIGNATURE = 'a{oa{sa{sv}}}'


@dataclass(frozen=True)
class Adapter:
    path: str
    address: str
    name: str
    powered: bool


def property_value(properties, name, signature):
    prop = properties.get(name)
    return prop.value if prop is not None and prop.signature == signature else None


def adapter_rows(objects):
    rows = {}
    for path, interfaces in objects.items():
        properties = interfaces.get(ADAPTER, {})
        address = property_value(properties, 'Address', 's')
        powered = property_value(properties, 'Powered', 'b')
        if not address or powered is None:
            continue
        name = property_value(properties, 'Alias', 's') or property_value(properties, 'Name', 's') or ''
        rows[path] = Adapter(path, address, ' '.join(name.split())[:128], powered)
    return rows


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


async def managed_objects(bus, owner):
    reply = await call(bus, owner, '/', MANAGER, 'GetManagedObjects')
    if (reply.message_type == MessageType.METHOD_RETURN and reply.sender == owner
            and reply.signature == OBJECTS_SIGNATURE):
        return reply.body[0]
    return None


async def current_owner(bus):
    reply = await call(bus, DBUS, '/org/freedesktop/DBus', DBUS, 'GetNameOwner', 's', [SERVICE])
    return reply.body[0] if reply.message_type == MessageType.METHOD_RETURN and reply.signature == 's' else None


async def transact(address, owner, expected):
    async with system_bus(address, timeout=6 if expected else 1) as bus:
        if expected and await current_owner(bus) != owner:
            return None, 'changed'
        objects = await managed_objects(bus, owner)
        if not expected:
            return objects, ''
        if objects is None or adapter_rows(objects).get(expected.path) != expected:
            return objects, 'changed'
        if await current_owner(bus) != owner:
            return None, 'changed'
        power = not expected.powered
        reply = await call(bus, owner, expected.path, f'{DBUS}.Properties', 'Set', 'ssv',
                           [ADAPTER, 'Powered', Variant('b', power)])
        objects = await managed_objects(bus, owner)
        if await current_owner(bus) != owner:
            return None, 'changed'
        if reply.message_type == MessageType.ERROR:
            denied = reply.error_name.rsplit('.', 1)[-1] in ('AccessDenied', 'NotAuthorized', 'PermissionDenied')
            return objects, 'denied' if denied else 'failed'
        actual = adapter_rows(objects or {}).get(expected.path)
        if (reply.message_type != MessageType.METHOD_RETURN or reply.sender != owner or reply.signature
                or not actual or actual.address != expected.address or actual.powered != power):
            return objects, 'failed'
        return objects, ''


class BluetoothStatus(SystemServiceStatus):
    completed = Signal(int, object, str, bool)

    def __init__(self, desktop, model):
        super().__init__(SERVICE, desktop, address=os.environ.get('LUMA_BLUETOOTH_ADDRESS'))
        self.desktop = desktop
        self._model = model
        self._adapters = {}
        self._revision = 0
        self._generation = 0
        self._reading = False
        self._changing = False
        self._queued = None
        self._error = ''
        self.completed.connect(self._snapshot_finished)

    @Property(QObject, constant=True)
    def adapters(self):
        return self._model

    def _writable(self):
        return bool(self._address or self.desktop._dock_actions.native_accessibility)

    def _publish(self, **view):
        super()._publish(**view, revision=str(self._revision), writable=self._writable(),
                         changing=self._changing, error=self._error, adapterCount=len(self._adapters))

    def _discard_pending(self):
        super()._discard_pending()
        self._generation += 1
        self._revision += 1
        self._adapters = {}
        self._model.update([])
        self._queued = None
        self._changing = False
        self._error = ''

    def _resolved(self, owner):
        if self._owner and owner != self._owner:
            self._discard_pending()
            self._publish(status='loading')
        super()._resolved(owner)

    def _refresh(self):
        if not self._reading:
            super()._refresh()

    def refresh_service(self):
        self._start()

    @Slot(QObject, str, str, bool)
    def togglePower(self, popup, path, revision, accessible):
        target = self._adapters.get(path)
        if (not self._active or not self._owner or not target or revision != str(self._revision)
                or self._changing or not self._writable() or not self.desktop.windowMenuFocused(popup)):
            return
        opening = self.desktop.windowMenuOpening(popup)
        if not opening:
            return
        if accessible:
            if not self.desktop._dock_actions.native_accessibility:
                return
        elif not self.desktop.captureInput():
            return
        self._changing = True
        self._error = ''
        if self._reading or self._pending:
            self._queued = (target, opening, popup)
        else:
            self._start(target)
        self._publish(**{key: self._view[key] for key in ('status', 'count', 'names') if key in self._view})

    def _start(self, expected=None):
        self._reading = True
        threading.Thread(target=self._snapshot, args=(self._owner, self._generation, expected),
                         daemon=True, name='luma-bluetooth').start()

    def _snapshot(self, owner, generation, expected):
        try:
            objects, error = asyncio.run(transact(self._address, owner, expected))
        except BUS_ERRORS:
            objects, error = None, 'failed' if expected else ''
        self.completed.emit(generation, objects, error, expected is not None)

    @Slot(int, object, str, bool)
    def _snapshot_finished(self, generation, objects, error, writing):
        self._reading = False
        if generation != self._generation:
            self._refresh()
            return
        adapters = adapter_rows(objects or {})
        queued, self._queued = self._queued, None
        if queued:
            expected, opening, popup = queued
            if (adapters.get(expected.path) == expected and self.desktop.windowMenuOpening(popup) == opening
                    and self.desktop.windowMenuFocused(popup) and self._writable()):
                self._start(expected)
                return
            error = 'changed'
        if writing or queued:
            self._changing = False
            self._error = error
        if adapters != self._adapters:
            self._adapters = adapters
            self._revision += 1
            self._model.update([dict(id=row.path, name=row.name, label=row.path.rsplit('/', 1)[-1],
                                     powered=row.powered) for row in adapters.values()])
        self._publish(**(read_view(objects) if objects is not None else dict(status='unavailable')))
