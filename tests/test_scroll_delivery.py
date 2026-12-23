from pathlib import Path
import runpy
import unittest


summarize = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                              'scripts/measure-preview-scroll.py'))['summarize_delivery']


class DeliveryTest(unittest.TestCase):
    def test_partial_frames_across_pauses(self):
        timeline = dict(inputs=[0, 700], changes=[200, 350, 400, 600, 850])
        frames = [dict(start=10, end=220), dict(start=300, end=450),
                  dict(start=500, end=800)]
        self.assertEqual(summarize(timeline, frames),
                         dict(count=2, duration_ms=350, fragmented_ms=220, remaining_ms=130))

    def test_no_stall(self):
        self.assertEqual(summarize(dict(inputs=[0, 900], changes=[400, 549]), [])['count'], 0)
