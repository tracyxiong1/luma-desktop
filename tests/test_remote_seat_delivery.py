"""Ordered key delivery and bounded wheel shutdown for one remote seat."""
from pathlib import Path
from select import select
import struct
import sys
from threading import Event
import unittest
from unittest.mock import patch
import weakref


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT/'.local/remote/usr/lib/python3/dist-packages'


@unittest.skipUnless((RUNTIME/'websockify/__init__.py').is_file(), 'requires the prepared remote runtime')
class SeatDeliveryTests(unittest.TestCase):
    def receive(self, frames):
        # Precisely one upstream read. No assumption about TCP segmentation.
        with patch.object(sys, 'path', [str(ROOT/'remote'), str(RUNTIME), *sys.path]):
            from transport import BoundedWebSocket, CompatibleWebSocket
        socket = BoundedWebSocket()
        socket.batch_seat = socket.receipt_window = True
        socket.sent_bytes = 1
        socket._recv_queue = [dict(fin=True, opcode=2, payload=f) if isinstance(f, bytes) else f for f in frames]
        with patch.object(CompatibleWebSocket, '_recv_frames', return_value=True):
            socket._recv_frames()
        return socket

    def test_buffered_release_survives_refresh_and_receipt_in_the_same_batch(self):
        request = struct.pack('!BBHHHH', 3, 1, 0, 0, 320, 200)
        receipt = dict(fin=True, opcode=1, payload=b'luma-received:0000000000000001')
        for key in (lambda down: struct.pack('!BBxxI', 4, down, 97),
                    lambda down: struct.pack('!BBHII', 255, 0, down, 97, 30)):
            down, up = key(1), key(0)
            sock = self.receive([request, down, request, receipt, up, down + up if len(up) == 8 else down])
            tail = down + up if len(up) == 8 else down
            self.assertEqual([f['payload'] for f in sock._recv_queue], [request, down + request + up + tail])
            self.assertEqual(sock.receipt_count, 1)
            self.assertEqual(sock.joined_key_messages, 2)
            self.assertEqual(self.receive([down])._recv_queue[0]['payload'], down)

    def test_release_fits_after_an_odd_prefix_without_raising_the_limit(self):
        for key in (lambda down: struct.pack('!BBxxI', 4, down, 97),
                    lambda down: struct.pack('!BBHII', 255, 0, down, 97, 30)):
            down, up = key(1), key(0)
            messages = [up] + [down, up] * 45
            batches = [frame['payload'] for frame in self.receive(messages)._recv_queue]
            self.assertEqual(b''.join(batches), b''.join(messages))
            self.assertTrue(all(len(batch) <= 32 * len(up) and batch.endswith(up) for batch in batches))

    def test_pointer_fragment_and_control_frames_end_a_key_batch(self):
        down, up = [struct.pack('!BBxxI', 4, d, 97) for d in (1, 0)]
        for boundary in (struct.pack('!BBHH', 5, 8, 40, 70), struct.pack('!BBHH', 5, 1, 40, 70),
                         dict(fin=True, opcode=9, payload=b'ping'), dict(fin=False, opcode=2, payload=up),
                         dict(fin=True, opcode=0, payload=b'')):
            self.assertEqual(len(self.receive([down, boundary, up])._recv_queue), 3)

    def test_display_messages_still_count_against_the_queue_limit(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), str(RUNTIME), *sys.path]):
            from transport import Expired
        with self.assertRaisesRegex(Expired, 'frame_queue_limit'):
            self.receive([struct.pack('!BBxxI', 4, 1, 97)] + [bytes([3]) + bytes(9)] * 64)

    def exercise(self, *, disconnect=False, reject=False):
        with patch.object(sys, 'path', [str(ROOT/'remote'), str(RUNTIME), *sys.path]):
            from transport import Expired, SeatDelivery
            from rfb_capture import KeyEvent, ScrollEvent

        wheel, key = ScrollEvent(11, 22, 0, 1), KeyEvent(65, True)
        started, release = Event(), Event()
        delivered = []

        def deliver(events):
            delivered.extend(events)
            if events[0] == wheel:
                started.set()
                self.assertTrue(release.wait(3))
                if reject:
                    raise Expired('fixture_rejected')

        seat = SeatDelivery(deliver, lambda: False, None)
        try:
            seat.send([wheel])
            self.assertTrue(started.wait(1))
            seat.send([key])
            self.assertEqual(delivered, [wheel])
            release.set()
            if not disconnect:
                self.assertTrue(select([seat.signal], [], [], 1)[0])
                # assertRaises clears exception tracebacks and would hide a
                # reference from the failed Future back to finish().
                try:
                    seat.finish()
                except Expired as error:
                    self.assertTrue(reject)
                    self.assertEqual(str(error), 'fixture_rejected')
                else:
                    self.assertFalse(reject)
        finally:
            release.set()
            seat.close()
        self.assertEqual(delivered, [wheel] if reject or disconnect else [wheel, key])
        self.assertIsNone(seat.pending)
        self.assertFalse(seat.queued)
        return weakref.ref(seat)

    def test_disconnect_before_consuming_wheel_reply(self):
        reference = self.exercise(disconnect=True)
        self.assertIsNone(reference())

    def test_failed_wheel_releases_exception_frame(self):
        reference = self.exercise(reject=True)
        self.assertIsNone(reference())

    def test_normal_wheel_drains_next_key_once(self):
        reference = self.exercise()
        self.assertIsNone(reference())


if __name__ == '__main__':
    unittest.main()
