"""No browser or desktop needed for the opt-in audio launcher diagnostic."""
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0, str(SCRIPTS))
AUDIO = runpy.run_path(str(SCRIPTS/'verify-remote-audio.py'))
Viewer = AUDIO['Viewer']
collect = AUDIO['collect_launcher_seat']
DOWN = b'\x04\x01\0\0KEY!'
UP = b'\x04\0\0\0KEY!'
EXT_DOWN = b'\xff\0\0\x01KEY!SCAN'
EXT_UP = b'\xff\0\0\0KEY!SCAN'


class LauncherTimingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = Path(tmp.name)
        self.delivery = self.run/'remote-delivery.json'
        self.desk = object.__new__(Viewer)
        self.desk.run = self.run
        self.desk.page = Mock()
        self.desk.owner = Mock(return_value={'phase': 'fenced'})
        self.desk.measurement = Mock(handshakes=[{}])
        self.desk.exporter_log = self.run
        self.desk.ready = Mock()
        self.socket = Mock(url='ws://example.invalid/websocket?lease=PRIVATE')
        self.app = Mock()

    def connect(self, direct=True, setting='segments'):
        desk = self.desk
        desk.launcher_socket = None
        desk.leases = []
        desk.connection_events = []
        desk.direct = {} if direct else None
        with patch.dict(os.environ, LUMA_TRACE_DELIVERY=setting):
            desk.socket_opened(self.socket)

    def launch(self, action):
        with patch.dict(Viewer.open_settings.__globals__, open_settings=action):
            return self.desk.open_settings(self.app)

    def test_opt_in_requires_both_conditions(self):
        for direct, setting in ((True, ''), (True, '1'), (False, 'segments')):
            self.connect(direct, setting)
            action = Mock(return_value=42)
            self.assertEqual(self.launch(action), 42)
            action.assert_called_once_with(self.app)
            self.assertIsNone(self.desk.launcher_socket)
            self.assertNotIn('launcher_timing', self.desk.direct or {})

    def test_only_complete_key_frames_in_the_launch_window(self):
        self.connect()

        def action(app):
            name, callback = self.socket.on.call_args.args
            self.assertEqual(name, 'framesent')
            for frame in ('PRIVATE', b'PRIVATE', b'\x04', DOWN[:-1], EXT_UP[:-1], DOWN+b'bad',
                          b'\x04\x02\0\0KEY!', b'\xff\0\x01\0KEY!SCAN', DOWN+UP, EXT_DOWN, EXT_UP):
                callback(frame)
            return callback

        callback = self.launch(action)
        self.socket.remove_listener.assert_called_once_with('framesent', callback)
        callback(DOWN)
        trace = self.desk.direct['launcher_timing']
        self.assertTrue(trace['completed'] and trace['observer_attached'])
        frames = trace['frames']
        self.assertEqual([(f['down'], f['extended']) for f in frames],
                         [(True, False), (False, False), (True, True), (False, True)])
        for frame in frames:
            self.assertEqual(set(frame), {'monotonic_us', 'down', 'extended'})
            self.assertLessEqual(trace['start_us'], frame['monotonic_us'])
            self.assertLessEqual(frame['monotonic_us'], trace['end_us'])
        self.assertNotRegex(json.dumps(trace), 'KEY!|SCAN|PRIVATE|example|lease')

    def test_bounded_frames_and_seat_batches(self):
        self.connect()
        self.launch(lambda _: self.socket.on.call_args.args[1]((DOWN+UP)*65))
        trace = self.desk.direct['launcher_timing']
        now = trace['start_us']
        self.delivery.write_text(json.dumps(dict(seat=[[now, now, 1]]*129, truncated=False)))
        collect(self.run, self.desk.direct)
        for key in ('frames', 'seat'):
            self.assertEqual(len(trace[key]), 128)
            self.assertTrue(trace[key+'_truncated'])

    def test_reconnect_keeps_first_matching_batches_even_on_error(self):
        self.connect()
        self.launch(Mock())
        trace = self.desk.direct['launcher_timing']
        start, end = trace['start_us'], trace['end_us']
        self.delivery.write_text(json.dumps(dict(events=['PRIVATE'], truncated=True,
            seat=[[0, start-1, 3], [start-1, end, 2], [end+1, end+2, 1]])))
        def reconnect_failure():
            self.delivery.write_text(json.dumps(dict(seat=[], truncated=False)))
            raise RuntimeError('original')

        self.desk.ready.side_effect = reconnect_failure
        with self.assertRaisesRegex(RuntimeError, 'original'):
            self.desk.reconnect()
        collect(self.run, self.desk.direct)
        self.assertEqual(trace['seat'], [dict(start_us=start-1, end_us=end, count=2)])
        self.assertEqual(trace['seat_status'], 'captured')
        self.assertTrue(trace['seat_truncated'])
        self.assertNotIn('PRIVATE', json.dumps(trace))

    def test_trace_published_after_the_fence(self):
        self.connect()
        self.launch(Mock())
        trace = self.desk.direct['launcher_timing']

        def publish():
            self.assertEqual(trace['seat_status'], 'missing')
            self.delivery.write_text(json.dumps(dict(seat=[[trace['start_us'], trace['end_us'], 1]], truncated=False)))

        self.desk.ready.side_effect = publish
        self.desk.reconnect()
        self.assertEqual(trace['seat_status'], 'captured')
        self.assertFalse(trace['seat_truncated'])

    def test_launcher_failure_survives_cleanup_and_late_delivery(self):
        self.connect()
        self.socket.remove_listener.side_effect = ValueError('PRIVATE')
        with self.assertRaisesRegex(AssertionError, 'original'):
            self.launch(Mock(side_effect=AssertionError('original')))
        trace = self.desk.direct['launcher_timing']
        self.assertFalse(trace['completed'])
        collect(self.run, self.desk.direct)
        self.assertEqual(trace['seat_status'], 'missing')
        for invalid in ('PRIVATE', '{"seat":[[1,2,"PRIVATE"]]}', '{"seat":[[1,2,true]],"truncated":false}'):
            self.delivery.write_text(invalid)
            collect(self.run, self.desk.direct)
            self.assertEqual(trace['seat_status'], 'invalid')
        self.delivery.write_text(json.dumps(dict(seat=[[trace['start_us'], trace['end_us'], 1]], truncated=False)))
        collect(self.run, self.desk.direct)
        self.assertEqual(trace['seat_status'], 'captured')
        self.assertNotIn('PRIVATE', json.dumps(trace))


if __name__ == '__main__':
    unittest.main()
