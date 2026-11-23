"""Observe NetworkManager access points and request scans from the Wi-Fi page."""
import asyncio
from dataclasses import dataclass
import threading
import time
import unicodedata

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot

from system_bus import BUS_ERRORS, call, system_bus
from system_service_status import DBUS

from dbus_next import MessageType

SERVICE = 'org.freedesktop.NetworkManager'
ROOT = '/org/freedesktop/NetworkManager'
DEVICE = f'{SERVICE}.Device'
WIRELESS = f'{DEVICE}.Wireless'
ACCESS_POINT = f'{SERVICE}.AccessPoint'
PROPERTIES = f'{DBUS}.Properties'
MAX_DEVICES = 64
MAX_ADAPTERS = 8
MAX_ACCESS_POINTS = 48
MAX_NETWORKS = 24
SCAN_SECONDS = 12


@dataclass(frozen=True)
class Adapter:
    path: str
    interface: str
    udi: str
    can_scan: bool

    @property
    def identity(self):
        return self.path, self.interface, self.udi


def value(properties, key, signature, default=None):
    item = properties.get(key)
    return item.value if item and item.signature == signature else default


def display_text(text):
    return ''.join('�' if unicodedata.category(character).startswith('C') else character for character in text)


async def name_owner(bus):
    reply = await call(bus, DBUS, '/org/freedesktop/DBus', DBUS, 'GetNameOwner', 's', [SERVICE])
    if reply.message_type == MessageType.METHOD_RETURN and reply.signature == 's':
        return reply.body[0]


async def properties(bus, owner, path, interface):
    reply = await call(bus, owner, path, PROPERTIES, 'GetAll', 's', [interface])
    if reply.message_type == MessageType.METHOD_RETURN and reply.sender == owner and reply.signature == 'a{sv}':
        return reply.body[0]
    return {}


async def read_adapter(bus, owner, path):
    facts = await properties(bus, owner, path, DEVICE)
    if value(facts, 'DeviceType', 'u') != 2 or value(facts, 'Managed', 'b') is not True:
        return None
    interface = value(facts, 'Interface', 's', '')
    udi = value(facts, 'Udi', 's', '')
    if not interface:
        return None
    state = value(facts, 'State', 'u', 0)
    return Adapter(path, interface, udi, 30 <= state <= 100), state == 100


async def read_networks(bus, owner, adapter, connected):
    radio = await properties(bus, owner, adapter.path, WIRELESS)
    active = value(radio, 'ActiveAccessPoint', 'o', '/') if connected else '/'
    paths = value(radio, 'AccessPoints', 'ao', [])[:MAX_ACCESS_POINTS]
    paths = tuple(dict.fromkeys(path for path in (active, *paths) if path != '/'))
    points = await asyncio.gather(*(properties(bus, owner, path, ACCESS_POINT) for path in paths))
    groups = {}
    for path, point in zip(paths, points):
        ssid = value(point, 'Ssid', 'ay', b'')
        strength = value(point, 'Strength', 'y')
        flags = value(point, 'Flags', 'u')
        wpa = value(point, 'WpaFlags', 'u')
        rsn = value(point, 'RsnFlags', 'u')
        if not 0 < len(ssid) <= 32 or None in (strength, flags, wpa, rsn):
            continue
        protected = bool(flags & 1 or wpa or rsn)
        key = (bytes(ssid), bool(flags & 1), wpa, rsn)
        rank = (path == active, min(strength, 100))
        if rank > groups.get(key, (False, -1, False))[:2]:
            groups[key] = (*rank, protected)
    rows = [dict(name=display_text(ssid.decode(errors='replace')), connected=active,
                 strength=strength, protected=protected)
            for (ssid, _, _, _), (active, strength, protected) in groups.items()]
    rows.sort(key=lambda row: (not row['connected'], -row['strength'], row['name'].casefold()))
    return rows[:MAX_NETWORKS]


async def inventory(bus, owner):
    manager = await properties(bus, owner, ROOT, SERVICE)
    paths = value(manager, 'Devices', 'ao')
    if (paths is None or value(manager, 'WirelessEnabled', 'b') is not True
            or value(manager, 'WirelessHardwareEnabled', 'b') is not True):
        return None
    results = await asyncio.gather(*(read_adapter(bus, owner, path) for path in paths[:MAX_DEVICES]))
    adapters = sorted((item for item in results if item), key=lambda item: item[0].interface)[:MAX_ADAPTERS]
    lists = await asyncio.gather(*(read_networks(bus, owner, adapter, connected)
                                  for adapter, connected in adapters))
    return {adapter.path: (adapter, rows) for (adapter, _), rows in zip(adapters, lists)}


async def scan(bus, owner, adapter, stop):
    device = await read_adapter(bus, owner, adapter.path)
    radio = await properties(bus, owner, adapter.path, WIRELESS)
    previous = value(radio, 'LastScan', 'x')
    manager = await properties(bus, owner, ROOT, SERVICE)
    if (not device or device[0] != adapter or previous is None or stop.is_set()
            or value(manager, 'WirelessEnabled', 'b') is not True
            or value(manager, 'WirelessHardwareEnabled', 'b') is not True or await name_owner(bus) != owner
            or stop.is_set()):
        return 'changed'
    began = time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1_000_000
    reply = await call(bus, owner, adapter.path, WIRELESS, 'RequestScan', 'a{sv}', [{}], interactive=True)
    if reply.message_type == MessageType.ERROR:
        name = reply.error_name.rsplit('.', 1)[-1]
        return 'denied' if name in ('AccessDenied', 'PermissionDenied', 'NotAuthorized') else 'failed'
    if reply.message_type != MessageType.METHOD_RETURN or reply.sender != owner or reply.signature:
        return 'failed'

    deadline = time.monotonic() + SCAN_SECONDS
    while not stop.is_set() and time.monotonic() < deadline:
        if await name_owner(bus) != owner:
            return 'changed'
        reply = await call(bus, owner, adapter.path, PROPERTIES, 'Get', 'ss', [WIRELESS, 'LastScan'])
        if reply.message_type != MessageType.METHOD_RETURN or reply.sender != owner or reply.signature != 'v':
            return 'changed'
        last = reply.body[0]
        if last.signature == 'x' and last.value > previous and last.value >= began:
            return 'finished'
        await asyncio.sleep(.25)
    return 'changed' if stop.is_set() else 'timeout'


async def transact(address, owner, adapter, stop):
    async with system_bus(address, timeout=SCAN_SECONDS + 5 if adapter else 3) as bus:
        if await name_owner(bus) != owner or stop.is_set():
            return None, 'changed'
        status = await scan(bus, owner, adapter, stop) if adapter else ''
        if stop.is_set() or await name_owner(bus) != owner:
            return None, 'changed'
        current = await inventory(bus, owner)
        if await name_owner(bus) != owner or stop.is_set():
            return None, 'changed'
        if adapter and (not current or adapter.path not in current
                        or current[adapter.path][0].identity != adapter.identity):
            return current, 'changed'
        return current, status


async def observe(address, owner, adapter, stop):
    task = asyncio.create_task(transact(address, owner, adapter, stop))
    try:
        while not stop.is_set():
            if (await asyncio.wait([task], timeout=.1))[0]:
                return task.result()
        return None, 'changed'
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class WifiNetworks(QObject):
    changed = Signal()
    completed = Signal(object, object, str)

    def __init__(self, network, address):
        super().__init__(network)
        self.network = network
        self.desktop = network.desktop
        self.address = address
        self.active = False
        self.owner = None
        self.generation = 0
        self.revision = 0
        self.adapters = {}
        self.state = 'loading'
        self.scan_path = ''
        self.running = None
        self.pending = None
        self.completed.connect(self._finished)
        self.timer = QTimer(self, interval=2000)
        self.timer.timeout.connect(self._refresh)
        self.network.wifiChanged.connect(self._radio_changed)

    @Property('QVariantMap', notify=changed)
    def view(self):
        adapters = [dict(path=adapter.path, name=display_text(adapter.interface), canScan=adapter.can_scan,
                         networks=rows) for adapter, rows in self.adapters.values()]
        return dict(adapters=adapters, state=self.state, scanPath=self.scan_path, revision=str(self.revision),
                    writable=self.network._writable())

    @Slot(bool)
    def watch(self, active):
        if self.active == active:
            return
        self.active = active
        if active:
            self.timer.start()
            self._radio_changed()
        else:
            self.timer.stop()
            self._reset(None, 'loading')

    def _reset(self, owner, state):
        self.owner = owner
        self.generation += 1
        self.revision += 1
        if self.running is not None:
            self.running.set()
        self.pending = None
        self.adapters = {}
        self.state = state
        self.scan_path = ''
        self.changed.emit()

    def _radio_changed(self):
        if not self.active:
            return
        radio = self.network.radio()
        owner = radio.owner if radio and radio.enabled and radio.hardware_enabled else None
        if owner != self.owner or (not owner and self.state != ('off' if radio else 'unavailable')):
            self._reset(owner, 'loading' if owner else 'off' if radio else 'unavailable')
        if owner:
            self._refresh()

    def _refresh(self):
        if self.active and self.owner and self.running is None:
            self._start()

    @Slot(QObject, str, str, bool)
    def requestScan(self, popup, path, revision, accessible):
        entry = self.adapters.get(path)
        if (not self.active or not entry or not entry[0].can_scan or not self.network._writable()
                or self.state == 'scanning' or revision != str(self.revision)
                or not self.desktop.windowMenuFocused(popup)):
            return
        opening = self.desktop.windowMenuOpening(popup)
        if not opening:
            return
        if accessible:
            if not self.desktop._dock_actions.native_accessibility:
                return
        elif not self.desktop.captureInput():
            return
        self.state = 'scanning'
        self.scan_path = path
        self.changed.emit()
        if self.running is None:
            self._start(entry[0])
        else:
            self.pending = entry[0], popup, opening

    def _start(self, adapter=None):
        stop = self.running = threading.Event()
        threading.Thread(target=self._work, args=(self.generation, self.owner, adapter, stop),
                         daemon=True, name='luma-wifi-networks').start()

    def _work(self, generation, owner, adapter, stop):
        try:
            adapters, status = asyncio.run(observe(self.address, owner, adapter, stop))
        except TimeoutError:
            adapters, status = None, 'timeout' if adapter else ''
        except BUS_ERRORS:
            adapters, status = None, 'failed' if adapter else ''
        self.completed.emit((generation, adapter is not None), adapters, status)

    @Slot(object, object, str)
    def _finished(self, operation, adapters, status):
        generation, scan_requested = operation
        self.running = None
        if generation != self.generation:
            self._refresh()
            return

        previous, previous_state = self.adapters, self.state
        self.adapters = adapters or {}
        if [pair[0] for pair in previous.values()] != [pair[0] for pair in self.adapters.values()]:
            self.revision += 1
        if self.pending:
            adapter, popup, opening = self.pending
            self.pending = None
            current = self.adapters.get(adapter.path)
            if (current and current[0] == adapter and self.desktop.windowMenuOpening(popup) == opening
                    and self.desktop.windowMenuFocused(popup)):
                self._start(adapter)
                self.changed.emit()
                return
            self.state = 'changed'
        elif scan_requested:
            self.state = status
        elif adapters is None:
            self.state = 'unavailable'
        elif self.state in ('loading', 'off', 'unavailable'):
            self.state = 'ready'
        if (previous, previous_state) != (self.adapters, self.state):
            self.changed.emit()
