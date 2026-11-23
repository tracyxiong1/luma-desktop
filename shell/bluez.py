"""BlueZ object snapshots and adapter identity used by the Shell."""
from dataclasses import dataclass
import asyncio
import json

from system_bus import call, system_bus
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


def device_identity(path, device, adapter):
    address = property_value(device, 'Address', 's')
    if not address or property_value(device, 'Adapter', 'o') != adapter.path:
        return ''
    address_type = property_value(device, 'AddressType', 's') or ''
    return json.dumps((adapter.path, adapter.address, path, address, address_type), separators=(',', ':'))


def paired_devices(objects, adapters):
    rows = []
    for path, interfaces in objects.items():
        device = interfaces.get(DEVICE, {})
        if property_value(device, 'Paired', 'b') is not True:
            continue
        adapter = adapters.get(property_value(device, 'Adapter', 'o'))
        token = device_identity(path, device, adapter) if adapter else ''
        connected = property_value(device, 'Connected', 'b')
        if not token or connected is None:
            continue
        address = property_value(device, 'Address', 's')
        name = property_value(device, 'Alias', 's') or property_value(device, 'Name', 's') or ''
        rows.append(dict(id=path, token=token, name=' '.join(name.split())[:128] or address[:48],
                         adapter=adapter.path, adapter_address=adapter.address,
                         adapter_label=adapter.path.rsplit('/', 1)[-1],
                         adapter_name=adapter.name, powered=adapter.powered, connected=connected,
                         blocked=property_value(device, 'Blocked', 'b') is True))
    return sorted(rows, key=lambda row: (not row['connected'], row['name'].casefold(), row['id']))


async def change_device(address, owner, target, operation, stopping):
    async with system_bus(address, timeout=28) as bus:
        async def snapshot():
            objects = await asyncio.wait_for(managed_objects(bus, owner), 2)
            if objects is None or await asyncio.wait_for(current_owner(bus), 2) != owner:
                return None, None, None
            adapter = adapter_rows(objects).get(target['adapter'])
            device = objects.get(target['id'], {}).get(DEVICE)
            return objects, adapter, device

        if await asyncio.wait_for(current_owner(bus), 2) != owner or stopping.is_set():
            return None, 'changed'
        objects, adapter, device = await snapshot()
        if (not adapter or not device or device_identity(target['id'], device, adapter) != target['token']
                or property_value(device, 'Paired', 'b') is not True or stopping.is_set()):
            return objects, 'changed'
        if operation != 'forget':
            connected = property_value(device, 'Connected', 'b')
            if (not adapter.powered or connected is not target['connected']
                    or (operation == 'connect' and property_value(device, 'Blocked', 'b') is True)):
                return objects, 'changed'
        path, interface, method, signature, body = {
            'connect': (target['id'], DEVICE, 'Connect', '', []),
            'disconnect': (target['id'], DEVICE, 'Disconnect', '', []),
            'forget': (adapter.path, ADAPTER, 'RemoveDevice', 'o', [target['id']]),
        }[operation]
        reply = await asyncio.wait_for(call(bus, owner, path, interface, method, signature, body), 18)
        objects, adapter, device = await snapshot()
        if objects is None:
            return None, 'changed'
        if reply.message_type == MessageType.ERROR:
            denied = reply.error_name.rsplit('.', 1)[-1] in ('AccessDenied', 'NotAuthorized', 'PermissionDenied')
            return objects, 'denied' if denied else 'failed'
        if reply.message_type != MessageType.METHOD_RETURN or reply.sender != owner or reply.signature:
            return objects, 'failed'
        if not adapter or adapter.address != target['adapter_address']:
            return objects, 'changed'
        if device is not None and device_identity(target['id'], device, adapter) != target['token']:
            return objects, 'changed'
        if operation == 'forget':
            confirmed = device is None or property_value(device, 'Paired', 'b') is False
        else:
            confirmed = (device is not None and property_value(device, 'Paired', 'b') is True
                         and property_value(device, 'Connected', 'b') is (operation == 'connect'))
        return objects, operation if confirmed else 'failed'
