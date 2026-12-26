"""Expected X11 client sizes use hints and logical work areas only."""
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    fitted_size = runpy.run_path(str(SCRIPTS/'verify-x11-floating-reflow.py'))['fitted_size']


class FloatingReflowTests(unittest.TestCase):
    def test_unconstrained_gtk_keeps_each_axis_that_already_fits(self):
        for width, height, expected in (
                (640, 332, (640, 332)), (640, 354, (640, 354)), (900, 526, (900, 526)),
                (1280, 354, (920, 354)), (1280, 774, (920, 688))):
            area = dict(x=0, y=28, width=width, height=height)
            self.assertEqual(fitted_size(area, (920, 688)), expected)

    def test_fixed_aspect_uses_the_largest_complete_cell_count_on_both_axes(self):
        hints = dict(minimum=[360, 270], base=[0, 0], increments=[16, 12], aspect=[4, 3, 4, 3])
        for width, height, expected in (
                (640, 332, (432, 324)), (640, 354, (464, 348)), (419, 354, (416, 312))):
            self.assertEqual(fitted_size(dict(width=width, height=height), (896, 672), **hints), expected)

    def test_single_axis_overflow_rounds_only_the_impossible_axis_up(self):
        for height, expected in ((332, (816, 332)), (354, (816, 352))):
            area = dict(width=640, height=height)
            self.assertEqual(fitted_size(area, (896, 672), minimum=(803, 180), increments=(16, 4)), expected)
            self.assertEqual(fitted_size(area, (896, 672), minimum=(180, 603), increments=(16, 8)), (640, 608))

    def test_xterm_grid_includes_nonzero_base_and_never_exceeds_requested_size(self):
        hints = dict(base=(4, 4), increments=(6, 13))
        self.assertEqual(fitted_size(dict(width=640, height=354), (874, 602), **hints), (640, 342))
        self.assertEqual(fitted_size(dict(width=900, height=526), (874, 602), **hints), (874, 524))
