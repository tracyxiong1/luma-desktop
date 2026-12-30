"""A delayed desktop save must not put a different action under a stationary pointer."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class WorkspaceSaveMenuTest(unittest.TestCase):
    def test_pending_failure_and_recovery(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QT_SCALE_FACTOR='1', QML_DISABLE_DISK_CACHE='1',
                       PYTHONOPTIMIZE='0')
            subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=20, check=True)


def probe():
    from PySide6.QtCore import QEvent, QPoint, Qt, QUrl
    from PySide6.QtGui import QGuiApplication, QKeyEvent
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
    tokens['menuInk'] = dict(disabled='#888888', muted='#666666')
    theme = dict(tokens=tokens, highContrast=False, scheme='light', translucentPopups=False,
                 menuSelection=dict(fill='#0066cc', ink='#ffffff'))
    engine.rootContext().setContextProperty('theme', theme)
    engine.loadData(b"""
        import QtQuick
        import QtQuick.Controls
        ApplicationWindow {
            id: panel
            width: 640; height: 650; visible: true
            property int menuWidth: 360
            property bool nativeDock: false
            readonly property var desktopIds: ["1", "2", "4", "9000000000000000001"]
            readonly property var menuWindow: popup.nativeMenuWindow
            property string layoutStatus: "saved"
            property string nameStatus: "saved"
            property string clicked: ""
            readonly property bool warning: popup.storageError.length > 0
            readonly property string selection: popup.focusedItem?.text ?? ""
            readonly property bool editing: popup.editingName
            function showMenu() { clicked = ""; popup.open() }
            function hideMenu() { popup.close() }
            property bool extraDisplay: false
            function showWindowMenu() {
                nativeDock = false
                popup.popupType = Popup.Window
                popup.alternatePage = true
                popup.width = 280
                popup.height = 152
                popup.open()
            }
            function closeVisible(): bool {
                return popup.focusedVisible && popup.workspaceSnapshot(popup.contentItem)
                    .some(row => row.name === "Close Window" && row.visible)
            }
            onExtraDisplayChanged: popup.bridge.changed()
            function hasAction(name: string): bool {
                return popup.workspaceSnapshot(panel.contentItem).some(row => row.name === name)
            }
            function point(): point {
                const row = popup.workspaceSnapshot(panel.contentItem).find(a => a.name === "Switch to Desktop 2")
                if (!row?.visible || !row.enabled) return Qt.point(-1, -1)
                const box = row.geometry
                return Qt.point(box.x + box.width/2, box.y + box.height/2)
            }
            ListModel {
                id: rows
                dynamicRoles: true
                Component.onCompleted: {
                    for (const id of panel.desktopIds) {
                        const info = panel.desktop(id)
                        info.id = Number(id)
                        append({workspaceTarget: id, workspaceInfo: info})
                    }
                }
            }
            function desktop(id) {
                const name = id === "4" ? "\\u9879\\u76ee" : null
                return {id: id, active: id === "4", custom_name: name, name: name || "Desktop " + id}
            }
            WorkspaceMenu {
                id: popup
                popupType: panel.nativeDock ? Popup.Window : Popup.Item
                dockMenuSize: panel.nativeDock ? Qt.size(panel.menuWidth, Math.ceil(desktopHeight)) : Qt.size(0, 0)
                width: panel.menuWidth; height: panel.nativeDock ? dockMenuSize.height : 600
                alternateContent: alternatePage ? windowCommands : null
                Component {
                    id: windowCommands
                    WindowMenuContent { bridge: popup.bridge; menu: popup; windowTarget: popup.bridge.menuInfo.window }
                }
                bridge: QtObject {
                    signal changed()
                    signal windowActionFinished()
                    property var tileMenuActions: []
                    function menuWindowInfo(target) {
                        return {available: true, window: {title: "Notes", can_move_to_other_display: panel.extraDisplay},
                                hidden_commands: ["unmaximize", "unfullscreen"], enabled_operations: ["activate", "move_to_other_display", "close"]}
                    }
                    property var workspaceEntries: rows
                    property var menuInfo: ({window: "8"})
                    property var shortcutLabels: ({show_desktop: "", workspace_overview: "", application_overview: ""})
                    property var workspaces: ({active: "4", entries: panel.desktopIds.map(panel.desktop), revision: "10",
                        overview_revision: "8", last_window: "8", storage: {status: panel.layoutStatus},
                        name_storage: {status: panel.nameStatus}})
                    signal nativeFocusChanged()
                    signal popupPointerMoved()
                    signal pointerMenuArmFinished()
                    signal workspaceActionFinished()
                    function registerPopup() {}
                    function identifyDockWorkspaceMenu() {}
                    function repositionPopup(menu, width, height) {
                        if (panel.nativeDock) {
                            menu.nativeMenuWindow.width = width
                            menu.nativeMenuWindow.height = height
                        }
                    }
                    function captureInput() { return "press" }
                    function beginWorkspaceAction(op, dest) { return op + "/" + dest }
                    function cancelWorkspaceAction() {}
                    function completeWorkspaceAction(handle) { panel.clicked = handle; return "receipt" }
                }
            }
        }
    """, QUrl.fromLocalFile(str(root/'shell/WorkspaceSaveFixture.qml')))
    assert engine.rootObjects(), warnings
    panel = engine.rootObjects()[0]
    for width in (360, 196):
        panel.setProperty('menuWidth', width)
        positions = {}
        for kind in ('layoutStatus', 'nameStatus'):
            for initial, final in [('saving', 'write_failed'), ('write_failed', 'saved'), ('saving', 'saved')]:
                panel.setProperty(kind, initial)
                panel.showMenu()
                QTest.qWait(50)
                target = panel.point().toPoint()
                assert target.x() > 0, (width, kind, target, warnings)
                assert panel.property('warning') == (initial == 'write_failed')
                # The space allowed for a pending save should match an actual warning,
                # even after a narrow popup has been laid out at its final width.
                assert positions.setdefault('reserved', target) == target
                QTest.mouseMove(panel, target)
                panel.setProperty(kind, final)
                QTest.qWait(40)
                current = panel.point().toPoint()
                assert panel.property('warning') == (final == 'write_failed')
                QTest.mouseClick(panel, Qt.LeftButton, Qt.NoModifier, target)
                context = (width, kind, initial, final, target, current, panel.property('clicked'), warnings)
                assert panel.property('clicked') == 'switch/2' and current == target, context
                panel.hideMenu()
                panel.setProperty(kind, 'saved')
                QTest.qWait(20)
                panel.showMenu()
                QTest.qWait(40)
                clean = panel.point().toPoint()
                assert clean.x() > 0 and clean.y() < target.y(), (target, clean)
                assert positions.setdefault('clean', clean) == clean
                panel.hideMenu()
                QTest.mouseMove(panel, QPoint(610, 610))
                QTest.qWait(20)
    panel.showMenu()
    QTest.qWait(50)
    QTest.keyClick(panel, Qt.Key_W, Qt.ControlModifier)
    assert panel.property('selection') == 'New Desktop'
    app.sendEvent(panel, QKeyEvent(QEvent.KeyPress, Qt.Key_unknown, Qt.NoModifier, '项'))
    assert panel.property('selection') == '项目'
    QTest.keyClick(panel, Qt.Key_F2)
    assert panel.property('editing')
    for key in (Qt.Key_N, Qt.Key_E, Qt.Key_W):
        QTest.keyClick(panel, key)
    assert panel.property('selection') == 'new'
    QTest.keyClick(panel, Qt.Key_Escape)
    assert not panel.property('editing') and panel.property('selection') == '项目'
    QTest.keyClick(panel, Qt.Key_W)
    assert panel.property('selection') == 'Window Overview' and not panel.property('clicked')
    panel.hideMenu()
    panel.setProperty('nativeDock', True)
    panel.showMenu()
    QTest.qWait(50)
    window = panel.property('menuWindow')
    assert window and window != panel and window.width() == 196
    assert panel.hasAction('Switch to Desktop 9000000000000000001')
    wrapped = window.height()
    panel.setProperty('menuWidth', 360)
    QTest.qWait(50)
    wide = window.size()
    assert wide.width() == 360 and wide.height() < wrapped
    # A late native resize can report the old wrapped height at the new width.
    window.resize(360, wrapped)
    assert window.height() == wrapped
    QTest.qWait(50)
    assert window.size() == wide and panel.property('selection') == 'New Desktop'
    panel.hideMenu()
    panel.resize(320, 240)
    panel.showWindowMenu()
    QTest.qWait(50)
    window = panel.property('menuWindow')
    assert window and window != panel and window.height() == 152
    QTest.keyClick(window, Qt.Key_End)
    QTest.qWait(50)
    assert panel.property('selection') == 'Close Window' and panel.closeVisible()
    assert not panel.hasAction('Move to Other Display')
    # A new command above the selection moves it without changing focus or popup size.
    panel.setProperty('extraDisplay', True)
    QTest.qWait(50)
    assert panel.hasAction('Move to Other Display')
    assert panel.property('selection') == 'Close Window' and panel.closeVisible()
    engine.rootContext().setContextProperty('theme', dict(theme, highContrast=True))
    QTest.qWait(50)
    assert panel.property('selection') == 'Close Window' and panel.closeVisible()
    panel.hideMenu()
    panel.close()
    assert not warnings, warnings


if __name__ == '__main__':
    if '--probe' in sys.argv:
        probe()
    else:
        unittest.main()
