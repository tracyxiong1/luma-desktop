"""Desktop reader handoff in the Shell, without a display or an inotify quota."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QObject

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'shell'), str(ROOT/'scripts'), *sys.path]):
    import desktop_items


class DesktopReader(unittest.TestCase):
    def setUp(self):
        self.app = QCoreApplication.instance() or QCoreApplication([])
        desktop = QObject()
        desktop.contentOpen = Mock(item_origin='')
        factory = patch.object(desktop_items, 'QProcess')
        self.worker = factory.start()
        self.addCleanup(factory.stop)
        self.child = self.worker.return_value
        with patch.object(desktop_items, 'DesktopVisibilityPreference', return_value=Mock(shown=True)), \
                patch.object(desktop_items, 'QStandardPaths') as paths:
            paths.writableLocation.return_value = str(ROOT/'Desktop')
            self.items = desktop_items.DesktopItems(desktop, Mock(desktopItemOrder='name'))
        self.addCleanup(self.items.close)
        self.assertIs(self.items.process, self.child)

    def queue(self, uri, *, polling=False):
        value = dict(rows=[dict(uri=uri)], message='')
        if polling:
            value['watch_mode'] = 'poll'
        data = json.dumps(value).encode() + b'\n'
        self.child.bytesAvailable.return_value = len(data)
        self.child.canReadLine.return_value = True
        self.child.readLine.return_value = data

    def start_poll(self):
        self.queue('file:///before', polling=True)
        self.items.receive(self.child)
        self.assertTrue(self.items.rescan.isActive())
        self.assertEqual(self.items.rescan.interval(), 2500)
        self.items.rescan.stop()  # A single-shot timer disarms before retry.
        self.child.write.return_value = 1
        self.items.retry()
        self.child.write.assert_called_once_with(b'\n')
        self.assertTrue(self.items.deadline.isActive())

    def test_event_during_restored_listing_drains_reply_and_schedules_rescan(self):
        self.start_poll()
        self.queue('file:///after')
        self.items.finish(self.child, True)
        self.assertEqual(list(self.items.items), ['file:///after'])
        self.assertFalse(self.items.deadline.isActive())
        self.assertIsNone(self.items.process)
        self.assertTrue(self.items.rescan.isActive())
        self.assertEqual(self.items.rescan.interval(), 200)

    def test_reopen_before_restored_reader_finishes_does_not_back_off(self):
        self.start_poll()
        self.queue('file:///after')
        self.items.receive(self.child)
        self.assertFalse(self.items.rescan.isActive())
        self.items.preference.shown = False
        self.items.preference_changed()
        self.child.kill.assert_called_once_with()
        self.items.preference.shown = True
        self.items.preference_changed()
        self.worker.assert_called_once()
        self.items.finish(self.child, False)
        self.assertFalse(self.items.items)
        self.assertFalse(self.items.error)
        self.assertIsNone(self.items.process)
        self.assertTrue(self.items.rescan.isActive())
        self.assertEqual(self.items.rescan.interval(), 0)

    def test_staying_hidden_cancels_polling_and_releases_the_reader(self):
        self.queue('file:///before', polling=True)
        self.items.receive(self.child)
        self.items.preference.shown = False
        self.items.preference_changed()
        self.items.finish(self.child, False)
        self.child.kill.assert_called_once_with()
        self.child.deleteLater.assert_called_once_with()
        self.assertIsNone(self.items.process)
        self.assertFalse(self.items.rescan.isActive())

    def test_failed_retry_without_a_listing_keeps_backoff(self):
        self.start_poll()
        self.child.bytesAvailable.return_value = 0
        self.child.canReadLine.return_value = False
        self.items.finish(self.child, False)
        self.assertTrue(self.items.error)
        self.assertTrue(self.items.rescan.isActive())
        self.assertEqual(self.items.rescan.interval(), 2500)
