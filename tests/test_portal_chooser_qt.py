"""The private chooser cannot change its decision while Qt shuts down."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    from portal_uri_chooser import ChoiceDecision


class PortalChooserTests(unittest.TestCase):
    def setUp(self):
        self.app = Mock()
        self.decision = ChoiceDecision(self.app)
        self.offer = dict(generation=4, choices=[dict(choice='A'), dict(choice='B')])

    def test_cancel_beats_a_queued_open(self):
        self.decision.finish(self.offer, -1)
        self.decision.finish(self.offer, 1)
        self.assertEqual(self.decision.reply, dict(choice=None, generation=4))
        self.app.quit.assert_called_once_with()

    def test_window_close_cannot_be_undone(self):
        self.decision.finish(self.offer, -1, closing=True)
        self.decision.finish(self.offer, 0)
        self.assertEqual(self.decision.reply, dict(choice=None, generation=4))
        self.app.quit.assert_not_called()

    def test_invalid_index_cannot_be_replaced(self):
        self.decision.finish(self.offer, 2)
        self.decision.finish(self.offer, 0)
        self.assertEqual(self.decision.reply, dict(choice=None, generation=4))

    def test_quit_preserves_the_generation_and_choice_seen_at_confirmation(self):
        def during_quit():
            self.offer.update(generation=5, choices=[dict(choice='C')])
            self.decision.finish(self.offer, 0)
            self.decision.finish(self.offer, -1, closing=True)
        self.app.quit.side_effect = during_quit
        self.decision.finish(self.offer, 1)
        self.assertEqual(self.decision.reply, dict(choice='B', generation=4))
        self.app.quit.assert_called_once_with()
