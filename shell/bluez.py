"""BlueZ object snapshots and adapter identity used by the Shell."""
from dataclasses import dataclass

from system_bus import call
from system_service_status import DBUS
from dbus_next import MessageType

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


async def managed_objects(bus, owner):
    reply = await call(bus, owner, '/', MANAGER, 'GetManagedObjects')
    if (reply.message_type == MessageType.METHOD_RETURN and reply.sender == owner
            and reply.signature == OBJECTS_SIGNATURE):
        return reply.body[0]
    return None


async def current_owner(bus):
    reply = await call(bus, DBUS, '/org/freedesktop/DBus', DBUS, 'GetNameOwner', 's', [SERVICE])
    return reply.body[0] if reply.message_type == MessageType.METHOD_RETURN and reply.signature == 's' else None
