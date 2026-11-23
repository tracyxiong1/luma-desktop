"""Authorize one explicit Device1.Pair on a dedicated BlueZ connection."""
import asyncio
from dataclasses import dataclass
from queue import Empty

from bluez import ADAPTER, DEVICE, MANAGER, SERVICE, Adapter, adapter_rows, current_owner, managed_objects, property_value
from system_bus import BUS_ERRORS, Message, call, system_bus
from system_service_status import DBUS
from dbus_next import MessageType

AGENT = f'{SERVICE}.Agent1'
MANAGER_AGENT = f'{SERVICE}.AgentManager1'
AGENT_PATH = '/org/luma/BluetoothPairing'
PAIR_SECONDS = 35


@dataclass(frozen=True)
class PairTarget:
    path: str
    address: str
    address_type: str
    adapter: Adapter


class PairAgent:
    def __init__(self, bus, owner, target, publish):
        self.bus = bus
        self.owner = owner
        self.target = target
        self.publish = publish
        self.active = False
        self.retired = ''
        self.pending = None
        self.sequence = 0

    def receive(self, message):
        if message.message_type == MessageType.SIGNAL:
            self.observe(message)
            return None
        if (message.message_type != MessageType.METHOD_CALL or message.interface != AGENT
                or message.path != AGENT_PATH):
            return None
        if message.sender != self.owner:
            return self.error(message, 'Rejected')
        if message.member in ('Release', 'Cancel') and not message.signature:
            if self.active:
                self.retired = 'canceled'
                self.reject_pending()
            return Message.new_method_return(message)
        if not self.active or self.retired or not message.body or message.body[0] != self.target.path:
            return self.error(message, 'Rejected')
        member, signature = message.member, message.signature
        if member == 'DisplayPinCode' and signature == 'os' and self.valid_pin(message.body[1]):
            self.prompt('display-pin', code=message.body[1])
            return Message.new_method_return(message)
        if member == 'DisplayPasskey' and signature == 'ouq' and message.body[1] <= 999999 and message.body[2] <= 6:
            self.prompt('display-passkey', code=f'{message.body[1]:06d}', entered=message.body[2])
            return Message.new_method_return(message)
        if self.pending:
            return self.error(message, 'Rejected')
        if member == 'RequestConfirmation' and signature == 'ou' and message.body[1] <= 999999:
            self.prompt('confirm', message, code=f'{message.body[1]:06d}')
        elif member == 'RequestAuthorization' and signature == 'o':
            self.prompt('authorize', message)
        elif member == 'RequestPinCode' and signature == 'o':
            self.prompt('pin', message)
        elif member == 'RequestPasskey' and signature == 'o':
            self.prompt('passkey', message)
        else:
            return self.error(message, 'Rejected')
        return True

    def observe(self, message):
        if (self.active and message.sender == self.owner and message.path == '/' and message.interface == MANAGER
                and message.member == 'InterfacesRemoved' and message.signature == 'oas'):
            path, interfaces = message.body
            if ((path == self.target.path and DEVICE in interfaces)
                    or (path == self.target.adapter.path and ADAPTER in interfaces)):
                self.retired = 'changed'

    @staticmethod
    def valid_pin(value):
        return 1 <= len(value) <= 16 and value.isascii() and value.isprintable()

    @staticmethod
    def error(message, reason):
        return Message.new_error(message, f'{SERVICE}.Error.{reason}', 'Pairing was not authorized')

    def prompt(self, kind, request=None, **details):
        if request is None and self.pending:
            return
        self.sequence += 1
        self.pending = (request, kind) if request else None
        self.publish(dict(kind=kind, challenge=str(self.sequence), **details))

    def respond(self, challenge, value):
        if not self.pending or challenge != str(self.sequence):
            return
        message, kind = self.pending
        if kind == 'pin':
            if not self.valid_pin(value):
                return
            reply = Message.new_method_return(message, 's', [value])
        elif kind == 'passkey':
            if not (1 <= len(value) <= 6 and value.isascii() and value.isdecimal()):
                return
            reply = Message.new_method_return(message, 'u', [int(value)])
        else:
            reply = Message.new_method_return(message)
        self.pending = None
        self.bus.send(reply)
        self.publish({})

    def reject_pending(self):
        if self.pending:
            message, _ = self.pending
            self.pending = None
            self.bus.send(self.error(message, 'Canceled'))


async def target_properties(bus, owner, target, *, paired=False):
    objects = await asyncio.wait_for(managed_objects(bus, owner), 2)
    if objects is None or await asyncio.wait_for(current_owner(bus), 2) != owner:
        return None
    adapter = adapter_rows(objects).get(target.adapter.path)
    if not adapter or adapter.address != target.adapter.address or not adapter.powered:
        return None
    device = objects.get(target.path, {}).get(DEVICE, {})
    address = property_value(device, 'Address', 's')
    address_type = property_value(device, 'AddressType', 's') or ''
    # BlueZ may publish the identity address of a privacy-enabled LE device
    # after bonding. Object removal still retires that operation.
    same_address = address == target.address and address_type == target.address_type
    identity_address = paired and target.address_type == 'random' and address and address_type in ('public', 'random')
    if (property_value(device, 'Adapter', 'o') != adapter.path or not (same_address or identity_address)
            or property_value(device, 'Paired', 'b') is not paired
            or property_value(device, 'Blocked', 'b') is True):
        return None
    return device


async def pair_device(address, owner, target, stopping, commands, publish):
    async with system_bus(address, timeout=PAIR_SECONDS + 22) as bus:
        if not await target_properties(bus, owner, target):
            return 'changed', None
        agent = PairAgent(bus, owner, target, publish)
        bus.add_message_handler(agent.receive)
        match = f"type='signal',sender='{owner}',path='/',interface='{MANAGER}',member='InterfacesRemoved'"
        match_reply = await asyncio.wait_for(call(bus, DBUS, '/org/freedesktop/DBus', DBUS, 'AddMatch', 's', [match]), 2)
        if match_reply.message_type != MessageType.METHOD_RETURN:
            return 'failed', None

        async def manager(member, signature, body):
            return await asyncio.wait_for(call(bus, owner, '/org/bluez', MANAGER_AGENT, member, signature, body), 2)

        pairing = None
        try:
            registration = await manager('RegisterAgent', 'os', [AGENT_PATH, 'KeyboardDisplay'])
            if registration.message_type != MessageType.METHOD_RETURN or registration.sender != owner or registration.signature:
                return 'failed', None
            if stopping.is_set():
                return 'canceled', None
            if not await target_properties(bus, owner, target):
                return 'changed', None
            if stopping.is_set():
                return 'canceled', None
            agent.active = True
            pairing = asyncio.create_task(call(bus, owner, target.path, DEVICE, 'Pair'))
            clock = asyncio.get_running_loop()
            deadline = clock.time() + PAIR_SECONDS
            while not pairing.done():
                if stopping.is_set() or agent.retired:
                    return agent.retired or 'canceled', None
                if clock.time() >= deadline:
                    return 'timeout', None
                try:
                    challenge, value = commands.get_nowait()
                except Empty:
                    pass
                else:
                    if agent.pending and challenge == str(agent.sequence):
                        if not await target_properties(bus, owner, target):
                            return 'changed', None
                        if stopping.is_set() or agent.retired:
                            return agent.retired or 'canceled', None
                        agent.respond(challenge, value)
                await asyncio.sleep(.05)
            if stopping.is_set() or agent.retired:
                return agent.retired or 'canceled', None
            reply = await pairing
            if reply.message_type == MessageType.ERROR:
                name = reply.error_name.rsplit('.', 1)[-1]
                return {'AuthenticationCanceled': 'canceled', 'AuthenticationRejected': 'rejected',
                        'AuthenticationTimeout': 'timeout', 'NotAuthorized': 'rejected'}.get(name, 'failed'), None
            if reply.message_type != MessageType.METHOD_RETURN or reply.sender != owner or reply.signature:
                return 'failed', None
            device = await target_properties(bus, owner, target, paired=True)
            if not device or agent.retired:
                return agent.retired or 'failed', None
            if stopping.is_set():
                return 'canceled', None
            return 'paired', dict(paired=True, connected=property_value(device, 'Connected', 'b') is True,
                                  address=property_value(device, 'Address', 's'),
                                  address_type=property_value(device, 'AddressType', 's') or '')
        finally:
            agent.active = False
            agent.reject_pending()
            if pairing and not pairing.done():
                try:
                    await asyncio.wait_for(call(bus, owner, target.path, DEVICE, 'CancelPairing'), 2)
                except BUS_ERRORS:
                    pass
                finally:
                    pairing.cancel()
            try:
                await manager('UnregisterAgent', 'o', [AGENT_PATH])
            except BUS_ERRORS:
                pass
