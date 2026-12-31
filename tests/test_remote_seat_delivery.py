"""Ordered key delivery and bounded wheel shutdown for one remote seat."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from select import select
import socket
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

    def test_direction_boundary_preserves_key_release_and_compact_echo(self):
        forward, reverse, release = [struct.pack('!BBHH', 5, mask, 40, 70) for mask in (8, 16, 0)]
        request = struct.pack('!BBHHHH', 3, 1, 0, 0, 320, 200)
        down, up = [struct.pack('!BBxxI', 4, pressed, 97) for pressed in (1, 0)]
        probe = dict(fin=True, opcode=1, payload=b'luma-health:' + b'A' * 22)
        sock = self.receive([forward, release, forward, release, reverse, release, down, request, probe, up])
        self.assertEqual([f['payload'] for f in sock._recv_queue],
                         [(forward + release) * 2, reverse + release, down + request + up])
        self.assertEqual([p for p, _ in sock.health_replies], [probe['payload']])
        self.assertEqual(sock.joined_key_messages, 1)
        self.assertEqual(sock.joined_wheel_messages, 4)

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

    def test_activity_excludes_cleanup_across_batches_and_stationary_pointer(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), str(RUNTIME), *sys.path]):
            from transport import InputActivity
            from rfb_capture import KeyEvent, PointerEvent, ScrollEvent

        observe = InputActivity().observe
        self.assertTrue(observe([PointerEvent(1, 7, 9), KeyEvent(97, True), KeyEvent(0xffd5, True)]))
        self.assertFalse(observe([KeyEvent(97, False), PointerEvent(0, 7, 9), KeyEvent(0xffd5, False)]))
        self.assertFalse(observe([PointerEvent(0, 7, 9)]))
        self.assertFalse(observe([KeyEvent(k, down) for k in (0, 0xffd3, 0xffd4) for down in (True, False)]))
        self.assertTrue(observe([PointerEvent(0, 7, 10)]))
        self.assertTrue(observe([PointerEvent(8, 7, 10)]))
        self.assertTrue(observe([ScrollEvent(7, 10, 0, -16)]))
        self.assertTrue(observe([KeyEvent(97, True, 30)]))
        self.assertTrue(observe([KeyEvent(97, False, 30)]))

    def test_idle_deadline_rejects_late_input_for_both_delivery_modes(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), str(RUNTIME), *sys.path]):
            from transport import BoundedWebSocket, proxy
            from rfb_capture import KeyEvent, SERVER_PREFIX, VERSION

        for control in (True, False):
            browser, frontend = socket.socketpair()
            target, exporter = socket.socketpair()
            with self.subTest(control=control), browser, frontend, target, exporter, ThreadPoolExecutor(1) as worker:
                ws = BoundedWebSocket()
                ws.socket, ws.client = frontend, False
                browser.settimeout(3)
                exporter.settimeout(3)
                activity, captured = [], []

                def refresh():
                    activity.append(True)
                    return len(activity) == 1

                task = worker.submit(proxy, ws, target, capture_input=captured.extend if control else None,
                                     activity=refresh, receipts=True, microphone_active=lambda: True)
                hello = SERVER_PREFIX + bytes(24)
                exporter.sendall(hello)
                with browser.makefile('rb') as output, exporter.makefile('rb') as incoming:
                    expected = ws._encode_hybi(2, hello)
                    self.assertEqual(output.read(len(expected)), expected)
                    init = VERSION + b'\x01\x01'
                    key = struct.pack('!BBxxI', 4, 1, 97)
                    request = struct.pack('!BBHHHH', 3, 1, 0, 0, 320, 200)
                    clipboard = struct.pack('!Bxxxi', 6, len(key)) + key
                    receipt = f'luma-received:{len(hello):016x}'.encode()

                    def send(data, opcode=2):
                        browser.sendall(ws._encode_hybi(opcode, data, b'abcd'))

                    send(init + request + clipboard)
                    send(b'luma-health:' + b'a' * 32, 1)
                    send(receipt, 1)
                    send(key[:3])
                    send(key[3:] + request)
                    expected = init + request + (b'' if control else clipboard + key) + request
                    self.assertEqual(incoming.read(len(expected)), expected)
                    self.assertEqual(len(activity), 1)
                    send(struct.pack('!BBHH', 5, 1, 20, 30))
                    stats = task.result(timeout=3)
                    self.assertEqual(stats['reason'], 'idle_timeout')
                    self.assertEqual(stats['browser_receipt_count'], 1)
                    self.assertEqual(len(activity), 2)
                    self.assertEqual(captured, [KeyEvent(97, True)] if control else [])
                    self.assertFalse(select([exporter], [], [], 0)[0])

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

    def test_only_sustained_discrete_reversals_wait(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), str(RUNTIME), *sys.path]):
            import transport
            from rfb_capture import PointerEvent, ScrollEvent, KeyEvent

        def notch(mask, x=11):
            return [PointerEvent(mask, x, 22), PointerEvent(0, x, 22)]

        with patch.object(transport.time, 'monotonic', return_value=50):
            for first, back in [(8, 16), (16, 8), (32, 64), (64, 32)]:
                single, delay = transport.wheel_run(notch(first), None)
                self.assertEqual(delay, 0)
                self.assertEqual(transport.wheel_run(notch(back), single)[1], 0)
                previous, delay = transport.wheel_run(notch(first), single)
                self.assertEqual(delay, 0)
                # A WebSocket read can split the release from its press.
                self.assertIs(transport.wheel_run([PointerEvent(0, 11, 22)], previous)[0], previous)
                self.assertAlmostEqual(transport.wheel_run(notch(back), previous)[1], transport.REVERSAL_GAP_S)
                for events in [notch(first), notch(back, 12), notch(1), notch(first) + notch(back),
                               [KeyEvent(65, True)], [ScrollEvent(11, 22, 0, -120)]]:
                    self.assertEqual(transport.wheel_run(events, previous)[1], 0)
                with patch.object(transport.time, 'monotonic', return_value=50.025):
                    self.assertAlmostEqual(transport.wheel_run(notch(back), previous)[1], .015)
                with patch.object(transport.time, 'monotonic', return_value=50.1):
                    self.assertEqual(transport.wheel_run(notch(back), previous)[1], 0)

    def test_close_interrupts_reversal_without_replaying_it(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), str(RUNTIME), *sys.path]):
            import transport
            from rfb_capture import PointerEvent
        down = [PointerEvent(16, 10, 30), PointerEvent(0, 10, 30)]
        up = [PointerEvent(8, 10, 30), PointerEvent(0, 10, 30)]
        received = []
        waiting = Event()
        seat = transport.SeatDelivery(received.extend, lambda: False, None)
        wait = seat.stopped.wait

        def observe(delay):
            waiting.set()
            return wait(delay)

        try:
            with patch.object(transport.time, 'monotonic', return_value=23), \
                    patch.object(transport, 'REVERSAL_GAP_S', 5), patch.object(seat.stopped, 'wait', observe):
                seat.send(down * 2)
                self.assertTrue(select([seat.signal], [], [], 2)[0])
                seat.finish()
                seat.send(up)
                self.assertTrue(waiting.wait(1))
        finally:
            seat.close()
        self.assertEqual(received, down * 2)

    def test_batched_and_queued_notches_keep_direction_boundaries(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), str(RUNTIME), *sys.path]):
            import transport
            from rfb_capture import PointerEvent
        ws = transport.BoundedWebSocket()
        frames = [bytes((5, mask, 0, 11, 0, 22)) for mask in (16, 0, 16, 0, 8, 0, 8, 0)]
        ws._recv_queue = [dict(payload=f, fin=True, opcode=2) for f in frames]
        ws._batch_seat_frames()
        self.assertEqual([f['payload'] for f in ws._recv_queue], [b''.join(frames[:4]), b''.join(frames[4:])])

        received = []
        seat = transport.SeatDelivery(received.append, lambda: False, None)
        down = [PointerEvent(16, 11, 22), PointerEvent(0, 11, 22)]
        up = [PointerEvent(8, 11, 22), PointerEvent(0, 11, 22)]
        try:
            with patch.object(transport.time, 'monotonic', return_value=20), \
                    patch.object(seat.stopped, 'wait', return_value=False) as wait:
                seat.send(down[:])
                seat.send(down[:])
                seat.send(down[:])
                seat.send(up)
                self.assertFalse(seat.can_read())
                while seat.pending:
                    self.assertTrue(select([seat.signal], [], [], 1)[0])
                    seat.finish()
                wait.assert_called_once_with(transport.REVERSAL_GAP_S)
            self.assertEqual(received, [down, down * 2, up])
        finally:
            seat.close()

    def test_recheck_original_deadline_after_wait(self):
        with patch.object(sys, 'path', [str(ROOT/'remote'), str(RUNTIME), *sys.path]):
            import transport
            from rfb_capture import PointerEvent

        received = []
        seat = transport.SeatDelivery(received.append, lambda: False, None)
        now = [50.0]

        def advance(delay):
            now[0] += delay
            return False

        try:
            with patch.object(transport.time, 'monotonic', side_effect=lambda: now[0]), \
                    patch.object(seat.stopped, 'wait', side_effect=advance):
                seat._call([PointerEvent(8, 1, 2), PointerEvent(0, 1, 2)] * 2)
                arrived = now[0] - transport.LIMITS['input_age_s'] + transport.REVERSAL_GAP_S / 2
                with self.assertRaisesRegex(transport.Expired, 'input_timeout'):
                    seat._call([PointerEvent(16, 1, 2)], arrived)
                self.assertEqual(len(received), 1)
        finally:
            seat.close()

    def test_normal_wheel_drains_next_key_once(self):
        reference = self.exercise()
        self.assertIsNone(reference())


if __name__ == '__main__':
    unittest.main()
