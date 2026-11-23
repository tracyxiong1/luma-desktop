"""Observe BlueZ and change a selected adapter's power state."""
import asyncio
import os
from queue import SimpleQueue
import threading

from PySide6.QtCore import QObject, Property, Signal, Slot

from bluez import (ADAPTER, DEVICE, MANAGER, SERVICE, adapter_rows, change_device, current_owner,
                   managed_objects, paired_devices, property_value)
from bluetooth_pairing import PairTarget, pair_device
from system_bus import BUS_ERRORS, call, system_bus
from system_service_status import DBUS, SystemServiceStatus

from dbus_next import MessageType, Variant

SCAN_SECONDS = 20
MAX_OBSERVED_DEVICES = 256
MAX_VISIBLE_DEVICES = 32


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


def discovery_rows(objects, observed, adapter):
    rows = []
    for path in observed:
        device = objects.get(path, {}).get(DEVICE, {})
        if property_value(device, 'Adapter', 'o') != adapter.path:
            continue
        name = property_value(device, 'Alias', 's') or property_value(device, 'Name', 's') or ''
        address = property_value(device, 'Address', 's') or ''
        rows.append(dict(id=path, name=' '.join(name.split())[:128], address=address[:48],
                         address_type=property_value(device, 'AddressType', 's') or '',
                         pairable=bool(address and property_value(device, 'Paired', 'b') is False
                                       and property_value(device, 'Blocked', 'b') is not True),
                         paired=property_value(device, 'Paired', 'b') is True,
                         connected=property_value(device, 'Connected', 'b') is True))
    rows.sort(key=lambda row: (not row['connected'], not row['paired'], row['name'].casefold(), row['id']))
    return rows[:MAX_VISIBLE_DEVICES]


def discovery_error(reply):
    if reply.message_type != MessageType.ERROR:
        return 'failed'
    reason = reply.error_name.rsplit('.', 1)[-1]
    return 'denied' if reason in ('AccessDenied', 'NotAuthorized', 'PermissionDenied') else 'failed'


async def discover(address, owner, adapter, stopping, publish):
    # BlueZ assigns discovery to the calling D-Bus connection. Keep it open
    # through StopDiscovery and disconnect it even when a reply times out.
    async with system_bus(address, timeout=SCAN_SECONDS + 15) as bus:
        observed = set()
        accepting = False

        def notice(message):
            if not accepting or message.message_type != MessageType.SIGNAL or message.sender != owner:
                return
            if message.interface == MANAGER and message.path == '/':
                if message.member == 'InterfacesAdded' and message.signature == 'oa{sa{sv}}':
                    path, interfaces = message.body
                    if DEVICE in interfaces and path.startswith(adapter.path + '/') and len(observed) < MAX_OBSERVED_DEVICES:
                        observed.add(path)
                elif message.member == 'InterfacesRemoved' and message.signature == 'oas' and DEVICE in message.body[1]:
                    observed.discard(message.body[0])
            elif (message.interface == f'{DBUS}.Properties' and message.member == 'PropertiesChanged'
                    and message.path.startswith(adapter.path + '/') and message.signature == 'sa{sv}as'
                    and message.body[0] == DEVICE and len(observed) < MAX_OBSERVED_DEVICES):
                if {'RSSI', 'ManufacturerData', 'ServiceData', 'AdvertisingData'} & message.body[1].keys():
                    observed.add(message.path)

        async def method(member, signature='', body=None):
            return await asyncio.wait_for(call(bus, owner, adapter.path, ADAPTER, member, signature, body), 3)

        async def snapshot():
            if await asyncio.wait_for(current_owner(bus), 2) != owner:
                return None, 'changed'
            objects = await asyncio.wait_for(managed_objects(bus, owner), 2)
            actual = adapter_rows(objects or {}).get(adapter.path)
            if not actual or actual.address != adapter.address or not actual.powered:
                return None, 'changed' if objects is not None else 'failed'
            return objects, ''

        _, error = await snapshot()
        if error or stopping.is_set():
            return error or 'finished'
        for match in (f"path='/',interface='{MANAGER}'",
                      f"path_namespace='{adapter.path}',interface='{DBUS}.Properties',member='PropertiesChanged'"):
            rule = f"type='signal',sender='{owner}',{match}"
            reply = await asyncio.wait_for(call(bus, DBUS, '/org/freedesktop/DBus', DBUS, 'AddMatch', 's', [rule]), 2)
            if reply.message_type != MessageType.METHOD_RETURN:
                return discovery_error(reply)
        bus.add_message_handler(notice)
        if stopping.is_set():
            return 'finished'
        reply = await method('SetDiscoveryFilter', 'a{sv}', [{'Transport': Variant('s', 'auto')}])
        if reply.message_type == MessageType.ERROR:
            if reply.error_name.rsplit('.', 1)[-1] not in ('UnknownMethod', 'NotSupported'):
                return discovery_error(reply)
        elif reply.message_type != MessageType.METHOD_RETURN or reply.sender != owner or reply.signature:
            return 'failed'
        _, error = await snapshot()
        if error or stopping.is_set():
            return error or 'finished'
        release = True
        try:
            accepting = True
            reply = await method('StartDiscovery')
            if reply.message_type == MessageType.ERROR:
                release = False
                return discovery_error(reply)
            if reply.message_type != MessageType.METHOD_RETURN or reply.sender != owner or reply.signature:
                return 'failed'
            publish([])
            clock = asyncio.get_running_loop()
            deadline = clock.time() + SCAN_SECONDS
            while not stopping.is_set() and clock.time() < deadline:
                objects, error = await snapshot()
                if error:
                    return error
                publish(discovery_rows(objects, observed, adapter))
                await asyncio.sleep(.5)
            return 'finished'
        finally:
            if release:
                try:
                    await method('StopDiscovery')
                except BUS_ERRORS:
                    pass  # Disconnect is the fallback when BlueZ stops responding.


class BluetoothStatus(SystemServiceStatus):
    completed = Signal(int, object, str, bool)
    scanChanged = Signal()
    scanUpdated = Signal(int, object)
    scanFinished = Signal(int, str)
    pairChanged = Signal()
    pairUpdated = Signal(int, object)
    pairFinished = Signal(int, str, object)
    managementChanged = Signal()
    managementFinished = Signal(int, object, str)

    def __init__(self, desktop, model, devices, known):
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
        self._devices = devices
        self._scan_serial = 0
        self._scan_target = None
        self._scan_state = 'idle'
        self._scan_stop = None
        self.scanUpdated.connect(self._scan_update)
        self.scanFinished.connect(self._scan_finished)
        self._pair_state = {}
        self._pair_serial = 0
        self._pair_stop = None
        self._pair_queued = None
        self._pair_target = None
        self._pair_commands = None
        self.pairUpdated.connect(self._pair_update)
        self.pairFinished.connect(self._pair_finished)
        self._known = known
        self._managed = None
        self._managed_owner = None
        self._management_state = ''
        self._management_stop = None
        self._forget_intent = None
        self.managementFinished.connect(self._management_finished)

    @Property(QObject, constant=True)
    def adapters(self):
        return self._model

    @Property(QObject, constant=True)
    def devices(self):
        return self._devices

    @Property(QObject, constant=True)
    def pairedDevices(self):
        return self._known

    @Property('QVariantMap', notify=scanChanged)
    def discovery(self):
        target = self._scan_target
        adapter = self._adapters.get(target.path) if target else None
        return dict(state=self._scan_state, active=self._scan_stop is not None, count=len(self._devices.rows),
                    path=target.path if target else '', serial=str(self._scan_serial),
                    retry=bool(adapter and adapter.address == target.address and adapter.powered and self._writable()))

    @Property('QVariantMap', notify=pairChanged)
    def pairing(self):
        return dict(self._pair_state, busy=self._pair_stop is not None, serial=str(self._pair_serial))

    @Property('QVariantMap', notify=managementChanged)
    def management(self):
        return dict(target=self._current_managed() or {}, name=self._managed['name'] if self._managed else '',
                    state=self._management_state, busy=self._management_stop is not None, count=len(self._known.rows))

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
        self._clear_scan('changed' if self._scan_target else 'idle')
        self._clear_pair('changed')
        self._known.update([])
        self._managed_owner = None
        self._forget_intent = None
        if self._management_stop is not None:
            self._management_stop.set()
        if self._managed:
            self._management_state = 'changed'
        self.managementChanged.emit()

    def _resolved(self, owner):
        if self._owner and owner != self._owner:
            self._discard_pending()
            self._publish(status='loading')
        super()._resolved(owner)

    def _refresh(self):
        if not self._reading and self._management_stop is None:
            super()._refresh()

    def refresh_service(self):
        if self._management_stop is None:
            self._start()

    def _action_opening(self, popup, revision, accessible):
        if (not self._active or not self._owner or revision != str(self._revision)
                or self._changing or not self._writable() or not self.desktop.windowMenuFocused(popup)):
            return ''
        opening = self.desktop.windowMenuOpening(popup)
        if accessible:
            if not self.desktop._dock_actions.native_accessibility:
                return ''
        elif not self.desktop.captureInput():
            return ''
        return opening

    @Slot(QObject, str, str, bool)
    def togglePower(self, popup, path, revision, accessible):
        target = self._adapters.get(path)
        if not target or any(item is not None for item in (self._scan_stop, self._pair_stop, self._management_stop)):
            return
        opening = self._action_opening(popup, revision, accessible)
        if not opening:
            return
        self._changing = True
        self._error = ''
        if self._reading or self._pending:
            self._queued = (target, opening, popup)
        else:
            self._start(target)
        self._publish(**{key: self._view[key] for key in ('status', 'count', 'names') if key in self._view})

    @Slot(QObject, str, str, bool, result=bool)
    def startDiscovery(self, popup, path, revision, accessible):
        target = self._adapters.get(path)
        if (not target or not target.powered
                or any(item is not None for item in (self._scan_stop, self._pair_stop, self._management_stop))
                or not self._action_opening(popup, revision, accessible)):
            return False
        self._scan_target = target
        self._scan_stop = threading.Event()
        self._scan_serial += 1
        self._scan_state = 'starting'
        self._devices.update([])
        self.scanChanged.emit()
        threading.Thread(target=self._discover, args=(self._scan_serial, self._owner, target, self._scan_stop),
                         daemon=True, name='luma-bluetooth-discovery').start()
        return True

    @Slot(QObject, str, bool)
    def stopDiscovery(self, popup, revision, accessible):
        if self._scan_stop is not None and self._scan_target and self._action_opening(popup, revision, accessible):
            self._scan_stop.set()
            self._scan_state = 'stopping'
            self.scanChanged.emit()

    @Slot()
    def clearDiscovery(self):
        self._clear_scan('idle')

    def _clear_scan(self, state):
        if self._scan_stop is not None:
            self._scan_stop.set()
        if self._scan_target or self._scan_state != state:
            self._scan_target = None
            self._scan_state = state
            self._devices.update([])
            self.scanChanged.emit()

    def _discover(self, serial, owner, target, stopping):
        try:
            state = asyncio.run(discover(self._address, owner, target, stopping,
                                         lambda rows: self.scanUpdated.emit(serial, rows)))
        except BUS_ERRORS:
            state = 'failed'
        self.scanFinished.emit(serial, state)

    @Slot(int, object)
    def _scan_update(self, serial, rows):
        if serial == self._scan_serial and self._scan_target and self._scan_state != 'stopping':
            if self._scan_state != 'scanning' or rows != self._devices.rows:
                self._scan_state = 'scanning'
                self._devices.update(rows)
                self.scanChanged.emit()

    @Slot(int, str)
    def _scan_finished(self, serial, state):
        if serial != self._scan_serial:
            return
        self._scan_stop = None
        if self._scan_target:
            self._scan_state = state
            if state == 'changed':
                self._devices.update([])
        self.scanChanged.emit()
        if self._pair_queued:
            self._start_pair()

    @Slot(QObject, str, str, str, str, bool, result=bool)
    def startPairing(self, popup, path, address, scan_serial, revision, accessible):
        adapter = self._scan_target
        if (not adapter or self._pair_stop is not None or self._management_stop is not None
                or scan_serial != str(self._scan_serial)):
            return False
        current = self._adapters.get(adapter.path)
        device = next((row for row in self._devices.rows if row['id'] == path), None)
        if (not current or current.address != adapter.address or not current.powered or not device
                or not device['pairable'] or device['address'] != address):
            return False
        opening = self._action_opening(popup, revision, accessible)
        if not opening:
            return False
        name = device['name'] or device['address']
        self._pair_serial += 1
        self._pair_target = PairTarget(path, address, device['address_type'], adapter)
        self._pair_stop = threading.Event()
        self._pair_commands = SimpleQueue()
        self._pair_queued = (popup, opening, self._owner)
        self._pair_state = dict(state='preparing', name=name)
        self.pairChanged.emit()
        if self._scan_stop is not None:
            self._scan_stop.set()
            self._scan_state = 'stopping'
            self.scanChanged.emit()
        else:
            self._start_pair()
        return True

    def _start_pair(self):
        popup, opening, owner = self._pair_queued
        self._pair_queued = None
        if (self._pair_stop.is_set() or self._owner != owner or not self._active or not self._writable()
                or self.desktop.windowMenuOpening(popup) != opening or not self.desktop.windowMenuFocused(popup)):
            self._pair_finished(self._pair_serial, 'changed', None)
            return
        self._pair_state['state'] = 'pairing'
        self.pairChanged.emit()
        threading.Thread(target=self._pair_device, name='luma-bluetooth-pairing',
                         args=(self._pair_serial, owner, self._pair_target, self._pair_stop, self._pair_commands),
                         daemon=True).start()

    def _pair_device(self, serial, owner, target, stopping, commands):
        try:
            state, result = asyncio.run(pair_device(self._address, owner, target, stopping, commands,
                                                     lambda prompt: self.pairUpdated.emit(serial, prompt)))
        except BUS_ERRORS:
            state, result = 'failed', None
        self.pairFinished.emit(serial, state, result)

    @Slot(QObject, str, str, str, str, bool)
    def respondPairing(self, popup, revision, serial, challenge, value, accessible):
        if (self._pair_stop is None or self._pair_stop.is_set() or serial != str(self._pair_serial)
                or not challenge or challenge != self._pair_state.get('challenge')
                or not self._action_opening(popup, revision, accessible)):
            return
        self._pair_commands.put((challenge, value))

    @Slot(QObject, str, str, bool)
    def cancelPairing(self, popup, revision, serial, accessible):
        if (self._pair_stop is not None and serial == str(self._pair_serial)
                and self._action_opening(popup, revision, accessible)):
            self._clear_pair('canceled')

    @Slot()
    def clearPairing(self):
        self._clear_pair('')

    def _clear_pair(self, state):
        if self._pair_stop is not None:
            self._pair_stop.set()
        if self._pair_queued:
            self._pair_queued = None
            self._pair_stop = None
            self._pair_target = None
            self._pair_commands = None
        if self._pair_state:
            self._pair_state = dict(state=state, name=self._pair_state['name']) if state else {}
            self.pairChanged.emit()

    @Slot(int, object)
    def _pair_update(self, serial, prompt):
        if (serial == self._pair_serial and self._pair_state
                and self._pair_stop is not None and not self._pair_stop.is_set()):
            self._pair_state = dict(state='pairing', name=self._pair_state['name'], **prompt)
            self.pairChanged.emit()

    @Slot(int, str, object)
    def _pair_finished(self, serial, state, result):
        if serial != self._pair_serial:
            return
        stopped = self._pair_stop and self._pair_stop.is_set()
        self._pair_stop = None
        if self._pair_state and not stopped:
            self._pair_state = dict(state=state, name=self._pair_state['name'])
            if result:
                path = self._pair_target.path
                self._devices.update([dict(row, **result, pairable=False) if row['id'] == path else row
                                      for row in self._devices.rows])
                self.scanChanged.emit()
        self._pair_target = None
        self._pair_commands = None
        self.pairChanged.emit()

    @Slot(str, str, result=bool)
    def selectPairedDevice(self, path, token):
        if not self._active or not self._owner or self._management_stop is not None:
            return False
        row = next((item for item in self._known.rows if item['id'] == path and item['token'] == token), None)
        if not row:
            return False
        self._managed = row
        self._managed_owner = self._owner
        self._management_state = ''
        self._forget_intent = None
        self.managementChanged.emit()
        return True

    def _current_managed(self):
        if not self._managed or not self._owner or self._managed_owner != self._owner:
            return None
        return next((row for row in self._known.rows if row['token'] == self._managed['token']), None)

    @Slot()
    def clearManagement(self):
        self._managed = None
        self._managed_owner = None
        self._management_state = ''
        self._forget_intent = None
        if self._management_stop is not None:
            self._management_stop.set()
        self.managementChanged.emit()

    @Slot(QObject, str, str, bool, result=bool)
    def prepareForget(self, popup, token, revision, accessible):
        target = self._current_managed()
        if not target or token != target['token'] or self._management_stop is not None:
            return False
        opening = self._action_opening(popup, revision, accessible)
        if not opening:
            return False
        self._forget_intent = (token, self._owner, opening)
        return True

    @Slot()
    def cancelForget(self):
        self._forget_intent = None

    @Slot(QObject, str, str, str, bool)
    def managePairedDevice(self, popup, operation, token, revision, accessible):
        target = self._current_managed()
        if (not target or target['token'] != token or operation not in ('connect', 'disconnect', 'forget')
                or any(item is not None for item in (self._scan_stop, self._pair_stop, self._management_stop))):
            return
        if operation != 'forget':
            if (not target['powered'] or target['connected'] is (operation == 'connect')
                    or (operation == 'connect' and target['blocked'])):
                return
        opening = self._action_opening(popup, revision, accessible)
        if not opening:
            return
        if operation == 'forget' and self._forget_intent != (token, self._owner, opening):
            return
        self._forget_intent = None
        self._generation += 1  # Retire a read that could still contain the old device status.
        self._management_stop = threading.Event()
        self._management_state = 'working'
        self.managementChanged.emit()
        threading.Thread(target=self._manage_device, name='luma-bluetooth-device',
                         args=(self._owner, self._generation, target, operation, self._management_stop),
                         daemon=True).start()

    def _manage_device(self, owner, generation, target, operation, stopping):
        try:
            objects, state = asyncio.run(change_device(self._address, owner, target, operation, stopping))
        except BUS_ERRORS:
            objects, state = None, 'failed'
        self.managementFinished.emit(generation, objects, state)

    @Slot(int, object, str)
    def _management_finished(self, generation, objects, state):
        self._management_stop = None
        if generation == self._generation:
            if self._managed:
                self._management_state = state
            if objects is not None:
                self._apply_snapshot(objects)
            else:
                self._refresh()
        else:
            self._refresh()
        self.managementChanged.emit()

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
        self._apply_snapshot(objects, adapters)

    def _apply_snapshot(self, objects, adapters=None):
        if adapters is None:
            adapters = adapter_rows(objects or {})
        if adapters != self._adapters:
            self._adapters = adapters
            self._revision += 1
            self._model.update([dict(id=row.path, name=row.name, label=row.path.rsplit('/', 1)[-1],
                                     powered=row.powered) for row in adapters.values()])
            target = self._scan_target
            if target:
                actual = adapters.get(target.path)
                if not actual or actual.address != target.address or not actual.powered:
                    self._clear_scan('changed')
                    self._clear_pair('changed')
                else:
                    self.scanChanged.emit()
        known = paired_devices(objects or {}, adapters)
        if known != self._known.rows:
            self._known.update(known)
            selected = self._current_managed()
            if self._managed and not selected and self._management_state != 'forget':
                self._management_state = 'changed'
            elif selected and ((self._management_state == 'connect' and not selected['connected'])
                               or (self._management_state == 'disconnect' and selected['connected'])):
                self._management_state = ''
            self.managementChanged.emit()
        self._publish(**(read_view(objects) if objects is not None else dict(status='unavailable')))
