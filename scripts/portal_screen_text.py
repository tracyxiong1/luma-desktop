"""Review a local screen-text request and deliver text under a temporary lease."""
import asyncio
from contextlib import suppress
import fcntl
import json
import os
from pathlib import Path
import socket
import struct

from portal_screenshot import MAX_WINDOW_CHOICES, selection_bounds
from screen_text_worker import MAX_TEXT


SOCKET_NAME = 'screen-text.sock'
LEASE_SECONDS = 60
OCR_TIMEOUT = 8
ROOT = Path(__file__).resolve().parents[1]


def crop_selection(fd, frame_width, rectangle, output):
    x, y, width, height = rectangle
    stride = frame_width * 4
    for row in range(y, y + height):
        line = os.pread(fd, width * 4, row * stride + 4 * x)
        if len(line) != width * 4 or os.write(output, line) != len(line):
            raise OSError('Could not copy selected pixels')
    seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
    fcntl.fcntl(output, fcntl.F_ADD_SEALS, seals)
    os.lseek(output, 0, os.SEEK_SET)


async def recognize(fd, rectangle, *, sparse):
    _, _, width, height = rectangle
    process = await asyncio.create_subprocess_exec(
        '/usr/bin/python3', '-IB', str(ROOT/'scripts/screen_text_worker.py'),
        str(fd), str(width), str(height), str(os.getpid()),
        *(['--sparse'] if sparse else []), stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, pass_fds=(fd,),
        env={'LANG': 'C.UTF-8', 'OMP_THREAD_LIMIT': '1'}, cwd='/',
    )
    try:
        async with asyncio.timeout(OCR_TIMEOUT):
            output = await process.stdout.readexactly(MAX_TEXT + 1)
            raise OSError(f'OCR output exceeds its limit ({len(output)} bytes)')
    except asyncio.IncompleteReadError as ended:
        if await asyncio.wait_for(process.wait(), 1):
            raise OSError('The OCR worker failed')
        return ended.partial.decode('utf-8')
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()


async def send(writer, status, **fields):
    writer.write(json.dumps(dict(status=status, **fields), ensure_ascii=False).encode('utf-8') + b'\n')
    await asyncio.wait_for(writer.drain(), 1)


class ScreenTextService:
    def __init__(self, backend):
        self.backend = backend
        self.capture = backend.screenshot
        self.path = Path(os.environ['XDG_RUNTIME_DIR'])/SOCKET_NAME
        self.server = None
        self.clients = set()

    async def start(self):
        self.server = await asyncio.start_unix_server(self.connect, path=self.path, backlog=4)
        self.path.chmod(0o600)

    def connect(self, reader, writer):
        peer = writer.get_extra_info('socket')
        credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
        pid, uid, _ = struct.unpack('3i', credentials)
        if uid != os.getuid() or len(self.clients) >= 4:
            writer.close()
            return
        task = asyncio.create_task(self.handle(reader, writer, pid))
        self.clients.add(task)
        task.add_done_callback(self.clients.discard)

    async def handle(self, reader, writer, pid):
        request = disconnect = None
        try:
            mode = await asyncio.wait_for(reader.read(1), 1)
            if mode not in (b'T', b'W'):
                return
            request = asyncio.create_task(self.review(writer, pid, mode == b'W'))
            disconnect = asyncio.create_task(reader.read(1))
            done, _ = await asyncio.wait((request, disconnect), return_when=asyncio.FIRST_COMPLETED)
            if request in done:
                request.result()
        except (OSError, TimeoutError):
            pass  # The local requester closed the connection or stopped reading.
        finally:
            tasks = [task for task in (request, disconnect) if task is not None]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            writer.close()

    async def review(self, writer, pid, for_window):
        if self.backend.stopping or self.backend.screenshot_handle is not None:
            await send(writer, 'busy')
            return
        self.backend.screenshot_handle = 'screen-text'
        value = {'sender': None, 'cancelled': False}
        self.backend.active['screen-text'] = value
        self.backend.record()
        try:
            result = await self.read_text(value, pid, for_window)
        except (OSError, TimeoutError, ValueError):
            await send(writer, 'unavailable')
            return
        finally:
            try:
                if (process := value.get('process')) and process.returncode is None:
                    await self.backend.stop_request(value)
            finally:
                self.backend.active.pop('screen-text', None)
                self.backend.screenshot_handle = None
                self.backend.record()
        if result is None:
            await send(writer, 'canceled')
            return
        epoch, text = result
        if not await self.capture.epoch_live(epoch):
            await send(writer, 'revoked')
            return
        await send(writer, 'ready', text=text)
        until = asyncio.get_running_loop().time() + LEASE_SECONDS
        while asyncio.get_running_loop().time() < until:
            await asyncio.sleep(.25)
            if not await self.capture.epoch_live(epoch):
                await send(writer, 'revoked')
                return
        await send(writer, 'expired')

    async def read_text(self, value, pid, for_window):
        request = {'app_id': 'Local session app', 'mode': 'region', 'purpose': 'screen-text', 'requester': pid}
        if for_window:
            consent = dict(request, mode='window-list')
        else:
            consent = request
        epoch, decision = await self.backend.screenshot_ui(value, consent)
        if decision is None:
            return None
        if for_window:
            choice = json.loads(decision)
            if type(choice) is not int or not 0 <= choice < MAX_WINDOW_CHOICES:
                raise OSError('Invalid window choice')
            frame, width, height = await self.capture.capture_frame(epoch, window_index=choice)
            request['window_capture'] = True
            outputs = []
        else:
            if decision != b'approved\n':
                raise OSError('Invalid screen text confirmation')
            frame, width, height, outputs = await self.capture.capture_frame(epoch, include_outputs=True)
        selected = None
        try:
            request['outputs'] = outputs
            _, decision = await self.backend.screenshot_ui(value, request, epoch, (frame, width, height))
            if decision is None:
                return None
            rectangle = selection_bounds(decision, width, height, color=False)
            await self.capture.authorize_selection(epoch)
            selected = os.memfd_create('luma-screen-text-selection', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
            try:
                crop_selection(frame, width, rectangle, selected)
            except BaseException:
                os.close(selected)
                raise
        finally:
            os.close(frame)
        try:
            sparse = rectangle in outputs or rectangle == (0, 0, width, height)
            text = await recognize(selected, rectangle, sparse=sparse)
            return epoch, text
        finally:
            os.close(selected)

    async def close(self):
        self.server.close()
        await self.server.wait_closed()
        tasks = list(self.clients)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.path.unlink(missing_ok=True)
