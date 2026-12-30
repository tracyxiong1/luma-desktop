"""Keyboard selection and focus in an isolated Files window."""
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


class FilesNavigationTest(unittest.TestCase):
    def run_probe(self, scenario):
        with tempfile.TemporaryDirectory() as home:
            runtime = Path(home)/'.runtime'
            runtime.mkdir(mode=0o700)
            env = dict(HOME=home, XDG_RUNTIME_DIR=str(runtime), XDG_CONFIG_HOME=home+'/.config',
                       XDG_STATE_HOME=home+'/.state', QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software',
                       QT_QUICK_CONTROLS_STYLE='Fusion', QML_DISABLE_DISK_CACHE='1')
            subprocess.run([sys.executable, '-B', __file__, '--probe', scenario], env=env, timeout=35, check=True)

    def test_resize_keeps_visible_selection(self):
        for mode in ('list', 'gallery'):
            with self.subTest(mode=mode):
                self.run_probe(mode)

    def test_address_returns_keyboard_to_search_results(self):
        self.run_probe('search')

    def test_history_and_tab_search_text_commands(self):
        self.run_probe('popup-search')

    def test_places_loses_window_focus(self):
        self.run_probe('places')


def probe(scenario):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'files'))
    from main import Appearance, FilesWindows, OutputObserver
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtQml import QQmlEngine, QQmlExpression
    from PySide6.QtQuick import QQuickItem, QQuickWindow
    from PySide6.QtTest import QSignalSpy, QTest
    from PySide6.QtWidgets import QApplication

    def wait(predicate):
        deadline = time.monotonic() + 6
        while not predicate():
            assert time.monotonic() < deadline
            QTest.qWait(20)

    def frame():
        rendered = QSignalSpy(window.frameSwapped)
        window.update()
        assert rendered.wait(2000)

    app = QApplication([])
    assert app.platformName() == 'offscreen'
    outputs = OutputObserver(app)
    outputs.update_areas([dict(name='test', work_area=dict(x=0, y=0, width=1300, height=800))])
    windows = FilesWindows(Appearance(app, multiple_engines=True), outputs, None)
    folder = Path.home()/'fixtures'
    folder.mkdir()
    for i in range(60):
        (folder/f'Sample-{i:02}.txt').touch()
    try:
        assert windows.open(str(folder), 1)
        browser, _ = windows.opened[1]
        window = browser.window
        context = QQmlEngine.contextForObject(window)
        listing = context.objectForName('listing')
        assert isinstance(listing, QQuickItem) and QTest.qWaitForWindowActive(window)
        wait(lambda: window.property('listShortcutEnabled') and browser.rowCount() == 60 and not browser.busy)
        window.resize(760 if scenario == 'list' else 1100, 640)
        frame()

        def click(button):
            assert button.isVisible()
            center = button.mapToScene(QPointF(button.width()/2, button.height()/2))
            QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, center.toPoint())

        def start_search():
            QTest.keyClick(window, Qt.Key_F, Qt.ControlModifier)
            wait(lambda: window.property('collaborationFocus') == 'filter')
            QTest.keyClick(window, Qt.Key_S)
            QTest.keyClick(window, Qt.Key_Return, Qt.ControlModifier)
            wait(lambda: len(browser.folder_search.rows) > 3)
            results = QQmlExpression(context, window, 'searchResults.view').evaluate()[0]
            assert isinstance(results, QQuickItem)
            QTest.keyClick(window, Qt.Key_Down)
            QTest.keyClick(window, Qt.Key_Down)
            return results

        if scenario == 'popup-search':
            ctrl, meta, shift = Qt.ControlModifier, Qt.MetaModifier, Qt.ShiftModifier
            QTest.keyClick(window, Qt.Key_T, ctrl)
            wait(lambda: len(browser.tabs) == 2 and browser.rowCount() == 60 and not browser.busy)
            QTest.keyClick(window, Qt.Key_Up, ctrl)
            wait(lambda: Path(browser.path) == Path.home() and browser.canBack and not browser.busy)

            def edit(field):
                wait(field.hasActiveFocus)
                QTest.keyClick(window, Qt.Key_F)
                QTest.keyClick(window, Qt.Key_I)
                QTest.keyClick(window, Qt.Key_A, meta)
                assert field.property('text') == field.property('selectedText') == 'fi'
                QTest.keyClick(window, Qt.Key_X, meta)
                assert app.clipboard().text() == 'fi' and not field.property('text')
                QTest.keyClick(window, Qt.Key_V, meta)
                QTest.keyClick(window, Qt.Key_A, ctrl)
                assert field.hasActiveFocus() and field.property('selectedText') == 'fi'
                app.clipboard().clear()

            history = context.objectForName('navigationHistory')
            QTest.keyClick(window, Qt.Key_Left, Qt.AltModifier | shift)
            wait(lambda: history.property('opened'))
            QTest.keyClick(window, Qt.Key_Tab)
            edit(context.objectForName('historyFilter'))
            QTest.keyClick(window, Qt.Key_Down)
            assert not context.objectForName('historyFilter').hasActiveFocus()
            QTest.keyClick(window, Qt.Key_Escape)
            wait(lambda: not history.property('visible'))
            QTest.keyClick(window, Qt.Key_F, ctrl | shift)
            edit(context.objectForName('tabSearch'))
            QTest.keyClick(window, Qt.Key_Return)
            wait(lambda: Path(browser.path) == folder and not browser.busy)
            return

        if scenario == 'places':
            window.resize(475, 460)
            frame()
            drawer = context.objectForName('placesDrawer')
            other = QQuickWindow()
            other.resize(160, 120)

            def switch_away():
                click(context.objectForName('placesButton'))
                wait(lambda: drawer.property('opened') and drawer.property('activeFocus'))
                other.show()
                other.requestActivate()
                assert QTest.qWaitForWindowActive(other)
                wait(lambda: not drawer.property('visible'))
                assert not window.isActive()

            def resume(view):
                index = view.property('currentIndex')
                assert view.hasActiveFocus() and index > 0
                switch_away()
                window.requestActivate()
                assert QTest.qWaitForWindowActive(window)
                frame()
                assert view.hasActiveFocus() and view.property('currentIndex') == index
                QTest.keyClick(window, Qt.Key_Down)
                assert view.property('currentIndex') == index + 1

            QTest.keyClick(window, Qt.Key_Down)
            resume(listing)
            resume(start_search())
            # Clicking a control on return should take priority over the list.
            switch_away()
            window.requestActivate()
            click(context.objectForName('address'))
            assert QTest.qWaitForWindowActive(window)
            frame()
            assert window.property('collaborationFocus') == 'address'
            other.close()
            return

        if scenario == 'search':
            results = start_search()
            button = context.objectForName('locationButton')

            def open_address():
                click(button)
                wait(lambda: window.property('collaborationFocus') == 'address')

            for key in (Qt.Key_Escape, Qt.Key_Return):
                index = results.property('currentIndex')
                assert results.hasActiveFocus() and index > 0
                open_address()
                QTest.keyClick(window, key)
                frame()
                assert results.hasActiveFocus() and results.property('currentIndex') == index
                QTest.keyClick(window, Qt.Key_Down)
                assert results.property('currentIndex') == index + 1
            QTest.keyClick(window, Qt.Key_Escape)
            wait(lambda: window.property('collaborationFocus') == 'filter')
            # Entering a different path closes the search before focus returns.
            QTest.keyClick(window, Qt.Key_Return, Qt.ControlModifier)
            wait(lambda: browser.folder_search.active)
            open_address()
            QTest.keyClick(window, Qt.Key_Period)
            QTest.keyClick(window, Qt.Key_Period)
            QTest.keyClick(window, Qt.Key_Return)
            wait(lambda: Path(browser.path) == folder.parent and window.property('listShortcutEnabled'))
            assert not browser.folder_search.active
            return

        def visible():
            item = listing.property('currentItem')
            point = item.mapToItem(listing, QPointF())
            return (0 <= point.x() <= listing.width() - item.width()
                    and 0 <= point.y() <= listing.height() - item.height())

        if scenario == 'list':
            QTest.keyClick(window, Qt.Key_PageDown)
            QTest.keyClick(window, Qt.Key_PageDown)
        else:
            QTest.keyClick(window, Qt.Key_4, Qt.ControlModifier)
            wait(lambda: listing.property('gallery') and listing.hasActiveFocus())
            frame()
            QTest.keyClick(window, Qt.Key_End)
        frame()
        index = browser.selectedRow
        assert index > 0 and visible()
        window.resize(645 if scenario == 'list' else 740, 640)
        frame()
        frame()
        assert browser.selectedRows == [index] and listing.hasActiveFocus()
        assert visible(), (scenario, index)
        # Scrolling away from a selection is deliberate. A later resize must not jump back.
        axis = 'Y' if scenario == 'list' else 'X'
        listing.setProperty('content'+axis, listing.property('origin'+axis))
        frame()
        assert not visible()
        window.resize(1000 if scenario == 'list' else 510, 640)
        frame()
        frame()
        assert not visible() and browser.selectedRows == [index]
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
