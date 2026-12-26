"""An X11 resize may complete before Firefox reports the new CSS viewport."""
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    FirefoxViewport = runpy.run_path(str(SCRIPTS/'verify-remote-dual-output.py'))['FirefoxViewport']


class FirefoxViewportTests(unittest.TestCase):
    def viewport(self, samples, scale=2, outer=(1364, 820)):
        view = FirefoxViewport.__new__(FirefoxViewport)
        view.page = Mock()
        view.page.evaluate.return_value = scale
        view.window = 'test'
        view.viewport_size = Mock(side_effect=[dict(css=size, visual=size) for size in samples])
        view.xdotool = Mock(return_value=f'WIDTH={outer[0]}\nHEIGHT={outer[1]}')
        return view

    def resizes(self, view):
        return [call.args[-2:] for call in view.xdotool.call_args_list if call.args[0] == 'windowsize']

    def test_late_layout_does_not_apply_the_native_delta_twice(self):
        for late in ([682, 360], [682, 740], [1400, 360]):
            with self.subTest(late=late), patch('validation.time') as clock:
                clock.monotonic.side_effect = [0, 1, 2]
                view = self.viewport([[682, 360], late, [1400, 740]])
                view(1400, 740, 2)
                self.assertEqual(self.resizes(view), [(2800, 1580)])
                self.assertEqual(view.attempts[0]['stale'], 1)

    def test_stalled_layout_fails_without_another_resize(self):
        view = self.viewport([[682, 360]]*4)
        with patch('validation.time') as clock:
            clock.monotonic.side_effect = [0, 1, 4]
            with self.assertRaisesRegex(AssertionError, 'Firefox layout'):
                view(1400, 740, 2)
        self.assertEqual(self.resizes(view), [(2800, 1580)])

    def test_one_css_pixel_correction_survives_fractional_zoom(self):
        # Neither the X11 geometry nor the DOM moved on the first 1 px request.
        view = self.viewport([[1280, 720], [1280, 720], [1281, 720]], scale=1.25, outer=(1600, 1000))
        view(1281, 720, 1.25)
        self.assertEqual(self.resizes(view), [(1601, 1000)]*2)
        stuck = self.viewport([[1280, 720]]*4, scale=1.25, outer=(1600, 1000))
        with self.assertRaisesRegex(AssertionError, 'differs from'):
            stuck(1281, 720, 1.25)
