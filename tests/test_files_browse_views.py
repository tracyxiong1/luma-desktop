"""Read-only columns and preview lifetimes without a window or worker processes."""
import os
from pathlib import Path
import stat
import sys
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication
import shiboken6

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT), str(ROOT/'files'), *sys.path]):
    import files.main as files


def entry(name, inode, mode=stat.S_IFREG):
    identity = dict.fromkeys(files.FIELDS, 1) | dict(ino=inode, mode=mode)
    return dict(_name=name, name=files.display(name), _path=f'/Travel/{name}', readable=True,
                directory=stat.S_ISDIR(mode), _identity=identity)


def loaded(model, inode, *rows):
    tab = model.current
    tab.loading = False
    tab.directory_entry_identity = tab.directory_identity = dict(dev=1, ino=inode)
    tab.replace_rows(rows)
    model.publish()
    return tab


class BrowseViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def setUp(self):
        self.enterContext(patch.object(files.Browser, 'refresh'))
        self.enterContext(patch.object(files, 'announcement_listeners'))
        self.browser = files.Browser('/Travel', tools=False)
        self.views = self.browser.views = files.BrowseViews(self.browser)
        self.tab = loaded(self.browser, 10, entry('Archive', 11, stat.S_IFDIR),
                          entry('Photo.jpg', 12), entry('Pipe', 13, stat.S_IFIFO))
        self.browser.select(0)

    def tearDown(self):
        self.browser.shutdown()
        self.app.processEvents()
        self.assertTrue(self.browser.closingReady)

    def columns(self):
        self.views.configure('columns-wide')
        self.views._populate()
        parent, child = self.views.parentColumn, self.views.childColumn
        self.assertTrue(parent._need_targets and child._need_targets)
        self.assertIsNone(child.opener)
        self.assertIsNone(child.tasks)
        return parent, child

    def test_pending_close_is_cancelled_when_an_idle_side_model_is_destroyed(self):
        # A column may be retired before its queued closeReady signal is delivered.
        side = files.Browser('/Travel', tools=False)
        with patch.object(sys, 'excepthook') as unexpected:
            side.shutdown()
            self.assertTrue(side.closingReady)
            shiboken6.delete(side)
            self.app.processEvents()
        unexpected.assert_not_called()

    def test_hidden_and_narrow_views_cancel_pending_jobs_and_readers(self):
        self.assertTrue(self.views.diagnostics()['quiet'])
        self.views.configure('columns-wide')
        self.assertTrue(self.views._delay.isActive())
        self.views.configure('')
        self.assertTrue(self.views.diagnostics()['quiet'])
        parent, child = self.columns()
        self.views.configure('columns')
        self.assertTrue(parent._closing)
        self.assertIsNone(self.views.parentColumn)
        self.assertIs(self.views.childColumn, child)
        self.views.configure('')
        self.assertTrue(child._closing)
        self.assertIsNone(self.views.childColumn)
        self.app.processEvents()
        self.assertTrue(self.views.quiet)

    def test_changed_side_revision_and_retargeted_folder_reject_press(self):
        parent, child = self.columns()
        loaded(parent, 1, entry('Travel', 10, stat.S_IFDIR))
        self.assertEqual(self.views.parentIndex, 0)
        loaded(child, 11, entry('A', 14))
        revision = self.views.revision
        loaded(child, 11, entry('B', 15))
        self.assertFalse(self.views.choose(False, 0, revision))
        loaded(child, 22, entry('B', 15))
        self.assertIsNone(self.views.childColumn)
        self.assertFalse(self.views.choose(False, 0, self.views.revision))
        loaded(parent, 1, entry('Travel', 99, stat.S_IFDIR))
        self.assertEqual(self.views.parentIndex, -1)
        self.assertEqual(self.tab.path, '/Travel')

    def test_raw_names_preserved_and_replacement_never_reselected(self):
        _, child = self.columns()
        name = os.fsdecode(b'July-\xff')
        target = entry(name, 14)
        loaded(child, 11, target)
        self.assertTrue(self.views.choose(False, 0, self.views.revision))
        self.assertEqual(self.tab.path, '/Travel/Archive')
        self.assertEqual(self.tab.saved_selection.items, (self.browser.selection_entry(target),))
        self.browser.restore_selection(self.tab, {name: entry(name, 55)})
        self.assertFalse(self.tab.selection)

    def test_rendering_skips_folders_groups_and_pipes_and_clears_old_file(self):
        self.views.configure('gallery')
        preview = self.views.preview
        self.assertIsNone(preview.selected())
        self.browser.select(2)
        self.assertIsNone(preview.selected())
        self.browser.selectAll()
        self.assertIsNone(preview.selected())
        self.browser.select(1)
        with patch.object(preview, 'start') as start:
            self.views._populate()
            start.assert_called_once_with(self.tab.rows[1], copy_image=False)
        preview._signature = preview.signature(self.tab.rows[1])
        self.assertTrue(self.views.diagnostics()['current'])
        self.browser.clearSelection()
        self.assertFalse(preview.opened)
        self.assertFalse(self.views.diagnostics()['current'])
