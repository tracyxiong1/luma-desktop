import unittest

from shell.catalog_search import ranked_entries
from shell.menu_label import launcher_entry


class LauncherOrderTests(unittest.TestCase):
    def setUp(self):
        self.entries = [
            dict(desktop_id='beta.desktop', name='Beta'),
            dict(desktop_id='alpha.desktop', name='Alpha'),
            dict(desktop_id='alphabet.desktop', name='Alphabet'),
        ]
        self.pins = ['missing.desktop', 'alphabet.desktop', 'beta.desktop']

    def names(self, query, pins=()):
        return [row['name'] for row in ranked_entries(self.entries, query, pins=pins)]

    def test_only_empty_search_follows_pins(self):
        self.assertEqual(self.names('  ', self.pins), ['Alphabet', 'Beta', 'Alpha'])
        self.assertEqual(self.names(''), ['Alpha', 'Alphabet', 'Beta'])
        self.assertEqual(self.names('alpha', self.pins), ['Alpha', 'Alphabet'])

    def test_translated_name_keeps_original_search_terms_and_identity(self):
        original = dict(desktop_id='org.luma.Files.desktop', name='Files', keywords=['folder'])
        entry = launcher_entry(original, lambda context, name: '文件管理器')
        self.assertEqual(entry['name'], '文件管理器')
        self.assertEqual(original['keywords'], ['folder'])
        self.assertEqual(original['name'], 'Files')
        for term in ('文件管理器', 'Files', 'folder'):
            result, = ranked_entries([entry], term)
            self.assertEqual(result['desktop_id'], original['desktop_id'])
