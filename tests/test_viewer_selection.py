"""Check the synthetic Chrome fixture without starting a browser."""
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    fixture = runpy.run_path(str(SCRIPTS / 'verify-viewer-selection.py'))
    sample = fixture['chrome_selection_sample']


class ChromeSelectionTest(unittest.TestCase):
    def test_wheel_failure_distinguishes_position_and_selection(self):
        for offset, selected, result in [
            (75.5, [0, 17, 17], 'fractional selection=match'),
            (80.0, [0, 17, 17], 'stale selection=match'),
            (75.0, [0, 0, 0], 'match selection=lost'),
            (74.0, [17, 0, 17], 'other selection=changed'),
        ]:
            flags = fixture['chrome_wheel_result'](3, [0, 80], [0, 75], [0.0, offset, *selected])
            self.assertEqual(flags, 'CI_CHROME wheel step=3 scroll=' + result)

    def test_subpixel_position_is_not_a_completed_wheel_step(self):
        title = 'Luma Chromium|260|56|0|15.199999809265137|0|17|17||end'
        target = [0, 15, 0, 17, 17]
        self.assertNotEqual(sample(title)[2:], target)
        self.assertEqual(sample(title.replace('260|56', '260.5|56'))[:2], [260.5, 56])
        self.assertEqual(sample(title.replace('15.199999809265137', '15'))[2:], target)

    def test_selection_offsets_are_still_integer_character_counts(self):
        with self.assertRaises(ValueError):
            sample('Luma Chromium|260|56|0.5|15|0|17.5|17||end')
