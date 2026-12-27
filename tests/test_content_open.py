"""Resolving an application must preserve the chooser's focused row."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

from PySide6.QtCore import QObject, Signal

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'shell'), str(ROOT / 'scripts')]
from content_open import ContentOpen


class Desktop(QObject):
    changed = Signal()
    launchActionFinished = Signal(str, bool, str)

    def record_state(self):
        pass


class ContentOpenTests(unittest.TestCase):
    def test_description_changes_the_launch_target_without_replacing_the_list(self):
        desktop = Desktop()
        chooser = ContentOpen(desktop)
        chooser.content = SimpleNamespace(digest='files', desktop_reveal=False, uris=())
        chooser.rows = [dict(desktop_id='editor.desktop', name='Editor', default=True),
                        dict(desktop_id='viewer.desktop', name='Viewer', default=False)]
        chooser.index = 0
        model = [row.copy() for row in chooser.handlers]
        chooser.awaiting = 'first'
        self.assertFalse(chooser.ready)
        chooser.described('first', dict(status='accepted', desktop_id='editor.desktop',
                                        content_fingerprint='files', entry_fingerprint='approved'))
        self.assertEqual(chooser.handlers, model)
        self.assertTrue(chooser.ready)
        self.assertEqual(chooser.target['entry_fingerprint'], 'approved')
        self.assertEqual(chooser.snapshot()['handlers'][0]['entry_fingerprint'], 'approved')

        chooser.awaiting = 'second'
        self.assertFalse(chooser.ready)
        chooser.described('second', dict(status='refused', reason='Changed'))
        self.assertEqual(chooser.handlers, model)
        self.assertFalse(chooser.ready)
        self.assertEqual(chooser.target['entry_fingerprint'], '')
        self.assertTrue(chooser.messageIsFailure)

        chooser.rows[0]['name'] = 'Another Editor'
        self.assertNotEqual(chooser.handlers, model)
