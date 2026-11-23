"""The pinned D-Bus runtime used by Shell's structured service adapters."""
import asyncio
from contextlib import asynccontextmanager
import sys

from portal_runtime import verify

sys.path.insert(0, str(verify()))
from dbus_next import BusType, Message, MessageFlag, Variant
from dbus_next.aio import MessageBus
from dbus_next.errors import AuthError, InvalidAddressError, InvalidMessageError

BUS_ERRORS = (OSError, EOFError, AuthError, InvalidAddressError, InvalidMessageError)


@asynccontextmanager
async def system_bus(address=None, timeout=1):
    bus = MessageBus(bus_address=address, bus_type=BusType.SYSTEM)
    try:
        async with asyncio.timeout(timeout):
            await bus.connect()
            yield bus
    finally:
        bus.disconnect()


async def call(bus, service, path, interface, member, signature='', body=None, *, interactive=False):
    flags = MessageFlag.NO_AUTOSTART
    if interactive:
        flags |= MessageFlag.ALLOW_INTERACTIVE_AUTHORIZATION
    return await bus.call(Message(destination=service, path=path, interface=interface, member=member,
                                  signature=signature, body=[] if body is None else body,
                                  flags=flags))
