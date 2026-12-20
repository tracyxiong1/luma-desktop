"""Application labels are presentation data, never icon resource paths."""
from pathlib import Path
import sys
import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'shell'), str(ROOT/'scripts')]
from notifications import Notifications
from notification_service import NotificationService


class NotificationBadges(unittest.TestCase):
    def mark(self, name):
        return Notifications.applicationBadge(None, name)

    def test_first_and_last_words(self):
        for name, expected in [('Luma fixture', 'LF'), ('  my desktop app  ', 'MA'),
                               ('系统设置', '系'), ('3D Viewer', '3V'), ('ß', 'S')]:
            with self.subTest(name=name):
                mark = self.mark(name)
                self.assertEqual(mark['initials'], expected)
                self.assertIn(mark['colorIndex'], range(6))

    def test_equivalent_names_have_the_same_mark(self):
        self.assertEqual(self.mark(' École '), self.mark('E\u0301cole'))
        self.assertEqual(self.mark('E\u0301cole')['initials'], 'É')

    def test_bell_fallback(self):
        for name in ('', '   ', '🌙', '<b>', '/tmp/image.png'):
            self.assertEqual(self.mark(name)['initials'], '')


    def test_files_name_and_icon_cannot_select_dock_artwork(self):
        published = []
        with TemporaryDirectory() as directory:
            service = NotificationService(None, Mock(), published.append, None, Path(directory)/'quiet')
            service.post_trash_notice(dict(title='Restored', body='One item'))
            self.assertTrue(published[-1]['banner']['dock_files'])
            self.assertTrue(published[-1]['history'][0]['dock_files'])
            service.notify(SimpleNamespace(sender=':1.2', body=[
                'Files', 0, 'org.luma.Files', 'Client message', '', [], {'dock_files': True}, 0]))
            self.assertTrue(published[-1]['banner']['dock_files'])
            self.assertEqual([r['dock_files'] for r in published[-1]['history']], [False, False])
            service.pending.pop(next(iter(service.pending)))
            service.update_view()
            self.assertFalse(published[-1]['banner']['dock_files'])


if __name__ == '__main__':
    unittest.main()
