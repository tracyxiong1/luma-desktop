"""Exercise the shared Qt Quick title bar at fractional output scale."""
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


class WindowTitleBarTest(unittest.TestCase):
    def run_probe(self, scenario):
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QT_SCALE_FACTOR='1.5', QML_DISABLE_DISK_CACHE='1')
            subprocess.run([sys.executable, '-B', __file__, '--probe', scenario], env=env, timeout=20, check=True)

    def test_double_click_after_reconfiguration(self):
        self.run_probe('double-click')

    def test_short_window_menus_and_held_fullscreen_key(self):
        self.run_probe('menus')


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
    if sys.argv[-1] == 'menus':
        exercise_menus(app, root)
        return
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


def exercise_menus(app, root):
    from appearance import Appearance
    from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QUrl, Slot
    from PySide6.QtGui import QAccessible, QAccessibleActionInterface, QKeyEvent, QWindow
    from PySide6.QtQml import QQmlApplicationEngine, QQmlEngine
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QSignalSpy, QTest

    class Layouts(Appearance):
        chosen = 0

        @Slot(QObject, int, result=int)
        def windowLayout(self, window, choice):
            self.chosen = choice
            return 0x3ef  # All eight tiles and Center, no restore.

    def wait(predicate):
        deadline = time.monotonic() + 4
        while not predicate():
            assert time.monotonic() < deadline
            QTest.qWait(20)

    QAccessible.setActive(True)
    theme = Layouts(app, multiple_engines=True)
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty('theme', theme)
    engine.loadData(b"""
        import QtQuick
        import QtQuick.Controls
        import "Luma" as Luma
        ApplicationWindow {
            id: host
            width: 320; height: 88; visible: true
            header: Luma.WindowTitleBar { id: bar; targetWindow: host; appearance: theme; height: 28 }
            TextField { id: editor; focus: true }
        }
    """, QUrl.fromLocalFile(str(root/'ui/TitleMenuProbe.qml')))
    window, = engine.rootObjects()
    context = QQmlEngine.contextForObject(window)
    bar, editor = (context.objectForName(name) for name in ('bar', 'editor'))
    assert isinstance(bar, QQuickItem) and QTest.qWaitForWindowActive(window)

    def frame():
        rendered = QSignalSpy(window.frameSwapped)
        window.update()
        assert rendered.wait(2000)

    def state():
        return bar.diagnostics().toVariant()

    def center(box):
        assert 0 <= box['x'] < box['x'] + box['width'] <= window.width(), box
        assert 0 <= box['y'] < box['y'] + box['height'] <= window.height(), box
        return QPoint(round(box['x'] + box['width']/2), round(box['y'] + box['height']/2))

    def hover_green():
        QTest.mouseMove(window, QPoint(230, 14))
        QTest.mouseMove(window, center(state()['fullscreen']))
        wait(lambda: state()['layoutActions'])
        frame()
        return state()

    frame()
    QTest.keyClick(window, Qt.Key_Space, Qt.AltModifier)
    wait(lambda: state()['menuSelectionFocused'])
    for key, expected in ((Qt.Key_End, 'Close'), (Qt.Key_Up, 'Minimize'), (Qt.Key_Home, 'Fill work area')):
        QTest.keyClick(window, key)
        wait(lambda: state()['menuSelection'] == expected)
        center(state()['menuSelectionRect'])
        if expected == 'Minimize':
            item = QAccessible.queryAccessibleInterface(window.activeFocusItem())
            assert item.text(QAccessible.Description) == 'Super+M'
    QTest.keyClick(window, Qt.Key_Escape)
    wait(editor.hasActiveFocus)

    menu = hover_green()
    tiles, commands = menu['tileActions'], menu['layoutActions']
    assert len(tiles) == 8 and all(t['enabled'] and t['visible'] for t in tiles)
    assert [item['name'] for item in commands] == ['Fill work area', 'Enter fullscreen']
    assert len({(p.x(), p.y()) for p in map(center, tiles + commands)}) == 10
    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, center(tiles[-1]))
    assert theme.chosen == 1 << 8

    # Resize dismisses the popup, even when the pointer has not moved.
    point = center(hover_green()['layoutActions'][-1])
    QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, point)
    button = next(item for item in window.findChildren(QQuickItem) if item.property('pressed'))
    assert button.property('text') == 'Enter fullscreen'
    window.resize(326, 89)
    wait(lambda: not state()['layoutActions'])
    QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, point)
    assert window.visibility() == QWindow.Windowed
    action = QAccessible.queryAccessibleInterface(button).actionInterface()
    action.doAction(QAccessibleActionInterface.pressAction())
    assert window.visibility() == QWindow.Windowed
    hover_green()
    action.doAction(QAccessibleActionInterface.pressAction())
    wait(lambda: window.visibility() == QWindow.FullScreen)

    for expected in (QWindow.Windowed, QWindow.FullScreen):
        QTest.keyPress(window, Qt.Key_F11)
        wait(lambda: window.visibility() == expected)
        for _ in range(3):
            app.sendEvent(window, QKeyEvent(QEvent.KeyPress, Qt.Key_F11, Qt.NoModifier, '', True))
            app.processEvents()
            assert window.visibility() == expected
        QTest.keyRelease(window, Qt.Key_F11)
        assert window.visibility() == expected
    window.hide()


if __name__ == '__main__':
    probe() if '--probe' in sys.argv else unittest.main()
