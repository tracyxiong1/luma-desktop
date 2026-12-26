"""The capture process may deliver several completed gestures before exec returns."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from portal_screenshot_ui import CaptureDecision


class CaptureDecisionTests(unittest.TestCase):
    def setUp(self):
        self.app = Mock()
        self.decision = CaptureDecision(self.app)
        self.closed, = self.app.lastWindowClosed.connect.call_args.args

    def test_cancel_before_pointer_approval_is_final(self):
        self.decision.review(False, 0, None)
        self.decision.review(True, 0, None)
        self.assertEqual(self.decision.reply, 'canceled')
        self.app.quit.assert_called_once_with()

    def test_quit_cannot_replace_a_completed_review(self):
        def during_quit():
            self.closed()
            self.decision.review(False, 0, None)

        self.app.quit.side_effect = during_quit
        self.decision.review(True, 0, None)
        self.assertEqual(self.decision.reply, 'approved')
        self.app.quit.assert_called_once_with()

    def test_window_close_prevents_late_area_or_screen_selection(self):
        self.closed()
        self.decision.finish([5, 6, 7, 8])
        self.decision.review(True, 0, ['Display'])
        self.assertEqual(self.decision.reply, 'canceled')
        self.app.quit.assert_not_called()

    def test_invalid_screen_choice_cannot_be_repaired_by_a_later_click(self):
        self.decision.review(True, -1, ['Display'])
        self.decision.review(True, 0, ['Display'])
        self.assertEqual(self.decision.reply, 'canceled')

    def test_source_zero_and_window_zero_are_valid(self):
        self.decision.review(True, 0, ['first', 'second'])
        self.decision.review(True, 1, ['first', 'second'])
        self.assertEqual(self.decision.reply, '0')
        window = CaptureDecision(Mock())
        window.finish(0)
        self.assertEqual(window.reply, '0')

    def test_region_and_color_reply_keep_the_original_coordinates(self):
        for values in ([10, 12], [25, 32, 45, 64]):
            with self.subTest(values=values):
                answer = CaptureDecision(Mock())
                expected = values.copy()
                answer.finish(values)
                values[0] += 5
                answer.finish(values)
                answer.finish()
                self.assertEqual(json.loads(answer.reply), expected)

    def test_picker_cancel_blocks_late_selection(self):
        self.decision.finish()
        self.decision.finish(0)
        self.assertEqual(self.decision.reply, 'canceled')
