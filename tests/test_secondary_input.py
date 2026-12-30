"""Secondary-window RFB input stays on the owner's seat and generation."""
from contextlib import nullcontext
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'scripts'), str(ROOT/'remote'), *sys.path]):
    from input_owner import InputOwner, Lease, OwnerError
    from rfb_capture import CaptureProtocol, CaptureProtocolError, KeyEvent, PointerEvent, SERVER_PREFIX, VERSION


def connected(limit=1024):
    capture = CaptureProtocol(limit)
    capture.observe_capture(SERVER_PREFIX + bytes(24))
    capture.receive_browser(VERSION + b'\x01\x01', 0)
    return capture


def secondary(message, generation=7):
    return struct.pack('!BQ', 253, generation) + message


class SecondaryInputTests(unittest.TestCase):
    def test_every_fragment_waits_for_one_complete_event(self):
        for wire, expected in [
            (secondary(struct.pack('!BBxxI', 4, 1, 97), 0), KeyEvent(97, True, None, 0)),
            (secondary(struct.pack('!BBHH', 5, 16, 900, 111), 2**64 - 1), PointerEvent(16, 900, 111, 2**64 - 1)),
            (secondary(struct.pack('!BBHII', 255, 0, 0, 97, 30)), KeyEvent(97, False, 30, 7)),
        ]:
            capture = connected()
            for now, byte in enumerate(wire[:-1], 1):
                self.assertEqual(capture.receive_browser(bytes([byte]), now), (b'', []))
                self.assertEqual(capture.partial_since, 1)
            self.assertEqual(capture.receive_browser(wire[-1:], len(wire)), (b'', [expected]))
            self.assertIsNone(capture.partial_since)

    def test_mixed_input_preserves_order_and_only_forwards_display_requests(self):
        request = struct.pack('!BBHHHH', 3, 1, 0, 0, 320, 200)
        key = struct.pack('!BBxxI', 4, 1, 97)
        pointer = struct.pack('!BBHH', 5, 1, 900, 111)
        display, events = connected().receive_browser(secondary(key, 0) + request + secondary(pointer) + key, 1)
        self.assertEqual(display, request)
        owner = Mock()
        owner._serial.return_value = nullcontext(100)
        owner._rpc.return_value = {'status': 'accepted'}
        lease = Lease('a' * 32, 7, 'fixture', 11, 0, 1)
        InputOwner.seat_input(owner, lease, events)
        owner._active.assert_called_once_with(lease)
        owner._rpc.assert_called_once_with('remote_seat_input', 100, **lease.command_fields(), events=[
            dict(kind='keysym', keysym=97, pressed=True, secondary_lock_generation=0),
            dict(kind='pointer', x=900, y=111, mask=1, secondary_lock_generation=7),
            dict(kind='keysym', keysym=97, pressed=True),
        ])
        with self.assertRaisesRegex(OwnerError, 'remote_seat_batch_limit'):
            InputOwner.seat_input(owner, lease, events * 22)
        self.assertEqual(owner._rpc.call_count, 1)

    def test_wrapping_does_not_relax_message_or_byte_limits(self):
        unsupported = [bytes([kind]) for kind in (0, 2, 3, 6, 150, 248, 253, 254)]
        invalid_keys = [struct.pack('!BBxxI', 4, 2, 97), struct.pack('!BBHII', 255, 1, 1, 97, 30),
                        struct.pack('!BBHII', 255, 0, 2, 97, 30)]
        for malformed in unsupported + invalid_keys:
            with self.assertRaisesRegex(CaptureProtocolError, 'rfb_client_message'):
                connected().receive_browser(secondary(malformed), 1)
        with self.assertRaisesRegex(CaptureProtocolError, 'input_limit'):
            connected(16).receive_browser(secondary(struct.pack('!BBxxI', 4, 1, 97))[:-1], 1)
