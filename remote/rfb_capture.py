"""Separate input from the RFB stream of an upstream, view-only capture server."""
from dataclasses import dataclass
import struct

VERSION = b'RFB 003.008\n'
# Private capture offers only None security. The browser is authenticated by
# the gateway before it opens the private RFB socket.
SERVER_PREFIX = VERSION + b'\x01\x01' + bytes(4)
SERVER_HEADER_SIZE = len(SERVER_PREFIX) + 24
MAX_DESKTOP_NAME = 4096
SECONDARY_INPUT = 253
SECONDARY_HEADER = 9  # type and the 64-bit lock generation
FIXED_CLIENT_SIZES = {0: 20, 3: 10, 4: 8, 5: 6, 150: 10, 254: 9, 255: 12}


class CaptureProtocolError(Exception):
    """A fixed close reason without any browser input bytes."""


@dataclass(frozen=True)
class KeyEvent:
    keysym: int
    pressed: bool
    scancode: int | None = None
    secondary_lock_generation: int | None = None


@dataclass(frozen=True)
class PointerEvent:
    mask: int
    x: int
    y: int
    secondary_lock_generation: int | None = None


@dataclass(frozen=True)
class ScrollEvent:
    x: int
    y: int
    dx: int
    dy: int


class CaptureProtocol:
    def __init__(self, max_client_bytes):
        self.max_client_bytes = max_client_bytes
        self._server_header = bytearray()
        self._server_seen = 0
        self._server_init_size = None
        self._client_phase = 0
        self._pending = bytearray()
        self.partial_since = None

    @property
    def pending_bytes(self):
        return len(self._pending)

    def observe_capture(self, data):
        """Track initialization without decoding or buffering framebuffer data."""
        if self._server_init_size is not None and self._server_seen >= self._server_init_size:
            return
        self._server_seen += len(data)
        if self._server_init_size is not None:
            return
        self._server_header.extend(data[:SERVER_HEADER_SIZE - len(self._server_header)])
        seen = min(len(self._server_header), len(SERVER_PREFIX))
        if self._server_header[:seen] != SERVER_PREFIX[:seen]:
            raise CaptureProtocolError('rfb_capture_handshake')
        if len(self._server_header) == SERVER_HEADER_SIZE:
            name_size = struct.unpack_from('!I', self._server_header, SERVER_HEADER_SIZE - 4)[0]
            if name_size > MAX_DESKTOP_NAME:
                raise CaptureProtocolError('rfb_capture_handshake')
            self._server_init_size = SERVER_HEADER_SIZE + name_size
            self._server_header.clear()

    def _client_size(self, start):
        kind = self._pending[start]
        if kind in FIXED_CLIENT_SIZES:
            return FIXED_CLIENT_SIZES[kind]
        available = len(self._pending) - start
        if kind == SECONDARY_INPUT:
            if available <= SECONDARY_HEADER:
                return None
            inner = self._pending[start + SECONDARY_HEADER]
            if inner not in (4, 5, 255):
                raise CaptureProtocolError('rfb_client_message')
            return SECONDARY_HEADER + FIXED_CLIENT_SIZES[inner]
        if kind == 2:
            return 4 + 4 * struct.unpack_from('!H', self._pending, start + 2)[0] if available >= 4 else None
        if kind == 6:
            return 8 + abs(struct.unpack_from('!i', self._pending, start + 4)[0]) if available >= 8 else None
        if kind == 248:
            if available < 9:
                return None
            length = self._pending[start + 8]
            if length > 64:
                raise CaptureProtocolError('rfb_client_message')
            return 9 + length
        # Output changes and clipboard ownership go through Luma's own APIs.
        raise CaptureProtocolError('rfb_client_message')

    def receive_browser(self, data, now):
        """Return bytes for the capture socket and an ordered batch for Luma."""
        if len(self._pending) + len(data) > self.max_client_bytes:
            raise CaptureProtocolError('input_limit')
        self._pending.extend(data)
        forwarded = bytearray()
        events = []
        offset = 0
        steps = ((len(VERSION), len(VERSION), (VERSION,)),
                 (1, len(VERSION) + 2, (b'\x01',)),
                 (1, len(SERVER_PREFIX), (b'\x00', b'\x01')))
        while self._client_phase < len(steps):
            size, seen, allowed = steps[self._client_phase]
            if len(self._pending) - offset < size:
                break
            message = self._pending[offset:offset + size]
            if self._server_seen < seen or message not in allowed:
                raise CaptureProtocolError('rfb_client_handshake')
            self._client_phase += 1
            forwarded.extend(message)
            offset += size
        while self._client_phase == len(steps) and offset < len(self._pending):
            if self._server_init_size is None or self._server_seen < self._server_init_size:
                raise CaptureProtocolError('rfb_client_handshake')
            size = self._client_size(offset)
            if size is None:
                break
            if size > self.max_client_bytes:
                raise CaptureProtocolError('input_limit')
            if offset + size > len(self._pending):
                break
            start = offset
            generation = None
            if self._pending[start] == SECONDARY_INPUT:
                generation = struct.unpack_from('!Q', self._pending, start + 1)[0]
                start += SECONDARY_HEADER
            message = self._pending[start:offset + size]
            kind = message[0]
            if kind == 4:
                down, keysym = struct.unpack_from('!BxxI', message, 1)
                if down not in (0, 1):
                    raise CaptureProtocolError('rfb_client_message')
                events.append(KeyEvent(keysym, bool(down), secondary_lock_generation=generation))
            elif kind == 5:
                events.append(PointerEvent(*struct.unpack_from('!BHH', message, 1), secondary_lock_generation=generation))
            elif kind == 254:
                # Luma-only logical pixels in sixteenths, never sent to the exporter.
                scroll = ScrollEvent(*struct.unpack_from('!HHhh', message, 1))
                if not 0 < max(abs(scroll.dx), abs(scroll.dy)) <= 800:
                    raise CaptureProtocolError('rfb_client_message')
                events.append(scroll)
            elif kind == 255:
                subtype, down, keysym, scancode = struct.unpack_from('!BHII', message, 1)
                if subtype or down not in (0, 1):
                    raise CaptureProtocolError('rfb_client_message')
                events.append(KeyEvent(keysym, bool(down), scancode, generation))
            elif kind != 6:
                forwarded.extend(message)
            offset += size

        if offset:
            del self._pending[:offset]
        if not self._pending:
            self.partial_since = None
        elif offset or self.partial_since is None:
            self.partial_since = now
        return bytes(forwarded), events
