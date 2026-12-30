"""Files Undo uses the committed name and leaves text editors and changed copies alone."""
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


class FilesUndoTest(unittest.TestCase):
    def test_undo_in_the_list_and_rename_editor(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, XDG_RUNTIME_DIR=home, XDG_STATE_HOME=home+'/state',
                       QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software',
                       QT_QUICK_CONTROLS_STYLE='Fusion', QML_DISABLE_DISK_CACHE='1')
            subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=35, check=True)


def probe():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'files'))
    from main import Appearance, FilesWindows, OutputObserver
    from PySide6.QtCore import QObject, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    def wait(predicate):
        deadline = time.monotonic() + 7
        while not predicate():
            assert time.monotonic() < deadline
            QTest.qWait(20)

    app = QApplication([])
    assert app.platformName() == 'offscreen'
    outputs = OutputObserver(app)
    outputs.update_areas([dict(name='test', work_area=dict(x=0, y=0, width=1024, height=768))])
    windows = FilesWindows(Appearance(app, multiple_engines=True), outputs, None)
    folder = Path.home()/'fixtures'
    folder.mkdir()
    source, copy = folder/'Budget.txt', folder/'Budget copy.txt'
    source.write_text('42')
    try:
        assert windows.open(str(folder), 1)
        browser, _ = windows.opened[1]
        window, tasks = browser.window, browser.tasks
        editor = window.findChild(QObject, 'task-destination')
        listing = window.findChild(QObject, 'files-list')
        assert QTest.qWaitForWindowActive(window)

        def ready():
            return window.property('listShortcutEnabled') and not tasks.busy

        def duplicate():
            QTest.keyClick(window, Qt.Key_D, Qt.ControlModifier | Qt.ShiftModifier)
            wait(lambda: ready() and tasks.canUndo and browser.rowCount() == 2)
            assert copy.read_text() == '42'

        wait(ready)
        assert not tasks.canUndo
        duplicate()
        label = 'Undo Copy “Budget copy.txt”'
        assert tasks.undoLabel == label
        controls = window.findChildren(QObject)
        menu, = [obj for obj in controls if obj.property('hint') == 'Ctrl+Z'
                 and obj.property('text') == label+'\tCtrl+Z']
        tool, = [obj for obj in controls if obj.property('hintText') == label+' (Ctrl+Z)']
        assert menu.property('enabled') and tool.property('enabled')

        QTest.keyClick(window, Qt.Key_L, Qt.ControlModifier)
        address = window.activeFocusItem()
        assert address.property('selectedText') == str(folder)
        QTest.keyClick(window, Qt.Key_A)
        assert address.property('text') == 'a'
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier)
        assert address.property('text') == str(folder) and not tasks.busy and copy.exists()
        QTest.keyClick(window, Qt.Key_Escape)
        wait(ready)

        QTest.keyClick(window, Qt.Key_F2)
        wait(lambda: editor.property('activeFocus'))
        assert not menu.property('enabled')
        original = editor.property('text')
        QTest.keyClick(window, Qt.Key_B)
        assert editor.property('text') != original
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier)
        assert editor.property('text') == original and not tasks.busy and copy.exists()
        QTest.keyClick(window, Qt.Key_Escape)
        wait(ready)
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier)
        wait(lambda: ready() and not tasks.canUndo and browser.rowCount() == 1)
        assert not menu.property('enabled') and not tool.property('enabled')
        assert list(folder.iterdir()) == [source] and source.read_text() == '42'

        duplicate()
        copy.write_text('edited')
        menu.triggered.emit()
        wait(lambda: not tasks.busy and 'result changed' in tasks.message)
        assert copy.read_text() == 'edited' and source.read_text() == '42'

        # Paste into a folder with a name collision. The copy is the next
        # rename/undo target, even though the original is the first row.
        destination = Path.home()/'Briefs'
        destination.mkdir()
        original = destination/source.name
        original.write_text('25')
        pasted = destination/'Budget (2).txt'
        browser.select(next(i for i, row in enumerate(browser.current.rows) if row['_name'] == source.name))
        QTest.keyClick(window, Qt.Key_C, Qt.ControlModifier)
        browser.go(str(destination))
        wait(lambda: ready() and browser.rowCount() == 1)
        def paste_conflict():
            QTest.keyClick(window, Qt.Key_V, Qt.ControlModifier)
            wait(lambda: tasks.conflict and window.activeFocusItem()
                 and window.activeFocusItem().property('text') == 'Keep Both')
            assert tasks.conflictCanPreview and len(tasks.conflictFiles) == 2
            assert not tasks.conflictBatch

        paste_conflict()
        QTest.keyClick(window, Qt.Key_Escape)
        wait(ready)
        assert original.read_text() == '25' and not pasted.exists()
        paste_conflict()
        QTest.keyClick(window, Qt.Key_Return)
        wait(lambda: ready() and (browser.sole_selection() or {}).get('_name') == pasted.name)
        assert pasted.read_text() == '42' and pasted.name in tasks.undoLabel
        copied = pasted.stat()
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier)
        wait(lambda: ready() and browser.rowCount() == 1)
        assert not pasted.exists() and original.read_text() == '25' and source.read_text() == '42'
        assert tasks.canRedo and tasks.redoLabel == 'Redo Copy “Budget (2).txt”'
        redo, = [obj for obj in window.findChildren(QObject) if obj.property('hint') == 'Ctrl+Shift+Z'
                 and obj.property('text') == tasks.redoLabel+'\tCtrl+Shift+Z']
        assert redo.property('enabled')
        source.write_text('changed after undo')
        browser.select(0)
        QTest.keyClick(window, Qt.Key_F2)
        wait(lambda: editor.property('activeFocus'))
        assert not redo.property('enabled')
        browser.refresh()
        assert browser.busy and editor.property('activeFocus') and tasks.canRedo
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier | Qt.ShiftModifier)
        assert not tasks.busy and not pasted.exists()
        QTest.keyClick(window, Qt.Key_Escape)
        wait(ready)

        # Changing folders must still block history until the first listing arrives.
        browser.go(str(folder))
        assert browser.busy and listing.property('activeFocus') and tasks.canRedo
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier | Qt.ShiftModifier)
        assert not tasks.busy and tasks.canRedo and not pasted.exists()
        wait(ready)
        browser.go(str(destination))
        wait(ready)

        # Send the key before pumping the event loop so the reread cannot finish.
        browser.refresh()
        assert browser.busy and listing.property('activeFocus') and tasks.canRedo
        assert not window.property('listShortcutEnabled')
        QTest.keyClick(window, Qt.Key_F2)
        assert browser.busy and not editor.property('activeFocus')
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier | Qt.ShiftModifier)
        assert tasks.busy, 'Redo must start during a same-folder refresh'
        wait(lambda: ready() and (browser.sole_selection() or {}).get('_name') == pasted.name)
        assert not tasks.canRedo and tasks.undoLabel == 'Undo Copy “Budget (2).txt”'
        assert pasted.read_text() == '42' and original.read_text() == '25'
        assert pasted.stat().st_dev == copied.st_dev and pasted.stat().st_ino == copied.st_ino
        assert tasks.taskAnnouncement == 'Copied “Budget (2).txt”.'
        browser.refresh()
        assert browser.busy and listing.property('activeFocus') and tasks.canUndo
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier)
        assert tasks.busy, 'Undo must start during a same-folder refresh'
        wait(lambda: ready() and tasks.canRedo and browser.rowCount() == 1)
        pasted.write_text('occupied')
        redo.triggered.emit()
        wait(lambda: ready() and 'occupied' in tasks.message)
        assert pasted.read_text() == 'occupied' and original.read_text() == '25'
    finally:
        # Release Python-owned clipboard data before the offscreen Qt app exits.
        app.clipboard().clear()
        windows.quit()
        wait(lambda: not windows.opened)
        windows.dispose()


if __name__ == '__main__':
    if sys.argv[1:] == ['--probe']:
        probe()
    else:
        unittest.main()
