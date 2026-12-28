"""The Open With buttons should stay put as a single handler becomes ready."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class ContentOpenLayoutTest(unittest.TestCase):
    def test_async_application_discovery(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QT_SCALE_FACTOR='1', QML_DISABLE_DISK_CACHE='1',
                       PYTHONOPTIMIZE='0')
            subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=20, check=True)


def probe():
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtTest import QTest

    root = Path(__file__).resolve().parents[1]
    app = QGuiApplication([])
    assert app.platformName() == 'offscreen'
    engine = QQmlApplicationEngine()
    warnings = []
    engine.warnings.connect(lambda errors: warnings.extend(e.toString() for e in errors))
    tokens = json.loads((root/'ui/tokens.json').read_bytes())
    tokens['colors'] = tokens['colors']['light']
    engine.rootContext().setContextProperty('theme', dict(tokens=tokens, highContrast=False, scheme='light'))
    scene = b"""
        import QtQuick
        ContentOpenWindow {
            id: dialog
            property var observed
            property int viewportWidth: 1280
            property int viewportHeight: 800
            property int choices: -1
            property int sequence: 0
            bridge: QtObject {
                property int outputWidth: dialog.viewportWidth
                property int outputHeight: dialog.viewportHeight
                property var panelDisplays: [{scale: 1}]
                property var dockGeometry: ({visible: false})
                property string dockPosition: "bottom"
            }
            controller: QtObject {
                property bool opened: true
                property string requestKey: "lookup"
                property bool busy: dialog.choices < 0
                property bool ready: dialog.choices > 0
                property int selected: ready ? 0 : -1
                property bool revealingItem: false
                property bool desktopItem: false
                property bool searchResult: false
                property string dockAppName: ""
                property bool terminalFolder: false
                property bool folder: false
                property var handlers: Array.from({length: Math.max(0, dialog.choices)},
                    (_, i) => ({name: "Terminal " + i, desktop_id: i + ".desktop",
                               icon_url: "", default: i === 0, entry_fingerprint: "ready"}))
                property var target: handlers[0] || ({})
                property string files: busy ? "" : "/tmp/Document.txt"
                property string message: busy ? "Finding applications..." : ""
                property bool messageIsFailure: false
                property var defaultApplications: ({message: "", canSave: false, fileTypes: busy ? "" : "text/plain"})
                function bindWindow(item) {}
                function cancel() { opened = false }
                function recordUi(value) { dialog.observed = value; dialog.sequence++ }
            }
        }
    """

    def layout(choices):
        start = window.property('sequence')
        window.setProperty('choices', choices)
        for _ in range(100):
            QTest.qWait(10)
            if window.property('sequence') >= start + 2:
                break
        else:
            raise AssertionError('no chooser layout receipt')
        ui = window.property('observed').toVariant()
        assert ui['open']['enabled'] == (choices > 0), ui
        rows = [row for row in ui['handlers'] if row['in_view']]
        assert bool(rows) == (choices > 0), ui
        boxes = [ui['cancel'], ui['open']]
        for box in boxes:
            assert 0 <= box['x'] < box['x'] + box['width'] <= window.width()
            assert 0 <= box['y'] < box['y'] + box['height'] <= window.height()
            assert all(row['y'] + row['height'] <= box['y'] for row in rows)
        return window.height(), [(box['x'], box['y'], box['width'], box['height']) for box in boxes]

    for width, height in ((1280, 800), (320, 480), (320, 240)):
        engine.loadData(scene, QUrl.fromLocalFile(str(root/'shell/TestContentOpen.qml')))
        window = engine.rootObjects()[-1]
        window.setProperty('viewportWidth', width)
        window.setProperty('viewportHeight', height)
        empty = layout(0)
        pending = layout(-1)
        ready = layout(1)
        assert pending == ready, (width, height, pending, ready)
        assert ready[0] <= height - 64
        more = layout(8)
        assert ready[0] <= more[0] <= height - 64
        assert empty[0] <= ready[0]
        window.hide()
    assert not warnings, warnings


if __name__ == '__main__':
    if sys.argv[1:] == ['--probe']:
        probe()
    else:
        unittest.main()
