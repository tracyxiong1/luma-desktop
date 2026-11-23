"""Shared NetworkManager D-Bus names and typed property reads."""
from system_bus import call
from system_service_status import DBUS

from dbus_next import MessageType

SERVICE = 'org.freedesktop.NetworkManager'
ROOT = '/org/freedesktop/NetworkManager'
DEVICE = f'{SERVICE}.Device'
WIRELESS = f'{DEVICE}.Wireless'
ACCESS_POINT = f'{SERVICE}.AccessPoint'
ACTIVE = f'{SERVICE}.Connection.Active'
PROPERTIES = f'{DBUS}.Properties'
PROFILE = f'{SERVICE}.Settings.Connection'


def value(properties, key, signature, default=None):
    item = properties.get(key)
    return item.value if item and item.signature == signature else default


async def name_owner(bus):
    reply = await call(bus, DBUS, '/org/freedesktop/DBus', DBUS, 'GetNameOwner', 's', [SERVICE])
    if reply.message_type == MessageType.METHOD_RETURN and reply.signature == 's':
        return reply.body[0]


async def properties(bus, owner, path, interface):
    reply = await call(bus, owner, path, PROPERTIES, 'GetAll', 's', [interface])
    if reply.message_type == MessageType.METHOD_RETURN and reply.sender == owner and reply.signature == 'a{sv}':
        return reply.body[0]
    return {}
