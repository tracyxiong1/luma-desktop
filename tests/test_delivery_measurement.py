import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
from delivery_measurement import capture_interval, correlate, gateway_interval, scroll_delivery, streams
from measurement_clock import CLOCK_GUARD_NS, clock_bounds


def connection(*events):
    return streams(dict(truncated=False, events=events))


class ScrollDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.run = Path(self.enterContext(TemporaryDirectory()))
        trace = dict(events=[('read', 1200, 23, 20, None), ('sent', 2200, 34, 20, 15)],
                     seat=[(999, 1200, 1), (1000, 1100, 3), (2001, 2100, 4)], truncated=False)
        (self.run/'remote-delivery.json').write_text(json.dumps(trace))
        (self.run/'compositor.log').write_text(
            'delivery_export 19 1000 1300 120 240 50\n'
            'delivery_export 20 2001 2300 80 190 77\n')
        (self.run/'remote-exporter-1.log').write_text(
            'delivery_capture 19 1280 1290 1400 200 0\n'
            'delivery_encode 19 2000 2100 1 1 10\n')
        self.burst = dict(commands_ns=[1_000_000], release_ns=2_000_000, trace_overflow=False,
                          updates=[dict(start_byte=0, end_byte=8), dict(start_byte=8, end_byte=20)])

    def test_shared_blocks_and_independent_server_intervals(self):
        scroll_delivery([self.burst], self.run)
        first, second = self.burst['updates']
        self.assertEqual([row['gateway']['rfb_bytes'] for row in (first, second)], [8, 12])
        self.assertIsNone(second['gateway']['websocket_payload_bytes'])
        server = self.burst['server']
        self.assertEqual([row['events'] for row in server['seat']], [3])
        self.assertEqual([row['pixels'] for row in server['exports']], [50])
        self.assertEqual([row['size'] for row in server['captures']], [200])
        self.assertIsNone(server['captures'][0]['damage'])
        self.assertEqual([row['start_us'] for row in server['encodes']], [2000])
        self.assertIsNone(server['requests'])
        self.assertNotIn('capture', first)
        self.assertNotIn('settling_server', self.burst)
        self.assertNotIn('complete_from_release_ms', first)

    def test_settling_is_separate_and_clock_uncertainty_survives_every_edge(self):
        self.burst.update(clock_offset_bounds_ns=[900_000, 1_100_000], settle_end_ns=2_001_000,
                          events=[dict(ms=1)])
        for update in self.burst['updates']:
            update.update(start_ms=1.4, complete_ms=2.1)
        with (self.run/'compositor.log').open('a') as output:
            output.write('delivery_export 21 2002 2301 80 190 77\n')
        scroll_delivery([self.burst], self.run)
        active, settling = self.burst['server'], self.burst['settling_server']
        self.assertEqual([row['inode'] for row in active['exports']], [19])
        self.assertEqual([row['inode'] for row in settling['exports']], [20])
        self.assertEqual([row['start_us'] for row in active['encodes']], [2000])
        self.assertFalse(settling['encodes'])
        self.assertEqual([row['events'] for row in settling['seat']], [4])
        self.assertEqual(self.burst['events'][0]['from_release_ms'], [-.1, .1])
        for row in self.burst['updates']:
            self.assertEqual(row['first_write_to_viewer_entry_ms'], [.1, .3])
            self.assertEqual(row['last_write_to_viewer_complete_ms'], [.8, 1])
            self.assertEqual(row['complete_from_release_ms'], [1, 1.2])

    def test_invalid_intervals_do_not_yield_cross_clock_estimates(self):
        for stop, bounds in [(2_000_000, [1, 2]), (3_000_000, [1, 1]), (3_000_000, [3, 1])]:
            with self.subTest(stop=stop, bounds=bounds), self.assertRaisesRegex(ValueError, 'interval or clock'):
                scroll_delivery([dict(self.burst, settle_end_ns=stop, clock_offset_bounds_ns=bounds)], self.run)

    def test_before_and_after_clock_samples_must_agree_including_coarsening(self):
        anchors = [dict(before_ns=9_000_000, browser_ns=1_000_000, after_ns=9_400_000),
                   dict(before_ns=19_200_000, browser_ns=11_000_000, after_ns=19_700_000)]
        self.assertEqual(clock_bounds(anchors), (8_200_000-CLOCK_GUARD_NS, 8_400_000+CLOCK_GUARD_NS))
        anchors[1]['browser_ns'] -= 4_000_000
        with self.assertRaisesRegex(AssertionError, 'do not intersect'):
            clock_bounds(anchors)

    def test_damage_tracks_request_quality_at_capture_even_when_inodes_repeat(self):
        with (self.run/'remote-exporter-1.log').open('a') as output:
            output.write('delivery_damage 19 1400 6 32 18 -2\n'
                         'delivery_capture 19 1780 1800 1900 300 1\n'
                         'delivery_damage 19 1900 -1 0 96 -2\n')
        scroll_delivery([self.burst], self.run)
        first, second = self.burst['server']['captures']
        self.assertEqual(first['damage'], dict(tight_quality=6, copy_pixels=32, modified_pixels=18, copy_dy=-2))
        self.assertEqual(second['damage'], dict(tight_quality=-1, copy_pixels=0, modified_pixels=96, copy_dy=None))
        self.assertTrue(second['pending'])

    def test_unmatched_or_impossible_damage_is_not_attributed_to_a_capture(self):
        path = self.run/'remote-exporter-1.log'
        base = path.read_text()
        row = 'delivery_damage 19 1400 6 30 20 1\n'
        for invalid in (row*2, row.replace('1400', '1401'), row.replace(' 6 ', ' 10 '),
                        row.replace(' 30 ', ' -1 '), row.replace(' 19 ', ' 20 ')):
            path.write_text(base + invalid)
            with self.assertRaisesRegex(ValueError, 'Inconsistent capture damage'):
                scroll_delivery([self.burst], self.run)

    def test_pull_sequence_references_the_trigger_and_is_not_a_frame_join(self):
        with (self.run/'remote-exporter-1.log').open('a') as output:
            output.write('delivery_request 17 500 510 1 1 0\n'
                         'delivery_request 19 1550 1560 2 4 7\n')
        scroll_delivery([self.burst], self.run)
        server = self.burst['server']
        self.assertEqual(server['requests'], [dict(trigger_inode=19, start_us=1550, sent_us=1560,
                                                   sequence=2, reason='viewer_pull', pull_count=7)])
        for key in ('exports', 'captures', 'encodes'):
            self.assertEqual(server[key][0]['inode'], 19)
        with (self.run/'remote-exporter-1.log').open('a') as output:
            output.write('delivery_request 26 2400 2500 4 2 8\n')
        with self.assertRaisesRegex(ValueError, 'Inconsistent incremental request'):
            scroll_delivery([self.burst], self.run)

    def test_overflow_missing_frames_and_duplicate_intervals_are_errors(self):
        for changes in (dict(trace_overflow=True), dict(updates=[])):
            with self.assertRaises(ValueError):
                scroll_delivery([dict(self.burst, **changes)], self.run)
        with self.assertRaisesRegex(ValueError, 'Overlapping'):
            scroll_delivery([self.burst, self.burst], self.run)


class GatewayTests(unittest.TestCase):
    def test_split_and_combined_reads_weight_every_byte_once(self):
        conn = connection(('read', 1000, 25, 20, None), ('read', 2000, 30, 10, None),
                          ('sent', 3000, 37, 5, 6), ('sent', 4000, 38, 25, 12))
        all_bytes = gateway_interval(conn, 0, 30)
        self.assertEqual(all_bytes['rfb_bytes'], 30)
        self.assertEqual(all_bytes['websocket_payload_bytes'], 18)
        self.assertEqual(all_bytes['gateway_byte_max_ms'], 3)
        self.assertAlmostEqual(all_bytes['gateway_byte_mean_ms'], (5*2 + 15*3 + 10*2) / 30)
        self.assertAlmostEqual(all_bytes['gateway_thread_cpu_ms'], .013)
        self.assertFalse(all_bytes['shared_read'])
        self.assertFalse(all_bytes['shared_write'])
        # The second compressed message spans two frames. No proportional
        # estimate can recover each frame's bytes on the wire.
        one = gateway_interval(conn, 5, 20)
        self.assertEqual(one['gateway_byte_mean_ms'], 3)
        self.assertTrue(one['shared_read'])
        self.assertTrue(one['shared_write'])
        self.assertIsNone(one['websocket_payload_bytes'])
        other = gateway_interval(conn, 20, 30)
        self.assertEqual(other['gateway_byte_mean_ms'], 2)
        self.assertEqual(other['first_read_us'], 2000)
        self.assertEqual(other['first_write_us'], 4000)

    def test_missing_and_impossible_events_fail_closed(self):
        with self.assertRaises(ValueError):
            streams(dict(truncated=True, events=[]))
        for event in [('sent', 12, 3, 21, 9), ('sent', 9, 2, 5, 5), ('read', 12, 0, 5, None),
                      ('sent', 12, 2, 20, None), ('unknown', 11, 4, 20, 11)]:
            with self.assertRaises(ValueError):
                connection(('read', 10, 1, 20, None), event)
        conn = connection(('read', 10, 1, 20, None), ('sent', 11, 2, 10, 3))
        for bounds in [(0, 11), (3, 3), (4, 2), (-1, 1), (20, 40)]:
            with self.assertRaises(ValueError):
                gateway_interval(conn, *bounds)


class AttributionTests(unittest.TestCase):
    def setUp(self):
        self.exports = {73: [[2000, 3500, 400, 900, 1024]]}
        self.captures = {73: [[3600, 3700, 4600, 4096, 0]]}
        self.encodes = [(73, 5000, 8000, 1, 1, 32768)]
        self.interval = dict(first_read_us=6000, last_read_us=8300, rfb_bytes=32772)
        self.marks = dict(pointer_ns=1_000_000, frame_swapped_ns=1_500_000)

    def match(self):
        return capture_interval((self.exports, self.captures, self.encodes), self.interval, self.marks)

    def test_sealed_export_matched_even_when_gateway_reads_before_encode_returns(self):
        value, reason = self.match()
        self.assertIsNone(reason)
        self.assertEqual(value['frame_inode'], 73)
        self.assertEqual(value['readback_ms'], .9)
        self.assertEqual(value['refresh_ms'], .9)
        self.assertEqual(value['encode_and_send_ms'], 3)
        self.assertEqual(value['qt_swap_to_export_ms'], .5)

    def test_do_not_select_nearest_timestamp_on_ambiguous_input(self):
        self.encodes.append((74, 8100, 8200, 1, 1, 4))
        self.assertEqual(self.match(), (None, 'multiple_or_missing_encodes'))
        self.encodes.pop()
        self.captures[73][0][-1] = 1
        self.assertEqual(self.match(), (None, 'prior_damage_pending'))
        self.exports[73].append(self.exports[73][0])
        self.assertEqual(self.match(), (None, 'missing_or_reused_frame_inode'))
        self.interval['rfb_bytes'] += 1
        self.assertEqual(self.match(), (None, 'rfb_size_mismatch'))

    def test_combined_capture_is_not_a_single_frame(self):
        self.encodes[0] = (73, 5000, 8000, 2, 1, 32768)
        self.assertEqual(self.match(), (None, 'merged_or_reused_capture'))

    def test_marker_correlates_once_and_reports_unknown_samples_separately(self):
        sample = dict(qt_marks=self.marks, rfb_update_ms=4, rfb_complete_to_browser_window_ms=[2, 3],
                      rfb=dict(start_byte=24, end_byte=32796, start_ms=8, complete_ms=12, active_ms=1))
        case = dict(samples=[sample, {}, sample.copy()], clock_offset_bounds_ns=[0, 1_000_000])
        with TemporaryDirectory() as directory:
            run = Path(directory)
            (run/'compositor.log').write_text('delivery_export 73 2000 3500 400 900 1024\n')
            (run/'remote-exporter-1.log').write_text('delivery_capture 73 3600 3700 4600 4096 0\n'
                                                     'delivery_encode 73 5000 8000 1 1 32768\n')
            events = [('read', 6000, 100, 32796, None), ('sent', 6100, 120, 32796, 15000)]
            (run/'remote-delivery.json').write_text(json.dumps(dict(truncated=False, events=events)))
            result = correlate(case, run, lambda values: dict(count=len(values), p95_ms=max(values)))
        self.assertEqual(result['complete_matches'], 1)
        self.assertEqual(result['unassigned'], dict(no_synchronous_marker=1, overlapping_rfb_updates=1))
        self.assertEqual(result['segments']['rfb_bytes'], dict(count=1, p95=32772))
        self.assertNotIn('websocket_payload_bytes', result['segments'])
        self.assertEqual(result['segments']['viewer_between_calls_ms']['p95_ms'], 3)
