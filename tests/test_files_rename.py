"""Exercise in-place rename and list shortcuts in an isolated Files window."""
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


class FilesRenameTest(unittest.TestCase):
    def run_probe(self, scenario):
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, XDG_RUNTIME_DIR=home, XDG_STATE_HOME=home+'/state',
                       QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software',
                       QT_QUICK_CONTROLS_STYLE='Fusion', QML_DISABLE_DISK_CACHE='1')
            subprocess.run([sys.executable, '-B', __file__, '--probe', scenario], env=env, timeout=35, check=True)

    def test_name_click_keyboard_and_folder_activation(self):
        self.run_probe('inline')

    def test_list_shortcuts_and_move_here(self):
        self.run_probe('shortcuts')

    def test_held_window_and_tab_shortcuts_fire_once(self):
        for modifier in ('meta', 'ctrl'):
            with self.subTest(modifier=modifier):
                self.run_probe(modifier)


def probe(scenario):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'files'))
    from main import Appearance, FilesWindows, OutputObserver
    from PySide6.QtCore import QObject, QPointF, Qt
    from PySide6.QtTest import QSignalSpy, QTest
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
    source, target = folder/'Budget.tar.gz', folder/'b.gz'
    source.write_text('42')
    identity = source.stat().st_ino
    try:
        assert windows.open(str(folder), 1)
        browser, _ = windows.opened[1]
        window, tasks = browser.window, browser.tasks
        listing = window.findChild(QObject, 'files-list')
        editor = window.findChild(QObject, 'task-destination')
        assert QTest.qWaitForWindowActive(window)

        def ready():
            return window.property('listShortcutEnabled') and not tasks.busy

        def name_point():
            label = listing.property('currentItem').property('detailCells').toVariant()[0]
            x = label.width()/2 if listing.property('iconView') else 8
            return label.mapToScene(QPointF(x, label.height()/2)).toPoint()

        def check_inline(point, selection):
            wait(lambda: editor.property('activeFocus') and editor.property('selectedText') == selection)
            wait(lambda: editor.contains(editor.mapFromScene(point)))

        wait(lambda: ready() and listing.property('currentItem'))
        if scenario in ('meta', 'ctrl'):
            from PySide6.QtCore import QEvent
            from PySide6.QtGui import QKeyEvent

            command = Qt.MetaModifier if scenario == 'meta' else Qt.ControlModifier

            def hold(key, modifiers=command):
                QTest.keyPress(window, key, modifiers)
                # A new window may already have taken focus before the next repeat.
                for _ in range(3):
                    app.processEvents()
                    app.sendEvent(app.focusWindow(), QKeyEvent(QEvent.KeyPress, key, modifiers, '', True))
                QTest.keyRelease(app.focusWindow(), key, modifiers)

            # Keep two closed tabs available so a second restore would be observable.
            for key, mods, count in ((Qt.Key_T, command, 2), (Qt.Key_T, command, 3),
                                     (Qt.Key_W, command, 2), (Qt.Key_W, command, 1),
                                     (Qt.Key_T, command | Qt.ShiftModifier, 2)):
                hold(key, mods)
                wait(ready)
                assert len(browser.tabs) == count, (key, mods, len(browser.tabs))
            assert browser.canReopenClosedTab
            hold(Qt.Key_N)
            wait(lambda: 2 in windows.opened and windows.opened[2][0].window.property('listShortcutEnabled'))
            assert len(windows.opened) == 2
            return

        if scenario == 'shortcuts':
            ctrl, meta = Qt.ControlModifier, Qt.MetaModifier
            directory = folder/'Projects'
            directory.mkdir()
            wait(lambda: ready() and browser.rowCount() == 2)
            QTest.keyClick(window, Qt.Key_Home)
            QTest.keyClick(window, Qt.Key_J, ctrl)
            assert browser.selectedRow == 1 and browser.selectedRows == [0]
            QTest.keyClick(window, Qt.Key_K, ctrl)
            assert browser.selectedRow == 0 and browser.selectedRows == [0]
            QTest.keyPress(window, Qt.Key_Return)
            assert not editor.property('activeFocus')
            QTest.keyClick(window, Qt.Key_Down)
            QTest.keyRelease(window, Qt.Key_Return)
            assert ready() and browser.selectedRows == [1]
            for key in (Qt.Key_Return, Qt.Key_Enter):
                point = name_point()
                QTest.keyClick(window, key)
                check_inline(point, source.stem)
                QTest.keyClick(window, Qt.Key_Up, ctrl)
                QTest.keyClick(window, Qt.Key_O, ctrl)
                assert editor.property('activeFocus') and Path(browser.current.path) == folder
                QTest.keyClick(window, Qt.Key_Escape)
                wait(ready)

            QTest.keyClick(window, Qt.Key_C, ctrl)
            QTest.keyClick(window, Qt.Key_V, ctrl | Qt.AltModifier)
            wait(lambda: ready() and 'already in this folder' in tasks.message)
            assert tasks.clipboard.read()[0] == 'copy' and source.exists() and not tasks.canUndo
            for command, key in ((ctrl, Qt.Key_Down), (meta, Qt.Key_O)):
                QTest.keyClick(window, Qt.Key_End)
                QTest.keyClick(window, Qt.Key_C, command)
                QTest.keyClick(window, Qt.Key_Home)
                QTest.keyClick(window, key, command)
                wait(lambda: ready() and Path(browser.current.path) == directory)
                dest = directory/source.name
                QTest.keyClick(window, Qt.Key_L, ctrl)
                QTest.keyClick(window, Qt.Key_V, command | Qt.AltModifier)
                assert not tasks.busy and source.exists() and not dest.exists()
                QTest.keyClick(window, Qt.Key_Escape)
                wait(ready)
                QTest.keyClick(window, Qt.Key_V, command | Qt.AltModifier)
                wait(lambda: ready() and dest.exists() and tasks.canUndo)
                assert not source.exists() and dest.stat().st_ino == identity and dest.read_text() == '42'
                QTest.keyClick(window, Qt.Key_Z, ctrl)
                wait(lambda: ready() and source.exists() and not dest.exists())
                assert source.stat().st_ino == identity
                QTest.keyClick(window, Qt.Key_Up, command)
                wait(lambda: ready() and Path(browser.current.path) == folder and browser.selectedRows == [0])
            QTest.keyClick(window, Qt.Key_I, meta)
            properties = window.findChild(QObject, 'file-properties')
            wait(lambda: properties.property('visible'))
            assert properties.property('snapshot')['name'] == 'Projects'
            QTest.keyClick(window, Qt.Key_Escape)
            wait(ready)
            QTest.keyClick(window, Qt.Key_F, meta)
            wait(lambda: window.property('nameFilterOpen'))
            QTest.keyClick(window, Qt.Key_Escape)
            wait(ready)
            return

        assert scenario == 'inline'
        point = name_point()
        QTest.keyClick(window, Qt.Key_F2)
        check_inline(point, 'Budget.tar')
        QTest.keyClick(window, Qt.Key_Return)
        assert editor.property('activeFocus') and not tasks.busy
        QTest.keyClick(window, Qt.Key_Slash)
        QTest.keyClick(window, Qt.Key_Return)
        assert editor.property('activeFocus') and not tasks.busy
        QTest.keyClick(window, Qt.Key_Escape)
        wait(ready)
        assert not tasks.canUndo and list(folder.iterdir()) == [source]

        QTest.keyClick(window, Qt.Key_Menu)
        wait(lambda: not ready())
        rename = next(obj for obj in window.findChildren(QObject)
                      if obj.property('hint') == 'Enter / F2' and obj.property('visible') and hasattr(obj, 'mapToScene'))
        center = rename.mapToScene(QPointF(rename.width()/2, rename.height()/2)).toPoint()
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, center)
        check_inline(point, 'Budget.tar')
        QTest.keyClick(window, Qt.Key_B)
        window.resize(390, 320)
        wait(lambda: window.property('compactWidth') and editor.property('activeFocus'))
        assert editor.property('text') == target.name
        QTest.keyClick(window, Qt.Key_Escape)
        wait(ready)
        window.resize(940, 620)
        wait(lambda: not window.property('compactWidth') and ready())
        point = name_point()
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, point)
        check_inline(point, 'Budget.tar')
        QTest.keyClick(window, Qt.Key_B)
        assert editor.property('text') == target.name
        QTest.keyClick(window, Qt.Key_Return)
        wait(lambda: ready() and tasks.canUndo and target.exists())
        assert not source.exists() and target.stat().st_ino == identity and target.read_text() == '42'

        directory = folder/'Projects.v1'
        directory.mkdir()
        wait(lambda: ready() and browser.rowCount() == 2)

        def folder_name_point():
            # The caption switches to icon mode before the grid lays it out.
            # Its old list center can land on the neighbouring file.
            rendered = QSignalSpy(window.frameSwapped)
            window.update()
            wait(lambda: rendered.count() and ready() and not listing.property('moving')
                 and (browser.sole_selection() or {}).get('_name') == directory.name)
            row = listing.property('currentItem')
            assert listing.property('iconView') and row.property('twoLineCaption') and row.property('entrySelected')
            point = name_point()
            assert row.contains(row.mapFromScene(point))
            return point

        windows.setIconView(True)
        QTest.keyClick(window, Qt.Key_Home)
        point = folder_name_point()
        QTest.keyClick(window, Qt.Key_F2)
        check_inline(point, directory.name)
        QTest.keyClick(window, Qt.Key_Escape)
        QTest.mouseDClick(window, Qt.LeftButton, Qt.NoModifier, folder_name_point())
        wait(lambda: ready() and Path(browser.current.path) == directory)
        QTest.qWait(app.styleHints().mouseDoubleClickInterval()+50)
        assert not editor.property('activeFocus') and ready()
    finally:
        app.clipboard().clear()
        windows.quit()
        wait(lambda: not windows.opened)
        windows.dispose()


if __name__ == '__main__':
    if sys.argv[1:2] == ['--probe']:
        probe(sys.argv[2])
    else:
        unittest.main()
