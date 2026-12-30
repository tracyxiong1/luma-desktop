"""Boundaries and identity checks on the Files transient folder search."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'files'), str(ROOT/'scripts'), *sys.path]):
    import file_search_worker as launcher
    import folder_search_worker as worker


class FolderSearchTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory()))
        self.home = base/'home'
        self.home.mkdir()
        self.outside = base/'outside'
        self.outside.mkdir()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), XDG_STATE_HOME=str(self.home/'state')))

    def query(self, term, *, scope=None, exclude=(), target=None, identity=None):
        scope = scope or self.home
        stamp = scope.stat()
        return worker.search_folder(dict(path=str(scope), query=term, target=target, exclude=exclude,
            directory_identity=identity or dict(dev=stamp.st_dev, ino=stamp.st_ino)))

    def test_names_only_literal_unicode_scope_and_relative_folders(self):
        for location in ('', 'Briefs', 'Briefs/Final'):
            folder = self.home/location
            folder.mkdir(exist_ok=True)
            (folder/'Café 10%.txt').touch()
        (self.home/'body.txt').write_text('Café 10%')
        (self.home/'Café 10%').mkdir()
        (self.home/'Café 10%/other.txt').touch()
        (self.home/'Café 01%.txt').touch()
        with patch.object(launcher, 'Contents', side_effect=AssertionError('No document index')):
            found = self.query('Cafe\u0301 10%')
        self.assertFalse(found['limited'])
        self.assertEqual([(r['detail'], r['folder']) for r in found['rows']],
                         [('', True), ('', False), ('Briefs', False), ('Briefs/Final', False)])
        rows = self.query('CAFÉ 10%', scope=self.home/'Briefs')['rows']
        self.assertEqual([r['detail'] for r in rows], ['', 'Final'])
        for row in rows:
            self.assertTrue(self.query('10%', target=row, scope=self.home/'Briefs')['matches'])
        self.assertEqual(self.query('   ')['rows'], [])

    def test_private_locations_links_and_special_files_are_not_searchable(self):
        for location in ('.Hidden', 'Downloads', 'state', 'Session', 'Profile', 'Live', 'Safe'):
            folder = self.home/location
            folder.mkdir()
            (folder/'Tide.txt').touch()
        (self.home/'Session/session.json').touch()
        (self.home/'Session/shell-state.json').touch()
        (self.home/'Profile'/worker.PROFILE_LOCK).touch()
        (self.home/'Live/remote-url').touch()
        (self.outside/'Tide.txt').touch()
        (self.home/'Tide.alias').symlink_to(self.outside/'Tide.txt')
        (self.home/'Tide.link').symlink_to(self.outside)
        (self.home/'Safe/.Tide').touch()
        (self.home/'Safe/Loop').symlink_to(self.home)
        os.mkfifo(self.home/'Tide.pipe')
        excluded = [str(self.home/'Downloads')]
        self.assertEqual([r['detail'] for r in self.query('Tide', exclude=excluded)['rows']], ['Safe'])
        for query in ('Live', 'Session', 'Profile', 'Downloads', 'state', '.Hidden', 'Loop'):
            self.assertFalse(self.query(query, exclude=excluded)['rows'], query)
        for scope in (self.home/'Session', self.home/'state', self.home/'.Hidden', self.home/'Downloads',
                      self.home/'Tide.link', self.home/'../outside', self.outside):
            self.assertTrue(self.query('Tide', scope=scope, exclude=excluded)['unavailable'])

    def test_new_mount_and_new_session_are_excluded_at_reveal(self):
        docs = self.home/'Briefs'
        docs.mkdir()
        (docs/'Tide.txt').touch()
        row, = self.query('Tide')['rows']
        with patch.object(worker, 'read_mounts', return_value={1: (str(docs), 'ext4', False)}):
            self.assertEqual(self.query('Tide')['rows'], [])
            self.assertFalse(self.query('Tide', target=row)['matches'])
        with patch.object(worker, 'mount_id', side_effect=lambda fd: 7 if os.fstat(fd).st_ino == docs.stat().st_ino else 6):
            self.assertEqual(self.query('Tide')['rows'], [])
            self.assertFalse(self.query('Tide', target=row)['matches'])
        (docs/worker.PROFILE_LOCK).touch()
        self.assertFalse(self.query('Tide', target=row)['matches'])

    def test_replacement_moved_ancestor_and_deleted_file_cannot_be_revealed(self):
        docs = self.home/'Briefs'
        docs.mkdir()
        tide = docs/'Tide#1?.txt'
        tide.touch()
        row, = self.query('Tide')['rows']
        self.assertTrue(self.query('Tide', target=row)['matches'])
        tide.rename(docs/'previous.txt')
        self.assertFalse(self.query('Tide', target=row)['matches'])
        tide.touch()
        self.assertFalse(self.query('Tide', target=row)['matches'])
        current, = self.query('Tide')['rows']
        docs.rename(self.outside/'moved')
        docs.symlink_to(self.outside/'moved')
        self.assertFalse(self.query('Tide', target=current)['matches'])
        self.assertTrue(self.query('Tide', identity=dict(dev=0, ino=-1))['unavailable'])

    def test_results_and_traversal_are_capped_with_an_explicit_warning(self):
        for index in range(launcher.LIMIT_RESULTS + 1):
            (self.home/f'Tide-{index:03}.txt').touch()
        limited = self.query('Tide')
        self.assertTrue(limited['limited'])
        self.assertEqual(len(limited['rows']), launcher.LIMIT_RESULTS)
        (self.home/'Briefs').mkdir()
        (self.home/'Briefs/Plan.txt').touch()
        with patch.object(launcher, 'LIMIT_DIRS', 1):
            self.assertEqual(self.query('Plan'), dict(limited=True, rows=[]))
        self.assertFalse(self.query('Plan')['limited'])
