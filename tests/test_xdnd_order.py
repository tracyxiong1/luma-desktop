import ctypes as C
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from x11_test_client import Event
from xdnd_order import Child, Cookie, RawMotion, Selection, XdndOrder


def event(layout, kind, **fields):
    value = Event()
    record = layout.from_buffer(value)
    record.type, record.serial = kind, 100
    for name, field in fields.items():
        setattr(record, name, field)
    return value


class OrderTests(unittest.TestCase):
    def setUp(self):
        self.observer = XdndOrder.__new__(XdndOrder)
        self.observer.display, self.observer.root = 1, 89
        self.observer.selection, self.observer.fixes_event, self.observer.xi_opcode = 22, 90, 131
        self.observer.x = Mock()
        self.observer.x.XGetEventData.return_value = 1
        self.observer.pointer = Mock(return_value=dict(child=2097160, xy=[605, 756]))

    def snapshot(self, events):
        self.observer.x.XEventsQueued.return_value = len(events)
        self.observer.events = lambda: iter(events)
        return self.observer.snapshot()

    def test_delivery_order_distinguishes_late_map_and_late_owner_even_with_equal_serials(self):
        owner = event(Selection, 90, owner=6291729, selection=22, timestamp=123)
        mapping = event(Child, 19, window=2097160)
        icon = event(Child, 22, window=6291738, x=605, y=756, width=32, height=32)
        raw = RawMotion(time=124)
        raw.valuators.mask_len = 1
        raw.valuators.mask = (C.c_ubyte * 1)(3)
        raw.valuators.values = (C.c_double * 2)(605, 756)
        motion = event(Cookie, 35, extension=131, evtype=17, data=C.addressof(raw))
        for order in ([owner, motion, icon, mapping], [motion, owner, mapping, icon], [owner, mapping, motion, icon]):
            trace = self.snapshot(order)
            records = trace['events']
            self.assertEqual([r['seq'] for r in records], [1, 2, 3, 4])
            self.assertEqual(records[order.index(mapping)]['xid'], trace['pointer']['child'])
            self.assertEqual(records[order.index(owner)]['owner'], 6291729)
            self.assertEqual(records[order.index(icon)]['geometry'], [605, 756, 32, 32])
            self.assertEqual(records[order.index(motion)]['axes'], {'0': 605, '1': 756})
            self.assertFalse(trace['truncated'])
        self.assertEqual(self.observer.x.XFreeEventData.call_count, 3)

    def test_sparse_motion_mask_and_missing_cookie_data(self):
        raw = RawMotion()
        raw.valuators.mask_len = 1
        raw.valuators.mask = (C.c_ubyte * 1)(2)
        raw.valuators.values = (C.c_double * 1)(-20)
        motion = event(Cookie, 35, extension=131, evtype=17, data=C.addressof(raw))
        self.observer.x.XGetEventData.side_effect = [1, 0]
        first, second = self.snapshot([motion, motion])['events']
        self.assertEqual(first['axes'], {'1': -20})
        self.assertTrue(second['unavailable'])
        self.observer.x.XFreeEventData.assert_called_once()

    def test_synthetic_unrelated_and_unsubscribed_events_do_not_establish_order(self):
        trace = self.snapshot([event(Child, 19, send_event=1), event(Selection, 90, selection=99),
                               event(Cookie, 35, extension=131, evtype=13), event(Child, 18, window=2097160)])
        self.assertEqual(trace['events'], [dict(seq=4, kind='UnmapNotify', xid=2097160)])
        self.observer.x.XGetEventData.assert_not_called()
        with patch('xdnd_order.C.CDLL', side_effect=OSError):
            self.observer.start()
        trace = self.snapshot([event(Child, 19, window=2097160)] * 513)
        self.assertFalse(trace['owner_subscribed'])
        self.assertFalse(trace['motion_subscribed'])
        self.assertTrue(trace['truncated'])
        self.assertEqual(len(trace['events']), 512)


if __name__ == '__main__':
    unittest.main()
