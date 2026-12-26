"""Review one source and pull real compositor frames on its approved channel."""
from array import array
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import socket
import struct

from portal_screenshot import exchange_frame_request, validate_frame

ROOT = Path(__file__).resolve().parents[1]
CAPTURE_INTERVAL = 1 / 24
REJECTION = 'The compositor rejected the screen sharing request'
MONITOR, WINDOW = 1, 2
SOURCE_REPLY_SIZES = range(10, 24 * 1024 + 9)


class ScreencastCapture:
    def __init__(self, channel):
        self.channel = channel
        self.channel.set_inheritable(False)

    async def exchange(self, message, descriptor=None, **options):
        return await exchange_frame_request(self.channel, message, descriptor, rejection=REJECTION, **options)

    async def review(self, environment, application, source_types=MONITOR):
        """Create a grant only after the trusted screen sharing dialog accepts."""
        process = grant = None
        compositor, prompt = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with compositor, prompt:
            description = await self.exchange(b'P'+bytes([source_types]), compositor.fileno(),
                                              reply_sizes=SOURCE_REPLY_SIZES)
            generation = description[:8]
            compositor.close()
            try:
                env = dict(environment, WAYLAND_SOCKET=str(prompt.fileno()))
                process = await asyncio.create_subprocess_exec(
                    '/usr/bin/setpriv', '--pdeathsig', 'KILL',
                    str(ROOT/'.local/venv/bin/python'), str(ROOT/'scripts/portal_screenshot_ui.py'),
                    env=env, pass_fds=(prompt.fileno(),), stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE)
                prompt.close()
                sources = json.loads(description[8:])
                request = json.dumps(dict(mode='screen-share', app_id=application, sources=sources),
                                     ensure_ascii=False).encode()+b'\n'
                decision, _ = await asyncio.wait_for(process.communicate(request), timeout=90)
                if process.returncode != 0:
                    raise OSError(f'Screen sharing chooser exited with status {process.returncode}')
                if decision == b'canceled\n':
                    return None
                selected = json.loads(decision)
                if type(selected) is not int or not 0 <= selected < len(sources):
                    raise ValueError('The screen sharing chooser returned an invalid source')
                source_type = {'display': MONITOR, 'window': WINDOW}[sources[selected]['kind']]
                lifetime, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                with peer:
                    try:
                        approval = b'A'+generation+bytes([selected])
                        async with asyncio.timeout(2):
                            while (reply := await self.exchange(approval, peer.fileno(), reply_sizes=(1, 24))) == b'W':
                                await asyncio.sleep(.01)
                        width, height, logical_w, logical_h, x, y = struct.unpack('<iiiiii', reply)
                        grant = FrameGrant(self, generation, lifetime, (width, height), (logical_w, logical_h),
                                           (x, y), source_type)
                    except BaseException:
                        lifetime.close()
                        raise
                return grant
            finally:
                if process is not None and process.returncode is None:
                    process.kill()
                    await process.wait()
                if grant is None:
                    with suppress(OSError, TimeoutError):
                        await self.exchange(b'Z'+generation, timeout=.5)


class FrameGrant:
    def __init__(self, capture, generation, lifetime, size, logical_size, position, source_type):
        self.capture = capture
        self.generation = generation
        self.lifetime = lifetime
        self.size = size
        self.logical_size = logical_size
        self.position = position
        self.source_type = source_type
        self.next_frame = 0
        self.in_flight = asyncio.Lock()

    def close(self):
        self.lifetime.close()

    def check_active(self):
        try:
            self.lifetime.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
        except BlockingIOError:
            return
        raise OSError('The screen sharing session is closed')

    async def frame(self):
        """Return one owned sealed frame descriptor. The caller closes it."""
        async with self.in_flight:
            loop = asyncio.get_running_loop()
            if self.next_frame > loop.time():
                await asyncio.sleep(self.next_frame - loop.time())
            self.check_active()
            descriptor = os.memfd_create('luma-screencast', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
            try:
                self.next_frame = loop.time() + CAPTURE_INTERVAL
                async with asyncio.timeout(3):
                    while True:
                        reply = await self.capture.exchange(b'S'+self.generation, descriptor, reply_sizes=(1, 8))
                        if reply != b'W':
                            break
                        await asyncio.sleep(.01)
                width, height = struct.unpack('<II', reply)
                if (width, height) != self.size:
                    raise OSError('The shared source changed size')
                validate_frame(descriptor, width, height)
                os.lseek(descriptor, 0, os.SEEK_SET)
                self.check_active()
            except BaseException:
                os.close(descriptor)
                raise
            return descriptor

    async def publish(self, publisher):
        """Forward complete frames, waiting for the media worker after each transfer."""
        with publisher:
            publisher.setblocking(False)
            while True:
                descriptor = await self.frame()
                try:
                    publisher.sendmsg([b'F'], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array('i', [descriptor]))],
                                      socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL)
                finally:
                    os.close(descriptor)
                if await asyncio.wait_for(asyncio.get_running_loop().sock_recv(publisher, 2), 2) != b'A':
                    raise OSError('The PipeWire publisher stopped receiving frames')
