"""Supervise stock Documents and wait for its storage replies on the same D-Bus stream."""
import array
import asyncio
from collections import deque
from contextlib import ExitStack
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time

from portal_permission_bridge import BUS, DOCUMENTS, STORE, ERROR, MessageBus, bus_call


class Packet:
    """Read just the routing fields. Keep the original wire data and SCM_RIGHTS."""
    def __init__(self, raw, files):
        self.raw, self.files = raw, files
        self.kind = raw[1]
        endian = '<' if raw[0] == 108 else '>'
        word = struct.Struct(endian+'I').unpack_from
        self.serial, length = struct.unpack_from(endian+'II', raw, 8)
        self.fields = {}
        pos = 16
        while pos < 16 + length:
            key, size, kind = raw[pos:pos+3]
            if size != 1 or kind not in b'sogu':
                raise ValueError('Unsupported bus header')
            pos += 4
            if kind == ord('g'):
                pos += raw[pos]+2
            else:
                value, = word(raw, pos)
                pos += 4
                if kind != ord('u'):
                    value = raw[pos:pos+value].decode()
                    pos += len(value.encode())+1
                self.fields[key] = value
            pos = (pos+7) & ~7

    def fail(self):
        # Preserve the original reply serial, destination and outgoing serial.
        fields = bytearray()
        for key, value in ((4, ERROR+'Failed'), (5, self.fields[5]), (6, self.fields[6])):
            fields.extend(bytes(-len(fields) % 8))
            if key == 5:
                fields.extend(struct.pack('<B3sI', key, b'\1u\0', value))
            else:
                data = value.encode()
                fields.extend(struct.pack('<B3sI', key, b'\1s\0', len(data))+data+b'\0')
        fields.extend(bytes(-len(fields) % 8)+b'\x08\x01g\0\x01s\0')
        text = b'Could not persist document permissions'
        body = struct.pack('<I', len(text))+text+b'\0'
        header = struct.pack('<4sIII', b'l\3\1\1', len(body), self.serial, len(fields))
        self.raw = header+fields+bytes(-len(fields) % 8)+body

    def send(self, stream):
        try:
            ancillary = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, self.files)] if self.files else []
            sent = stream.sendmsg([self.raw], ancillary)
            if sent < len(self.raw):
                stream.sendall(self.raw[sent:])
        finally:
            self.close()

    def close(self):
        while self.files:
            os.close(self.files.pop())


def receive(stream):
    data = bytearray()
    files = array.array('i')
    try:
        length = 16
        while len(data) < length:
            part, control, flags, _ = stream.recvmsg(min(65536, length-len(data)),
                                                    socket.CMSG_SPACE(253*4), socket.MSG_CMSG_CLOEXEC)
            for level, kind, payload in control:
                if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                    files.frombytes(payload)
            if not part or flags & socket.MSG_CTRUNC:
                raise EOFError
            data.extend(part)
            if len(data) == 16:
                body, _, fields = struct.unpack_from('<III' if data[0] == 108 else '>III', data, 4)
                length = 16 + ((fields+7) & ~7) + body
                if length > 128*1024*1024:
                    raise ValueError('Oversized bus packet')
        return Packet(data, files)
    except BaseException:
        for fd in files:
            os.close(fd)
        raise


def authenticate(child, bus):
    # Relay EXTERNAL authentication and Unix FD negotiation before binary frames.
    while True:
        for source, destination in ((child, bus), (bus, child)):
            line = bytearray()
            while not line.endswith(b'\r\n'):
                part = source.recv(1)
                if not part or len(line) > 16384:
                    raise EOFError
                line.extend(part)
            destination.sendall(line)
            if source is child and line == b'BEGIN\r\n':
                return


class Receipts:
    def __init__(self, child, bus):
        self.child, self.bus = child, bus
        self.queue = deque()
        self.active = None
        self.response = None
        self.pending = {}
        self.failed = False
        self.queued_bytes = 0

    def dispatch(self, request):
        self.deadline = time.monotonic() + 5
        self.active = (request.fields[7], request.serial)
        self.silent = bool(request.raw[2] & 1)
        request.raw[2] &= ~1
        request.send(self.child)

    def finish(self):
        if self.response is None or self.pending:
            return
        if self.failed and self.response.kind == 2:
            self.response.fail()
        if self.silent:
            self.response.close()
        else:
            self.response.send(self.bus)
        self.active = self.response = None
        self.failed = False
        if self.queue:
            request = self.queue.popleft()
            self.queued_bytes -= len(request.raw)
            self.dispatch(request)

    def incoming(self, packet):
        fields = packet.fields
        if (packet.kind == 1 and fields.get(2) == DOCUMENTS
                and fields.get(3) in ('GrantPermissions', 'AddFull', 'Add', 'AddNamed', 'AddNamedFull')):
            if self.active:
                self.queued_bytes += len(packet.raw)
                if len(self.queue) >= 128 or self.queued_bytes > 128*1024*1024:
                    packet.close()
                    raise RuntimeError('Too many outstanding document operations')
                self.queue.append(packet)
            else:
                self.dispatch(packet)
            return
        if packet.kind in (2, 3) and fields.get(5) in self.pending:
            target = self.pending[fields[5]]
            if target != STORE and fields.get(7) not in (target, BUS):
                packet.close()
                return
            self.pending.pop(fields[5])
            self.failed |= packet.kind == 3
        packet.send(self.child)
        self.finish()

    def outgoing(self, packet):
        fields = packet.fields
        if self.active and self.response is None:
            if packet.kind == 1 and fields.get(2) == STORE and fields.get(3) in ('Set', 'SetPermission'):
                # Stock GDBus sends fire-and-forget writes. Ask for an
                # acknowledgement without changing sender, serial or payload.
                self.pending[packet.serial] = fields[6]
                packet.raw[2] &= ~1
            if packet.kind in (2, 3) and (fields.get(6), fields.get(5)) == self.active:
                self.response = packet
                self.finish()
                return
        packet.send(self.bus)


async def relay(child, bus):
    monitor = await MessageBus().connect()
    state = Receipts(child, bus)
    loop = asyncio.get_running_loop()
    stopped = loop.create_future()

    def read(stream, handler):
        try:
            handler(receive(stream))
        except Exception as error:
            if not stopped.done():
                stopped.set_exception(error)

    loop.add_reader(child, read, child, state.outgoing)
    loop.add_reader(bus, read, bus, state.incoming)
    try:
        while True:
            if (await asyncio.wait([stopped], timeout=.1))[0]:
                stopped.result()
            if state.response and time.monotonic() >= state.deadline:
                # A delivered call with no acknowledgement is ambiguous.
                # Fail closed without sending the mutation a second time.
                state.failed = True
                state.pending.clear()
                state.finish()
            if state.response and STORE in state.pending.values():
                response = state.response
                async with asyncio.timeout(2):
                    owner = await bus_call(monitor, 'GetNameOwner', 's', [STORE])
                # During public service replacement dbus-daemon queues calls
                # for activation. Keep the existing live/offline contract.
                if owner.error_name == BUS+'.Error.NameHasNoOwner' and state.response is response:
                    state.pending = {serial: name for serial, name in state.pending.items()
                                     if name != STORE}
                    state.finish()
    finally:
        loop.remove_reader(child)
        loop.remove_reader(bus)
        monitor.disconnect()
        if state.response:
            state.response.close()
        for packet in state.queue:
            packet.close()


def main(program, runtime):
    address = str(Path(runtime)/'doc-bus')
    with ExitStack() as stack:
        listener = stack.enter_context(socket.socket(socket.AF_UNIX))
        Path(address).unlink(missing_ok=True)
        listener.bind(address)
        stack.callback(Path(address).unlink, missing_ok=True)
        listener.listen(1)
        listener.settimeout(5)
        worker = subprocess.Popen(['setpriv', '--pdeathsig', 'KILL', program, '--verbose'],
                                  env=dict(os.environ, DBUS_SESSION_BUS_ADDRESS='unix:path='+address))
        try:
            child = stack.enter_context(listener.accept()[0])
            if struct.unpack('3i', child.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0] != worker.pid:
                raise PermissionError('Unknown Documents connection')
            listener.close()
            bus = stack.enter_context(socket.socket(socket.AF_UNIX))
            bus.connect(str(Path(runtime)/'bus'))
            for stream in (child, bus):
                stream.settimeout(5)
            authenticate(child, bus)
            asyncio.run(relay(child, bus))
        finally:
            worker.kill()
            worker.wait()


if __name__ == '__main__':
    main(*sys.argv[1:])
