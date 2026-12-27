"""Dock controls must keep each press with its original menu action."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class DockMenuControlsTest(unittest.TestCase):
    def test_held_return_and_fresh_press(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QML_DISABLE_DISK_CACHE='1', PYTHONOPTIMIZE='0')
            subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=15, check=True)


def probe():
    from PySide6.QtCore import QEvent, Qt, QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest

    root = Path(__file__).resolve().parents[1]
    app = QGuiApplication([])
    assert app.platformName() == 'offscreen'
    engine = QQmlApplicationEngine()
    warnings = []
    engine.warnings.connect(lambda errors: warnings.extend(error.toString() for error in errors))
    tokens = json.loads((root/'ui/tokens.json').read_bytes())
    tokens['colors'] = tokens['colors']['light']
    engine.rootContext().setContextProperty('fixtureTokens', tokens)
    # Instantiate the exported types from a different file, without a global
    # theme, desktop or shellWindow. Parsing the QML alone cannot test this.
    engine.loadData(b"""
        import QtQuick
        import QtQuick.Controls
        ApplicationWindow {
            id: menuRoot
            width: 360; height: 200; visible: true
            property string openingKey: "first"
            property string selectedWindowTarget: "17"
            property string entry: "original"
            property string events: ""
            property string actionError: ""
            property bool awaitingCommand: false
            property string pendingAction: ""
            property string pendingLaunch: ""
            property string pendingLaunchError: ""
            property var windowInfo: ({available: true, window: {}, enabled_operations: ["close"]})
            function handleKey(event) { return false }

            DockMenuControls {
                id: host
                verticalDock: false
                appearance: QtObject {
                    property var tokens: fixtureTokens
                    property bool highContrast: false
                    property var menuSelection: ({fill: "#0066cc", ink: "#ffffff"})
                }
                bridge: QtObject {
                    property var directory: ({ready: true})
                    function captureInput() { return "fixture" }
                    function beginWindowState() { menuRoot.events += "begin "; return "state" }
                    function cancelWindowActivation() { menuRoot.events += "cancel " }
                    function completeWindowState() { menuRoot.events += "commit "; return "done" }
                    function beginLaunchActivation() { menuRoot.events += "begin "; return "launch" }
                    function invalidateLaunchItem() {}
                    function cancelLaunchAction() { menuRoot.events += "cancel " }
                    function completeLaunchActivation() { menuRoot.events += "commit "; return "done" }
                }
            }
            Column {
                DockMenuControls.WindowAction {
                    objectName: "window"; width: 320; height: 42
                    controls: host; menu: menuRoot
                    modelData: ({operation: "close", label: "Close"})
                }
                DockMenuControls.LaunchItem {
                    objectName: "launch"; width: 320; height: 42
                    controls: host; menu: menuRoot
                    launchTarget: "fixture.desktop"
                    launchOwnerKey: "test"
                    launchFingerprint: menuRoot.entry
                }
                DockMenuControls.Preference {
                    objectName: "preference"; width: 320; height: 42
                    controls: host; menu: menuRoot
                    symbol: "shiftBack"
                    submit: function(keyboard) {
                        menuRoot.events += keyboard ? "commit " : "pointer "
                        return "keep open"
                    }
                }
            }
        }
    """, QUrl.fromLocalFile(str(root/'shell/DockMenuControlsTest.qml')))
    window, = engine.rootObjects()
    window.requestActivate()
    app.processEvents()
    for name, field, value in [('window', 'selectedWindowTarget', '18'),
                               ('launch', 'entry', 'replacement'),
                               ('preference', 'openingKey', 'second')]:
        item = window.findChild(QQuickItem, name)
        item.forceActiveFocus(Qt.TabFocusReason)
        assert item.hasActiveFocus()
        window.setProperty('events', '')
        QTest.keyPress(window, Qt.Key_Return)
        assert window.setProperty(field, value)
        QTest.keyRelease(window, Qt.Key_Return)
        assert window.property('events') == ('' if name == 'preference' else 'begin cancel ')
        window.setProperty('events', '')
        QTest.keyClick(window, Qt.Key_Return)
        assert window.property('events') == ('commit ' if name == 'preference' else 'begin commit ')
    window.close()
    engine.deleteLater()
    app.sendPostedEvents(None, QEvent.DeferredDelete)
    assert not warnings, warnings


if __name__ == '__main__':
    if sys.argv[1:] == ['--probe']:
        probe()
    else:
        unittest.main()
