"""Match saved NetworkManager profiles to the currently advertised access points."""
from dataclasses import dataclass
import asyncio

from network_manager import PROFILE, value
from system_bus import call

from dbus_next import MessageType

MAX_PROFILES = 64
MAX_CHOICES = 12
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

    def matches(self, point):
        if self.ssid != point.ssid or (self.bssid and self.bssid != point.bssid):
            return False
        security = point.wpa | point.rsn
        if not self.key_management:
            return not point.privacy and not security
        if self.key_management == 'none':
            return point.privacy and not security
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
    if uuid and name and 0 < len(ssid) <= 32 and len(bssid) in (0, 6) and key is not None:
        return SavedProfile(path, uuid, name, bytes(ssid), key, bytes(bssid))


async def read_profiles(bus, owner, paths):
    found = await asyncio.gather(*(read_profile(bus, owner, path) for path in paths[:MAX_PROFILES]))
    return sorted((item for item in found if item), key=lambda item: (item.name.casefold(), item.uuid))
