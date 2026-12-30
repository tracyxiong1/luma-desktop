"""Reduce motion stops the native spinner without hiding the busy state."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class ActivityIndicatorTests(unittest.TestCase):
    def test_live_motion_preference(self):
        for style, scale in (('Fusion', '1'), ('Basic', '2'), ('Imagine', '1')):
            with self.subTest(style=style), tempfile.TemporaryDirectory() as home:
                env = dict(os.environ, HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                           QT_QUICK_BACKEND='software', QT_QUICK_CONTROLS_STYLE=style, QT_SCALE_FACTOR=scale,
                           QML_DISABLE_DISK_CACHE='1', PYTHONOPTIMIZE='0')
                subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=15, check=True)


def probe():
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QAccessible, QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtQuickControls2 import QQuickStyle
    from PySide6.QtTest import QTest

    app = QGuiApplication([])
    QAccessible.setActive(True)
    engine = QQmlApplicationEngine()
    warnings = []
    engine.warnings.connect(lambda errors: warnings.extend(error.toString() for error in errors))
    root = Path(__file__).resolve().parents[1]
    for page in ('files/Chooser.qml', 'files/FilePreviewPanel.qml',
                 'settings/DefaultApplications.qml', 'settings/Displays.qml'):
        component = QQmlComponent(engine, QUrl.fromLocalFile(str(root/page)))
        assert component.isReady(), component.errorString()
    engine.loadData(b"""
        import QtQuick
        import QtQuick.Controls
        import "../ui/Luma" as Luma
        Window {
            width: 80; height: 80; visible: true; color: "white"
            BusyIndicator { objectName: "native"; running: false; visible: false }
            Luma.ActivityIndicator {
                objectName: "activity"; anchors.centerIn: parent
                busy: false; reduceMotion: false
                Accessible.name: "Loading"
                palette.text: "black"
            }
        }
    """, QUrl.fromLocalFile(str(Path(__file__).with_suffix('.qml').resolve())))
    window, = engine.rootObjects()
    app.processEvents()
    if style := os.environ.get('QT_QUICK_CONTROLS_STYLE'):
        assert QQuickStyle.name() == style, QQuickStyle.name()
    item = window.findChild(QQuickItem, 'activity')
    native = window.findChild(QQuickItem, 'native')
    blank = window.grabWindow()
    assert not blank.isNull() and not item.isVisible()
    item.setProperty('busy', True)

    def check_moving():
        assert item.property('running')
        QTest.qWait(350)  # Let the native style's startup fade finish.
        for size in (24, 28, native.implicitWidth()):
            item.setWidth(size)
            item.setHeight(size)
            frame = window.grabWindow()
            assert item.width() == item.height() == size
            assert item.implicitWidth() == native.implicitWidth() and item.implicitHeight() == native.implicitHeight()
            assert frame != blank, size
            for _ in range(10):
                QTest.qWait(50)
                if window.grabWindow() != frame:
                    break
            else:
                raise AssertionError(f'No visible spinner movement at {size} px')

    check_moving()
    item.setProperty('reduceMotion', True)
    assert not item.property('running') and item.isVisible()
    assert item.implicitWidth() == native.implicitWidth() and item.implicitHeight() == native.implicitHeight()
    accessible = QAccessible.queryAccessibleInterface(item)
    assert accessible.role() == QAccessible.Role.Indicator and not accessible.state().focusable
    assert accessible.text(QAccessible.Text.Name) == 'Loading' and accessible.childCount() == 0
    for size in (item.implicitWidth(), 24, 28):
        item.setWidth(size)
        item.setHeight(size)
        first = window.grabWindow()
        assert first != blank, size
        QTest.qWait(140)
        assert window.grabWindow() == first, size
    item.setProperty('busy', False)
    assert not item.isVisible() and window.grabWindow() == blank
    item.setProperty('busy', True)
    assert not item.property('running') and window.grabWindow() == first
    item.setProperty('reduceMotion', False)
    check_moving()
    window.close()
    assert not warnings, warnings


if __name__ == '__main__':
    if sys.argv[1:] == ['--probe']:
        probe()
    else:
        unittest.main()
