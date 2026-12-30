"""Exercise the shared compact Files and Settings navigation drawer offscreen."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class SidebarDrawerTests(unittest.TestCase):
    def test_position_and_keyboard_focus(self):
        for style in ('Fusion', 'Basic'):
            with self.subTest(style=style), tempfile.TemporaryDirectory() as home:
                env = dict(os.environ, HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                           QT_QUICK_BACKEND='software', QT_QUICK_CONTROLS_STYLE=style,
                           QML_DISABLE_DISK_CACHE='1', PYTHONOPTIMIZE='0')
                subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=15, check=True)


def probe():
    from PySide6.QtCore import Qt, QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtTest import QTest

    app = QGuiApplication([])
    engine = QQmlApplicationEngine()
    # Cover both an existing saved choice and a live preference change.
    initial = os.environ['QT_QUICK_CONTROLS_STYLE'] == 'Basic'
    engine.setInitialProperties(dict(reduced=initial))
    engine.loadData(b"""
        import QtQuick
        import QtQuick.Controls
        import "../ui/Luma" as Luma
        ApplicationWindow {
            id: window
            width: 360; height: 320; visible: true
            property bool reduced: false
            property real position: drawer.position
            property bool ready: drawer.opened && section.activeFocus
            property bool returned: !drawer.visible && trigger.activeFocus
            property var originalEnter
            property var originalExit
            Component.onCompleted: {
                originalEnter = drawer.enter
                originalExit = drawer.exit
            }
            readonly property bool originalMotion: drawer.enter === originalEnter && drawer.exit === originalExit
            Button { id: trigger; text: "Sections"; focus: true; onClicked: drawer.open() }
            Luma.SidebarDrawer {
                id: drawer
                width: 232; height: window.height
                reduceMotion: window.reduced
                onOpened: section.forceActiveFocus(Qt.TabFocusReason)
                onClosed: Qt.callLater(() => trigger.forceActiveFocus(Qt.TabFocusReason))
                Button { id: section; text: "Files"; Keys.onEscapePressed: drawer.close() }
            }
        }
    """, QUrl.fromLocalFile(str(Path(__file__).with_suffix('.qml').resolve())))
    window, = engine.rootObjects()
    window.requestActivate()
    app.processEvents()
    assert window.property('returned')
    for reduced in (initial, not initial, initial):
        window.setProperty('reduced', reduced)
        assert window.property('originalMotion') == (initial == reduced)
        for key, destination, state in [(Qt.Key_Space, 1, 'ready'), (Qt.Key_Escape, 0, 'returned')]:
            QTest.keyClick(window, key)
            # Check the endpoint before a frame timer can advance.
            assert (window.property('position') == destination) == reduced
            for _ in range(100):
                QTest.qWait(10)
                if window.property(state):
                    break
            assert window.property(state) and window.property('position') == destination, (reduced, state)
    window.close()


if __name__ == '__main__':
    if sys.argv[1:] == ['--probe']:
        probe()
    else:
        unittest.main()
