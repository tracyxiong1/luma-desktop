"""Exercise the Files list model without a window, D-Bus or a directory worker."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QPersistentModelIndex, Qt, QUrl
from PySide6.QtQml import QQmlComponent, QQmlEngine

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT), str(ROOT/'files'), *sys.path]):
    import files.main as files

CTRL = Qt.ControlModifier.value
SHIFT = Qt.ShiftModifier.value


def entry(name, **options):
    return dict(_name=name, name=files.display(name), kind='File', size_label='1 B', readable=True,
                read_only=False, link=False, _identity=dict.fromkeys(files.FIELDS, 1)) | options


class Rows(list):
    walks = 0

    def __iter__(self):
        self.walks += 1
        return super().__iter__()


class SelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def setUp(self):
        self.enterContext(patch.object(files.Browser, 'refresh'))
        with patch.object(files, 'announcement_listeners'):
            self.browser = files.Browser('/Documents', tools=False)
        self.tab = self.browser.current
        self.tab.loading = False
        self.tab.watching = True

    def test_status_describes_the_file_that_actions_will_use(self):
        browser = self.browser
        rows = [entry('selected.txt', read_only=True), entry('focused.txt', readable=False)]
        browser.apply_scan_rows(self.tab, rows, set(), False)
        browser.select(0)
        browser.stepModified(1, CTRL)
        self.assertEqual((browser.selectedRows, browser.selectedRow), ([0], 1))
        self.assertEqual(browser.status, 'selected.txt · File · 1 B · Read-only')
        self.assertEqual(browser.selectionSummary, '1 of 2 selected · Read-only')
        browser.pick(1, CTRL)
        self.assertEqual(browser.status, '2 selected · 2 items')
        browser.pick(0, CTRL)
        self.assertEqual(browser.status, 'focused.txt · File · 1 B · Not accessible')
        browser.clearSelection()
        self.assertEqual((browser.selectedRows, browser.selectedRow), ([], 0))
        self.assertEqual(browser.status, '2 items')

    def test_empty_listing_cannot_report_a_phantom_selection(self):
        browser = self.browser
        browser.apply_scan_rows(self.tab, [entry('old')], set(), False)
        browser.select(0)
        browser.apply_scan_rows(self.tab, [], {'old'}, False)
        self.assertEqual((browser.selectedRows, browser.selectedCount), ([], 0))
        self.assertEqual(browser.selectionSummary, '0 items')
        browser.apply_scan_rows(self.tab, [entry('old')], set(), False)
        self.assertFalse(browser.rowSelected(0))

    def rescan(self, rows):
        tab = self.tab
        previous = tab.selection.copy()
        lookup = files.RowIndex(rows)
        self.browser.reconcile_scan_selection(tab, lookup, True)
        tab.selected_row = lookup.positions.get(tab.selected, -1)
        self.browser.apply_scan_rows(tab, rows, previous, True, positions=lookup.positions)

    def test_removed_anchor_keeps_a_stable_shift_range_from_focus(self):
        rows = [entry(name) for name in 'abcde']
        self.rescan(rows)
        self.browser.select(0)
        self.browser.stepModified(1, SHIFT)
        self.browser.stepModified(1, CTRL)
        self.rescan(rows[1:])
        self.assertEqual((self.tab.selection, self.tab.selected), ({'b'}, 'c'))
        for distance, expected in ((1, 'cd'), (1, 'cde'), (-1, 'cd')):
            self.browser.stepModified(distance, SHIFT)
            self.assertEqual(self.tab.selection, set(expected))
        self.browser.capture_selection(self.tab, force=True)
        self.assertEqual(self.tab.saved_selection.anchor[0], 'c')

    def test_range_survives_an_edit_but_never_reselects_a_replacement(self):
        rows = [entry(name) for name in 'abcd']
        self.rescan(rows)
        self.browser.select(0)
        self.browser.stepModified(1, SHIFT)
        self.rescan([dict(rows[0], size_label='2 B'), *rows[1:]])
        self.browser.stepModified(1, SHIFT)
        self.assertEqual(self.tab.selection, set('abc'))
        self.rescan([entry('a', _identity=dict.fromkeys(files.FIELDS, 2)), *rows[1:]])
        self.assertEqual(self.tab.selection, set('bc'))
        self.browser.stepModified(1, SHIFT)
        self.assertEqual(self.tab.selection, set('cd'))
        self.rescan([])
        self.rescan([entry('new')])
        self.assertEqual((self.tab.selected, self.tab.selection), ('new', set()))

    def test_duplicate_labels_keep_independent_raw_names(self):
        browser = self.browser
        a, b = [entry(os.fsdecode(name)) for name in (b'raw-\x80', b'raw-\x81')]
        self.assertEqual(a['name'], b['name'])
        browser.apply_scan_rows(self.tab, [a, b], set(), False)
        browser.select(0)
        browser.stepModified(1, CTRL)
        self.assertIs(browser.sole_selection(), a)
        self.assertEqual(browser.selectedRows, [0])

    def test_qml_selection_changes_do_not_rebuild_metadata(self):
        browser = self.browser
        rows = [entry(name, modified_label='—') for name in 'abc']
        browser.apply_scan_rows(self.tab, rows, set(), False)
        self.assertIn(b'entrySelected', browser.roleNames().values())
        engine = QQmlEngine()
        engine.rootContext().setContextProperty('testBrowser', browser)
        component = QQmlComponent(engine)
        component.setData(b"""
            import QtQml
            import QtQml.Models
            Instantiator {
                model: testBrowser
                delegate: QtObject {
                    required property var entryInfo
                    required property bool entrySelected
                    property string label: entryInfo.size_label + (entrySelected ? "*" : "")
                }
                function labelAt(index) { return objectAt(index).label }
            }
        """, QUrl())
        self.assertTrue(component.isReady(), component.errorString())
        with patch.object(files, 'thumbnail_request', return_value=None) as thumbnail:
            items = component.create()
            self.assertEqual(items.labelAt(0), '1 B')
            thumbnail.reset_mock()
            browser.select(0)
            browser.stepModified(1, 0)
            self.assertEqual([items.labelAt(i) for i in range(3)], ['1 B', '1 B*', '1 B'])
            browser.selectAll()
            self.assertEqual(items.labelAt(2), '1 B*')
            browser.clearSelection()
            self.assertEqual(items.labelAt(2), '1 B')
            thumbnail.assert_not_called()
            self.tab.selection = {'b'}
            browser.apply_scan_rows(self.tab, [rows[0], dict(rows[1], size_label='2 B'), rows[2]], set(), True)
            self.assertEqual(items.labelAt(1), '2 B*')
            thumbnail.assert_called()

    def test_sparse_navigation_and_checkpoint_do_not_walk_the_directory(self):
        browser = self.browser
        rows = Rows(entry(str(i)) for i in range(2500))
        browser.apply_scan_rows(self.tab, rows, set(), False)
        changes = []
        browser.dataChanged.connect(lambda first, last, roles: changes.append((first.row(), last.row())))
        rows.walks = 0
        browser.select(2495)
        browser.stepModified(1, 0)
        browser.stepModified(1, CTRL)
        self.assertEqual(browser.sole_selection()['_name'], '2496')
        browser.capture_selection(self.tab, force=True)
        saved = self.tab.saved_selection
        self.assertEqual((saved.items[0][0], saved.focus[0], saved.anchor[0]), ('2496', '2497', '2496'))
        browser.stepModified(2, SHIFT)
        self.assertEqual(browser.selectedRows, [2496, 2497, 2498, 2499])
        self.assertEqual(changes, [(2495, 2495), (2495, 2496), (2497, 2499)])
        self.assertEqual(rows.walks, 0)
        browser.selectAll()
        self.assertEqual(browser.selectedRows, list(range(len(rows))))
        browser.clearSelection()
        self.assertEqual(changes[-1], (0, 2499))

    def test_switch_drops_index_and_copy_captures_many_entries_in_one_pass(self):
        browser, tab = self.browser, self.tab
        stop = 2000 + files.MAX_SELECTION_ITEMS
        focus = stop + 9
        rows = Rows(entry(str(i)) for i in range(focus + 1))
        browser.apply_scan_rows(tab, rows, set(), False)
        browser.select(2000)
        browser.stepModified(files.MAX_SELECTION_ITEMS - 1, SHIFT)
        browser.stepModified(10, CTRL)
        tab.selection_dirty = True
        rows.walks = 0
        browser.newTab()
        self.assertIsNone(tab.row_positions)
        self.assertEqual(rows.walks, 0)
        expected = tab.saved_selection
        self.assertEqual(len(expected.items), files.MAX_SELECTION_ITEMS)
        self.assertEqual((expected.anchor[0], expected.focus[0]), ('2000', str(focus)))
        copy = browser.copy_tab_view(tab, 3)
        self.assertEqual(copy.saved_selection, expected)
        self.assertLessEqual(rows.walks, 1)
        self.assertIsNone(tab.row_positions)

        rows.walks = 0
        browser.switchTab(0)
        self.assertEqual(rows.walks, 0)
        self.assertIsNone(tab.row_positions)
        self.assertEqual(browser.selectedRows, list(range(2000, stop)))
        browser.apply_scan_rows(tab, list(rows), tab.selection, True)
        self.assertEqual(tab.row_positions[str(focus)], focus)

    def test_select_all_and_clear_emit_only_changed_ranges_without_scanning_rows(self):
        browser = self.browser
        rows = Rows(entry(str(i)) for i in range(12))
        browser.apply_scan_rows(self.tab, rows, set(), False)
        browser.select(2)
        browser.pick(7, CTRL)
        changes = []
        browser.dataChanged.connect(lambda a, b, roles: changes.append((a.row(), b.row())))
        rows.walks = 0
        browser.selectAll()
        self.assertEqual(changes, [(0, 1), (3, 6), (8, 11)])
        self.assertEqual(browser.selectedCount, 12)
        changes.clear()
        browser.selectAll()
        self.assertEqual(changes, [])
        browser.select(6)
        self.assertEqual(changes, [(0, 5), (7, 11)])
        browser.selectAll()
        changes.clear()
        browser.clearSelection()
        self.assertEqual(changes, [(0, 11)])
        self.assertEqual(rows.walks, 0)

        self.tab.row_positions = None
        changes.clear()
        browser.selectAll()
        self.assertEqual(changes, [(0, 11)])
        self.assertEqual(browser.selectedRows, list(range(12)))

    def test_closing_tabs_to_the_right_can_keep_the_outgoing_tab_alive(self):
        browser, first = self.browser, self.tab
        browser.open_tabs(['/Documents/second', '/Documents/third'])
        browser.switchTab(0)
        browser.apply_scan_rows(first, [entry('a'), entry('b')], set(), False)
        browser.select(1)
        self.assertTrue(browser.closeOtherTabs(2, True))
        self.assertEqual(browser.activeTabId, 2)
        self.assertIsNone(first.row_positions)
        self.assertTrue(browser.closeTabById(first.identity))
        self.assertTrue(browser.reopenClosedTab())
        self.assertEqual(browser.current.saved_selection.items[0][0], 'b')

    def test_reorder_filter_and_incremental_rescan_preserve_selection_order(self):
        browser = self.browser
        tab = self.tab
        a, b, c = entry('a.txt'), entry('b.pdf'), entry('c.txt')
        browser.apply_scan_rows(tab, [a, b, c], set(), False)
        browser.select(0)
        browser.pick(2, CTRL)
        browser.setNameFilter('.txt')
        self.assertEqual(browser.selectedRows, [0, 1])
        browser.setNameFilter('')
        self.assertEqual(browser.selectedRows, [0, 2])
        original = QPersistentModelIndex(browser.index(0))
        browser.apply_scan_rows(tab, [c, b, a], tab.selection, True)
        self.assertEqual(original.row(), 2)
        browser.select(0)
        browser.stepModified(1, SHIFT)
        self.assertEqual(tab.selection, {'c.txt', 'b.pdf'})
        browser.apply_scan_rows(tab, [b, entry('d.txt'), c], tab.selection, True)
        self.assertFalse(original.isValid())
        self.assertEqual(browser.selectedRows, [0, 2])
        browser.pick(1, SHIFT)
        self.assertEqual(tab.selection, {'d.txt', 'c.txt'})
        browser.navigate('/Documents/empty')
        self.assertEqual(browser.selectedRows, [])
        self.assertIsNone(browser.sole_selection())
