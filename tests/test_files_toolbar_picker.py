"""A late popup layout must not override keyboard selection under a parked pointer."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class ToolbarPickerTest(unittest.TestCase):
    def test_keyboard_selection_until_the_pointer_moves(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QT_QUICK_CONTROLS_STYLE='Fusion',
                       QML_DISABLE_DISK_CACHE='1', PYTHONOPTIMIZE='0')
            subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=15, check=True)


def probe():
    from PySide6.QtCore import QPoint, Qt, QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtTest import QSignalSpy, QTest

    app = QGuiApplication([])
    assert app.platformName() == 'offscreen'
    engine = QQmlApplicationEngine()
    source = b"""
        import QtQuick
        import QtQuick.Controls
        ApplicationWindow {
            width: 400; height: 320; visible: true
            property bool settled: false
            property int chosen: -1
            property alias highlighted: picker.highlightedIndex
            property alias hovering: picker.hoverEnabled
            ToolbarComboBox {
                id: picker
                x: 56; y: 50; width: 136; height: 28
                model: ["Small", "Medium", "Large"]
                currentIndex: 2
                popup.x: settled ? 0 : 155
                onActivated: index => chosen = index
            }
            function row(index: int): point {
                const list = picker.popup.contentItem
                return list.mapToItem(contentItem, list.width / 2, list.height * (index + 0.5) / 3)
            }
        }
    """
    url = Path(__file__).resolve().parents[1] / 'files' / 'PickerTest.qml'
    engine.loadData(source, QUrl.fromLocalFile(str(url)))
    window, = engine.rootObjects()

    def frame():
        rendered = QSignalSpy(window.frameSwapped)
        window.update()
        assert rendered.wait(2000)

    def navigate():
        QTest.keyClick(window, Qt.Key_Home)
        QTest.keyClick(window, Qt.Key_Down)
        assert window.property('highlighted') == 1

    frame()
    opening = QPoint(124, 64)
    QTest.mouseMove(window, opening)
    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, opening)
    frame()
    navigate()
    window.setProperty('settled', True)
    frame()
    # Its first row now covers the unmodified pointer coordinates.
    row_height = window.row(1).y() - window.row(0).y()
    assert abs(window.row(0).y() - opening.y()) < row_height / 2
    assert window.property('highlighted') == 1
    QTest.keyClick(window, Qt.Key_Return)
    frame()
    assert window.property('chosen') == 1 and window.property('hovering')

    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, opening)
    frame()
    navigate()
    target = window.row(2).toPoint()
    QTest.mouseMove(window, target)
    frame()
    assert window.property('highlighted') == 2
    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, target)
    frame()
    assert window.property('chosen') == 2

    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, opening)
    frame()
    navigate()
    QTest.keyClick(window, Qt.Key_Escape)
    frame()
    assert window.property('chosen') == 2 and window.property('hovering')
    window.close()


if __name__ == '__main__':
    if '--probe' in sys.argv:
        probe()
    else:
        unittest.main()
