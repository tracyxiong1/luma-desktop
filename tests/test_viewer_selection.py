"""Check the synthetic Notes and Chrome fixtures without starting a browser."""
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    fixture = runpy.run_path(str(SCRIPTS / 'verify-viewer-selection.py'))
    sample = fixture['chrome_selection_sample']


class NotesSelectionTest(unittest.TestCase):
    def test_drag_requires_the_current_selection_and_a_matching_displayed_frame(self):
        matches = fixture['notes_view_matches']
        drag = dict(anchor=0, cursor=17, scroll_y=0)
        reverse = dict(anchor=17, cursor=0, scroll_y=0)
        home = dict(anchor=0, cursor=0, scroll_y=0)
        wheel = dict(anchor=0, cursor=17, scroll_y=4)
        sample = dict(selection=[0, 17], chrome=dict(editorView=drag))
        self.assertTrue(matches(sample, drag))
        self.assertFalse(matches(sample, wheel))
        self.assertFalse(matches(sample, reverse))
        sample['selection'] = [0, 0]
        self.assertFalse(matches(sample, drag))
        self.assertFalse(matches(sample, home))
        sample['chrome']['editorView'] = home
        self.assertTrue(matches(sample, home))
        sample['selection'] = [0, 17]
        self.assertFalse(matches(sample, home))
        sample['chrome']['editorView'] = reverse
        self.assertTrue(matches(sample, reverse))
        sample['chrome']['editorView'] = wheel
        self.assertTrue(matches(sample, wheel))
        sample['selection'] = [0, 0]
        self.assertFalse(matches(sample, wheel))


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

    def test_scroll_and_pointer_coordinates_must_be_finite(self):
        for fields in ('1|2|0|nan', 'inf|2|0|15', '2|3|-inf|15'):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                sample(f'Luma Chromium|{fields}|0|17|17||end')
        self.assertEqual(sample('Luma Chromium|20.5|28.25|11.75|15|0|17|17||end')[:4],
                         [20.5, 28.25, 11.75, 15])

    def test_selection_offsets_are_still_integer_character_counts(self):
        with self.assertRaises(ValueError):
            sample('Luma Chromium|260|56|0.5|15|0|17.5|17||end')


class ChromeFindTest(unittest.TestCase):
    def test_waits_for_finished_click_and_selection_in_this_tab(self):
        ready = fixture['find_field_ready']
        for title in ('Beta|b|INPUT|1|LumaSearch|1|end', 'Beta|b|INPUT|1||1|end',
                      'Beta|b|INPUT|1|LumaSearch|2|end', 'Beta|b|INPUT|0||2|end',
                      'Alpha|b|INPUT|1||2|end', 'Beta|bb|INPUT|1||2|end'):
            self.assertFalse(ready(title, 'Beta', 'b', 2), title)
        clicked = 'Beta|b|INPUT|1||2|end - Chrome'
        self.assertTrue(ready(clicked, 'Beta', 'b', 2))
        self.assertFalse(ready(clicked, 'Beta', 'b', 2, selected=True))
        self.assertTrue(ready('Beta|b|INPUT|1|b|2|end', 'Beta', 'b', 2, selected=True))

    def test_prior_round_cannot_acknowledge_edit_selection_or_paste(self):
        rounds = fixture['FIND_ROUNDS']
        self.assertEqual(len(rounds), 4)
        for index, (key, match) in enumerate(rounds):
            self.assertTrue(len(key) == 1 and key.islower())
            self.assertTrue(match.isascii() and match.isalpha())
            for old_key, old_match in rounds[:index]:
                self.assertNotEqual(key, old_key)
                self.assertNotIn(match.lower(), old_match.lower())
                self.assertNotIn(old_match.lower(), match.lower())
