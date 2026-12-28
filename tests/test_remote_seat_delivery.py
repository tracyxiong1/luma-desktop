"""Wheel shutdown must not retain an old connection until cyclic collection."""
from pathlib import Path
from select import select
import sys
from threading import Event
import unittest
from unittest.mock import patch
import weakref


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT/'.local/remote/usr/lib/python3/dist-packages'


@unittest.skipUnless((RUNTIME/'websockify/__init__.py').is_file(), 'requires the prepared remote runtime')
class SeatDeliveryTests(unittest.TestCase):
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
