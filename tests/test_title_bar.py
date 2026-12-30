"""Exercise the shared Qt Quick title drag area at fractional output scale."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class WindowTitleBarTest(unittest.TestCase):
    def test_double_click_after_reconfiguration(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QT_SCALE_FACTOR='1.5', QML_DISABLE_DISK_CACHE='1')
            subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=20, check=True)


def probe():
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root/'scripts'))
    from appearance import Appearance
    from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QUrl
    from PySide6.QtGui import QWindow
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtQuick import QQuickWindow
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    app = QApplication([])
    assert app.platformName() == 'offscreen'
    theme = Appearance(app, multiple_engines=True)
    assert theme.titleBarDoubleClick == 'fill'

    class BetweenClicks(QObject):
        releases = 0
        doubles = 0

        def eventFilter(self, window, event):
            if event.type() == QEvent.MouseButtonDblClick:
                self.doubles += 1
                if change == 'drag':
                    # The second press becomes a drag before the button is released.
                    QTest.mouseMove(window, QPoint(292, 31), 10)
            if event.type() == QEvent.MouseButtonRelease:
                self.releases += 1
                if self.releases == 1:
                    if change == 'width':
                        window.resize(510, 300)
                    elif change == 'height':
                        window.resize(480, 340)
                    elif change == 'remap':
                        window.hide()
                        window.show()
                    # Flush the offscreen platform's resize notification
                    # before the second press at the same local point.
                    app.processEvents()
            return False

    for change in ('none', 'width', 'height', 'remap', 'drag'):
        engine = QQmlApplicationEngine()
        engine.rootContext().setContextProperty('theme', theme)
        engine.loadData(b"""
            import QtQuick
            import QtQuick.Controls
            import "Luma" as Luma
            ApplicationWindow {
                id: host
                width: 480; height: 300; visible: true
                header: Luma.WindowTitleBar { targetWindow: host; appearance: theme }
            }
        """, QUrl.fromLocalFile(str(root/'ui/TitleProbe.qml')))
        window, = engine.rootObjects()
        assert isinstance(window, QQuickWindow) and QTest.qWaitForWindowActive(window)
        assert window.devicePixelRatio() == 1.5 and window.visibility() == QWindow.Windowed
        watcher = BetweenClicks()
        window.installEventFilter(watcher)
        QTest.mouseDClick(window, Qt.LeftButton, Qt.NoModifier, QPoint(260, 20), 125)
        app.processEvents()
        assert (watcher.releases, watcher.doubles) == (2, 1), change
        expected = QWindow.Maximized if change == 'none' else QWindow.Windowed
        assert window.visibility() == expected, (change, window.visibility())
        if change == 'width':
            # The ignored Qt pair ends in the first click after the resize.
            QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, QPoint(260, 20), 10)
            app.processEvents()
            assert (watcher.releases, watcher.doubles) == (3, 1)
            assert window.visibility() == QWindow.Maximized
        window.removeEventFilter(watcher)
        window.hide()
        del window, watcher, engine


if __name__ == '__main__':
    probe() if '--probe' in sys.argv else unittest.main()
