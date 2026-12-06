from pathlib import Path
import runpy
import unittest


verifier = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/verify-live-touchpad.py'))
diagonal_scroll = verifier['diagonal_scroll']
reversed_pinch = verifier['reversed_pinch']
host_pinch_events = verifier['host_pinch_events']
horizontal_swipe = verifier['horizontal_swipe']
host_swipe_events = verifier['host_swipe_events']


def finger_frames(*frames):
    return [event for frame in frames for event in ('axis source 1', *frame, 'axis frame')]


class TouchpadScrollTests(unittest.TestCase):
    def test_axes_exchanging_in_one_frame_do_not_overlap(self):
        self.assertFalse(diagonal_scroll(finger_frames(
            ('axis value 1 4.25',),
            ('axis stop 1', 'axis value 0 -7'),
            ('axis stop 0',),
        )))

    def test_axes_started_in_separate_frames_overlap_and_both_stop(self):
        frames = (('axis value 1 4.25',), ('axis value 0 -7',), ('axis stop 1',))
        self.assertFalse(diagonal_scroll(finger_frames(*frames)))
        self.assertTrue(diagonal_scroll(finger_frames(*frames, ('axis stop 0',))))

    def test_both_axes_can_move_and_stop_in_the_same_frame(self):
        self.assertTrue(diagonal_scroll(finger_frames(
            ('axis value 1 4.25', 'axis value 0 -7', 'axis stop 1', 'axis stop 0'),
        )))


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


class TouchpadSwipeTests(unittest.TestCase):
    def test_host_direction_uses_net_horizontal_displacement(self):
        swipe = 'zwp_pointer_gesture_swipe_v1@37'
        trace = '\n'.join([
            f'{swipe}.begin(12, 43, wl_surface@3, 3)',
            f'{swipe}.update(44, 25.0, -4.0)',
            f'{swipe}.update(45, -100.0, 8.0)',
            f'{swipe}.end(12, 46, 0)',
        ])
        events = host_swipe_events(trace)
        self.assertTrue(horizontal_swipe(events))
        self.assertTrue(horizontal_swipe(events, -1))
        self.assertFalse(horizontal_swipe(events, 1))

    def test_vertical_cancelled_or_separate_swipes_do_not_pass_for_the_desktop(self):
        cases = [
            ['swipe begin 3', 'swipe update -5 -50', 'swipe end 0'],
            ['swipe begin 3', 'swipe update -50 -5', 'swipe end 1'],
            ['swipe begin 4', 'swipe update -50 -5', 'swipe end 0'],
            ['swipe begin 3', 'swipe update -50 -5', 'swipe begin 3',
             'swipe update 10 1', 'swipe end 0'],
        ]
        for events in cases:
            with self.subTest(events=events):
                self.assertFalse(horizontal_swipe(events, -1))
