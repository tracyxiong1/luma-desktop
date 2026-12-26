"""One approved screenshot per portal request, from the private compositor channel."""
from array import array
import asyncio
from contextlib import asynccontextmanager, contextmanager
import fcntl
import io
import json
import os
from pathlib import Path
import socket
import struct
import tempfile
import zlib

from portal_launch_lifetime import require_live_request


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
DISPLAY_REPLY_SIZES = (24, 40)
WINDOW_LIST_REPLY_SIZES = range(10, 24 * 1024 + 9)
MAX_WINDOW_CHOICES = 32


async def exchange_frame_request(channel, packet, fd=None, *, timeout=FRAME_TIMEOUT, reply_sizes=(8,),
                                 rejection='The compositor rejected the screenshot request'):
    receiver, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with receiver, peer:
        descriptors = array('i', [peer.fileno()])
        if fd is not None:
            descriptors.append(fd)
        channel.sendmsg([packet], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, descriptors)],
                        socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL)
        peer.close()
        loop = asyncio.get_running_loop()
        readable = asyncio.Event()
        loop.add_reader(receiver, readable.set)
        try:
            await asyncio.wait_for(readable.wait(), timeout)
            reply = receiver.recv(max(reply_sizes) + 1)
            if len(reply) not in reply_sizes:
                raise OSError(rejection)
            return reply
        finally:
            loop.remove_reader(receiver)


class Screenshot:
    def __init__(self, fd):
        self.channel = socket.socket(fileno=fd)
        self.channel.set_inheritable(False)
        self.directory = Path(os.environ['XDG_RUNTIME_DIR'])/'screenshots'
        self.directory.mkdir(mode=0o700, exist_ok=True)
        for partial in self.directory.glob('.Screenshot-*.pending'):
            partial.unlink()

    async def register_backend(self, reader):
        await self.exchange(b'B', reader)

    async def exchange(self, packet, fd=None, *, timeout=FRAME_TIMEOUT, reply_sizes=(8,)):
        return await exchange_frame_request(self.channel, packet, fd, timeout=timeout, reply_sizes=reply_sizes)

    async def start(self, review_socket, require_storage, requester=None):
        if require_storage and sum(1 for _ in self.directory.iterdir()) >= MAX_SCREENSHOTS:
            raise OSError('Screenshot storage limit reached')
        packet = b'P' if requester is None else b'P' + struct.pack('<i', requester)
        return await self.exchange(packet, review_socket.fileno())

    async def start_window_list(self, review_socket, requester):
        reply = await self.exchange(b'L' + struct.pack('<i', requester), review_socket.fileno(),
                                    reply_sizes=WINDOW_LIST_REPLY_SIZES)
        labels = json.loads(reply[8:])
        if (not isinstance(labels, list) or len(labels) > MAX_WINDOW_CHOICES
                or any(not isinstance(row, dict) or row.keys() != {'title', 'application'}
                       or any(not isinstance(value, str) or len(value) > 64 for value in row.values())
                       for row in labels)):
            raise OSError('The compositor returned invalid window choices')
        return reply[:8], labels

    async def capture_frame(self, epoch, *, include_outputs=False, window_index=None):
        fd = os.memfd_create('luma-screenshot', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        try:
            if window_index is not None:
                reply = await self.exchange(b'W' + epoch + struct.pack('<Q', window_index), fd)
            elif include_outputs:
                reply = await self.exchange(b'T' + epoch, fd, reply_sizes=DISPLAY_REPLY_SIZES)
            else:
                reply = await self.exchange(b'S' + epoch, fd)
            width, height = struct.unpack_from('<II', reply)
            validate_frame(fd, width, height)
            if include_outputs:
                return fd, width, height, display_regions(reply[8:], width, height)
        except BaseException:
            os.close(fd)
            raise
        return fd, width, height

    async def finish(self, epoch, lock_reader):
        fd, width, height = await self.capture_frame(epoch)
        try:
            # Cancellation of the awaiting task does not stop an encoder thread.
            guard = os.dup(lock_reader)
        except OSError:
            os.close(fd)
            raise
        return await asyncio.to_thread(save_png, fd, width, height, self.directory, guard)

    async def attach_picker(self, epoch, review_socket):
        await self.exchange(b'V' + epoch, review_socket.fileno())

    async def begin_choice(self, handles):
        # Unlike a reveal, choices can run concurrently. Only Core keeps the
        # write end, so a lock cannot be hidden by a subsequent unlock.
        reader, writer = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        handles.callback(os.close, reader)
        try:
            generation = await self.exchange(b'A', writer)
        finally:
            os.close(writer)
        if len(generation) != 8 or not 0 < int.from_bytes(generation, 'little') < 2**64 - 1:
            raise OSError('Invalid application choice lock generation')
        return generation, reader

    async def attach_application_chooser(self, chooser_socket, generation):
        await self.exchange(b'D' + generation, chooser_socket.fileno())

    @asynccontextmanager
    async def reveal_lifetime(self):
        reader, writer = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        try:
            try:
                await self.exchange(b'G', writer)
            finally:
                os.close(writer)
            yield reader
        finally:
            os.close(reader)

    async def attach_x11_file_chooser(self, chooser_socket, xid, pid, start, chooser_pid):
        await self.exchange(b'F' + struct.pack('<IiQi', xid, pid, start, chooser_pid), chooser_socket.fileno())

    async def authorize_selection(self, epoch):
        await self.exchange(b'C' + epoch)

    async def epoch_live(self, epoch):
        try:
            return await self.exchange(b'I' + epoch, timeout=.5) == epoch
        except (OSError, TimeoutError):
            return False

    def save_region(self, content, lock_reader):
        with png_file(self.directory, lock_reader) as (path, output):
            output.write(content)
            return path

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


def display_regions(data, width, height):
    regions = list(struct.iter_unpack('<IIII', data))
    # The renderer currently lays out one or two side-by-side regions in
    # physical pixels. A frame between host and output resizes is not a
    # suitable source for display selection.
    seam = 0
    for x, y, w, h in regions:
        if x != seam or y != 0 or not w or h != height:
            raise OSError('Invalid screenshot display layout')
        seam += w
    if seam != width:
        raise OSError('Screenshot displays do not match the frame width')
    return regions


def selection_bounds(decision, frame_width, frame_height, *, color):
    try:
        values = json.loads(decision)
    except (ValueError, TypeError) as error:
        raise OSError('Invalid screenshot selection') from error
    if not isinstance(values, list) or len(values) != (2 if color else 4) or not all(type(n) is int for n in values):
        raise OSError('Invalid screenshot selection')
    x, y, width, height = [*values, 1, 1] if color else values
    if not (x >= 0 and y >= 0 and 0 < width <= frame_width-x and 0 < height <= frame_height-y):
        raise OSError('Selection is outside the snapshot')
    return x, y, width, height


def write_png(fd, frame_width, selection, output):
    x, y, width, height = selection
    row_bytes = width * 4
    stride = frame_width * 4
    offset = y * stride + x * 4
    output.write(b'\x89PNG\r\n\x1a\n')
    write_chunk(output, b'IHDR', struct.pack('!2I5B', width, height, 8, 2, 0, 0, 0))
    encoder = zlib.compressobj(level=3)
    row = bytearray(width * 3 + 1)
    for _ in range(height):
        rgba = os.pread(fd, row_bytes, offset)
        offset += stride
        row[1::3] = rgba[0::4]
        row[2::3] = rgba[1::4]
        row[3::3] = rgba[2::4]
        if chunk := encoder.compress(row):
            write_chunk(output, b'IDAT', chunk)
    write_chunk(output, b'IDAT', encoder.flush())
    write_chunk(output, b'IEND', b'')


def encode_region(fd, frame_width, selection):
    output = io.BytesIO()
    write_png(fd, frame_width, selection, output)
    return output.getvalue()


@contextmanager
def png_file(directory, lock_reader):
    fd, name = tempfile.mkstemp(prefix='.Screenshot-', suffix='.pending', dir=directory)
    partial = Path(name)
    path = partial.with_name(partial.stem[1:]+'.png')
    try:
        with os.fdopen(fd, 'wb') as output:
            yield path, output
        require_live_request(lock_reader)
        os.link(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def save_png(fd, width, height, directory, lock_reader):
    try:
        with png_file(directory, lock_reader) as (path, output):
            write_png(fd, width, (0, 0, width, height), output)
            return path
    finally:
        os.close(fd)
        os.close(lock_reader)
