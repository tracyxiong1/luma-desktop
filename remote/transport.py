"""Bounded, deadline-driven transport for the pinned websockify 0.10 adapter.

RFB is a byte stream: dropping individual queued updates would corrupt it.
On expiry we terminate the connection, discard its queues, and let the
gateway release its input lease. Desktop processes have a separate lifetime.
"""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import base64
import fcntl
import os
import re
import secrets
import select
import socket
import struct
import termios
from threading import Event
import time
import zlib

from websockify.websockifyserver import CompatibleWebSocket
from websockify.websocket import WebSocketWantReadError, WebSocketWantWriteError
from rfb_capture import CaptureProtocol, CaptureProtocolError, KeyEvent, PointerEvent, ScrollEvent

LIMITS = {
    'heartbeat_interval_s': 1.0,
    'pong_timeout_s': 3.0,
    'input_age_s': 1.0,
    'output_age_s': 3.0,
    # A browser waking at its 3 s probe deadline needs a dispatch turn
    # and a return trip for the receipt. Keep pong and input limits strict.
    'receipt_timeout_s': 3.5,
    'input_bytes': 64 * 1024,
    'output_bytes': 2 * 1024 * 1024,
    'message_bytes': 64 * 1024,
    'control_frames': 8,
    'queue_chunks': 128,
    'receipt_window_bytes': 256 * 1024,
    'interactive_window_bytes': 512 * 1024,
    'oldest_output_s': 12.0,
}
BROWSER_LIMITS = {
    'connect_timeout_s': 8.0,
    'probe_interval_s': 1.0,
    'base64_probes': True,
    'short_probe_prefix': True,
    'binary_probe_reply': True,
    'probe_timeout_s': 3.0,
    'graphics_timeout_s': 3.0,
    'graphics_progress_limit_s': 12.0,
    'layout_frame_limit_s': 24.0,
    'receipt_window_bytes': LIMITS['receipt_window_bytes'],
    'send_bytes': 64 * 1024,
    'image_cache': 2,
    'image_cache_zlib': True,
    'image_cache_pixel': True,
    'image_cache_pixel_repeat': True,
    'send_age_s': 1.0,
}
CHUNK = 64 * 1024

# Four striped byte translations implement RFC 6455 section 5.3. The tables
# are shared by all connections. Each frame starts with a fresh mask.
_MASK_TABLE = tuple(bytes(i ^ key for i in range(256)) for key in range(256))


class Expired(Exception):
    """A fixed reason code; never includes desktop input or credentials."""


class BoundedWebSocket(CompatibleWebSocket):
    def __init__(self):
        super().__init__()
        self.batch_seat = False
        self.joined_key_messages = 0
        self.joined_wheel_messages = 0
        self.pongs = deque()
        self.expected_pong = None
        self.ping_started = None
        self.pong_count = 0
        self.last_pong = None
        self.last_pong_rtt = 0.0
        self.max_pong_rtt_ms = 0.0
        self.message_started = None
        self.fragment_bytes = 0
        self.fragmenting = False
        self.health_replies = deque()
        self.health_reply_count = 0
        self.binary_probe_reply = False
        self.receipt_window = False
        self.sent_bytes = 0
        self.received_bytes = 0
        self.last_receipt = 0
        self.receipt_count = 0
        self.peer_close_frame = False

    def close_gracefully(self, code, reason, timeout):
        deadline = time.monotonic() + timeout
        try:
            while self.socket is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.settimeout(remaining)
                try:
                    self.shutdown(socket.SHUT_RDWR, code, reason)
                    # Discard application frames while waiting for the peer's close.
                    if self.recvmsg() is None:
                        break
                except (WebSocketWantReadError, WebSocketWantWriteError):
                    continue
        except (Expired, OSError):
            pass
        finally:
            if self.socket is not None:
                self._close()

    def handle_ping(self, data):
        # All writes go through one scheduler. Calling upstream pong() here
        # could interleave it with a partially written binary message.
        if len(self.pongs) >= LIMITS['control_frames']:
            raise Expired('control_limit')
        self.pongs.append(data)

    def handle_pong(self, data):
        if self.expected_pong is not None and data == self.expected_pong:
            self.last_pong = time.monotonic()
            self.last_pong_rtt = self.last_pong - self.ping_started
            self.max_pong_rtt_ms = max(self.max_pong_rtt_ms, self.last_pong_rtt * 1000)
            self.expected_pong = None
            self.pong_count += 1

    def _unmask(self, buf, mask):
        data = bytearray(buf)
        for start, key in enumerate(mask):
            data[start::4] = data[start::4].translate(_MASK_TABLE[key])
        return bytes(data)

    def _decode_hybi(self, buf):
        # Check advertised length before upstream waits for/allocates a full
        # frame. Account fragments when decoding, including still queued ones.
        if buf and self.message_started is None:
            self.message_started = time.monotonic()
        if len(buf) < 2:
            return None
        opcode = buf[0] & 15
        final = bool(buf[0] & 128)
        size = buf[1] & 127
        if buf[0] & 112 or not buf[1] & 128 or opcode not in (0, 1, 2, 8, 9, 10):
            raise Expired('frame_protocol')
        if size == 126:
            if len(buf) < 4:
                return None
            size = struct.unpack('>H', buf[2:4])[0]
            if size < 126:
                raise Expired('frame_protocol')
        elif size == 127:
            if len(buf) < 10:
                return None
            size = struct.unpack('>Q', buf[2:10])[0]
            if size < 65536:
                raise Expired('frame_protocol')
        if opcode == 1:
            # Fixed-length text controls only. Keep accepting legacy hex probes.
            if not final or self.fragmenting or (size not in (24, 34, 44) and not (self.receipt_window and size == 30)):
                raise Expired('health_protocol')
        elif opcode >= 8:
            if not final or size > 125:
                raise Expired('frame_protocol')
        else:
            if (opcode == 0) != self.fragmenting:
                raise Expired('frame_protocol')
            if size + self.fragment_bytes > LIMITS['message_bytes']:
                raise Expired('message_limit')
        frame = super()._decode_hybi(buf)
        if frame:
            if opcode == 8:
                self.peer_close_frame = True
            if opcode in (0, 2):
                self.fragmenting = not final
                self.fragment_bytes = self.fragment_bytes + size if not final else 0
            if not self.fragmenting:
                self.message_started = None
        return frame

    def _batch_seat_frames(self):
        # Only combine complete messages from this read, never wait for more.
        # RFB update requests and viewer receipts can split an already buffered
        # key pair. A separate RPC may delay key-up past the repeat deadline.
        # Keep the RFB bytes in wire order. CaptureProtocol extracts the seat
        # events and forwards each display request to the view-only exporter.
        # A key, control frame, fragment, drag or position change ends a wheel
        # burst. Keep direction changes separate for wheel pacing.
        frames = []
        keys = wheel = updates = 0
        key_frame = None
        point = None
        for frame in self._recv_queue:
            payload = frame['payload']
            count = 0
            pressed = False
            button = None
            if keys and frame['opcode'] == 1:
                # Validated and removed by _recv_frames before RFB dispatch.
                frames.append(frame)
                continue
            if frame['fin'] and frame['opcode'] == 2:
                if len(payload) in (8, 16) and payload[0] == 4 and (len(payload) == 8 or payload[8] == 4):
                    count = len(payload) // 8
                    pressed = payload[1 if count == 1 else 9] != 0
                elif len(payload) == 12 and payload[:2] == b'\xff\x00':
                    count = 1
                    pressed = payload[2:4] != b'\0\0'
                elif keys and len(payload) == 10 and payload[0] == 3:
                    key_frame['payload'] += payload
                    updates += 1
                    continue
                elif len(payload) == 6 and payload[0] == 5:
                    button = payload[1]
            press = button in (8, 16, 32, 64)
            # Leave room for a release instead of ending a full batch with
            # a fresh press. A real hold still dispatches without waiting.
            if count and keys and keys + count + int(pressed) <= 32:
                key_frame['payload'] += payload
                keys += count
                self.joined_key_messages += 1
            elif (0 < wheel < 32
                  and button == (0 if wheel % 2 else frames[-1]['payload'][1])
                  and payload[2:] == point):
                frames[-1]['payload'] += payload
                wheel += 1
                self.joined_wheel_messages += 1
            else:
                frames.append(frame)
                keys = count
                key_frame = frame if keys else None
                wheel = 1 if press else 0
                point = payload[2:] if press else None
        self._recv_queue = frames
        return updates

    def _recv_frames(self):
        result = super()._recv_frames()
        updates = 0
        if self.batch_seat and len(self._recv_queue) > 1:
            updates = self._batch_seat_frames()
        # Even coalesced display requests count against the original cap.
        if len(self._recv_queue) + updates > 64:
            raise Expired('frame_queue_limit')
        frames = []
        for frame in self._recv_queue:
            if frame['opcode'] != 1:
                frames.append(frame)
                continue
            payload = frame['payload']
            if self.receipt_window and re.fullmatch(b'luma-received:[0-9a-f]{16}', payload):
                received = int(payload[14:], 16)
                if not self.received_bytes < received <= self.sent_bytes:
                    raise Expired('receipt_protocol')
                self.received_bytes = received
                self.last_receipt = time.monotonic()
                self.receipt_count += 1
                continue
            # A 16-byte nonce uses 22 unpadded Base64 characters. The final
            # character carries two bits and its four unused bits must be zero.
            if not re.fullmatch(b'luma-health:[0-9a-f]{32}|(?:luma-health|h):[A-Za-z0-9+/]{21}[AQgw]', payload):
                raise Expired('health_protocol')
            if len(self.health_replies) >= LIMITS['control_frames']:
                raise Expired('health_limit')
            self.health_replies.append((frame['payload'], time.monotonic()))
        self._recv_queue = frames
        return result

    def send_health(self, data):
        # Same partial-write contract as upstream sendmsg()/ping(). All of
        # them run through proxy's one pending frame, so bytes cannot interleave.
        if self._previous_sendmsg is not None:
            if self._previous_sendmsg != data:
                raise ValueError('Changed pending health reply')
            self._flush()
            self._previous_sendmsg = None
            return
        try:
            # _recv_frames already checked canonical unpadded Base64. Keep
            # the original text for the queue and for partial write retries.
            if self.binary_probe_reply and len(data) == 24 and data.startswith(b'h:'):
                self._sendmsg(2, b'\x42' + base64.b64decode(data[2:] + b'==', validate=True))
            else:
                self._sendmsg(1, data)
        except WebSocketWantWriteError:
            self._previous_sendmsg = data
            raise


def is_key_release(data):
    # noVNC flushes one standard or extended RFB key message per key event.
    return ((len(data) == 8 and data[:2] == b'\x04\0') or
            (len(data) == 12 and data[:4] == b'\xff\0\0\0'))


INTERACTIVE_CHUNK = 16 * 1024
INITIAL_WINDOW = 64 * 1024
# At least one immediate browser receipt per full window, even while the
# viewer's timer is throttled in the background.
RECORDING_WINDOW = 32 * 1024
RECORDING_BLOCK = 4096
RECORDING_BYTES_PER_SECOND = 240_000


def next_credit(credit, elapsed, *, microphone=False, recent_drain=0.0):
    """Limit in-flight bytes using the last busy window's receipt time."""
    # Desktop bytes and microphone ACKs share the downlink. A busy window
    # taking five 40 ms capture intervals leaves one of six credits spare.
    # Back off one chunk, or halve after the full window. Keep at least
    # the browser's 32 KiB receipt threshold, and probe growth on fast ACKs.
    if microphone:
        if elapsed > .20:
            return max(RECORDING_WINDOW, credit // 2 if elapsed > .24 else credit - 16 * 1024)
        # When paced, the last part of a slow window can appear fast.
        # Require the preceding sample, if any, to agree before growth.
        if credit < INITIAL_WINDOW and max(elapsed, recent_drain) >= .11:
            return credit
    elif credit < INITIAL_WINDOW:
        return INITIAL_WINDOW
    if elapsed > .30:
        return max(INITIAL_WINDOW, credit // 2)
    # Cover delayed receipts on moderate links without allowing the
    # high-throughput growth policy until a window drains in 150 ms.
    if credit < 96 * 1024 and elapsed < .235:
        return min(96 * 1024, credit + 16 * 1024)
    if credit < LIMITS['receipt_window_bytes']:
        if elapsed < .15:
            return min(LIMITS['receipt_window_bytes'], credit + 16 * 1024)
    elif elapsed < .21:
        # A 30 Mbps path at 90 ms RTT needs about 338 kB in flight.
        # Keep the unsent queue bounded independently of this credit.
        return min(LIMITS['interactive_window_bytes'], credit + 32 * 1024)
    return credit


class DesktopWindow:
    """Per-viewer receipts and pacing for the interactive byte stream."""

    def __init__(self, *, pace_first=False):
        self.pace_first = pace_first
        self.credit = INITIAL_WINDOW
        self.sample = None
        self.recording = False
        self.last_drain = 0.0
        self.next_write = 0.0

    def observe(self, now, received, recording):
        if recording != self.recording:
            # A pending receipt describes the previous media load. Give the
            # first microphone ACK room without waiting for another window.
            self.recording = recording
            self.credit = RECORDING_WINDOW if recording else max(self.credit, INITIAL_WINDOW)
            self.next_write = 0.0
            self.sample = None
        if self.sample and received >= self.sample[0]:
            elapsed = now - self.sample[1]
            self.credit = next_credit(self.credit, elapsed, microphone=recording, recent_drain=self.last_drain)
            self.last_drain = elapsed
            self.pace_first = False
            self.sample = None

    @property
    def paced(self):
        # At 2 Mbps, a 32 KiB write can queue an audio ACK for 131 ms.
        # On a long link even the first burst can exhaust six audio credits.
        return (self.recording and self.credit == RECORDING_WINDOW
                and (self.pace_first or self.last_drain >= .16))

    def sent(self, now, sent, unconfirmed, wire_size):
        if self.paced:
            self.next_write = now + wire_size / RECORDING_BYTES_PER_SECOND
        # A fast link may never fill a paced window. Let the first receipt
        # override the RTT estimate even for a single small write.
        if self.sample is None and (self.pace_first or unconfirmed >= self.credit * 3 // 4):
            self.sample = (sent, now)


def _dimension_gap(data, left, scan):
    # Baseline JPEG stores height and width after the SOF precision.
    if scan >= left + 2 * 128 + 4:
        frame = data.find(b'\xff\xc0', left + 3, scan)
        if frame + 5 - left >= 128 and scan - (frame + 9) >= 128:
            return frame + 5
    return None


def _strip_prefix(data, gap, scan, end):
    # A thin scroll strip often starts with the same icon and label
    # even when the row number changes. Leave at least 128 bytes behind.
    if (gap is not None and end - scan >= 640
            and 0 < int.from_bytes(data[gap:gap+2], 'big') <= 48
            and int.from_bytes(data[gap+2:gap+4], 'big') >= 256):
        return scan + 512
    return None


def _strip_edges(data, prefix, end, available):
    # Variable-length filename data shifts the metadata columns within
    # each JPEG scan. Use stuffed bytes as landmarks, never as proof of
    # equality. Bound dictionary churn and leave a legal final block.
    edges = [prefix]
    for _ in range(min(5, available)):
        marker = data.find(b'\xff\x00', edges[-1] + 256, end - 126)
        if marker < 0:
            break
        edges.append(marker)
    edges.append(end)
    return edges


def image_chunks(data, limit, cache):
    """Split a read of up to twice the message limit into at most three parts."""
    if len(data) <= limit:
        return (data,)
    # Keep a complete JPEG in the second message when it straddles the
    # normal cut. Markers select boundaries only, never prove equality.
    left = data.rfind(b'\xff\xd8\xff', 0, limit)
    if left >= 256:
        end = data.find(b'\xff\xd9', left + 3, left + limit)
        scan = data.find(b'\xff\xda', left + 3, end if end >= 0 else left + limit)
        known_image = end >= limit - 1 and (data[left:end+2] in cache.index or
            (scan >= left + 256 and data[scan:end+2] in cache.index))
        if not known_image and end >= limit - 1 and cache.version >= 2:
            prefix = _strip_prefix(data, _dimension_gap(data, left, scan), scan, end+2)
            if prefix is not None and data[scan:prefix] in cache.index:
                edges = _strip_edges(data, prefix, end+2, 5)
                known_image = data[prefix:end+2] in cache.index or all(
                    data[a:b] in cache.index for a, b in zip(edges, edges[1:]))
        # If the cut splits the tables or the scan marker, even a partial
        # image can reuse a cached header. Never wait for the next read.
        known_header = False
        if scan >= left + 256 and scan + 2 > limit:
            gap = _dimension_gap(data, left, scan) if cache.version >= 2 else None
            if gap is None:
                known_header = data[left:scan] in cache.index
            else:
                known_header = data[left:gap] in cache.index and data[gap+4:scan] in cache.index
        if known_image or known_header:
            if len(data) <= left + limit:
                return data[:left], data[left:]
            return data[:left], data[left:left+limit], data[left+limit:]
    return data[:limit], data[limit:]


class ImageCache:
    """Connection-local FIFO. Markers choose boundaries, never establish equality."""
    # One rectangle at (0,0), 1×1. Keep the encoding byte and all four
    # following bytes literal. This is a byte substitution, even if a read
    # happens to match inside a larger RFB update.
    PIXEL_PREFIX = bytes.fromhex('00000001 00000000 00010001 000000')

    def __init__(self, version=1, *, pixel=0):
        self.pixel = pixel if version == 3 and pixel in (1, 2) else 0
        self.last_pixel = None
        self.pixel_saved = 0
        self.version = version
        self.compress = version == 3
        self.slots = [None] * 512
        self.index = {}
        self.cursor = 0
        self.saved = 0

    def encode(self, data):
        if self.pixel and len(data) == 20 and data.startswith(self.PIXEL_PREFIX):
            # Compared with a literal cache packet we also save its one-byte tag.
            tail = data[len(self.PIXEL_PREFIX):]
            # Mode 2 remembers only the last explicit pixel on this connection.
            # Compare every literal byte, including the encoding and padding.
            if self.pixel == 2 and tail == self.last_pixel:
                packet = b'\x41'
            else:
                packet = b'\x40' + tail
                if self.pixel == 2:
                    self.last_pixel = tail
            self.pixel_saved += len(data) + 1 - len(packet)
            self.saved += len(data) - len(packet)
            return packet
        # Commands carry a literal prefix length and either a new block
        # length or a high-bit reference. The final literal tail is implicit.
        webp = data.find(b'RIFF') if b'WEBPVP8L' in data else -1
        if webp < 0 and b'\xff\xd8\xff' not in data:
            self.saved -= 1
            return b'\x00' + data
        commands = bytearray()
        literals = bytearray()
        start = pos = 0
        while len(commands) < 128:
            # Lossless WebP tiles can recur after returning to a Dock icon.
            # Cache only complete blocks in this message. Never buffer a
            # partial image or interpret JPEG markers inside a matched tile.
            if 0 <= webp < pos:
                webp = data.find(b'RIFF', pos)
            left = data.find(b'\xff\xd8\xff', pos, webp if webp >= 0 else len(data))
            if webp >= 0 and left < 0:
                left = webp
                pos = left + 4
                if data[left+8:left+16] != b'WEBPVP8L':
                    continue
                size = 8 + int.from_bytes(data[left+4:left+8], 'little')
                if size < 256 or left + size > len(data):
                    continue
                pos = left + size
                edges = (pos,)
                gap = None
            else:
                if left < 0:
                    break
                end = data.find(b'\xff\xd9', left + 3)
                # A scan can continue into the next transport message. Reuse
                # the complete header now and pass the partial scan literally.
                pos = end + 2 if end >= 0 else len(data)
                if pos - left < 256:
                    continue
                # Tight JPEGs often share tables even when all scan data changes.
                # Split only when both blocks fit the existing wire format.
                scan = data.find(b'\xff\xda', left + 3, pos)
                if end < 0:
                    if scan < left + 256:
                        break
                    edges = (scan,)
                elif len(commands) <= 120 and left + 256 <= scan <= pos - 256:
                    edges = (scan, pos)
                else:
                    edges = (pos,)
                # Keep dimensions literal so tables survive changing tile sizes.
                gap = None
                if self.version >= 2 and len(commands) <= 128 - 3 * 4:
                    gap = _dimension_gap(data, left, scan)
                    if gap is not None:
                        edges = (gap, scan, pos) if end >= 0 and pos - scan >= 128 else (gap, scan)
                        if len(edges) == 3 and len(commands) <= 112:
                            prefix = _strip_prefix(data, gap, scan, pos)
                            if prefix is not None:
                                # A fresh thumbnail often repeats as a whole.
                                # Keep it in two slots until a familiar prefix
                                # has a new suffix, as in changing file columns.
                                if data[scan:prefix] in self.index and data[prefix:pos] not in self.index:
                                    spare = (112 - len(commands)) // 4
                                    edges = (gap, scan, *_strip_edges(data, prefix, pos, spare))
                                else:
                                    edges = (gap, scan, prefix, pos)
            for edge in edges:
                if left == gap:
                    left += 4
                block = data[left:edge]
                slot = self.index.get(block)
                literals.extend(data[start:left])
                if slot is None:
                    slot = self.cursor
                    self.index.pop(self.slots[slot], None)
                    self.slots[slot] = block
                    self.index[block] = slot
                    self.cursor = (slot + 1) % len(self.slots)
                    commands.extend(struct.pack('!HH', left - start, len(block)))
                    literals.extend(block)
                else:
                    commands.extend(struct.pack('!HH', left - start, 0x8000 | slot))
                start = left = edge
        literals.extend(data[start:])
        encoded = bytes([len(commands) // 4]) + commands + literals
        # Independent streams keep the viewer's memory bounded. Avoid the
        # CPU cost for small packets and raw lossless updates.
        if self.compress and len(encoded) >= 1024 and commands:
            packed = zlib.compress(encoded, 1)
            if len(packed) + 64 < len(encoded):
                encoded = b'\x80' + packed
        self.saved += len(data) - len(encoded)
        return encoded


class InputActivity:
    """Distinguish controller input from viewer cleanup across RFB batches."""

    def __init__(self):
        self.cleanup = False
        self.pointer = None

    def observe(self, events):
        active = False
        for event in events:
            if isinstance(event, KeyEvent):
                # F22 cancels a drag, F23 is the exporter fence, and F24
                # brackets synthetic key and button releases on focus loss.
                if event.keysym == 0xffd5:
                    self.cleanup = event.pressed
                elif not self.cleanup and event.keysym not in (0, 0xffd3, 0xffd4):
                    active = True
            elif isinstance(event, PointerEvent):
                if not self.cleanup and event != self.pointer:
                    active = True
                self.pointer = event
            elif not self.cleanup and isinstance(event, ScrollEvent):
                active = True
        return active


# A busy client can merge opposite wheel notches into a zero delta before
# committing a frame. After sustained motion leave two display refreshes
# plus scheduling slack between opposite detents. Never pace a first step,
# a continuing scroll, a drag, a target change or a high-resolution gesture.
REVERSAL_GAP_S = .040


@dataclass
class WheelRun:
    point: tuple[int, int]
    direction: int
    count: int
    acknowledged: float


def wheel_run(events, previous):
    """Return the next run and minimum wait. Preserve mixed RPCs as sent."""
    first = events[0]
    if not isinstance(first, PointerEvent):
        return None, 0
    point = first.x, first.y
    direction = count = 0
    for event in events:
        if not isinstance(event, PointerEvent) or (event.x, event.y) != point:
            return None, 0
        if not event.mask:
            continue
        if event.mask not in (8, 16, 32, 64) or (direction and event.mask != direction):
            return None, 0
        direction = event.mask
        count += 1
    if not count:
        # A release may be in a separate WebSocket read.
        return (previous if previous and previous.point == point else None), 0
    now = time.monotonic()
    delay = 0
    if previous and previous.point == point:
        elapsed = now - previous.acknowledged
        if elapsed < .120 and previous.direction == direction:
            count += previous.count
        elif previous.count >= 2 and (previous.direction | direction) in (8 | 16, 32 | 64):
            delay = max(0, REVERSAL_GAP_S - elapsed)
    return WheelRun(point, direction, count, now), delay


class SeatDelivery:
    """Allow graphics to drain while a scroll RPC waits for the same seat."""

    def __init__(self, deliver, cancelled, trace):
        self.deliver = deliver
        self.cancelled = cancelled
        self.trace = trace
        self.worker = self.signal = self.pending = None
        self.queued = deque()
        self.last_wheel = None
        self.stopped = Event()

    @staticmethod
    def _scroll_batch(events):
        first = events[0]
        if not isinstance(first, (PointerEvent, ScrollEvent)):
            return None
        point = first.x, first.y
        # Do not rejoin reverse notches behind an outstanding seat RPC.
        if isinstance(first, ScrollEvent):
            if all(isinstance(e, ScrollEvent) and (e.x, e.y) == point for e in events):
                return point, None
        elif first.mask in (0, 8, 16, 32, 64) and all(
                isinstance(e, PointerEvent) and e.mask in (0, first.mask) and (e.x, e.y) == point
                for e in events):
            return point, first.mask
        return None

    def can_read(self):
        # During a wheel RPC continue consuming receipts. Stop at the
        # first boundary or full batch. Keep at most one following message.
        return (not self.queued or (len(self.queued) == 1 and self.queued[0][2] is not None
                                    and len(self.queued[0][0]) < 32))

    def _call(self, events, received=None):
        # Only wheel calls use the worker. It may wait briefly while the
        # main transport keeps draining graphics, health and receipts.
        group, delay = wheel_run(events, self.last_wheel)
        if delay and self.stopped.wait(delay):
            return
        if received is not None and time.monotonic() - received >= LIMITS['input_age_s']:
            raise Expired('input_timeout')
        if self.cancelled():
            raise Expired('client_disconnect')
        if self.trace is not None:
            started = time.monotonic_ns() // 1000
        self.deliver(events)
        if group and group is not self.last_wheel:
            group.acknowledged = time.monotonic()
        self.last_wheel = group
        if self.trace is not None:
            self.trace.seat_reply(started, len(events))

    def send(self, events, received=None):
        if self.pending is not None:
            point = self._scroll_batch(events)
            if (self.queued and point is not None and point == self.queued[0][2]
                    and len(self.queued[0][0]) + len(events) <= 32):
                self.queued[0][0].extend(events)
            else:
                self.queued.append((events, time.monotonic(), point))
            return
        if not any(isinstance(e, ScrollEvent) or (isinstance(e, PointerEvent) and e.mask & 0x78)
                   for e in events):
            self._call(events)
            return
        # No work queues on the worker. Use a pollable completion so neither
        # idle nor a blocked frame requires a timer to resume input.
        if self.worker is None:
            self.signal = os.eventfd(0, os.EFD_CLOEXEC | os.EFD_NONBLOCK)
            self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='wheel')
        assert self.pending is None
        if received is None:
            received = time.monotonic()
        self.pending = self.worker.submit(self._call, events, received)
        self.pending.add_done_callback(lambda _: os.eventfd_write(self.signal, 1))

    def finish(self):
        os.eventfd_read(self.signal)
        # A failed Future keeps its exception traceback. Do not leave a
        # reference to that Future in the frame that retrieves its result.
        try:
            self.pending.result()
        finally:
            self.pending = None
        while self.queued and self.pending is None:
            events, started, _ = self.queued.popleft()
            if time.monotonic() - started >= LIMITS['input_age_s']:
                raise Expired('input_timeout')
            self.send(events, started)

    def close(self):
        # The owner RPC has its own deadline. Join before retiring its lease.
        self.stopped.set()
        if self.worker is not None:
            self.worker.shutdown()
        # A disconnect may skip finish(). Release the completion callback
        # and queued events only once the worker can no longer signal.
        self.pending = None
        self.queued.clear()
        if self.signal is not None:
            os.close(self.signal)


class DeliveryTrace:
    """Bounded metadata for one private diagnostic connection, without message contents."""

    # Two marks per chunk plus splits and startup traffic. With 100 clicks
    # and animated background windows Firefox exceeded 16,384 marks.
    LIMIT = 65536
    SEAT_LIMIT = 16384

    def __init__(self):
        self.events = []
        self.seat = []
        self.unconfirmed = []
        self.truncated = False

    def mark(self, kind, size, payload=None, *, unconfirmed=None):
        if len(self.events) >= self.LIMIT:
            self.truncated = True
            return
        # size counts reconstructed RFB bytes. A data frame's WebSocket
        # payload can be shorter after image reuse, or longer on a cache miss.
        self.events.append((kind, time.monotonic_ns() // 1000, time.thread_time_ns() // 1000, size, payload))
        if unconfirmed is not None:
            # Parallel to 'sent' marks only. Keep the original event tuples
            # readable by diagnostic tools from earlier desktop versions.
            self.unconfirmed.append(unconfirmed)

    def seat_reply(self, start_us, count):
        if len(self.seat) >= self.SEAT_LIMIT:
            self.truncated = True
            return
        self.seat.append((start_us, time.monotonic_ns() // 1000, count))


def proxy(websocket, target, cancelled=lambda: False, *, receipts=False, interactive=False, capture_input=None,
          image_cache=0, image_cache_pixel=0, delivery=None, microphone_active=lambda: False, activity=None,
          idle_wake=None, binary_probe_reply=False):
    """Run one connection. Caller owns socket closure and input release."""
    incoming, outgoing = deque(), deque()
    input_size = output_size = 0
    pending = None
    pending_ping = None
    last_empty = False
    started = time.monotonic()
    next_ping = started + LIMITS['heartbeat_interval_s']
    websocket.receipt_window = receipts
    output_budget = LIMITS['receipt_window_bytes'] if receipts else LIMITS['output_bytes']
    # Start small enough for probes to pass on a constrained connection.
    # Grow only after a busy window drains promptly. Control frames never
    # wait for credit and the byte stream is never discarded or reordered.
    adaptive = interactive and receipts
    websocket.binary_probe_reply = binary_probe_reply is True and adaptive and image_cache == 3
    images = ImageCache(image_cache, pixel=image_cache_pixel) if adaptive and image_cache else None
    window = DesktopWindow() if adaptive else None
    chunk = INTERACTIVE_CHUNK if adaptive else CHUNK
    block_size = 0
    seat = SeatDelivery(capture_input, cancelled, delivery) if capture_input is not None else None
    websocket.batch_seat = seat is not None
    observer = InputActivity() if activity is not None else None
    capture = CaptureProtocol(LIMITS['input_bytes']) if seat is not None or observer is not None else None
    # Attribute a write timeout to the current queue head only. Never log
    # message bodies or start a per-event timer when the queue is empty.
    last_write = 'not_attempted'
    seat_dispatch_s = 0.0
    watch_key_releases = seat is None and receipts and target.family == socket.AF_UNIX
    forwarded_release_waiting = False
    stats = {'reason': 'closed', 'peak_input_bytes': 0, 'peak_output_bytes': 0,
             'peak_input_chunks': 0, 'peak_output_chunks': 0, 'peak_unconfirmed_bytes': 0}
    websocket.setblocking(False)
    target.setblocking(False)
    # Kernel socket buffers are separate from the application queue budgets.
    for connection in (websocket, target):
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, CHUNK)
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, CHUNK)

    def check_deadlines(now):
        if cancelled():
            raise Expired('client_disconnect')
        if websocket.expected_pong is not None and now - websocket.ping_started >= LIMITS['pong_timeout_s']:
            raise Expired('pong_timeout')
        if incoming and now - incoming[0][1] >= LIMITS['input_age_s']:
            stats.update(input_timeout_phase='target_write', queued_output_bytes=output_size,
                         queued_output_chunks=len(outgoing),
                         input_queue=dict(chunks=len(incoming), bytes=input_size,
                                          age_ms=round((now - incoming[0][1]) * 1000, 3),
                                          last_write=last_write,
                                          seat_pending=seat is not None and seat.pending is not None,
                                          seat_dispatch_ms=round(seat_dispatch_s * 1000, 3)))
            raise Expired('input_timeout')
        if seat is not None and seat.queued and now - seat.queued[0][1] >= LIMITS['input_age_s']:
            stats['input_timeout_phase'] = 'seat'
            raise Expired('input_timeout')
        if (capture is not None and capture.partial_since is not None
                and now - capture.partial_since >= LIMITS['input_age_s']):
            stats['input_timeout_phase'] = 'partial_message'
            raise Expired('input_timeout')
        if receipts:
            # Only a responsive socket can be waiting for browser dispatch.
            live_socket = (websocket.last_pong is not None and
                           now - websocket.last_pong < 2 * LIMITS['heartbeat_interval_s'])
            receipt_limit = LIMITS['receipt_timeout_s'] if live_socket else LIMITS['output_age_s']
            if ((outgoing or websocket.sent_bytes > websocket.received_bytes)
                    and now - websocket.last_receipt >= receipt_limit):
                stats['output_timeout_phase'] = 'receipt'
                raise Expired('output_timeout')
            if outgoing and now - outgoing[0][1] >= LIMITS['oldest_output_s']:
                stats['output_timeout_phase'] = 'queue'
                raise Expired('output_timeout')
        elif outgoing and now - outgoing[0][1] >= LIMITS['output_age_s']:
            stats['output_timeout_phase'] = 'queue'
            raise Expired('output_timeout')
        if websocket.message_started is not None and now - websocket.message_started >= LIMITS['input_age_s']:
            raise Expired('message_timeout')
        if websocket.health_replies and now - websocket.health_replies[0][1] >= BROWSER_LIMITS['probe_timeout_s']:
            raise Expired('health_timeout')

    try:
        while True:
            now = time.monotonic()
            check_deadlines(now)
            recording = receipts and microphone_active()
            # Ordinary RFB also shares the downlink with microphone ACKs.
            # Restore its fixed budget immediately after recording ends.
            if not adaptive and recording != (window is not None):
                # The most recent completed heartbeat is a hint only until
                # a recording receipt provides the actual drain time.
                slow = (websocket.last_pong is not None
                        and now - websocket.last_pong < 2 * LIMITS['heartbeat_interval_s']
                        and websocket.last_pong_rtt >= .11)
                window = DesktopWindow(pace_first=slow) if recording else None
            if window:
                window.observe(now, websocket.received_bytes, recording)
                if not adaptive:
                    window.credit = min(window.credit, output_budget)
                if images and images.version == 3:
                    images.compress = window.credit <= INITIAL_WINDOW
            if websocket.expected_pong is None and pending_ping is None and now >= next_ping:
                pending_ping = secrets.token_bytes(16)
                websocket.expected_pong = pending_ping
                websocket.ping_started = now
                next_ping = now + LIMITS['heartbeat_interval_s']
            timeout = .05
            if pending is None:
                if pending_ping is not None:
                    pending = ('ping', pending_ping)
                elif websocket.pongs:
                    pending = ('pong', websocket.pongs[0])
                elif websocket.health_replies:
                    pending = ('health', websocket.health_replies[0][0])
                elif outgoing:
                    block = outgoing[0][0]
                    paced = window and window.paced
                    if paced:
                        block = block[:RECORDING_BLOCK]
                    elif window and not adaptive and window.credit < output_budget:
                        # A queued 64 KiB read cannot fit a 32 KiB window.
                        # Never resize an already pending WebSocket write.
                        block = block[:INTERACTIVE_CHUNK]
                    credit = window.credit if window else LIMITS['receipt_window_bytes']
                    if not receipts or websocket.sent_bytes - websocket.received_bytes + len(block) <= credit:
                        if paced and now < window.next_write:
                            # Control frames, input and deadlines remain live.
                            timeout = min(timeout, window.next_write - now)
                        else:
                            block_size = len(block)
                            pending = ('data', images.encode(block) if images else block)
            waiting = seat is not None and seat.pending is not None
            read_browser = not waiting or (not incoming and seat.can_read())
            reads = [seat.signal] if waiting else []
            if read_browser:
                reads.append(websocket)
            output_limit = output_budget
            if forwarded_release_waiting:
                forwarded_release_waiting = fcntl.ioctl(target, termios.TIOCOUTQ, bytes(4)) != bytes(4)
            if watch_key_releases and output_size >= output_budget:
                # The exporter uses the same thread for socket output and input
                # dispatch. Allow extra read-ahead while a key release waits
                # in the gateway or remains unread in the Unix socket.
                if forwarded_release_waiting or any(release for _, _, release in incoming):
                    output_limit = LIMITS['output_bytes']
            # In control mode actual seat events bypass this socket. A
            # synchronous capture can block writing a large frame and stop
            # reading RFB requests when browser receipts slow down. Drain
            # within the existing hard cap, without extending input age or
            # increasing the viewer's unacknowledged byte window.
            if (adaptive and seat is not None and incoming and
                    now - incoming[0][1] >= LIMITS['input_age_s'] / 4):
                output_limit = LIMITS['output_bytes']
            if output_size < output_limit and len(outgoing) < LIMITS['queue_chunks']:
                reads.append(target)
            writes = ([websocket] if pending else []) + ([target] if incoming and not waiting else [])
            buffered = read_browser and websocket.pending()
            # After one empty poll, a fully drained session needs only the
            # heartbeat. Owner/stop/media transitions signal the same wait.
            # An idle logout can expire before that heartbeat. Keep its
            # original poll cadence whenever activity is being observed.
            drained = (last_empty and idle_wake is not None and activity is None
                       and not buffered and not recording and not incoming and not outgoing
                       and pending is None and not waiting
                       and not forwarded_release_waiting and not (seat and seat.queued)
                       and (capture is None or capture.partial_since is None)
                       and websocket.message_started is None and websocket.expected_pong is None
                       and websocket.last_pong is not None and websocket.sent_bytes == websocket.received_bytes)
            if drained:
                reads.append(idle_wake)
                timeout = max(0, next_ping - time.monotonic())
            readable, writable, _ = select.select(reads, writes, [], 0 if buffered else timeout)
            last_empty = not (readable or writable or buffered)
            if last_empty:
                # The top of the loop checks every deadline before doing work.
                continue
            check_deadlines(time.monotonic())
            if drained and idle_wake in readable:
                os.eventfd_read(idle_wake)
                # Recheck microphone pacing and any concurrent cancellation.
                continue

            if waiting and seat.signal in readable:
                if incoming:
                    dispatch_started = time.monotonic()
                seat.finish()
                if incoming:
                    seat_dispatch_s += time.monotonic() - dispatch_started
            first_capture_write = False
            if websocket in readable or buffered:
                try:
                    data = websocket.recvmsg()
                    if data is None:
                        raise Expired('peer_closed')
                    if data and capture is not None:
                        buffered = input_size + capture.pending_bytes + len(data)
                        if buffered > LIMITS['input_bytes']:
                            raise Expired('input_limit')
                        stats['peak_input_bytes'] = max(stats['peak_input_bytes'], buffered)
                        forwarded, events = capture.receive_browser(data, time.monotonic())
                        # Legacy X11 delivers the original stream directly. Parse
                        # it only when observing activity, without stripping keys.
                        if seat is not None:
                            data = forwarded
                            # Reject oversized batches before crediting activity.
                            if len(events) > 64:
                                raise Expired('remote_seat_batch_limit')
                        if events and observer is not None and observer.observe(events) and not activity():
                            raise Expired('idle_timeout')
                        if events and seat is not None:
                            dispatch_started = time.monotonic()
                            check_deadlines(dispatch_started)
                            seat.send(events)
                            if incoming:
                                seat_dispatch_s += time.monotonic() - dispatch_started
                            if all(isinstance(e, KeyEvent) for e in events):
                                stats['peak_key_batch'] = max(stats.get('peak_key_batch', 0), len(events))
                                stats['key_batches'] = stats.get('key_batches', 0) + 1
                    if data:
                        if input_size + len(data) > LIMITS['input_bytes'] or len(incoming) >= LIMITS['queue_chunks']:
                            raise Expired('input_limit')
                        # A later key RPC can block the next select turn. Give
                        # the first display request one nonblocking write now,
                        # without overtaking older bytes or a pending wheel.
                        first_capture_write = seat is not None and seat.pending is None and not incoming
                        incoming.append((data, time.monotonic(), watch_key_releases and is_key_release(data)))
                        input_size += len(data)
                        stats['peak_input_bytes'] = max(stats['peak_input_bytes'], input_size)
                        stats['peak_input_chunks'] = max(stats['peak_input_chunks'], len(incoming))
                except WebSocketWantReadError:
                    pass
                except WebSocketWantWriteError:
                    # Only upstream's close path writes from recvmsg(). Do not
                    # wait for a dead peer to accept its close acknowledgement.
                    raise Expired('peer_closed') from None
                if websocket._received_close or websocket._sent_close:
                    raise Expired('peer_closed')
            check_deadlines(time.monotonic())

            if target in writable or first_capture_write:
                data, received, release = incoming[0]
                try:
                    sent = target.send(data)
                    if not sent:
                        raise Expired('target_closed')
                    input_size -= sent
                    if release:
                        forwarded_release_waiting = True
                    if sent == len(data):
                        incoming.popleft()
                        last_write = 'not_attempted'
                        seat_dispatch_s = 0.0
                    else:
                        incoming[0] = (data[sent:], received, release)
                        last_write = 'partial'
                except BlockingIOError:
                    last_write = 'would_block'
            if websocket in writable:
                kind, data = pending
                try:
                    {'data': websocket.sendmsg, 'ping': websocket.ping, 'pong': websocket.pong,
                     'health': websocket.send_health}[kind](data)
                    if kind == 'data':
                        # Consume the exact plaintext prefix only after any
                        # partial write retries, even across a recording change.
                        size = block_size
                        original, queued_at = outgoing[0]
                        if len(original) == size:
                            outgoing.popleft()
                        else:
                            outgoing[0] = (original[size:], queued_at)
                        output_size -= size
                        if receipts:
                            websocket.sent_bytes += size
                            pending_bytes = websocket.sent_bytes - websocket.received_bytes
                            if window:
                                window.sent(time.monotonic(), websocket.sent_bytes, pending_bytes, len(data))
                            stats['peak_unconfirmed_bytes'] = max(stats['peak_unconfirmed_bytes'], pending_bytes)
                        if delivery is not None:
                            # Count the write once, after any partial WebSocket retries.
                            delivery.mark('sent', size, len(data), unconfirmed=pending_bytes if receipts else None)
                    elif kind == 'ping':
                        pending_ping = None
                    elif kind == 'health':
                        websocket.health_replies.popleft()
                        websocket.health_reply_count += 1
                    else:
                        websocket.pongs.popleft()
                    pending = None
                except WebSocketWantWriteError:
                    pass
            if target in readable:
                try:
                    # A nonblocking read can already contain both halves
                    # of an image. Reserve room for the worst split first.
                    pair = images and len(outgoing) + 3 <= LIMITS['queue_chunks']
                    data = target.recv(min(2 * chunk if pair else chunk, output_limit - output_size))
                    if not data:
                        raise Expired('target_closed')
                    if delivery is not None:
                        delivery.mark('read', len(data))
                    if capture is not None:
                        capture.observe_capture(data)
                    now = time.monotonic()
                    if receipts and not outgoing and websocket.sent_bytes == websocket.received_bytes:
                        websocket.last_receipt = now
                    # Short reads can exhaust the slot budget well before
                    # the byte limit and deadlock a synchronous frame writer.
                    # Never touch the head: it may already be encoded for a
                    # partial WebSocket write. Keep the oldest byte's age.
                    if len(data) > chunk:
                        blocks = image_chunks(data, chunk, images)
                        if len(blocks[0]) < chunk:
                            stats['aligned_images'] = stats.get('aligned_images', 0) + 1
                        outgoing.extend((block, now) for block in blocks)
                    elif adaptive and seat is not None and len(outgoing) > 1 and len(outgoing[-1][0]) < chunk:
                        tail, queued_at = outgoing[-1]
                        take = min(chunk - len(tail), len(data))
                        outgoing[-1] = (tail + data[:take], queued_at)
                        if take < len(data):
                            outgoing.append((data[take:], now))
                    else:
                        outgoing.append((data, now))
                    output_size += len(data)
                    stats['peak_output_bytes'] = max(stats['peak_output_bytes'], output_size)
                    stats['peak_output_chunks'] = max(stats['peak_output_chunks'], len(outgoing))
                except BlockingIOError:
                    pass
    except (Expired, CaptureProtocolError) as error:
        stats['reason'] = str(error)
    except OSError:
        stats['reason'] = 'socket_error'
    finally:
        if seat is not None:
            seat.close()
        if websocket.batch_seat:
            stats['joined_key_messages'] = websocket.joined_key_messages
            stats['joined_wheel_messages'] = websocket.joined_wheel_messages
        if stats['reason'] == 'peer_closed':
            # The adapter also reports an abnormal close on EOF. Keep the
            # frame observation separate and omit the peer's free-form text.
            stats['peer_close'] = dict(frame_received=websocket.peer_close_frame,
                                       code=websocket.close_code)
        if images:
            stats['image_cache_saved'] = images.saved
            stats['image_cache_pixel_saved'] = images.pixel_saved
        stats.update(lifetime_s=round(time.monotonic() - started, 4),
                     pong_count=websocket.pong_count,
                     browser_probe_count=websocket.health_reply_count,
                     browser_receipt_count=websocket.receipt_count,
                     max_pong_rtt_ms=round(websocket.max_pong_rtt_ms, 3),
                     discarded_input_bytes=input_size + (capture.pending_bytes if capture is not None else 0),
                     discarded_output_bytes=output_size)
    return stats
