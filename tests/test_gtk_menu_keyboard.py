"""Opening a GTK root menu must not treat a parked pointer as a new selection."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest


class GtkMenuKeyboardTest(unittest.TestCase):
    def test_keyboard_open_and_pointer_return(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QT_SCALE_FACTOR='1', QML_DISABLE_DISK_CACHE='1',
                       PYTHONOPTIMIZE='0')
            subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=15, check=True)


def probe():
    from PySide6.QtCore import QEvent, QObject, QPointF, Qt, QUrl
    from PySide6.QtGui import QCursor, QGuiApplication, QHoverEvent
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtTest import QTest

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root/'shell'))
    from popup_authority import PopupAuthority

    app = QGuiApplication([])
    assert app.platformName() == 'offscreen'
    engine = QQmlApplicationEngine()
    tokens = json.loads((root/'ui/tokens.json').read_bytes())
    tokens['colors'] = tokens['colors']['light']
    tokens['menuInk'] = dict(disabled='#888888', muted='#666666')
    engine.rootContext().setContextProperty('fixtureTokens', tokens)
    engine.loadData(b"""
        import QtQuick
        import QtQuick.Controls
        ApplicationWindow {
            id: panel
            flags: Qt.Window | Qt.FramelessWindowHint
            width: 640; height: 28; visible: true; x: 0; y: 0
            property var popup: menu
            function openRoot() { menu.openKey() }
            function openHeader() { menu.openKey({window: stub.window, index: 0, label: "one"}) }
            function relayPointer(x: real, y: real, held: bool) { stub.popupPointerMoved(menu, x, y, held) }
            QtObject {
                id: theme
                property var tokens: fixtureTokens
                property bool highContrast: false
                property bool translucentPopups: false
                property bool reduceMotion: true
                property string scheme: "light"
            }
            QtObject {
                id: stub
                property var gtkMenu: stub
                property string window: "test"
                property string topology: "fixed"
                property string generation: "1"
                property var menuInfo: ({window: window, app_id: "test"})
                property var entries: ["one", "two", "three"].map(label => ({
                    label, kind: "submenu", children: ["first", "second"].map(name =>
                        ({kind: "action", label: name, enabled: true}))}))
                property int outputWidth: 640
                property int outputHeight: 800
                property bool headlessPreview: false
                signal nativeFocusChanged()
                signal popupPointerMoved(var popup, real x, real y, bool held)
                signal preparationSlow(string token)
                signal changed()
                function registerPopup(menu) {}
                function repositionPopup(menu, w, h) {}
                function setPopupColumns(w, h, top, child) {}
                function capturePopupInput() { return "test" }
                function captureInput() { return true }
                function beginPopupInput(menu, kind, press, release) { return true }
                function windowMenuFocused(menu) { return true }
                function windowMenuOpening(menu) { return "test" }
                function prepare(win, id) { return "" }
                function dismiss(win) {}
            }
            GtkApplicationMenu {
                id: menu
                parent: panel.contentItem
                x: 44; y: 28; barHeight: 28; bottomLimit: 718
                parentPosition: Qt.point(44, 28)
                bridge: stub
            }
        }
    """, QUrl.fromLocalFile(str(root/'shell/KeyboardMenuTest.qml')))
    panel, = engine.rootObjects()
    menu = panel.property('popup')
    forwarded = []

    class PointerFilter(QObject):
        def eventFilter(self, window, event):
            if event.type() not in (QEvent.Enter, QEvent.MouseMove):
                return False

            def forward(_, x, y, held):
                forwarded.append(event.type())
                engine.rootObjects()[0].relayPointer(x, y, held)

            receiver = SimpleNamespace(popups={1: SimpleNamespace(popup=menu)},
                                       pointerMoved=SimpleNamespace(emit=forward))
            return PopupAuthority.eventFilter(receiver, window, event)

    pointer = PointerFilter()
    app.installEventFilter(pointer)

    def popup():
        window, = (w for w in app.allWindows() if w.type() == Qt.Popup and w.isVisible())
        return window

    def key(code):
        QTest.keyClick(popup(), code)
        app.processEvents()

    def stale_hover():
        # A synthetic hover can retain another surface's local coordinates.
        app.sendEvent(popup(), QHoverEvent(QEvent.HoverMove, QPointF(97, 38), QPointF(478, 756), QPointF(-1, -1)))
        assert menu.property('selection') == 0

    app.processEvents()
    QCursor.setPos(97, 38)
    app.processEvents()
    panel.openRoot()
    app.processEvents()
    assert menu.property('selection') == 0
    key(Qt.Key_Escape)

    QCursor.setPos(478, 756)
    app.processEvents()
    panel.openRoot()
    app.processEvents()
    stale_hover()
    key(Qt.Key_Down)
    assert menu.property('selection') == 1
    key(Qt.Key_Right)
    assert menu.property('cascade')
    key(Qt.Key_Left)
    assert menu.property('depth') == 0 and menu.property('selection') == 1
    forwarded.clear()
    QCursor.setPos(141, 98)
    app.processEvents()
    assert forwarded == [QEvent.Enter] and menu.property('selection') == 2
    key(Qt.Key_Escape)

    # Opening an exported header goes straight to its commands. Ignore a
    # stale hover until a real crossing gives the pointer control again.
    QCursor.setPos(478, 756)
    app.processEvents()
    engine.rootObjects()[0].openHeader()
    app.processEvents()
    assert menu.property('depth') == 1 and menu.property('selection') == 0
    stale_hover()
    forwarded.clear()
    QCursor.setPos(141, 76)
    app.processEvents()
    assert forwarded and forwarded[0] == QEvent.Enter
    assert menu.property('selection') == 1
    key(Qt.Key_Escape)
    app.removeEventFilter(pointer)
    engine.rootObjects()[0].close()


if __name__ == '__main__':
    if '--probe' in sys.argv:
        probe()
    else:
        unittest.main()
