"""One approved screenshot per portal request, from the private compositor channel."""
from array import array
import asyncio
import fcntl
import os
from pathlib import Path
import socket
import struct
import tempfile
import zlib


INTERFACE = 'org.freedesktop.impl.portal.Screenshot'
ACCESS_INTERFACE = 'org.freedesktop.impl.portal.Access'
VERSION = 1
CAPTURE_METHODS = ('Screenshot', 'PickColor')
XML = f'<interface name="{INTERFACE}">' + ''.join(f'''<method name="{name}">
<arg type="o" direction="in"/><arg type="s" direction="in"/><arg type="s" direction="in"/>
<arg type="a{{sv}}" direction="in"/><arg type="u" direction="out"/><arg type="a{{sv}}" direction="out"/>
</method>''' for name in CAPTURE_METHODS) + f'''<property name="version" type="u" access="read"/></interface>
<interface name="{ACCESS_INTERFACE}"><method name="AccessDialog">
<arg type="o" direction="in"/><arg type="s" direction="in"/><arg type="s" direction="in"/>
<arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="s" direction="in"/>
<arg type="a{{sv}}" direction="in"/><arg type="u" direction="out"/><arg type="a{{sv}}" direction="out"/>
</method></interface>'''
FRAME_TIMEOUT = 3
MAX_PIXELS = 3200 * 2400
MAX_SCREENSHOTS = 32


class Screenshot:
    def __init__(self, fd):
        self.channel = socket.socket(fileno=fd)
        self.channel.set_inheritable(False)
        self.directory = Path(os.environ['XDG_RUNTIME_DIR'])/'screenshots'
        self.directory.mkdir(mode=0o700)

    async def exchange(self, packet, fd=None):
        receiver, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with receiver, peer:
            fds = array('i', [peer.fileno()])
            if fd is not None:
                fds.append(fd)
            self.channel.sendmsg([packet], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, fds)],
                                 socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL)
            peer.close()
            loop = asyncio.get_running_loop()
            readable = asyncio.Event()
            loop.add_reader(receiver, readable.set)
            try:
                await asyncio.wait_for(readable.wait(), FRAME_TIMEOUT)
                reply = receiver.recv(9)
                if len(reply) != 8:
                    raise OSError('The compositor rejected the screenshot request')
                return reply
            finally:
                loop.remove_reader(receiver)

    async def start(self, review_socket, pick_color):
        if not pick_color and sum(1 for _ in self.directory.iterdir()) >= MAX_SCREENSHOTS:
            raise OSError('Screenshot storage limit reached')
        return await self.exchange(b'P', review_socket.fileno())

    async def capture_frame(self, epoch):
        fd = os.memfd_create('luma-screenshot', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        try:
            dims = await self.exchange(b'S' + epoch, fd)
            width, height = struct.unpack('<II', dims)
            validate_frame(fd, width, height)
        except BaseException:
            os.close(fd)
            raise
        return fd, width, height

    async def finish(self, epoch):
        fd, width, height = await self.capture_frame(epoch)
        return await asyncio.to_thread(save_png, fd, width, height, self.directory)

    async def attach_picker(self, epoch, review_socket):
        await self.exchange(b'V' + epoch, review_socket.fileno())

    async def authorize_color(self, epoch):
        await self.exchange(b'C' + epoch)

    def close(self):
        self.channel.close()


def write_chunk(output, kind, data):
    output.write(struct.pack('!I', len(data)))
    output.write(kind)
    output.write(data)
    output.write(struct.pack('!I', zlib.crc32(data, zlib.crc32(kind))))


def validate_frame(fd, width, height):
    seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK
    if fcntl.fcntl(fd, fcntl.F_GET_SEALS) & seals != seals:
        raise OSError('The screenshot framebuffer is mutable')
    if not width or not height or width * height > MAX_PIXELS or os.fstat(fd).st_size != width * height * 4:
        raise OSError('Invalid screenshot dimensions')


def save_png(fd, width, height, directory):
    with os.fdopen(fd, 'rb') as frame:
        stride = width * 4
        frame.seek(0)
        output_fd, name = tempfile.mkstemp(prefix='Screenshot-', suffix='.png', dir=directory)
        path = Path(name)
        try:
            with os.fdopen(output_fd, 'wb') as output:
                output.write(b'\x89PNG\r\n\x1a\n')
                write_chunk(output, b'IHDR', struct.pack('!2I5B', width, height, 8, 2, 0, 0, 0))
                encoder = zlib.compressobj(level=3)
                row = bytearray(width * 3 + 1)
                for _ in range(height):
                    rgba = frame.read(stride)
                    row[1::3] = rgba[0::4]
                    row[2::3] = rgba[1::4]
                    row[3::3] = rgba[2::4]
                    if chunk := encoder.compress(row):
                        write_chunk(output, b'IDAT', chunk)
                write_chunk(output, b'IDAT', encoder.flush())
                write_chunk(output, b'IEND', b'')
            return path
        except BaseException:
            path.unlink(missing_ok=True)
            raise
