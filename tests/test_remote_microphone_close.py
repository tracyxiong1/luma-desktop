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

        server = SimpleNamespace(input_owner=SimpleNamespace(transfer_generation=generation, pump_allowed=lambda _: True),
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
