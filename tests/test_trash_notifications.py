"""Queued Dock drops keep the undo target bound to the visible banner."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from notification_service import NotificationService


class TrashNotifications(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.loop = Mock()
        self.loop.call_later.side_effect = lambda *args: Mock()
        self.service = NotificationService(Mock(), Mock(), Mock(), self.loop, Path(directory.name)/'quiet')

    def drop(self):
        batch = str(uuid4())
        self.service.post_trash_notice(dict(title='Moved', body='', batch=batch, label='Undo'))
        return batch

    def test_second_drop_extends_only_the_first_banner_once(self):
        first = self.drop()
        notice = self.service.current()
        self.service.presented(notice.ticket)
        original = self.service.expiry[notice.identity]
        second = self.drop()
        original.cancel.assert_called_once_with()
        self.drop()
        self.assertEqual(self.loop.call_later.call_count, 2)
        self.assertEqual(self.service.invoke(notice.ticket, 'undo')['id'], first)
        self.assertEqual(self.service.current().trash_batch, second)
        self.assertIsNone(self.service.invoke(notice.ticket, 'undo'))
        self.assertEqual(self.service.current().trash_batch, second)

    def test_unpainted_banner_does_not_start_a_timer(self):
        self.drop()
        self.drop()
        self.loop.call_later.assert_not_called()


if __name__ == '__main__':
    unittest.main()
