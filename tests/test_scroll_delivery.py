from pathlib import Path
import runpy
import tempfile
import unittest


metrics = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                              'scripts/measure-preview-scroll.py'))
summarize = metrics['summarize_delivery']


class DeliveryTest(unittest.TestCase):
    def test_partial_frames_across_pauses(self):
        timeline = dict(inputs=[0, 700], changes=[200, 350, 400, 600, 850])
        frames = [dict(start=10, end=220), dict(start=300, end=450),
                  dict(start=500, end=800)]
        self.assertEqual(summarize(timeline, frames),
                         dict(count=2, duration_ms=350, fragmented_ms=220, remaining_ms=130,
                              fragmented_by_update_ms=dict(copy_rect=0, other=0, unclassified=220),
                              gaps_200ms=[dict(start_ms=400, duration_ms=200, updates=2,
                                               before_ms=0, fragmented_ms=150, between_ms=50, after_ms=0)]))

    def test_mixed_update_counts_once_and_clips_to_visible_pause(self):
        timeline = dict(inputs=[0, 800], changes=[100, 400, 500, 710])
        frames = [dict(start=130, end=200, rectangles=[dict(encoding=7), dict(encoding=1)]),
                  dict(start=220, end=370, rectangles=[dict(encoding=5)]),
                  dict(start=375, end=395, rectangles=[])]
        self.assertEqual(summarize(timeline, frames),
                         dict(count=2, duration_ms=510, fragmented_ms=240, remaining_ms=270,
                              fragmented_by_update_ms=dict(copy_rect=70, other=150, unclassified=20),
                              gaps_200ms=[dict(start_ms=100, duration_ms=300, updates=3,
                                               before_ms=30, fragmented_ms=240, between_ms=25, after_ms=5),
                                          dict(start_ms=500, duration_ms=210, updates=0)]))

    def test_no_stall(self):
        self.assertEqual(summarize(dict(inputs=[0, 900], changes=[400, 549]), [])['count'], 0)

    def test_panel_during_scroll(self):
        timeline = dict(epoch_ms=58000, inputs=[0, 4700])
        log = ('capture 59999 592 16 1616 1172 0 0 0 1\n'
               'capture 60123 592 314 1376 874 0 0 0 1\n'
               'capture 60400 592 16 1616 1172 0 0 0 1\n'
               'capture 62701 2150 16 58 30 0 0 0 1\n')
        self.assertEqual(metrics['panel_rollover'](timeline, log),
                         dict(boundary_ms=2000, captures=[dict(ms=2400, rect=[592, 16, 1616, 1172])]))
        timeline['inputs'] = [0, 1900]
        self.assertFalse(metrics['panel_rollover'](timeline, log)['captures'])

    def test_panel_attribution_stops_on_send_or_next_capture(self):
        timeline = dict(epoch_ms=58000, inputs=[0, 4700])
        log = ('capture 60000 592 16 1616 1172 1 0 0 1\n'
               'damage 40000 40000 20\nsparse 10 80000 180000\nsend 60010 3 12 1234 -1\n'
               'sparse 2 100 200\ncapture 60100 2150 16 58 30 0 0 0 1\n'
               'capture 60120 592 314 1376 874 0 0 0 1\ndamage 0 11200 0\n')
        first, second = metrics['panel_rollover'](timeline, log)['captures']
        self.assertEqual(first['sparse'], dict(pieces=10, pixels=80000, bounds=180000))
        self.assertEqual((first['copied_pixels'], first['quality']), (40000, 3))
        self.assertNotIn('copied_pixels', second)

    def test_page_samples_keep_fractional_offsets_and_exclude_previous_burst(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'luma-scroll.txt'
            log.write_text('16000\n16120\n16000.5')
            log.with_suffix('.events').write_text('100\n120\n140')
            self.assertEqual(metrics['page_samples'](log, 1), [[120, 16120], [140, 16000.5]])
            with self.assertRaises(AssertionError):
                metrics['page_samples'](log, 3)
            log.write_text('16000\n16120')
            with self.assertRaises(AssertionError):
                metrics['page_samples'](log)

    def test_reverse_segments_expose_cancellation_with_zero_net_input(self):
        wheel = [[i, 0, dy] for i, dy in enumerate((120, 0, 240, -240, 120, -240))]
        self.assertEqual(metrics['wheel_segments'](wheel), [360, -240, 120, -240])
