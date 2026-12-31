"""Check Notes recovery samples without launching a desktop."""
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    fixture = runpy.run_path(str(SCRIPTS / 'verify-notes-view-recovery.py'))


class NotesViewRecoveryTest(unittest.TestCase):
    def test_wait_for_all_five_backward_steps_below_the_fold(self):
        for anchor, cursor, scroll, ready in (
            (1762, 1758, 631, False),
            (1757, 1762, 631, False),
            (1762, 1757, 0, False),
            (1762, 1757, 631, True),
        ):
            view = dict(anchor=anchor, cursor=cursor, scroll_y=scroll)
            snapshot = dict(selection=sorted((anchor, cursor)), chrome=dict(editorView=view))
            with self.subTest(view=view), patch.object(fixture['notes'], 'diagnostic',
                                                       return_value=(None, snapshot)) as read:
                self.assertEqual(fixture['backward_selection'](None, None), view if ready else None)
                read.assert_called_once_with(None, None, 1)

    def test_a_previous_frame_cannot_confirm_a_changed_range(self):
        view = dict(anchor=1762, cursor=1757, scroll_y=775)
        snapshot = dict(selection=[1757, 1762], chrome=dict(editorView=view))
        with patch.object(fixture['notes'], 'diagnostic', return_value=(None, snapshot)):
            read = fixture['read_view']
            self.assertEqual(read(None, None, 1), view)
            snapshot['selection'] = [1757, 1757]
            self.assertEqual(read(None, None, 1), {})
            snapshot['chrome']['editorView'] = dict(view, anchor=1757)
            self.assertEqual(read(None, None, 1)['anchor'], 1757)
            del snapshot['selection']
            self.assertEqual(read(None, None, 1), {})
