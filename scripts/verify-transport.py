#!/usr/bin/env python3
"""Real nonblocking sockets: backpressure, heartbeats and hostile framing."""
from contextlib import contextmanager
import json
import os
import runpy
from pathlib import Path
import socket
import struct
import sys
import threading
import time

from validation import wait

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'remote'), str(ROOT / '.local/remote/usr/lib/python3/dist-packages')]
from transport import BoundedWebSocket, CHUNK, DeliveryTrace, Expired, LIMITS, next_credit, proxy
from rfb_capture import KeyEvent, PointerEvent, ScrollEvent, VERSION

run = ROOT / '.local/verification' / f"transport-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
run.mkdir(parents=True, mode=0o700)
result = {'scope': 'real socket pairs; production budgets; no graphical or GPU claim',
          'limits': LIMITS, 'checks': []}


def frame(data, opcode=2, final=True, advertised=None):
    size = len(data) if advertised is None else advertised
    first = opcode | (128 if final else 0)
    header = (bytes([first, 128 | size]) if size < 126 else
              struct.pack('>BBH', first, 254, size) if size < 65536 else
              struct.pack('>BBQ', first, 255, size))
    mask = b'abcd'
    return header + mask + bytes(byte ^ mask[index % 4] for index, byte in enumerate(data))


def read_exact(connection, size):
    parts = bytearray()
    while len(parts) < size:
        chunk = connection.recv(size - len(parts))
        assert chunk, 'socket closed before expected frame'
        parts.extend(chunk)
    return bytes(parts)


def read_frame(connection):
    first, size = read_exact(connection, 2)
    assert not size & 128
    if size == 126:
        size = struct.unpack('>H', read_exact(connection, 2))[0]
    elif size == 127:
        size = struct.unpack('>Q', read_exact(connection, 8))[0]
    return first & 15, read_exact(connection, size)


@contextmanager
def connection(frontend_buffer=None, *, receipts=False, interactive=False, capture_input=None, read_cap=None,
               image_cache=0, image_cache_pixel=False, binary_probe_reply=False, cancelled=lambda: False,
               microphone_active=lambda: False, delivery=None):
    client, frontend = socket.socketpair()
    target, backend = socket.socketpair()
    if read_cap:
        class ShortReads(socket.socket):
            def recv(self, size, flags=0):
                return super().recv(min(size, read_cap), flags)
        target = ShortReads(fileno=target.detach())
    client.settimeout(6)
    backend.settimeout(6)
    websocket = BoundedWebSocket()
    websocket.socket = frontend
    websocket.client = False
    stats = {}
    def work():
        try:
            stats.update(proxy(websocket, target, cancelled, receipts=receipts, interactive=interactive,
                               capture_input=capture_input, image_cache=image_cache, microphone_active=microphone_active,
                               image_cache_pixel=image_cache_pixel, binary_probe_reply=binary_probe_reply,
                               delivery=delivery))
        except Exception as error:
            stats['unexpected'] = repr(error)
        finally:
            frontend.close()
            target.close()
    thread = threading.Thread(target=work)
    thread.start()
    try:
        if frontend_buffer:
            wait(lambda: not frontend.getblocking(), 'nonblocking frontend')
            time.sleep(.05)
            frontend.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, frontend_buffer)
        yield client, backend, target, stats, thread
    finally:
        client.close()
        backend.close()
        thread.join(5)
        assert not thread.is_alive(), 'transport did not stop'
        assert 'unexpected' not in stats, stats


def finished(thread, stats, expected):
    thread.join(5)
    assert not thread.is_alive(), 'deadline exceeded'
    assert stats['reason'] in expected, stats
    assert stats['peak_input_bytes'] <= LIMITS['input_bytes'], stats
    assert stats['peak_output_bytes'] <= LIMITS['output_bytes'], stats
    assert stats['peak_input_chunks'] <= LIMITS['queue_chunks'], stats
    assert stats['peak_output_chunks'] <= LIMITS['queue_chunks'], stats


def record(name, stats):
    result['checks'].append(dict(name=name, passed=True, **stats))
    print(name, flush=True)


def send_capture_bytes(client, backend, expected):
    backend.sendall(expected)
    actual = bytearray()
    while len(actual) < len(expected):
        opcode, payload = read_frame(client)
        assert opcode == 2, opcode
        actual.extend(payload)
    assert actual == expected


def fill_target(target):
    while True:
        try:
            target.send(b'x' * 65536)
        except BlockingIOError:
            return


def initialize_capture(client, backend, *, hold_name=False):
    for server, browser in ((VERSION, VERSION), (b'\x01\x01', b'\x01'), (bytes(4), b'\x01')):
        send_capture_bytes(client, backend, server)
        client.sendall(frame(browser))
        assert read_exact(backend, len(browser)) == browser
    name = b'stock capture'
    header = struct.pack('!HH16xI', 320, 200, len(name))
    send_capture_bytes(client, backend, header[:17])
    send_capture_bytes(client, backend, header[17:])
    if not hold_name:
        send_capture_bytes(client, backend, name)
        return len(VERSION) + 2 + 4 + len(header) + len(name)


def verify_pixel_packets():
    # Pixel compression applies to a single cache packet. A fragmented
    # framebuffer update still streams as literals, without buffering.
    pixel = struct.pack('!BBH4Hi4s', 0, 0, 1, 0, 0, 1, 1, 0, b'\x12\x34\x56\x00')
    for receipts, interactive, version, enabled in (
            (True, True, 3, 2), (True, True, 3, True), (True, True, 3, False),
            (True, True, 2, 2), (True, True, 1, 2), (True, False, 3, 2), (False, True, 3, 2),
            (True, True, 2, True), (True, True, 1, True),
            (True, False, 3, True), (False, True, 3, True)):
        delivery = DeliveryTrace()
        with connection(receipts=receipts, interactive=interactive, image_cache=version,
                        image_cache_pixel=enabled, delivery=delivery) as (client, backend, _, stats, thread):
            cached = receipts and interactive
            compact = cached and version == 3 and enabled
            reuse = compact and enabled == 2
            probe = b'luma-health:' + b'e' * 32
            total = 0
            sent = []
            for block in (pixel, pixel[:15], pixel[15:], pixel):
                backend.sendall(block)
                expected = b'\x00' + block if cached else block
                if compact and block == pixel:
                    expected = b'\x41' if reuse and sent else b'\x40' + block[15:]
                assert read_frame(client) == (2, expected)
                total += len(block)
                sent.append((len(block), len(expected)))
                # Wait for the echoed probe after each cumulative receipt.
                # No backend bytes from the next fragment can arrive yet.
                if receipts:
                    client.sendall(frame(f'luma-received:{total:016x}'.encode(), opcode=1))
                client.sendall(frame(probe, opcode=1))
                assert read_frame(client) == (1, probe)
            client.shutdown(socket.SHUT_RDWR)
            finished(thread, stats, {'peer_closed', 'socket_error'})
            assert [(size, wire) for kind, _, _, size, wire in delivery.events if kind == 'sent'] == sent
            assert stats['browser_receipt_count'] == (len(sent) if receipts else 0)
            assert stats['peak_unconfirmed_bytes'] == (len(pixel) if receipts else 0)
            assert stats.get('image_cache_saved') == (sum(a-b for a, b in sent) if cached else None)
            if cached:
                assert stats['image_cache_pixel_saved'] == (35 if reuse else 30 if compact else 0)
                assert stats['image_cache_saved'] - stats['image_cache_pixel_saved'] == -len(sent)
            record(f'pixel packets v{version} opt-in={enabled} interactive={interactive} receipts={receipts}', stats)


def verify_probe_replies():
    token = b'AAECAwQFBgcICQoLDA0ODw'
    probes = (b'luma-health:' + b'e' * 32, b'luma-health:' + token, b'h:' + token)
    for receipts, interactive, version, echo in (
            (True, True, 3, True), (True, True, 3, False), (True, True, 2, True),
            (True, True, 1, True), (False, True, 3, True), (True, False, 3, True)):
        delivery = DeliveryTrace()
        with connection(receipts=receipts, interactive=interactive, image_cache=version, delivery=delivery,
                        binary_probe_reply=echo) as (client, backend, _, stats, thread):
            client.sendall(b''.join(frame(probe, opcode=1) for probe in probes) + frame(b'rfb'))
            assert read_exact(backend, 3) == b'rfb'
            for probe in probes:
                compact = receipts and interactive and version == 3 and echo and probe.startswith(b'h:')
                assert read_frame(client) == ((2, b'\x42' + bytes(range(16))) if compact else (1, probe))
            client.shutdown(socket.SHUT_RDWR)
            finished(thread, stats, {'peer_closed', 'socket_error'})
            assert stats['browser_probe_count'] == len(probes)
            assert stats['browser_receipt_count'] == stats['peak_unconfirmed_bytes'] == 0
            assert not any(event[0] == 'sent' for event in delivery.events)
            assert stats.get('image_cache_saved', 0) == stats.get('image_cache_pixel_saved', 0) == 0
            record(f'echo v{version} opt-in={echo} interactive={interactive} receipts={receipts}', stats)


def verify_recording(*, interactive):
    recording = threading.Event()
    recording.set()
    with connection(receipts=True, interactive=interactive, microphone_active=recording.is_set) as (
            client, backend, _, stats, thread):
        # Fill the recording window and hold the receipt until pacing starts.
        original = b''.join(struct.pack('>I', i) for i in range(32768))
        backend.sendall(original)
        received = bytearray()
        while len(received) < 32768:
            opcode, payload = read_frame(client)
            assert opcode == 2 and len(payload) <= 16384
            received.extend(payload)
        time.sleep(.21)
        client.sendall(frame(b'luma-received:0000000000008000', opcode=1))
        opcode, payload = read_frame(client)
        assert opcode == 2 and len(payload) <= 4096
        received.extend(payload)
        probe = b'luma-health:' + b'e' * 32
        client.sendall(frame(probe, opcode=1) + frame(b'input'))
        assert read_exact(backend, 5) == b'input'
        while True:
            opcode, payload = read_frame(client)
            if opcode == 1:
                assert payload == probe
                break
            assert opcode == 2 and len(payload) <= 4096
            received.extend(payload)
        assert len(received) <= 65536
        recording.clear()
        sizes = []
        while len(received) < len(original):
            client.sendall(frame(f'luma-received:{len(received):016x}'.encode(), opcode=1))
            opcode, payload = read_frame(client)
            assert opcode == 2
            sizes.append(len(payload))
            received.extend(payload)
        assert received == original and max(sizes) > 4096, sizes
        client.shutdown(socket.SHUT_RDWR)
        finished(thread, stats, {'peer_closed', 'socket_error'})
        assert stats['discarded_output_bytes'] == 0 and stats['browser_probe_count'] == 1, stats
        path = 'interactive' if interactive else 'ordinary RFB'
        record(f'{path} recording keeps input and probes live and restores exact desktop bytes after a paced split', stats)

try:
    with connection() as (client, _, _, stats, thread):
        client.sendall(frame(struct.pack('>H', 1000) + b'fixture close text', opcode=8))
        finished(thread, stats, {'peer_closed'})
        assert stats['peer_close'] == {'frame_received': True, 'code': 1000}, stats
        assert 'fixture close text' not in json.dumps(stats)
        record('a received close frame records the code without its text', stats)

    with connection() as (client, _, _, stats, thread):
        client.shutdown(socket.SHUT_RDWR)
        finished(thread, stats, {'peer_closed'})
        assert stats['peer_close'] == {'frame_received': False, 'code': 1006}, stats
        record('browser socket EOF records an abnormal close without a close frame', stats)

    with connection() as (client, backend, _, stats, thread):
        original = bytes(range(256)) * 128
        backend.sendall(original)
        received = bytearray()
        pings = 0
        while pings < 3 or len(received) < len(original):
            opcode, payload = read_frame(client)
            if opcode == 9:
                client.sendall(frame(payload, opcode=10))
                pings += 1
            else:
                assert opcode == 2
                received.extend(payload)
        assert received == original
        # A fragmented client message, with a ping between fragments.
        probe = b'luma-health:' + b'a' * 32
        client.sendall(frame(probe, opcode=1) + frame(b'first', final=False) + frame(b'control', opcode=9)
                       + frame(b'-last', opcode=0))
        assert read_exact(backend, 10) == b'first-last'
        replies = [read_frame(client), read_frame(client)]
        assert sorted(replies) == [(1, probe), (10, b'control')], replies
        client.shutdown(socket.SHUT_RDWR)
        finished(thread, stats, {'peer_closed', 'socket_error'})
        assert stats['pong_count'] == 3
        assert stats['browser_probe_count'] == 1
        record('idle heartbeats, browser probe excluded from RFB, exact binary bytes and interleaved control', stats)

    with connection() as (client, backend, _, stats, thread):
        for prefix in (b'luma-health:', b'h:'):
            compact = prefix + b'+/' * 10 + b'Ag'
            client.sendall(frame(compact, opcode=1) + frame(b'rfb'))
            assert read_exact(backend, 3) == b'rfb'
            assert read_frame(client) == (1, compact)
        client.shutdown(socket.SHUT_RDWR)
        finished(thread, stats, {'peer_closed', 'socket_error'})
        assert stats['browser_probe_count'] == 2
        record('both compact browser probes echoed unchanged outside the RFB stream', stats)

    credit = 64 * 1024
    for elapsed, expected in [(.24, 64), (.20, 80), (.20, 96), (.20, 96), (.14, 112),
                              (.31, 64), (.31, 64)]:
        credit = next_credit(credit, elapsed)
        assert credit == expected * 1024
    assert next_credit(88 * 1024, .2) == 96 * 1024
    assert next_credit(512 * 1024, .1) == 512 * 1024
    record('moderate links grow to 96 KiB and back off on slow receipts', {})

    for read_cap in (None, 4096, 3000):
        delivery = DeliveryTrace()
        with connection(receipts=True, interactive=True, capture_input=lambda events: None, read_cap=read_cap,
                        delivery=delivery) as (
                client, backend, target, stats, thread):
            prefix = initialize_capture(client, backend)
            target.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            backend.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384)
            # A synchronous capture cannot read more pulls until it finishes
            # this update. Hold browser receipts while the Unix socket fills.
            pixels = b''.join(struct.pack('>I', i) * 1024 for i in range(192))
            request = struct.pack('>BBHHHH', 3, 1, 0, 0, 320, 200)
            written = threading.Event()

            def publish():
                try:
                    backend.sendall(pixels)
                    written.set()
                except OSError:
                    pass

            writer = threading.Thread(target=publish)
            writer.start()
            assert not written.wait(.2)
            for _ in range(32):
                client.sendall(frame(request))
            assert written.wait(.8), 'capture could not drain before the input deadline'
            writer.join()
            assert read_exact(backend, 32 * len(request)) == request * 32
            if read_cap:
                received = bytearray()
                # RFB handshake bytes count toward the cumulative browser receipt.
                while len(received) < len(pixels):
                    opcode, payload = read_frame(client)
                    if opcode == 9:
                        client.sendall(frame(payload, opcode=10))
                        continue
                    assert opcode == 2 and len(payload) <= 16384
                    received.extend(payload)
                    client.sendall(frame(f'luma-received:{prefix + len(received):016x}'.encode(), opcode=1))
                assert received == pixels
            client.shutdown(socket.SHUT_RDWR)
            finished(thread, stats, {'peer_closed', 'socket_error'})
            assert LIMITS['receipt_window_bytes'] < stats['peak_output_bytes'] <= LIMITS['output_bytes']
            assert stats['peak_unconfirmed_bytes'] <= (LIMITS['interactive_window_bytes'] if read_cap else 64 * 1024)
            sent = [size for kind, _, _, size, _ in delivery.events if kind == 'sent']
            assert not delivery.truncated and len(delivery.unconfirmed) == len(sent)
            assert max(delivery.unconfirmed) == stats['peak_unconfirmed_bytes']
            assert all(size <= pending for size, pending in zip(sent, delivery.unconfirmed))
            record(f'fragmented capture ({read_cap} byte reads) drains without losing bytes' if read_cap else
                   'blocked capture pulls drain in order without enlarging browser credit', stats)

    verify_pixel_packets()
    verify_probe_replies()

    for version in (2, 3):
        with connection(receipts=True, interactive=True, image_cache=version) as (client, backend, _, stats, thread):
            decoder = runpy.run_path(str(ROOT/'scripts/measure-preview-scroll.py'))['ImageTraceDecoder'](version)
            image = b'\xff\xd8\xff' + b'i' * 4091 + b'\xff\xd9'
            block = image + b'p' * 10240 + image + b't' * 14336
            original = block * 4
            # Alignment requires a known image. Let the first block reach
            # the decoder before the exporter queues the repeated blocks.
            backend.sendall(block)
            received = bytearray()
            packed = 0
            while len(received) < len(original):
                opcode, payload = read_frame(client)
                assert opcode == 2
                packed += payload[0] == 128
                data = decoder.decode(payload)
                assert 0 < len(data) <= 16384
                received.extend(data)
                client.sendall(frame(f'luma-received:{len(received):016x}'.encode(), opcode=1))
                # Keep each split at the same offset. A single large write
                # can be fragmented at arbitrary offsets by the stream socket.
                if len(received) < len(original) and len(received) % len(block) == 0:
                    backend.sendall(block)
            assert received == original
            assert bool(packed) == (version == 3)
            client.shutdown(socket.SHUT_RDWR)
            finished(thread, stats, {'peer_closed', 'socket_error'})
            assert stats['aligned_images'] >= 2 and stats['image_cache_saved'] > 4000, stats
            record(f'v{version} split JPEGs reuse complete images with exact reconstructed receipts', stats)

    with connection(receipts=True, interactive=True) as (client, backend, _, stats, thread):
        # Delay acknowledgements across the first full window. The probe
        # must still arrive ahead of the remaining framebuffer bytes.
        original = bytes(range(256)) * 512
        backend.sendall(original)
        received = bytearray()
        while len(received) < 65536:
            opcode, payload = read_frame(client)
            assert opcode == 2 and len(payload) <= 16384
            received.extend(payload)
        assert len(received) == 65536
        probe = b'luma-health:' + b'd' * 32
        client.sendall(frame(probe, opcode=1))
        assert read_frame(client) == (1, probe)
        client.sendall(frame(b'luma-received:0000000000010000', opcode=1))
        while len(received) < len(original):
            opcode, payload = read_frame(client)
            assert opcode == 2
            received.extend(payload)
        assert received == original
        client.shutdown(socket.SHUT_RDWR)
        finished(thread, stats, {'peer_closed', 'socket_error'})
        record('interactive preview limits startup backlog without blocking probes', stats)

    verify_recording(interactive=True)
    verify_recording(interactive=False)

    with connection(receipts=True) as (client, backend, _, stats, thread):
        window = LIMITS['receipt_window_bytes']
        original = bytes(range(256)) * (2 * window // 256)
        writer = threading.Thread(target=backend.sendall, args=(original,))
        writer.start()
        received = bytearray()
        probe = b'luma-health:' + b'c' * 32
        probe_sent = False
        saw_probe = False
        acknowledged = 0
        while not saw_probe or len(received) < len(original):
            opcode, payload = read_frame(client)
            if opcode == 9:
                client.sendall(frame(payload, opcode=10))
            elif opcode == 1:
                assert payload == probe and window - CHUNK <= len(received) <= window
                saw_probe = True
            else:
                assert opcode == 2
                received.extend(payload)
                assert saw_probe or len(received) <= window
                if not probe_sent and len(received) >= window - CHUNK:
                    client.sendall(frame(probe, opcode=1))
                    probe_sent = True
            if saw_probe and len(received) > acknowledged:
                acknowledged = len(received)
                receipt = f'luma-received:{acknowledged:016x}'.encode()
                client.sendall(frame(receipt, opcode=1))
        assert received == original
        writer.join(2)
        assert not writer.is_alive()
        client.sendall(frame(b'fixture input'))
        assert read_exact(backend, 13) == b'fixture input'
        client.shutdown(socket.SHUT_RDWR)
        finished(thread, stats, {'peer_closed', 'socket_error'})
        assert window - CHUNK <= stats['peak_unconfirmed_bytes'] <= window
        assert stats['peak_output_bytes'] <= window
        assert stats['browser_receipt_count'] > 1
        record('the receipt window keeps control responsive and resumes byte-exact framebuffer delivery', stats)

    with connection(receipts=True) as (client, backend, _, stats, thread):
        window = LIMITS['receipt_window_bytes']
        original = bytes(range(256)) * (6 * window // 256)
        graphics_written = threading.Event()

        def write_graphics():
            try:
                backend.sendall(original)
            except OSError:
                return
            graphics_written.set()

        def next_graphics():
            while True:
                opcode, payload = read_frame(client)
                if opcode == 2:
                    return payload
                assert opcode == 9
                client.sendall(frame(payload, opcode=10))

        writer = threading.Thread(target=write_graphics)
        writer.start()
        received = bytearray()
        while len(received) < window - CHUNK:
            received.extend(next_graphics())
        assert len(received) <= window and writer.is_alive()

        request = struct.pack('>BBHHHH', 3, 1, 0, 0, 3200, 2400)
        client.sendall(frame(request))
        assert backend.recv(len(request), socket.MSG_PEEK) == request
        assert not graphics_written.wait(.25), 'a framebuffer request increased read-ahead'

        # A synchronous exporter cannot read the release until its graphics
        # write returns. Keep withholding receipts while that write drains.
        release = struct.pack('>BBHI', 4, 0, 0, ord('x'))
        client.sendall(frame(release))
        assert graphics_written.wait(2), 'graphics backpressure blocked a queued key release'
        writer.join()
        assert read_exact(backend, len(request + release)) == request + release

        while len(received) < len(original):
            receipt = f'luma-received:{len(received):016x}'.encode()
            client.sendall(frame(receipt, opcode=1))
            received.extend(next_graphics())
        assert received == original
        client.shutdown(socket.SHUT_RDWR)
        finished(thread, stats, {'peer_closed', 'socket_error'})
        assert window < stats['peak_output_bytes'] <= LIMITS['output_bytes']
        assert window - CHUNK <= stats['peak_unconfirmed_bytes'] <= window
        record('pending exporter input permits bounded graphics read-ahead without increasing the browser window', stats)

    with connection(receipts=True) as (client, backend, _, stats, thread):
        backend.sendall(b'one framebuffer chunk')
        while True:
            try:
                opcode, payload = read_frame(client)
            except AssertionError:
                break
            if opcode == 9:
                client.sendall(frame(payload, opcode=10))
            else:
                assert opcode == 2 and payload == b'one framebuffer chunk'
        finished(thread, stats, {'output_timeout'})
        assert stats['output_timeout_phase'] == 'receipt'
        assert LIMITS['receipt_timeout_s'] <= stats['lifetime_s'] < 4.5, stats
        assert stats['pong_count'] >= 1
        assert stats['browser_receipt_count'] == 0
        record('missing delivery receipts retire a stream with an otherwise responsive socket', stats)

    with connection(frontend_buffer=4096) as (client, backend, _, stats, thread):
        original = bytes(range(256)) * 10000
        writer = threading.Thread(target=backend.sendall, args=(original,))
        writer.start()
        # Send a control frame while the first data frame cannot fit in the
        # real socket buffer. Its pong must wait without corrupting that data.
        time.sleep(.05)
        probe = b'luma-health:' + b'b' * 32
        client.sendall(frame(b'control-during-data', opcode=9) + frame(probe, opcode=1))
        received = bytearray()
        control_reply = False
        health_reply = False
        while len(received) < len(original) or not control_reply or not health_reply:
            opcode, payload = read_frame(client)
            if opcode == 9:
                client.sendall(frame(payload, opcode=10))
            elif opcode == 10:
                assert payload == b'control-during-data'
                control_reply = True
            elif opcode == 1:
                assert payload == probe
                health_reply = True
            else:
                assert opcode == 2
                received.extend(payload)
                time.sleep(.04)
        assert received == original
        writer.join(2)
        assert not writer.is_alive()
        client.shutdown(socket.SHUT_RDWR)
        finished(thread, stats, {'peer_closed', 'socket_error'})
        assert stats['pong_count'] >= 1
        assert stats['browser_probe_count'] == 1
        record('partial writes serialize binary data, text health and control under sustained backpressure', stats)

    with connection() as (client, _, _, stats, thread):
        # Unsolicited/wrong pongs must not extend the deadline.
        for _ in range(12):
            if not thread.is_alive():
                break
            try:
                client.sendall(frame(b'wrong nonce', opcode=10))
            except OSError:
                break
            time.sleep(.4)
        finished(thread, stats, {'pong_timeout'})
        assert stats['pong_count'] == 0 and 3.9 <= stats['lifetime_s'] < 4.5
        record('wrong pongs cannot keep an unreachable peer alive', stats)

    for name, data, reason in (
        ('oversized advertised frame rejected before payload', frame(b'', advertised=2**40), 'message_limit'),
        ('fragment aggregate bounded before next payload', frame(b'a' * 40000, final=False)
         + frame(b'', opcode=0, advertised=40000), 'message_limit'),
        ('partial client frame expires', frame(b'x', advertised=100), 'message_timeout'),
        ('control flood bounded', frame(b'ping', opcode=9) * 9, 'control_limit'),
        ('decoded frame object queue bounded', frame(b'') * 65, 'frame_queue_limit'),
        ('oversized browser probe rejected before body', frame(b'', opcode=1, advertised=1024), 'health_protocol'),
        ('invalid browser probe rejected', frame(b'x' * 44, opcode=1), 'health_protocol'),
        ('invalid compact probe rejected', frame(b'luma-health:' + b'a' * 22, opcode=1), 'health_protocol'),
        ('compact probe wrong length', frame(b'luma-health:' + b'A' * 21, opcode=1), 'health_protocol'),
        ('compact probe flood bounded', frame(b'luma-health:' + b'A' * 22, opcode=1) * 9, 'health_limit'),
        ('fragmented browser probe rejected', frame(b'luma-health:' + b'c' * 32, opcode=1, final=False), 'health_protocol'),
        ('browser probe flood bounded', frame(b'luma-health:' + b'd' * 32, opcode=1) * 9, 'health_limit'),
    ):
        with connection() as (client, _, _, stats, thread):
            client.sendall(data)
            finished(thread, stats, {reason})
            assert stats['lifetime_s'] < 1.5
            record(name, stats)

    with connection() as (client, _, target, stats, thread):
        wait(lambda: not target.getblocking(), 'nonblocking transport')
        # Occupy the real downstream socket buffer before sending input.
        time.sleep(.05)
        fill_target(target)
        client.sendall(frame(b'held key event'))
        finished(thread, stats, {'input_timeout'})
        assert stats['input_timeout_phase'] == 'target_write'
        assert stats['discarded_input_bytes'] == len(b'held key event')
        assert stats['input_queue']['last_write'] == 'not_attempted'
        assert not stats['input_queue']['seat_pending']
        record('stalled downstream expires queued input', stats)

    with connection() as (client, _, _, stats, thread):
        try:
            for _ in range(100):
                client.sendall(frame(b'x' * 16384))
        except OSError:
            pass
        finished(thread, stats, {'input_limit'})
        record('input flood disconnects at bounded queue', stats)

    with connection() as (_, backend, _, stats, thread):
        try:
            backend.sendall(b'x' * (4 * 1024 * 1024))
        except OSError:
            pass
        finished(thread, stats, {'output_timeout', 'pong_timeout'})
        assert stats['peak_output_bytes'] == LIMITS['output_bytes'], stats
        assert stats['lifetime_s'] < 4.5
        record('non-reading peer reaches output cap and expires without blocking', stats)

    captured = []

    def slow_seat(events):
        # A busy compositor may acknowledge each control request two
        # frames later. The Pong is already behind 99 separate messages.
        time.sleep(.04)
        captured.extend(events)

    with connection(capture_input=slow_seat) as (client, backend, _, stats, thread):
        initialize_capture(client, backend)
        opcode, ping = read_frame(client)
        assert opcode == 9
        burst = []
        expected = []
        for i in range(99):
            symbol = ord('a') + i % 26
            burst.append(frame(b''.join(struct.pack('!BBxxI', 4, down, symbol) for down in (1, 0))))
            expected.extend([KeyEvent(symbol, True), KeyEvent(symbol, False)])
        pointer = struct.pack('!BBHH', 5, 0, 77, 101)
        burst.insert(47, frame(pointer))
        expected.insert(94, PointerEvent(0, 77, 101))
        refresh = struct.pack('!BBHHHH', 3, 0, 0, 0, 320, 200)
        client.sendall(b''.join(burst) + frame(ping, opcode=10) + frame(refresh))
        assert read_exact(backend, len(refresh)) == refresh
        assert captured == expected
        client.shutdown(socket.SHUT_RDWR)
        finished(thread, stats, {'peer_closed'})
        assert stats['pong_count'] == 1 and stats['joined_key_messages'] > 0
        assert stats['peak_key_batch'] <= 32
        record('buffered typing preserves key and pointer order without starving Pong', stats)

    batches = []
    with connection(capture_input=batches.append, receipts=True) as (client, backend, _, stats, thread):
        received = initialize_capture(client, backend)
        request = struct.pack('!BBHHHH', 3, 1, 1, 2, 100, 80)
        down, up = [struct.pack('!BBxxI', 4, d, ord('g')) for d in (1, 0)]
        receipt = frame(f'luma-received:{received:016x}'.encode(), opcode=1)
        client.sendall(frame(down) + frame(refresh) + receipt + frame(up) + frame(pointer) +
                       frame(down) + frame(request) + frame(up) + frame(refresh))
        assert read_exact(backend, len(refresh)*3) == refresh + request + refresh
        assert [event for batch in batches for event in batch] == [
            KeyEvent(103, True), KeyEvent(103, False), PointerEvent(0, 77, 101),
            KeyEvent(103, True), KeyEvent(103, False)]
        client.shutdown(socket.SHUT_RDWR)
        finished(thread, stats, {'peer_closed'})
        assert stats['browser_receipt_count'] == 1
        record('interleaved display requests and receipts preserve typing and pointer order', stats)

    batches = []
    with connection(capture_input=batches.append) as (client, backend, _, stats, thread):
        initialize_capture(client, backend)
        # Once the compositor catches up a read can contain many unmodified
        # wheel press/release pairs. Retain every notch and the intervening key.
        pulses = [PointerEvent(mask, 77, 101) for direction in (16, 8) for _ in range(50)
                  for mask in (direction, 0)]
        burst = [frame(struct.pack('!BBHH', 5, p.mask, p.x, p.y)) for p in pulses]
        burst.insert(100, frame(struct.pack('!BBxxI', 4, 1, ord('a'))))
        pulses.insert(100, KeyEvent(ord('a'), True))
        client.sendall(b''.join(burst) + frame(refresh))
        assert read_exact(backend, len(refresh)) == refresh
        client.shutdown(socket.SHUT_RDWR)
        finished(thread, stats, {'peer_closed'})
        assert [event for batch in batches for event in batch] == pulses
        assert all(1 <= len(batch) <= 32 for batch in batches)
        assert [batch for batch in batches if any(isinstance(e, KeyEvent) for e in batch)] == [[pulses[100]]]
        assert stats['joined_wheel_messages'] > 0
        record('buffered wheel bursts retain every detent and never cross a key', stats)

    # The display request arrived in a separate browser frame before the
    # key. Waiting for the seat must not strand it on an already writable
    # capture socket or charge that RPC against the display request's age.
    key_started, allow_key = threading.Event(), threading.Event()
    received_keys = []

    def held_key_batch(events):
        received_keys.extend(events)
        key_started.set()
        assert allow_key.wait(3)

    with connection(capture_input=held_key_batch, receipts=True, interactive=True) as (client, backend, _, stats, thread):
        initialize_capture(client, backend)
        keystroke = b''.join(struct.pack('!BBxxI', 4, down, ord('x')) for down in (1, 0))
        try:
            client.sendall(frame(refresh) + frame(keystroke))
            assert key_started.wait(2)
            backend.settimeout(.5)
            assert read_exact(backend, len(refresh)) == refresh
            backend.settimeout(6)
        finally:
            allow_key.set()
        client.sendall(frame(refresh))
        assert read_exact(backend, len(refresh)) == refresh
        assert received_keys == [KeyEvent(ord('x'), True), KeyEvent(ord('x'), False)]
        client.shutdown(socket.SHUT_RDWR)
        finished(thread, stats, {'peer_closed'})
        assert 'input_queue' not in stats
        record('a display pull reaches the capture socket before a later slow key batch', stats)

    unexpected_keys = []
    with connection(capture_input=unexpected_keys.extend, receipts=True, interactive=True) as (
            client, backend, target, stats, thread):
        initialize_capture(client, backend)
        fill_target(target)
        client.sendall(frame(refresh))
        finished(thread, stats, {'input_timeout'})
        assert stats['input_timeout_phase'] == 'target_write'
        assert stats['discarded_input_bytes'] == len(refresh)
        queue = stats['input_queue']
        assert queue['age_ms'] >= LIMITS['input_age_s'] * 1000
        assert queue == dict(chunks=1, bytes=len(refresh), age_ms=queue['age_ms'], last_write='would_block',
                             seat_pending=False, seat_dispatch_ms=0)
        assert not unexpected_keys
        record('a blocked capture socket keeps the original display request deadline', stats)

    wheel_started, allow_reply = threading.Event(), threading.Event()
    captured = []

    def blocked_wheel(events):
        captured.extend(events)
        if not wheel_started.is_set():
            wheel_started.set()
            assert allow_reply.wait(3)

    wheel_down = struct.pack('!BBHH', 5, 16, 77, 101)
    key_down = struct.pack('!BBxxI', 4, 1, ord('a'))
    with connection(capture_input=blocked_wheel, receipts=True) as (client, backend, _, stats, thread):
        received = initialize_capture(client, backend)
        try:
            client.sendall(frame(wheel_down + pointer))
            assert wheel_started.wait(1)
            # More than a credit window requires processing receipts while
            # input waits. The later key and pull cannot overtake the wheel.
            client.settimeout(.8)
            pixels = bytes(range(256)) * 256
            for _ in range(6):
                client.sendall(frame(wheel_down + pointer))
                send_capture_bytes(client, backend, pixels)
                received += len(pixels)
                client.sendall(frame(f'luma-received:{received:016x}'.encode(), opcode=1))
            client.sendall(frame(key_down) + frame(refresh))
            send_capture_bytes(client, backend, b'last')
            assert captured == [PointerEvent(16, 77, 101), PointerEvent(0, 77, 101)]
        finally:
            allow_reply.set()
        assert read_exact(backend, len(refresh)) == refresh
        assert captured == [PointerEvent(16, 77, 101), PointerEvent(0, 77, 101)] * 7 + [KeyEvent(ord('a'), True)]
        client.shutdown(socket.SHUT_RDWR)
        finished(thread, stats, {'peer_closed'})
        assert stats['browser_receipt_count'] == 6
        assert stats['peak_unconfirmed_bytes'] <= LIMITS['receipt_window_bytes']
        record('a pending wheel reply allows graphics only, with input kept in order', stats)

    captured = []

    def rejected_wheel(events):
        captured.extend(events)
        raise Expired('fixture_rejected')

    with connection(capture_input=rejected_wheel) as (client, backend, _, stats, thread):
        initialize_capture(client, backend)
        client.sendall(frame(wheel_down) + frame(key_down))
        finished(thread, stats, {'fixture_rejected'})
        assert captured == [PointerEvent(16, 77, 101)]
        record('a rejected wheel reply closes the stream before the next key', stats)

    captured = []
    wheel_started.clear()
    allow_reply.clear()
    revoked = threading.Event()
    with connection(capture_input=blocked_wheel, cancelled=revoked.is_set) as (client, backend, _, stats, thread):
        initialize_capture(client, backend)
        try:
            client.sendall(frame(wheel_down) + frame(pointer) + frame(key_down))
            assert wheel_started.wait(1)
            revoked.set()
        finally:
            allow_reply.set()
        finished(thread, stats, {'client_disconnect'})
        assert captured == [PointerEvent(16, 77, 101), PointerEvent(0, 77, 101)]
        record('revoking a waiting seat never replays the buffered key', stats)

    captured = []

    def stalled_wheel(events):
        captured.extend(events)
        time.sleep(LIMITS['input_age_s'] + .25)

    with connection(capture_input=stalled_wheel) as (client, backend, _, stats, thread):
        initialize_capture(client, backend)
        client.sendall(frame(wheel_down) + frame(key_down))
        finished(thread, stats, {'input_timeout'})
        assert stats['input_timeout_phase'] == 'seat'
        assert captured == [PointerEvent(16, 77, 101)]
        record('an expired seat queue drops waiting input before retiring', stats)

    captured = []
    with connection(capture_input=stalled_wheel) as (client, backend, _, stats, thread):
        initialize_capture(client, backend)
        client.sendall(frame(wheel_down + refresh))
        finished(thread, stats, {'input_timeout'})
        assert stats['input_timeout_phase'] == 'target_write'
        assert stats['input_queue']['seat_pending']
        assert stats['input_queue']['last_write'] == 'not_attempted'
        assert stats['input_queue']['bytes'] == len(refresh)
        assert captured == [PointerEvent(16, 77, 101)]
        record('a pull waiting on the wheel expires before attempting any downstream write', stats)

    def stalled_key(events):
        assert events == [KeyEvent(ord('a'), True)]
        time.sleep(LIMITS['input_age_s'] + .05)

    with connection(capture_input=stalled_key) as (client, backend, target, stats, thread):
        initialize_capture(client, backend)
        fill_target(target)
        client.sendall(frame(refresh) + frame(key_down))
        finished(thread, stats, {'input_timeout'})
        queue = stats['input_queue']
        assert queue['last_write'] == 'would_block' and not queue['seat_pending']
        assert LIMITS['input_age_s'] * 1000 <= queue['seat_dispatch_ms'] <= queue['age_ms']
        record('a later seat call is timed only while the display request is queued', stats)

    with connection(capture_input=captured.extend) as (client, backend, _, stats, thread):
        initialize_capture(client, backend)
        client.sendall(frame(wheel_down * 65))
        finished(thread, stats, {'remote_seat_batch_limit'})
        assert captured == [PointerEvent(16, 77, 101)]
        record('a single WebSocket message cannot exceed the seat batch cap', stats)

    with connection(capture_input=captured.extend) as (client, backend, _, stats, thread):
        initialize_capture(client, backend)
        client.sendall(frame(pointer) * 65)
        finished(thread, stats, {'frame_queue_limit'})
        record('plain motion cannot bypass the decoded frame queue cap', stats)

    with connection(capture_input=captured.extend) as (client, backend, _, stats, thread):
        initialize_capture(client, backend)
        client.sendall(frame(b'') * 65)
        finished(thread, stats, {'frame_queue_limit'})
        record('capture still bounds non-key frame queues', stats)

    captured = []
    with connection(capture_input=captured.extend) as (client, backend, _, stats, thread):
        initialize_capture(client, backend)
        down = struct.pack('!BBxxI', 4, 1, ord('a'))
        up = struct.pack('!BBHII', 255, 0, 0, ord('a'), 30)
        client.sendall(frame(down) + frame(up) + frame(down[:3], final=False)
                       + frame(b'probe', opcode=9) + frame(down[3:], opcode=0)
                       + frame(up) + frame(refresh))
        assert read_exact(backend, len(refresh)) == refresh
        assert read_frame(client) == (10, b'probe')
        assert captured == [KeyEvent(ord('a'), True), KeyEvent(ord('a'), False, 30)] * 2
        client.shutdown(socket.SHUT_RDWR)
        finished(thread, stats, {'peer_closed'})
        record('extended keys preserve fragments and intervening control traffic', stats)

    captured = []
    with connection(capture_input=captured.extend) as (client, backend, _, stats, thread):
        initialize_capture(client, backend)
        key = struct.pack('!BBxxI', 4, 1, ord('a'))
        pointer = struct.pack('!BBHH', 5, 33, 77, 101)
        scroll = struct.pack('!BHHhh', 254, 77, 101, -24, 36)
        extended_up = struct.pack('!BBHII', 255, 0, 0, ord('a'), 30)
        clipboard = struct.pack('!Bxxxi', 6, -6) + key[:6]
        encodings = struct.pack('!BBHi', 2, 0, 1, 0)
        refresh = struct.pack('!BBHHHH', 3, 0, 0, 0, 320, 200)
        client.sendall(frame(key[:3]) + frame(key[3:] + pointer + clipboard[:9]))
        client.sendall(frame(clipboard[9:] + encodings + scroll[:4]) + frame(scroll[4:] + extended_up + refresh))
        assert read_exact(backend, len(encodings + refresh)) == encodings + refresh
        assert captured == [KeyEvent(ord('a'), True), PointerEvent(33, 77, 101),
                            ScrollEvent(77, 101, -24, 36), KeyEvent(ord('a'), False, 30)]
        client.shutdown(socket.SHUT_RDWR)
        finished(thread, stats, {'peer_closed'})
        record('capture transport splits input and discards clipboard across message boundaries', stats)

    for name, data, reason, discarded in (
        ('zero pixel scroll is rejected', bytes([254]) + bytes(8), 'rfb_client_message', 9),
        ('oversized pixel scroll is rejected', struct.pack('!BHHhh', 254, 1, 2, 0, -801), 'rfb_client_message', 9),
        ('unknown client message closes the capture transport', b'\x07', 'rfb_client_message', 1),
        ('partial RFB key expires at the input deadline', b'\x04\x01\x00', 'input_timeout', 3),
        ('oversized RFB clipboard closes before its payload', struct.pack('!Bxxxi', 6, -2**31), 'input_limit', 8),
        ('unknown QEMU input subtype closes the capture transport', b'\xff\x01' + bytes(10), 'rfb_client_message', 12),
    ):
        captured = []
        with connection(capture_input=captured.extend) as (client, backend, _, stats, thread):
            initialize_capture(client, backend)
            client.sendall(frame(data))
            finished(thread, stats, {reason})
            assert not captured and backend.recv(1) == b''
            if reason == 'input_timeout':
                assert stats['input_timeout_phase'] == 'partial_message'
            assert stats['discarded_input_bytes'] == discarded
            record(name, stats)

    with connection(capture_input=captured.extend) as (client, backend, _, stats, thread):
        backend.sendall(b'RFB 003.007\n')
        finished(thread, stats, {'rfb_capture_handshake'})
        assert not captured
        record('capture version disagreement closes before accepting input', stats)

    with connection(capture_input=captured.extend) as (client, backend, _, stats, thread):
        initialize_capture(client, backend, hold_name=True)
        client.sendall(frame(key))
        finished(thread, stats, {'rfb_client_handshake'})
        assert not captured and backend.recv(1) == b''
        record('input before the full capture initialization closes the stream', stats)
    result['passed'] = True
except Exception as error:
    result.update(passed=False, error=repr(error))
    raise
finally:
    (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(run)
