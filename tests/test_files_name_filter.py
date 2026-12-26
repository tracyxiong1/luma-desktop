"""Exercise Files filtering without starting a window or a directory reader."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QPersistentModelIndex

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT), str(ROOT/'files'), *sys.path]):
    import files.main as files


def entry(name, inode=1, *, directory=False):
    identity = dict.fromkeys(files.FIELDS, 1) | {'ino': inode}
    return dict(_name=name, name=files.display(name), directory=directory, _identity=identity)


def deliver(reader, *events):
    reader.readAllStandardOutput.return_value = b''.join(json.dumps(event).encode() + b'\n' for event in events)
    reader.readyReadStandardOutput.connect.call_args.args[0]()


def done(inode):
    identity = dict(dev=1, ino=inode)
    return dict(event='done', read_only=False, directory_identity=identity, directory_entry_identity=identity,
                places=[], watching=True, watch_mode='inotify', watch_errno=None)


class FolderFilterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def setUp(self):
        with patch.object(files.Browser, 'refresh'), patch.object(files, 'announcement_listeners'):
            self.browser = files.Browser('/Documents', tools=False)
        self.enterContext(patch.object(files, 'QProcess', side_effect=lambda parent: Mock()))
        self.enterContext(patch.object(files, 'standard_folders', return_value={}))
        self.tab = self.browser.current
        self.tab.loading = False
        self.tab.watching = True

    def load(self, *names):
        rows = self.browser.filter_rows(self.tab, [entry(n) for n in names])
        self.browser.apply_scan_rows(self.tab, rows, self.tab.selection, True)

    def test_narrowing_visits_only_prior_matches_and_keeps_the_complete_snapshot(self):
        names = [f'Note {i}.txt' for i in range(128)] + ['Report 1.pdf', 'Report 2.pdf']
        self.load(*names)
        self.browser.selectAll()
        self.browser.setNameFilter('port')
        original = self.tab.unfiltered_rows
        self.assertEqual(self.browser.selectedRows, [0, 1])
        with patch.object(files, 'fold_name', wraps=files.fold_name) as fold:
            self.browser.setNameFilter('Report 2')
        self.assertEqual([c.args[0] for c in fold.call_args_list if c.args[0] in names], names[-2:])
        self.assertIs(self.tab.unfiltered_rows, original)
        self.assertEqual(self.browser.selectedRows, [0])
        self.browser.setNameFilter('Report 27')
        self.assertEqual(self.browser.rowCount(), 0)
        with patch.object(files, 'fold_name', wraps=files.fold_name) as fold:
            self.browser.setNameFilter('Report 270')
        self.assertFalse(any(c.args[0] in names for c in fold.call_args_list))
        self.browser.setNameFilter('')
        self.assertEqual([r['_name'] for r in self.tab.rows], names)
        self.assertFalse(self.browser.selectedRows)

    def test_combining_mark_can_reintroduce_rows_and_equivalent_text_still_updates_the_field(self):
        self.load('Cafe.txt', 'Café.txt', 'Cafe\u0301.txt', 'Straße.txt')
        self.browser.setNameFilter('Cafe')
        self.assertEqual([r['_name'] for r in self.tab.rows], ['Cafe.txt'])
        self.browser.setNameFilter('Cafe\u0301')
        self.assertEqual([r['_name'] for r in self.tab.rows], ['Café.txt', 'Cafe\u0301.txt'])
        first = QPersistentModelIndex(self.browser.index(0))
        changed = []
        self.browser.nameFilterChanged.connect(lambda: changed.append(self.browser.nameFilter))
        with patch.object(files, 'fold_name', wraps=files.fold_name) as fold:
            self.browser.setNameFilter('CAFÉ')
        self.assertFalse(any(c.args[0].endswith('.txt') for c in fold.call_args_list))
        self.assertTrue(first.isValid())
        self.assertEqual(changed, ['CAFÉ'])
        self.browser.setNameFilter('STRASS')
        self.browser.setNameFilter('Straße')
        self.assertEqual([r['_name'] for r in self.tab.rows], ['Straße.txt'])

    def test_new_scan_and_reverse_sort_replace_the_full_snapshot(self):
        self.load('a.txt', 'b.pdf')
        self.browser.setNameFilter('.txt')
        self.load('a.txt', 'b.pdf', 'c.txt')
        self.browser._process = Mock()
        self.browser._process.state.return_value = files.QProcess.Running
        self.browser.setDescending(True)
        self.assertEqual([r['_name'] for r in self.tab.rows], ['c.txt', 'a.txt'])
        self.browser.setNameFilter('c.txt')
        self.assertEqual([r['_name'] for r in self.tab.rows], ['c.txt'])
        self.browser.setNameFilter('')
        self.assertEqual([r['_name'] for r in self.tab.rows], ['c.txt', 'b.pdf', 'a.txt'])

    def test_delayed_cancelled_scan_cannot_overwrite_rename_or_select_a_replacement(self):
        browser = self.browser
        browser.refresh()
        deliver(browser._process, dict(event='rows', rows=[entry('note.txt'), entry('other.txt', 2)]), done(4))
        browser.setNameFilter('no')
        browser.select(0)
        browser.refresh()
        stale = browser._process
        deliver(stale, dict(event='rows', rows=[entry('note-stale.txt')]))
        browser.refresh()
        stale.kill.assert_called_once_with()
        fresh = [entry('note.txt', 3), entry('note-renamed.txt', 2), entry('spare.pdf', 5)]
        deliver(browser._process, dict(event='rows', rows=fresh))
        browser.setNameFilter('note')
        self.assertEqual(browser.selectedRows, [0])
        deliver(browser._process, done(4))
        deliver(stale, done(4), dict(event='error', message='late failure'))
        self.assertFalse(browser.error)
        self.assertEqual(self.tab.rows, fresh[:2])
        self.assertFalse(browser.selectedRows)
        browser.setNameFilter('note-')
        self.assertEqual(self.tab.rows, fresh[1:2])
        browser.setNameFilter('')
        self.assertEqual(self.tab.rows, fresh)

    def test_history_and_up_use_the_destination_snapshot(self):
        browser = self.browser
        parent = dict(event='rows', rows=[entry('Project', 5, directory=True), entry('memo.txt', 6)])
        child = dict(event='rows', rows=[entry('memo.txt', 7), entry('report.txt', 8)])
        browser.refresh()
        deliver(browser._process, parent, done(4))
        browser.setNameFilter('Pro')
        browser.select(0)
        browser.navigate('/Documents/Project')
        deliver(browser._process, child, done(5))
        browser.setNameFilter('rep')
        browser.back()
        self.assertEqual(browser.nameFilter, 'Pro')
        browser.setNameFilter('Proj')
        deliver(browser._process, parent, done(4))
        self.assertEqual(self.tab.rows, parent['rows'][:1])
        self.assertEqual(browser.selectedRows, [0])
        browser.forward()
        deliver(browser._process, child, done(5))
        self.assertEqual(browser.nameFilter, 'rep')
        self.assertEqual(self.tab.rows, child['rows'][1:])
        browser.up()
        deliver(browser._process, parent, done(4))
        self.assertEqual(browser.nameFilter, '')
        self.assertIsNone(self.tab.unfiltered_rows)
        self.assertEqual(self.tab.rows, parent['rows'])
        self.assertEqual(browser.selectedRows, [0])

    def test_empty_result_after_tab_reload_is_a_complete_projection(self):
        browser = self.browser
        payload = dict(event='rows', rows=[entry('memo.txt'), entry('report.txt', 2)])
        browser.refresh()
        deliver(browser._process, payload, done(4))
        browser.setNameFilter('absent')
        browser.newTab()
        browser.switchTab(0)
        deliver(browser._process, payload, done(4))
        self.assertFalse(browser.rowCount())
        with patch.object(files, 'fold_name', wraps=files.fold_name) as fold:
            browser.setNameFilter('absent-x')
        self.assertFalse(any(c.args[0].endswith('.txt') for c in fold.call_args_list))
        browser.setNameFilter('')
        self.assertEqual(self.tab.rows, payload['rows'])


if __name__ == '__main__':
    unittest.main()
