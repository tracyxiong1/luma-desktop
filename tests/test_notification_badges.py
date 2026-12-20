"""Application labels are presentation data, never icon resource paths."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'shell'), str(ROOT/'scripts')]
from notifications import Notifications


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


if __name__ == '__main__':
    unittest.main()
