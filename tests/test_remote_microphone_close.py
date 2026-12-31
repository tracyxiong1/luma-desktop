from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import struct
import sys
from threading import Event
from types import SimpleNamespace
import unittest


ROOT = Path(__file__).resolve().parents[1]
REMOTE_RUNTIME = ROOT / '.local/remote/usr/lib/python3/dist-packages/websockify/__init__.py'
sys.path[:0] = [str(ROOT / 'remote'), str(REMOTE_RUNTIME.parents[1])]


@unittest.skipUnless(REMOTE_RUNTIME.is_file(), 'requires the prepared remote runtime')
class MicrophoneCloseTests(unittest.TestCase):
    def check_locked_close(self, acknowledge):
        from gateway import Connection, Handler, MICROPHONE_FRAME_BYTES, OwnerError
        from transport import BoundedWebSocket

        activity = []

        def generation(*_):
            activity.append(connection.microphone_active.is_set())
            if len(activity) == 1:
                return 1
            raise OwnerError('audio_locked', 409)

        events = []
        played = []

        @contextmanager
        def microphone():
            read, write = os.pipe()
            with os.fdopen(read, 'rb') as output:
                try:
                    with os.fdopen(write, 'wb') as stdin:
                        yield SimpleNamespace(stdin=stdin, poll=lambda: None)
                finally:
                    played.append(output.read())

        server = SimpleNamespace(input_owner=SimpleNamespace(transfer_generation=generation, pump_allowed=lambda _: True,
                                                               wake_pump=lambda: None),
                                 microphone=SimpleNamespace(microphone=microphone), stopping=Event(),
                                 record_event=lambda name, **details: events.append((name, details)))
        connection = Connection('fixture', lease='fixture')
        reason = struct.pack('>H', 4001) + b'microphone_locked'
        with socket.create_server(('127.0.0.1', 0)) as listener:
            with socket.create_connection(listener.getsockname(), timeout=2) as peer:
                socket_to_peer, _ = listener.accept()
                with socket_to_peer, ThreadPoolExecutor(max_workers=1) as worker:
                    websocket = BoundedWebSocket()
                    websocket.socket, websocket.client = socket_to_peer, False
                    frame = websocket._encode_hybi(2, bytes(MICROPHONE_FRAME_BYTES), os.urandom(4))
                    peer.sendall(frame + frame)
                    handler = SimpleNamespace(request=websocket, server=server)
                    task = worker.submit(Handler.receive_microphone, handler, connection)
                    expected = websocket._encode_hybi(2, b'\x01') + websocket._encode_hybi(8, reason)
                    with peer.makefile('rb') as incoming:
                        self.assertEqual(incoming.read(len(expected)), expected)
                        if acknowledge:
                            peer.sendall(websocket._encode_hybi(8, reason, os.urandom(4)))
                        self.assertEqual(incoming.read(1), b'')
                    task.result(timeout=1)

        self.assertEqual(activity, [False, True])
        self.assertFalse(connection.microphone_active.is_set())
        self.assertEqual(played, [b''])
        self.assertEqual(events, [('microphone_stopped', dict(reason='microphone_locked', frames=0, dropped=0))])

    def test_delivers_lock_close_with_queued_audio(self):
        self.check_locked_close(acknowledge=True)

    def test_closes_after_bounded_wait_for_peer(self):
        self.check_locked_close(acknowledge=False)


@unittest.skipUnless(REMOTE_RUNTIME.is_file(), 'requires the prepared remote runtime')
class DesktopWindowTests(unittest.TestCase):
    def test_ordinary_rfb_keeps_partial_writes_and_waits_out_old_microphone_debt(self):
        from unittest.mock import patch
        import transport

        source = bytes(range(256)) * 512
        accepted, attempts = bytearray(), []
        recording, now, offset = False, 0., 0
        state = dict(setblocking=lambda *_: None, setsockopt=lambda *_: None)

        def read(count):
            nonlocal offset
            data = source[offset:offset + count]
            offset += len(data)
            return data

        def send(block):
            nonlocal recording
            attempts.append(block)
            if len(attempts) in (1, 3):
                recording = not recording
                raise transport.WebSocketWantWriteError()
            accepted.extend(block)

        target = SimpleNamespace(**state, family=socket.AF_INET, recv=read)
        ws = SimpleNamespace(**state, expected_pong=None, pongs=[], health_replies=[], last_pong=None,
                             pending=lambda: False, sendmsg=send, ping=None, pong=None, send_health=None,
                             message_started=None, last_receipt=0,
                             sent_bytes=0, received_bytes=0, pong_count=0, health_reply_count=0,
                             receipt_count=0, max_pong_rtt_ms=0)

        polls = 0

        def ready(reads, writes, _, timeout):
            nonlocal now, polls
            polls += 1
            self.assertLess(polls, 32, 'recording transition stalled delivery')
            if offset == len(source) and not writes:
                # The previous 64 KiB write completed after recording started.
                self.assertEqual(ws.sent_bytes - ws.received_bytes, 65536)
                ws.received_bytes = ws.sent_bytes
                now += .19
            return ([target] if offset < len(source) else []), writes, []

        with patch.object(transport, 'select', SimpleNamespace(select=ready)), \
                patch.object(transport, 'time', SimpleNamespace(monotonic=lambda: now)):
            stats = transport.proxy(ws, target, lambda: len(accepted) == len(source),
                                    receipts=True, microphone_active=lambda: recording)
        self.assertEqual(accepted, source)
        self.assertEqual([len(b) for b in attempts], [65536, 65536, 4096, 4096, 61440])
        self.assertEqual(attempts[0], attempts[1])
        self.assertEqual(attempts[2], attempts[3])
        self.assertEqual(stats['peak_unconfirmed_bytes'], 65536)
        self.assertEqual(stats['discarded_output_bytes'], 0)

    def test_only_busy_desktops_with_an_active_microphone_reduce_the_credit_floor(self):
        from gateway import Connection
        from transport import next_credit

        recording, other = Connection('recording'), Connection('other')
        recording.microphone_active.set()
        self.assertFalse(other.microphone_active.is_set())
        self.assertEqual(next_credit(64 * 1024, .32), 64 * 1024)
        self.assertEqual(next_credit(80 * 1024, .22, microphone=True), 64 * 1024)
        credit = next_credit(64 * 1024, .32, microphone=True)
        self.assertEqual(credit, 32 * 1024)
        self.assertEqual(next_credit(credit, .40, microphone=True), credit)
        self.assertEqual(next_credit(credit, .13, microphone=True), credit)
        self.assertEqual(next_credit(credit, .06, microphone=True), 48 * 1024)
        self.assertEqual(next_credit(credit, .40), 64 * 1024)
        self.assertEqual(next_credit(256 * 1024, .1, microphone=True), next_credit(256 * 1024, .1))

    def test_reset_on_recording_changes_and_pace_encoded_bytes_only(self):
        from transport import DesktopWindow

        window = DesktopWindow()
        window.sent(1, 64000, 64000, 16384)
        window.observe(1.05, 64000, True)
        self.assertEqual(window.credit, 32768)
        self.assertFalse(window.paced)
        window.sent(2, 96000, 32000, 4096)
        window.observe(2.18, 95999, True)
        self.assertFalse(window.paced)
        window.observe(2.19, 96000, True)
        self.assertTrue(window.paced)
        window.sent(2.2, 128000, 32000, 1200)
        self.assertAlmostEqual(window.next_write, 2.205)
        window.observe(2.201, 128000, False)
        self.assertEqual(window.credit, 65536)
        self.assertFalse(window.paced)
        self.assertEqual(window.next_write, 0)
        self.assertIsNone(window.sample)

    def test_only_a_recent_slow_heartbeat_paces_ordinary_recording_start(self):
        from unittest.mock import patch
        import transport

        def first_block(rtt, *, age=0, recording=True, interactive=False):
            ws = transport.BoundedWebSocket()
            sent = []
            now = 10.
            # An old slow sample must not penalize a new low-latency link.
            ws.max_pong_rtt_ms = 800
            ws.expected_pong = b'probe'
            ws.ping_started = now - age - rtt
            with patch.object(transport.time, 'monotonic', return_value=now-age):
                ws.handle_pong(b'probe')
            self.assertAlmostEqual(ws.last_pong_rtt, rtt)
            ws.last_receipt = now
            ws.sendmsg = sent.append
            ws.pending = lambda: False
            ws.setblocking = ws.setsockopt = lambda *_: None
            target = SimpleNamespace(family=socket.AF_INET, setblocking=lambda *_: None,
                                     setsockopt=lambda *_: None, recv=bytes)

            def ready(reads, writes, _, timeout):
                return ([] if writes else [target]), writes, []

            with patch.object(transport, 'select', SimpleNamespace(select=ready)), \
                    patch.object(transport.time, 'monotonic', return_value=now):
                transport.proxy(ws, target, lambda: bool(sent), receipts=True,
                                microphone_active=lambda: recording, interactive=interactive)
            return len(sent[0])

        self.assertEqual(first_block(.15), 4096)
        self.assertEqual(first_block(.04), 16384)
        self.assertEqual(first_block(.15, age=3), 16384)
        self.assertEqual(first_block(.15, recording=False), 65536)
        self.assertEqual(first_block(.15, interactive=True), 16384)

    def test_first_receipt_can_end_startup_pacing_below_a_full_window(self):
        from transport import DesktopWindow

        for elapsed, paced in ((.04, False), (.18, True)):
            window = DesktopWindow(pace_first=True)
            window.observe(1, 0, True)
            self.assertTrue(window.paced)
            window.sent(1, 800, 800, 800)
            window.observe(1.01, 799, True)
            self.assertTrue(window.paced)
            window.observe(1+elapsed, 800, True)
            self.assertFalse(window.pace_first)
            self.assertEqual(window.paced, paced)

    def test_one_fast_tail_cannot_reopen_a_slow_recording_window(self):
        from transport import DesktopWindow, next_credit

        window = DesktopWindow()
        window.observe(0, 0, True)
        for index, (delay, expected) in enumerate(((.28, 32), (.103, 32), (.09, 48), (.09, 64)), start=1):
            window.sent(index, 65536 * index, window.credit, 4096)
            window.observe(index + delay, 65536 * index, True)
            self.assertEqual(window.credit, expected * 1024)
        self.assertEqual(next_credit(48 * 1024, .28, microphone=True, recent_drain=.09), 32 * 1024)
        self.assertEqual(next_credit(64 * 1024, .10, microphone=True, recent_drain=.28), 80 * 1024)
