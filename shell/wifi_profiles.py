"""Read and manage NetworkManager Wi-Fi profiles without requesting secrets."""
from dataclasses import dataclass
import asyncio
import hashlib
import time

from network_manager import PROFILE, ROOT, SERVICE, name_owner, properties, value
from system_bus import call

from dbus_next import MessageType

MAX_PROFILES = 64
MAX_CHOICES = 12
SETTINGS = f'{SERVICE}.Settings'
SETTINGS_PATH = ROOT+'/Settings'
UNSAVED = 0x01
EPHEMERAL = 0x02 | 0x04 | 0x08  # NetworkManager-generated, volatile or external.
FORGET_SECONDS = 15
KEY_MGMT = {
    'wpa-psk': 0x100, 'wpa-eap': 0x200, 'sae': 0x400,
    'owe': 0x800 | 0x1000, 'wpa-eap-suite-b-192': 0x2000,
}


@dataclass(frozen=True)
class SavedProfile:
    path: str
    uuid: str
    name: str
    ssid: bytes
    key_management: str
    bssid: bytes
    hidden: bool
    interface: str
    protocols: tuple[str, ...]

    @property
    def token(self):
        return hashlib.sha256(repr(self).encode()).hexdigest()

    def accepts_adapter(self, adapter):
        return self.hidden and adapter.can_scan and (not self.interface or self.interface == adapter.interface)

    def matches(self, point):
        if self.ssid != point.ssid or (self.bssid and self.bssid != point.bssid):
            return False
        security = point.wpa | point.rsn
        if not self.key_management:
            return not point.privacy and not security
        if self.key_management == 'none':
            return point.privacy and not security
        if self.protocols:
            security = ((point.wpa if 'wpa' in self.protocols else 0)
                        | (point.rsn if 'rsn' in self.protocols else 0))
        return bool(security & KEY_MGMT.get(self.key_management, 0))


async def read_profile(bus, owner, path):
    reply = await call(bus, owner, path, PROFILE, 'GetSettings')
    if reply.message_type != MessageType.METHOD_RETURN or reply.sender != owner or reply.signature != 'a{sa{sv}}':
        return None
    settings = reply.body[0]
    connection = settings.get('connection', {})
    wireless = settings.get('802-11-wireless', {})
    security = settings.get('802-11-wireless-security')
    if (value(connection, 'type', 's') != '802-11-wireless'
            or value(wireless, 'mode', 's', 'infrastructure') != 'infrastructure'):
        return None
    uuid = value(connection, 'uuid', 's')
    name = value(connection, 'id', 's')
    ssid = value(wireless, 'ssid', 'ay', b'')
    bssid = value(wireless, 'bssid', 'ay', b'')
    key = value(security, 'key-mgmt', 's') if security is not None else ''
    protocols = value(security, 'proto', 'as', []) if security is not None else []
    if uuid and name and 0 < len(ssid) <= 32 and len(bssid) in (0, 6) and key is not None:
        return SavedProfile(path, uuid, name, bytes(ssid), key, bytes(bssid),
                            value(wireless, 'hidden', 'b') is True,
                            value(connection, 'interface-name', 's', ''), tuple(sorted(protocols)))


async def read_profiles(bus, owner, paths):
    found = await asyncio.gather(*(read_profile(bus, owner, path) for path in paths[:MAX_PROFILES]))
    return sorted((item for item in found if item), key=lambda item: (item.name.casefold(), item.uuid))


async def profile_paths(bus, owner):
    reply = await call(bus, owner, SETTINGS_PATH, SETTINGS, 'ListConnections')
    if reply.message_type == MessageType.METHOD_RETURN and reply.sender == owner and reply.signature == 'ao':
        return tuple(dict.fromkeys(reply.body[0]))


async def read_stored_profile(bus, owner, path):
    facts = await properties(bus, owner, path, PROFILE)
    flags = value(facts, 'Flags', 'u')
    if flags is None or flags & EPHEMERAL or (flags & UNSAVED and not value(facts, 'Filename', 's')):
        return None
    return await read_profile(bus, owner, path)


async def stored_profiles(bus, owner):
    paths = await profile_paths(bus, owner)
    if paths is None:
        return None
    profiles = []
    for offset in range(0, len(paths), MAX_PROFILES):
        found = await asyncio.gather(*(read_stored_profile(bus, owner, path)
                                       for path in paths[offset:offset+MAX_PROFILES]))
        profiles.extend(item for item in found if item)
    return sorted(profiles, key=lambda item: (item.name.casefold(), item.uuid))


async def forget_profile(bus, owner, selected, stop):
    paths = await profile_paths(bus, owner)
    if (paths is None or selected.path not in paths
            or await read_stored_profile(bus, owner, selected.path) != selected
            or await name_owner(bus) != owner or stop.is_set()):
        return 'forget_changed'
    reply = await call(bus, owner, selected.path, PROFILE, 'Delete', interactive=True)
    if reply.message_type == MessageType.ERROR:
        name = reply.error_name.rsplit('.', 1)[-1]
        return 'forget_denied' if name in ('AccessDenied', 'PermissionDenied', 'NotAuthorized') else 'forget_failed'
    if reply.message_type != MessageType.METHOD_RETURN or reply.sender != owner or reply.signature:
        return 'forget_failed'
    deadline = time.monotonic() + FORGET_SECONDS
    while not stop.is_set() and time.monotonic() < deadline:
        if await name_owner(bus) != owner:
            return 'forget_changed'
        paths = await profile_paths(bus, owner)
        if paths is not None and selected.path not in paths:
            return 'forgotten'
        current = await read_profile(bus, owner, selected.path)
        if current is not None and current != selected:
            return 'forget_changed'
        await asyncio.sleep(.25)
    return 'forget_changed' if stop.is_set() else 'forget_timeout'
