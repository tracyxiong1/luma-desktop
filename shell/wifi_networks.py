"""Observe and operate NetworkManager Wi-Fi connections from the network list."""
import asyncio
from collections import Counter
from dataclasses import dataclass, field, replace
import threading
import time
import unicodedata

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot

from system_bus import BUS_ERRORS, call, system_bus
from network_manager import (ACCESS_POINT, ACTIVE, DEVICE, PROPERTIES, ROOT, SERVICE, WIRELESS,
                             name_owner, properties, value)
from wifi_join import (ENTERPRISE, EnterpriseLogin, connection_settings, enterprise_ca_bundle,
                       enterprise_login, hidden_ssid, join_mode, supports_mode, valid_password)
from wifi_profiles import (MAX_CHOICES, SavedProfile, forget_profile, read_profile, read_profiles,
                           read_stored_profile, stored_profiles)

from dbus_next import MessageType

MAX_DEVICES = 64
MAX_ADAPTERS = 8
MAX_ACCESS_POINTS = 48
MAX_NETWORKS = 24
SCAN_SECONDS = 12
CONNECT_SECONDS = 20
BUSY_STATES = ('scanning', 'connecting', 'disconnecting', 'forgetting')


@dataclass(frozen=True)
class Adapter:
    path: str
    interface: str
    udi: str
    can_scan: bool

    @property
    def identity(self):
        return self.path, self.interface, self.udi


@dataclass(frozen=True)
class DisconnectTarget:
    path: str
    profile: str
    uuid: str
    point_token: str

    @property
    def token(self):
        return f'{self.path}:{self.profile}:{self.uuid}:{self.point_token}'


@dataclass(frozen=True)
class AccessPoint:
    path: str
    ssid: bytes
    privacy: bool
    wpa: int
    rsn: int
    bssid: bytes
    infrastructure: bool
    strength: int
    connected: bool
    disconnect: DisconnectTarget | None = None

    @property
    def network(self):
        return self.ssid, self.privacy, self.wpa, self.rsn

    @property
    def token(self):
        return f'{self.path}:{self.ssid.hex()}:{int(self.privacy)}:{self.wpa}:{self.rsn}:{self.bssid.hex()}'


@dataclass(frozen=True)
class SavedChoice:
    profile: SavedProfile
    point: AccessPoint | None

    @property
    def token(self):
        return f'{self.profile.token}:{self.point.token}' if self.point else self.profile.token


@dataclass(frozen=True)
class NewConnection:
    point: AccessPoint
    mode: str
    password: str = field(repr=False)
    remember: bool
    enterprise: EnterpriseLogin | None = field(default=None, repr=False)


@dataclass(frozen=True)
class HiddenNetwork:
    ssid: bytes
    mode: str

    def matches(self, point):
        return point.ssid == self.ssid and supports_mode(point, self.mode)


@dataclass(frozen=True)
class HiddenConnection:
    network: HiddenNetwork
    password: str = field(repr=False)
    remember: bool
    enterprise: EnterpriseLogin | None = field(default=None, repr=False)


@dataclass(frozen=True)
class WifiOperation:
    adapter: Adapter
    choice: SavedChoice | NewConnection | HiddenConnection | DisconnectTarget | None = None

    @property
    def managing(self):
        return isinstance(self.choice, SavedChoice) and self.choice.point is None

    @property
    def working(self):
        if isinstance(self.choice, DisconnectTarget):
            return 'disconnecting'
        return 'connecting' if self.choice else 'scanning'

    @property
    def status_prefix(self):
        return {'disconnecting': 'disconnect_', 'connecting': 'connection_', 'scanning': ''}[self.working]


@dataclass(frozen=True)
class ProfileRemoval:
    profile: SavedProfile
    working = 'forgetting'
    status_prefix = 'forget_'
    managing = True


@dataclass(frozen=True)
class SavedInventory:
    profiles: list[SavedProfile]
    adapters: dict[str, tuple[Adapter, tuple[str, str] | None]]

    def connected(self, path, profile):
        entry = self.adapters.get(path)
        return bool(entry and entry[1] == (profile.path, profile.uuid))


def display_text(text):
    return ''.join('�' if unicodedata.category(character).startswith('C') else character for character in text)


async def read_adapter(bus, owner, path):
    facts = await properties(bus, owner, path, DEVICE)
    if value(facts, 'DeviceType', 'u') != 2 or value(facts, 'Managed', 'b') is not True:
        return None
    interface = value(facts, 'Interface', 's', '')
    udi = value(facts, 'Udi', 's', '')
    if not interface:
        return None
    state = value(facts, 'State', 'u', 0)
    return Adapter(path, interface, udi, 30 <= state <= 100), facts


async def read_point(bus, owner, path, active='/'):
    point = await properties(bus, owner, path, ACCESS_POINT)
    ssid = value(point, 'Ssid', 'ay', b'')
    strength = value(point, 'Strength', 'y')
    flags = value(point, 'Flags', 'u')
    wpa = value(point, 'WpaFlags', 'u')
    rsn = value(point, 'RsnFlags', 'u')
    if not 0 < len(ssid) <= 32 or None in (strength, flags, wpa, rsn):
        return None
    try:
        bssid = bytes.fromhex(value(point, 'HwAddress', 's', '').replace(':', ''))
    except ValueError:
        bssid = b''
    return AccessPoint(path, bytes(ssid), bool(flags & 1), wpa, rsn, bssid,
                       value(point, 'Mode', 'u') == 2, strength if 0 <= strength <= 100 else -1, path == active)


async def disconnect_target(bus, owner, adapter, device, point):
    path = value(device, 'ActiveConnection', 'o', '/')
    if path == '/' or value(device, 'State', 'u') != 100 or not point or not point.connected:
        return None
    facts = await properties(bus, owner, path, ACTIVE)
    profile = value(facts, 'Connection', 'o', '/')
    uuid = value(facts, 'Uuid', 's')
    if (profile != '/' and uuid and value(facts, 'Type', 's') == '802-11-wireless'
            and value(facts, 'State', 'u') == 2 and value(facts, 'Devices', 'ao') == [adapter.path]):
        return DisconnectTarget(path, profile, uuid, point.token)


async def read_networks(bus, owner, adapter, facts, profiles, writable):
    radio = await properties(bus, owner, adapter.path, WIRELESS)
    connected = value(facts, 'State', 'u') == 100
    active = value(radio, 'ActiveAccessPoint', 'o', '/') if connected else '/'
    paths = value(radio, 'AccessPoints', 'ao', [])[:MAX_ACCESS_POINTS]
    paths = tuple(dict.fromkeys(path for path in (active, *paths) if path != '/'))
    points = await asyncio.gather(*(read_point(bus, owner, path, active) for path in paths))
    available = set(value(facts, 'AvailableConnections', 'ao', []))
    groups = {}
    for point in points:
        if point:
            if writable and point.connected:
                target = await disconnect_target(bus, owner, adapter, facts, point)
                point = replace(point, disconnect=target)
            groups.setdefault(point.network, []).append(point)
    rows = []
    for group in groups.values():
        group.sort(key=lambda point: (not point.connected, -point.strength, point.path))
        representative = group[0]
        choices = []
        if not representative.connected:
            for profile in profiles:
                if profile.path not in available:
                    continue
                point = next((item for item in group if item.infrastructure and profile.matches(item)), None)
                if point:
                    choices.append(SavedChoice(profile, point))
                    if len(choices) == MAX_CHOICES:
                        break
        rows.append((representative, choices))
    rows.sort(key=lambda row: (not row[0].connected, -row[0].strength, row[0].ssid.lower()))
    return rows[:MAX_NETWORKS]


async def ready_adapters(bus, owner):
    manager = await properties(bus, owner, ROOT, SERVICE)
    paths = value(manager, 'Devices', 'ao')
    if (paths is None or value(manager, 'WirelessEnabled', 'b') is not True
            or value(manager, 'WirelessHardwareEnabled', 'b') is not True):
        return None
    results = await asyncio.gather(*(read_adapter(bus, owner, path) for path in paths[:MAX_DEVICES]))
    return sorted((item for item in results if item), key=lambda item: item[0].interface)[:MAX_ADAPTERS]


async def inventory(bus, owner, include_profiles):
    adapters = await ready_adapters(bus, owner)
    if adapters is None:
        return None
    profiles = []
    if include_profiles:
        profile_paths = tuple(dict.fromkeys(path for _, facts in adapters
                                           for path in value(facts, 'AvailableConnections', 'ao', [])))
        profiles = await read_profiles(bus, owner, profile_paths)
    lists = await asyncio.gather(*(read_networks(bus, owner, adapter, facts, profiles, include_profiles)
                                  for adapter, facts in adapters))
    return {adapter.path: (adapter, rows) for (adapter, _), rows in zip(adapters, lists)}


async def active_saved_profile(bus, owner, adapter, device):
    path = value(device, 'ActiveConnection', 'o', '/')
    if path == '/' or value(device, 'State', 'u') != 100:
        return None
    facts = await properties(bus, owner, path, ACTIVE)
    profile = value(facts, 'Connection', 'o', '/')
    uuid = value(facts, 'Uuid', 's')
    if (profile != '/' and uuid and value(facts, 'Type', 's') == '802-11-wireless'
            and value(facts, 'State', 'u') == 2 and value(facts, 'Devices', 'ao') == [adapter.path]):
        return profile, uuid


async def saved_inventory(bus, owner):
    profiles = await stored_profiles(bus, owner)
    if profiles is None:
        return None
    adapters = await ready_adapters(bus, owner) if any(profile.hidden for profile in profiles) else ()
    adapters = adapters or ()
    active = await asyncio.gather(*(active_saved_profile(bus, owner, adapter, facts)
                                    for adapter, facts in adapters))
    return SavedInventory(profiles, {adapter.path: (adapter, link)
                                     for (adapter, _), link in zip(adapters, active)})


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


def activation_network(choice):
    if isinstance(choice, HiddenConnection):
        return choice.network
    return choice.point.network if choice.point else choice.profile


def matches_network(point, network):
    return point.infrastructure and (network.matches(point) if isinstance(network, (HiddenNetwork, SavedProfile))
                                     else point.network == network)


async def activate(bus, owner, adapter, choice, stop):
    hidden = isinstance(choice, HiddenConnection)
    saved = isinstance(choice, SavedChoice)
    reconnecting = saved and choice.point is None
    device, manager, wireless = await asyncio.gather(
        read_adapter(bus, owner, adapter.path),
        properties(bus, owner, ROOT, SERVICE),
        properties(bus, owner, adapter.path, WIRELESS),
    )
    access_points = value(wireless, 'AccessPoints', 'ao')
    if (not device or device[0] != adapter or access_points is None
            or value(manager, 'WirelessEnabled', 'b') is not True
            or value(manager, 'WirelessHardwareEnabled', 'b') is not True):
        return 'connection_changed'
    available = value(device[1], 'AvailableConnections', 'ao', [])
    network = activation_network(choice)
    if reconnecting:
        point_path = '/'
    elif hidden:
        # NetworkManager probes for the supplied SSID when no AP path is known.
        ssid, mode, point_path = choice.network.ssid, choice.network.mode, '/'
    else:
        point = await read_point(bus, owner, choice.point.path)
        if not point or point.token != choice.point.token or not point.infrastructure or point.path not in access_points:
            return 'connection_changed'
        ssid, point_path = point.ssid, point.path
    if saved:
        if reconnecting:
            profile = await read_stored_profile(bus, owner, choice.profile.path)
            if (profile != choice.profile or not profile.accepts_adapter(adapter)
                    or await active_saved_profile(bus, owner, adapter, device[1]) == (profile.path, profile.uuid)):
                return 'connection_changed'
        else:
            profile = await read_profile(bus, owner, choice.profile.path)
            if profile != choice.profile or profile.path not in available or not profile.matches(point):
                return 'connection_changed'
        name, signature = 'ActivateConnection', 'ooo'
        body = [profile.path, adapter.path, point_path]
        uuid = profile.uuid
    else:
        if not hidden:
            mode = choice.mode
            if (join_mode(point) != mode or value(wireless, 'ActiveAccessPoint', 'o') == point_path
                    or any(profile.matches(point) for profile in await read_profiles(bus, owner, available))):
                return 'connection_changed'
        label = display_text(ssid.decode(errors='replace')).strip() or ssid.hex()
        payload = connection_settings(ssid, label, mode, choice.password, choice.remember,
                                      hidden=hidden, enterprise=choice.enterprise)
        if payload is None:
            return 'connection_failed'
        uuid, settings, options = payload
        name, signature = 'AddAndActivateConnection2', 'a{sa{sv}}ooa{sv}'
        body = [settings, adapter.path, point_path, options]
    if await name_owner(bus) != owner or stop.is_set():
        return 'connection_changed'
    reply = await call(bus, owner, ROOT, SERVICE, name, signature, body, interactive=True)
    if reply.message_type == MessageType.ERROR:
        name = reply.error_name.rsplit('.', 1)[-1]
        return 'connection_denied' if name in ('AccessDenied', 'PermissionDenied', 'NotAuthorized') else 'connection_failed'
    if reply.message_type != MessageType.METHOD_RETURN or reply.sender != owner:
        return 'connection_failed'
    if saved and reply.signature == 'o':
        profile_path, active = profile.path, reply.body[0]
    elif not saved and reply.signature == 'ooa{sv}':
        profile_path, active, _ = reply.body
    else:
        return 'connection_failed'
    if '/' in (profile_path, active):
        return 'connection_failed'

    deadline = time.monotonic() + CONNECT_SECONDS
    while not stop.is_set() and time.monotonic() < deadline:
        if await name_owner(bus) != owner:
            return 'connection_changed'
        facts = await properties(bus, owner, active, ACTIVE)
        state = value(facts, 'State', 'u')
        if state in (3, 4):
            return 'connection_failed'
        if state == 2:
            if (value(facts, 'Connection', 'o') != profile_path or value(facts, 'Uuid', 's') != uuid
                    or adapter.path not in value(facts, 'Devices', 'ao', [])):
                return 'connection_changed'
            current = await read_adapter(bus, owner, adapter.path)
            radio = await properties(bus, owner, adapter.path, WIRELESS)
            ap_path = value(radio, 'ActiveAccessPoint', 'o', '/')
            observed = await read_point(bus, owner, ap_path) if ap_path != '/' else None
            if not current or current[0].identity != adapter.identity:
                return 'connection_changed'
            if (value(current[1], 'ActiveConnection', 'o') == active and value(current[1], 'State', 'u') == 100
                    and observed and matches_network(observed, network)
                    and (not saved or reconnecting or profile.matches(observed))):
                return 'connected'
        await asyncio.sleep(.25)
    return 'connection_changed' if stop.is_set() else 'connection_timeout'


async def deactivate(bus, owner, adapter, target, stop):
    device, manager, wireless = await asyncio.gather(
        read_adapter(bus, owner, adapter.path),
        properties(bus, owner, ROOT, SERVICE),
        properties(bus, owner, adapter.path, WIRELESS),
    )
    point_path = value(wireless, 'ActiveAccessPoint', 'o', '/')
    if (not device or device[0] != adapter or point_path == '/'
            or value(manager, 'WirelessEnabled', 'b') is not True
            or value(manager, 'WirelessHardwareEnabled', 'b') is not True):
        return 'disconnect_changed'
    point = await read_point(bus, owner, point_path, point_path)
    if (await disconnect_target(bus, owner, adapter, device[1], point) != target
            or await name_owner(bus) != owner or stop.is_set()):
        return 'disconnect_changed'

    # The active connection path limits the write to the selected link even
    # if the adapter begins activating another profile after preflight.
    reply = await call(bus, owner, ROOT, SERVICE, 'DeactivateConnection', 'o', [target.path], interactive=True)
    if reply.message_type == MessageType.ERROR:
        name = reply.error_name.rsplit('.', 1)[-1]
        return 'disconnect_denied' if name in ('AccessDenied', 'PermissionDenied', 'NotAuthorized') else 'disconnect_failed'
    if reply.message_type != MessageType.METHOD_RETURN or reply.sender != owner or reply.signature:
        return 'disconnect_failed'

    deadline = time.monotonic() + CONNECT_SECONDS
    while not stop.is_set() and time.monotonic() < deadline:
        if await name_owner(bus) != owner:
            return 'disconnect_changed'
        current, active = await asyncio.gather(
            read_adapter(bus, owner, adapter.path), properties(bus, owner, target.path, ACTIVE))
        if not current or current[0].identity != adapter.identity:
            return 'disconnect_changed'
        current_path = value(current[1], 'ActiveConnection', 'o')
        uuid = value(active, 'Uuid', 's')
        profile = value(active, 'Connection', 'o')
        if (uuid is not None and uuid != target.uuid) or (profile is not None and profile != target.profile):
            return 'disconnect_changed'
        if current_path is not None and current_path != target.path:
            if value(active, 'State', 'u') == 4 and uuid == target.uuid and profile == target.profile:
                return 'disconnected'
            if not active:
                manager = await properties(bus, owner, ROOT, SERVICE)
                active_paths = value(manager, 'ActiveConnections', 'ao')
                if active_paths is not None and target.path not in active_paths:
                    return 'disconnected'
        await asyncio.sleep(.25)
    return 'disconnect_changed' if stop.is_set() else 'disconnect_timeout'


async def transact(address, owner, operation, stop, include_profiles, managing):
    timeout = (CONNECT_SECONDS + 12 if isinstance(operation, ProfileRemoval) or (operation and operation.choice)
               else SCAN_SECONDS + 5 if operation else 3)
    async with system_bus(address, timeout=timeout) as bus:
        changed = operation.status_prefix+'changed' if operation else 'changed'
        if await name_owner(bus) != owner or stop.is_set():
            return None, changed
        status = ''
        if managing:
            if not include_profiles:
                return None, changed
            if isinstance(operation, ProfileRemoval):
                status = await forget_profile(bus, owner, operation.profile, stop)
            elif operation:
                status = await activate(bus, owner, operation.adapter, operation.choice, stop)
            if stop.is_set() or await name_owner(bus) != owner:
                return None, changed
            current = await saved_inventory(bus, owner)
            if stop.is_set() or await name_owner(bus) != owner:
                return None, changed
            if status == 'forgotten' and (current is None or any(
                    profile.uuid == operation.profile.uuid for profile in current.profiles)):
                status = changed
            if status == 'connected' and (current is None or operation.choice.profile not in current.profiles
                    or not current.connected(operation.adapter.path, operation.choice.profile)):
                status = changed
            return current, status
        if operation:
            choice = operation.choice
            if isinstance(choice, DisconnectTarget):
                status = await deactivate(bus, owner, operation.adapter, choice, stop)
            elif choice:
                status = await activate(bus, owner, operation.adapter, choice, stop)
            else:
                status = await scan(bus, owner, operation.adapter, stop)
        if stop.is_set() or await name_owner(bus) != owner:
            return None, changed
        current = await inventory(bus, owner, include_profiles)
        if await name_owner(bus) != owner or stop.is_set():
            return None, changed
        if operation:
            adapter = operation.adapter
            if not current or adapter.path not in current or current[adapter.path][0].identity != adapter.identity:
                return current, changed
            if status == 'connected' and not connected_to(current[adapter.path], activation_network(operation.choice)):
                return current, changed
        return current, status


def connected_to(entry, network):
    return entry and any(point.connected and matches_network(point, network) for point, _ in entry[1])


async def observe(address, owner, operation, stop, include_profiles, managing):
    task = asyncio.create_task(transact(address, owner, operation, stop, include_profiles, managing))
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
        self.managing = False
        self.owner = None
        self.generation = 0
        self.revision = 0
        self.adapters = {}
        self.saved = SavedInventory([], {})
        self.forget_confirmation = None
        self.state = 'loading'
        self.operation_path = ''
        self.confirmed_network = None
        self.running = None
        self.pending = None
        self.completed.connect(self._finished)
        self.timer = QTimer(self, interval=2000)
        self.timer.timeout.connect(self._refresh)
        self.network.wifiChanged.connect(self._radio_changed)
        self.network.ownerChanged.connect(self._radio_changed)

    @Property('QVariantMap', notify=changed)
    def view(self):
        def network(point, choices):
            names = [display_text(choice.profile.name[:96]).strip() or choice.profile.uuid for choice in choices]
            counts = Counter(names)
            profiles = [dict(name=name if counts[name] == 1 else f'{name} ({choice.profile.uuid[-8:]})',
                             token=choice.token) for name, choice in zip(names, choices)]
            return dict(name=display_text(point.ssid.decode(errors='replace')), connected=point.connected,
                        strength=point.strength, protected=bool(point.privacy or point.wpa or point.rsn),
                        token=point.token, profiles=profiles,
                        disconnectToken=point.disconnect.token if point.disconnect else '',
                        joinMode=join_mode(point) if not profiles and self.network._writable() else '')

        adapters = [dict(path=adapter.path, name=display_text(adapter.interface), canScan=adapter.can_scan,
                         networks=[network(*row) for row in rows]) for adapter, rows in self.adapters.values()]
        names = [display_text(profile.name[:96]).strip() or profile.uuid for profile in self.saved.profiles]
        counts = Counter(names)
        saved = [dict(name=name if counts[name] == 1 else f'{name} ({profile.uuid[-8:]})',
                      ssid=display_text(profile.ssid.decode(errors='replace')), token=profile.token,
                      hidden=profile.hidden,
                      availableAdapters=[adapter.path for adapter, _ in self.saved.adapters.values()
                                         if profile.accepts_adapter(adapter)],
                      connectedAdapters=[path for path in self.saved.adapters if self.saved.connected(path, profile)])
                 for name, profile in zip(names, self.saved.profiles)]
        saved_adapters = [dict(path=adapter.path, name=display_text(adapter.interface))
                          for adapter, _ in self.saved.adapters.values() if adapter.can_scan]
        return dict(adapters=adapters, saved=saved, savedAdapters=saved_adapters,
                    state=self.state, operationPath=self.operation_path,
                    revision=str(self.revision), writable=self.network._writable(),
                    busy=self.state in BUSY_STATES)

    @Slot(bool)
    def watchSaved(self, active):
        if self.managing != active:
            self.watch(False)
            self.managing = active
            if active:
                self.watch(True)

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
        self.saved = SavedInventory([], {})
        self.forget_confirmation = None
        self.state = state
        self.operation_path = ''
        self.confirmed_network = None
        self.changed.emit()

    def _radio_changed(self):
        if not self.active:
            return
        radio = self.network.radio()
        owner = self.network._owner if self.managing else (
            radio.owner if radio and radio.enabled and radio.hardware_enabled else None)
        absent = 'off' if radio and not self.managing else 'unavailable'
        if owner != self.owner or (not owner and self.state != absent):
            self._reset(owner, 'loading' if owner else absent)
        if owner:
            self._refresh()

    def _refresh(self):
        if self.active and self.owner and self.running is None:
            self._start()

    @Slot(QObject, str, str, bool)
    def requestScan(self, popup, path, revision, accessible):
        entry = self.adapters.get(path)
        if entry and entry[0].can_scan:
            self._request(popup, WifiOperation(entry[0]), revision, accessible)

    @Slot(QObject, str, str, str, bool)
    def requestConnect(self, popup, path, token, revision, accessible):
        entry = self.adapters.get(path)
        if not entry or not entry[0].can_scan:
            return
        choice = self._choice(entry, token)
        if choice:
            self._request(popup, WifiOperation(entry[0], choice), revision, accessible)

    @Slot(QObject, str, str, str, bool, result=bool)
    def requestDisconnect(self, popup, path, token, revision, accessible):
        entry = self.adapters.get(path)
        target = self._disconnect_target(entry, token) if entry else None
        return bool(target and self._request(popup, WifiOperation(entry[0], target), revision, accessible))

    @Property(bool, constant=True)
    def enterpriseTrustAvailable(self):
        return enterprise_ca_bundle() is not None

    @Slot(str, str, result=bool)
    def enterpriseLoginValid(self, identity, server):
        return enterprise_login(identity, server) is not None

    @Slot(QObject, str, str, str, str, str, str, str, bool, bool, result=bool)
    def requestJoin(self, popup, path, token, revision, opening, password, identity, server, remember, accessible):
        entry = self.adapters.get(path)
        if not entry or not entry[0].can_scan or self.desktop.windowMenuOpening(popup) != opening:
            return False
        point = self._join_point(entry, token)
        mode = join_mode(point) if point else ''
        enterprise = enterprise_login(identity, server) if mode == ENTERPRISE else None
        if not valid_password(mode, password) or (mode == ENTERPRISE and not enterprise):
            return False
        return self._request(popup, WifiOperation(entry[0], NewConnection(point, mode, password, remember, enterprise)),
                             revision, accessible)

    @Slot(QObject, str, str, str, str, str, str, str, str, bool, bool, result=bool)
    def requestHiddenJoin(self, popup, path, revision, opening, name, mode, password,
                          identity, server, remember, accessible):
        entry = self.adapters.get(path)
        ssid = hidden_ssid(name)
        enterprise = enterprise_login(identity, server) if mode == ENTERPRISE else None
        if (not entry or not entry[0].can_scan or not ssid or not valid_password(mode, password)
                or (mode == ENTERPRISE and not enterprise)
                or self.desktop.windowMenuOpening(popup) != opening):
            return False
        choice = HiddenConnection(HiddenNetwork(ssid, mode), password, remember, enterprise)
        return self._request(popup, WifiOperation(entry[0], choice), revision, accessible)

    @Slot(QObject, str, str, str, bool, result=bool)
    def requestSavedReconnect(self, popup, path, token, revision, accessible):
        operation = self._saved_reconnect(path, token)
        return bool(operation and self._request(popup, operation, revision, accessible))

    @Slot(QObject, str, str, bool, result=bool)
    def prepareForget(self, popup, token, revision, accessible):
        if self.managing and self._saved_profile(token):
            opening = self._input_opening(popup, revision, accessible)
            if opening:
                self.forget_confirmation = popup, opening, token
                return True
        return False

    @Slot()
    def cancelForget(self):
        self.forget_confirmation = None

    @Slot(QObject, str, str, bool, result=bool)
    def requestForget(self, popup, token, revision, accessible):
        profile = self._saved_profile(token)
        if (not self.managing or not profile
                or self.forget_confirmation != (popup, self.desktop.windowMenuOpening(popup), token)):
            return False
        if not self._request(popup, ProfileRemoval(profile), revision, accessible):
            return False
        self.cancelForget()
        return True

    def _saved_profile(self, token):
        return next((profile for profile in self.saved.profiles if profile.token == token), None)

    def _saved_reconnect(self, path, token):
        entry = self.saved.adapters.get(path)
        profile = self._saved_profile(token)
        if (entry and profile and profile.accepts_adapter(entry[0])
                and not self.saved.connected(path, profile)):
            return WifiOperation(entry[0], SavedChoice(profile, None))

    @staticmethod
    def _choice(entry, token):
        return next((choice for _, choices in entry[1] for choice in choices if choice.token == token), None)

    @staticmethod
    def _join_point(entry, token):
        return next((point for point, choices in entry[1] if not choices and point.token == token), None)

    @staticmethod
    def _disconnect_target(entry, token):
        return next((point.disconnect for point, _ in entry[1]
                     if point.disconnect and point.disconnect.token == token), None)

    def _input_opening(self, popup, revision, accessible):
        if (not self.active or not self.network._writable()
                or self.state in BUSY_STATES or revision != str(self.revision)
                or not self.desktop.windowMenuFocused(popup)):
            return False
        opening = self.desktop.windowMenuOpening(popup)
        if not opening:
            return False
        if accessible:
            if not self.desktop._dock_actions.native_accessibility:
                return False
        elif not self.desktop.captureInput():
            return False
        return opening

    def _request(self, popup, operation, revision, accessible):
        removing = isinstance(operation, ProfileRemoval)
        if self.managing != operation.managing:
            return False
        opening = self._input_opening(popup, revision, accessible)
        if not opening:
            return False
        self.state = operation.working
        self.operation_path = '' if removing else operation.adapter.path
        self.confirmed_network = None
        self.changed.emit()
        if self.running is None:
            self._start(operation)
        else:
            self.pending = operation, popup, opening
        return True

    def _start(self, operation=None):
        stop = self.running = threading.Event()
        threading.Thread(target=self._work,
                         args=(self.generation, self.owner, operation, stop, self.network._writable(), self.managing),
                         daemon=True, name='luma-wifi-networks').start()

    def _work(self, generation, owner, operation, stop, include_profiles, managing):
        prefix = operation.status_prefix if operation else ''
        try:
            data, status = asyncio.run(observe(self.address, owner, operation, stop, include_profiles, managing))
        except TimeoutError:
            data, status = None, prefix+'timeout' if operation else ''
        except BUS_ERRORS:
            data, status = None, prefix+'failed' if operation else ''
        confirmed = activation_network(operation.choice) if status == 'connected' else None
        self.completed.emit((generation, operation is not None, confirmed), data, status)

    def _pending_current(self, request):
        if isinstance(request, ProfileRemoval):
            return self._saved_profile(request.profile.token) == request.profile
        if request.managing:
            return self._saved_reconnect(request.adapter.path, request.choice.profile.token) == request
        current = self.adapters.get(request.adapter.path)
        if not current or current[0] != request.adapter:
            return False
        choice = request.choice
        if isinstance(choice, SavedChoice):
            return self._choice(current, choice.token)
        if isinstance(choice, NewConnection):
            return self._join_point(current, choice.point.token)
        if isinstance(choice, DisconnectTarget):
            return self._disconnect_target(current, choice.token)
        if isinstance(choice, HiddenConnection):
            return current[0].can_scan
        return choice is None

    @Slot(object, object, str)
    def _finished(self, operation, data, status):
        generation, completed_request, confirmed = operation
        self.running = None
        if generation != self.generation:
            self._refresh()
            return

        previous, previous_saved, previous_state = self.adapters, self.saved, self.state
        if self.managing:
            self.saved = data or SavedInventory([], {})
            old_adapters, adapters = previous_saved.adapters, self.saved.adapters
        else:
            self.adapters = data or {}
            old_adapters, adapters = previous, self.adapters
        if [pair[0] for pair in old_adapters.values()] != [pair[0] for pair in adapters.values()]:
            self.revision += 1
        if self.pending:
            request, popup, opening = self.pending
            self.pending = None
            if (self._pending_current(request) and self.desktop.windowMenuOpening(popup) == opening
                    and self.desktop.windowMenuFocused(popup)):
                self._start(request)
                self.changed.emit()
                return
            self.state = request.status_prefix+'changed'
        elif completed_request:
            self.state = status
            self.confirmed_network = confirmed
        elif data is None:
            self.state = 'unavailable'
        elif self.state == 'connected' and not self._still_connected():
            self.state = 'ready'
            self.confirmed_network = None
        elif self.state in ('loading', 'off', 'unavailable'):
            self.state = 'ready'
        if (previous, previous_saved, previous_state) != (self.adapters, self.saved, self.state):
            self.changed.emit()

    def _still_connected(self):
        if self.managing:
            return (self.confirmed_network in self.saved.profiles
                    and self.saved.connected(self.operation_path, self.confirmed_network))
        return connected_to(self.adapters.get(self.operation_path), self.confirmed_network)
