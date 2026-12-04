from pathlib import Path
import runpy
import unittest


verifier = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/verify-live-touchpad.py'))
reversed_pinch = verifier['reversed_pinch']
host_pinch_events = verifier['host_pinch_events']


class TouchpadReversalTests(unittest.TestCase):
    def test_gradual_reversal_from_host_events(self):
        pinch = 'zwp_pointer_gesture_pinch_v1@17'
        scales = (1.0, 1.02, 1.04, 1.06, 1.08, 1.06, 1.04, 1.02)
        trace = '\n'.join([
            f'{pinch}.begin(8, 53, wl_surface@6, 2)',
            *(f'{pinch}.update({54 + index}, 0, 0, {scale}, 0)' for index, scale in enumerate(scales)),
            f'{pinch}.end(9, 62, 0)',
        ])
        self.assertTrue(reversed_pinch(host_pinch_events(trace)))

    def test_separate_pinch_gestures_do_not_share_peaks(self):
        self.assertFalse(reversed_pinch([
            'pinch begin 2', 'pinch update 0 0 1.08 0', 'pinch end 0',
            'pinch begin 2', 'pinch update 0 0 0.92 0', 'pinch end 0',
        ]))

    def test_cancelled_or_insufficient_reversal_does_not_pass(self):
        for scale, cancelled in ((1.01, 1), (1.07, 0)):
            with self.subTest(scale=scale, cancelled=cancelled):
                self.assertFalse(reversed_pinch([
                    'pinch begin 2', 'pinch update 0 0 1.08 0',
                    f'pinch update 0 0 {scale} 0', f'pinch end {cancelled}',
                ]))
