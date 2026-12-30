"""Exercise both Settings search editors and preserve result visibility through resizing."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


class SettingsFinderTest(unittest.TestCase):
    def test_resize_search(self):
        for locale in ('en_US.UTF-8', 'zh_CN.UTF-8'):
            with self.subTest(locale=locale), tempfile.TemporaryDirectory() as home:
                env = dict(PATH=os.environ['PATH'], LD_LIBRARY_PATH=os.getenv('LD_LIBRARY_PATH', ''),
                           HOME=home, XDG_RUNTIME_DIR=home, XDG_CONFIG_HOME=home, XDG_STATE_HOME=home,
                           XDG_DATA_HOME=home, XDG_CACHE_HOME=home, LC_ALL=locale, QT_QPA_PLATFORM='offscreen',
                           QT_QUICK_BACKEND='software', QML_DISABLE_DISK_CACHE='1')
                subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=15, check=True)


def probe():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'settings'))
    import main
    from PySide6.QtCore import QPointF, Qt, QTimer
    from PySide6.QtGui import QGuiApplication, QInputMethodEvent
    from PySide6.QtQml import QQmlEngine
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest

    def wait(predicate, detail=lambda: 'Settings search did not settle'):
        deadline = time.monotonic() + 2
        while not predicate():
            assert time.monotonic() < deadline, detail()
            QTest.qWait(10)

    def edit_search(window, field, query):
        assert field.hasActiveFocus() and field.property('text') == query
        QTest.keyClick(window, Qt.Key_A, Qt.MetaModifier)
        assert field.property('selectedText') == query
        QTest.keyClick(window, Qt.Key_B)
        assert field.property('text') == 'b'
        QTest.keyClick(window, Qt.Key_Z, Qt.MetaModifier)
        assert field.property('text') == query
        QTest.keyClick(window, Qt.Key_End)
        QGuiApplication.sendEvent(field, QInputMethodEvent('p', []))
        assert field.property('inputMethodComposing')
        QTest.keyClick(window, Qt.Key_A, Qt.MetaModifier)
        assert field.property('text') == query and not field.property('selectedText')
        QGuiApplication.sendEvent(field, QInputMethodEvent('', []))
        wait(lambda: not field.property('inputMethodComposing'))

    def show(window, *args, **kwargs):
        window.resize(1280, 800)
        window.show()
        assert QTest.qWaitForWindowActive(window, 1000)
        context = QQmlEngine.contextForObject(window)
        # Drive display notifications explicitly. There is no compositor
        # in this offscreen fixture to answer the periodic reconnect.
        displays = context.contextProperty('displays')
        displays.timer.stop()
        QTest.keyClick(window, Qt.Key_F, Qt.ControlModifier)
        QTest.keyClick(window, Qt.Key_A)
        finder = context.objectForName('finder')
        results = next(item for item in finder.findChildren(QQuickItem)
                       if item.inherits('QQuickListView'))
        field = window.activeFocusItem()

        def selected(index):
            def visible():
                row = results.property('currentItem')
                if not row or results.property('currentIndex') != index:
                    return False
                top = row.mapToItem(results, QPointF()).y()
                return 0 <= top <= results.height() - row.height()

            wait(visible, lambda: (index, results.property('currentIndex'), results.property('count'),
                                   results.height(), field.property('text')))
            return results.property('currentItem').property('text')

        def shrink(width, height):
            before = results.height()
            window.resize(width, height)
            wait(lambda: 0 < results.height() < before)

        wait(lambda: results.property('count') > 15 and results.property('currentItem'))
        edit_search(window, field, 'a')
        wait(lambda: results.property('count') > 15 and results.property('currentItem'))
        selected(0)
        for index in range(1, 15):
            QTest.keyClick(window, Qt.Key_Down)
            actual = results.property('currentIndex')
            assert actual == index, (index, actual, results.property('count'), field.hasActiveFocus())
        title = selected(14)
        shrink(950, 525)
        assert selected(14) == title
        assert window.activeFocusItem() == field
        QTest.keyClick(window, Qt.Key_Tab)
        shrink(740, 420)
        assert selected(14) == title
        assert results.hasActiveFocus()

        # A display update inserts another matching row above the selection.
        # Enter should still open the same setting, even if its index moved.
        displays.remote = False
        displays.virtual_secondary_connected = False
        displays.publish()
        assert selected(15) == title
        displays.disconnected()
        assert selected(14) == title
        assert results.hasActiveFocus()

        # A refresh with unchanged results must not snap a partially visible
        # selection to the nearest edge of the viewport.
        for top in (-15, results.height() - 15):
            row = results.property('currentItem')
            results.setProperty('contentY', row.y() - top)
            QTest.qWait(50)
            offset = row.mapToItem(results, QPointF()).y()
            assert -row.height() < offset < 0 or 0 < results.height() - offset < row.height()
            displays.publish()
            QTest.qWait(50)
            row = results.property('currentItem')
            assert row.mapToItem(results, QPointF()).y() == offset

        # Scroll away from the selected row. Resizing must preserve the
        # browse position until the next navigation key.
        results.setProperty('contentY', results.property('originY'))
        displays.remote = False
        displays.publish()
        shrink(640, 340)
        QTest.qWait(30)
        assert results.property('contentY') == results.property('originY')
        QTest.keyClick(window, Qt.Key_Down)
        selected(16)
        QTest.keyClick(window, Qt.Key_Escape)

        # Empty search terms can also have a selection in Recent Settings.
        for section in ('appearance', 'displays', 'sound'):
            QTest.keyClick(window, Qt.Key_F, Qt.ControlModifier)
            for char in section:
                QTest.keyClick(window, char)
            selected(0)
            QTest.keyClick(window, Qt.Key_Return)
            wait(lambda: window.property('section') == section and not finder.property('searching'))
            QTest.qWait(20)
        QTest.keyClick(window, Qt.Key_F, Qt.ControlModifier)
        wait(lambda: finder.property('showingRecent') and results.property('count') == 3)
        QTest.keyClick(window, Qt.Key_Down)
        QTest.keyClick(window, Qt.Key_Down)
        recent = selected(2)
        displays.disconnected()
        assert selected(2) == recent
        QTest.keyClick(window, Qt.Key_Return)
        wait(lambda: window.property('section') == 'appearance' and not finder.property('searching'))
        QTest.qWait(20)
        QTest.keyClick(window, Qt.Key_F, Qt.ControlModifier)
        QTest.keyClick(window, Qt.Key_Down)
        selected(1)
        QTest.keyClick(window, Qt.Key_A)
        selected(0)
        QTest.keyClick(window, Qt.Key_Escape)

        # No desktop catalog, MIME lookups or changes to the user's defaults.
        preferences = context.contextProperty('preferences')
        preferences._loaded = True
        preferences._types = [dict(mime_type='application/pdf', label='PDF', grouped=False)]
        preferences.typesChanged.emit()
        requests = []
        preferences.start = lambda command, message: requests.append(command)
        window.setProperty('section', 'applications')
        page = context.objectForName('defaultApplicationsPage')
        search = next(item for item in page.findChildren(QQuickItem) if item.inherits('QQuickTextField'))
        search.forceActiveFocus()
        for key in (Qt.Key_P, Qt.Key_D, Qt.Key_F):
            QTest.keyClick(window, key)
        edit_search(window, search, 'pdf')
        assert preferences.query == 'pdf'
        QTest.keyClick(window, Qt.Key_Down)
        assert not search.hasActiveFocus()
        assert requests == [dict(command='describe', mime_type='application/pdf')]
        QTimer.singleShot(0, QGuiApplication.quit)

    main.show_window_with_work_area = show
    sys.argv = [main.__file__]
    assert main.main() == 0


if __name__ == '__main__':
    if sys.argv[1:] == ['--probe']:
        probe()
    else:
        unittest.main()
