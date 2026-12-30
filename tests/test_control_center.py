"""Drive the native control center popup without a shell, display server, or desktop services."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


class ControlCenterTest(unittest.TestCase):
    def test_appearance_picker_and_switch(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(PATH=os.environ['PATH'], LD_LIBRARY_PATH=os.getenv('LD_LIBRARY_PATH', ''),
                       HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software',
                       QT_QUICK_CONTROLS_HOVER_ENABLED='1', QML_DISABLE_DISK_CACHE='1')
            subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=20, check=True)


def probe():
    from PySide6.QtCore import QPoint, Qt, QUrl
    from PySide6.QtGui import QAccessible, QAccessibleActionInterface
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtQuick import QQuickWindow
    from PySide6.QtTest import QSignalSpy, QTest
    from PySide6.QtWidgets import QApplication

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root/'scripts'))
    from appearance import Appearance

    app = QApplication([])
    assert app.platformName() == 'offscreen'
    QAccessible.setActive(True)
    theme = Appearance(app)
    assert theme.choose('light')
    engine = QQmlApplicationEngine()
    warnings = []
    engine.warnings.connect(lambda errors: warnings.extend(error.toString() for error in errors))
    theme.bind_token_engine(engine)
    engine.rootContext().setContextProperty('theme', theme)
    engine.loadData(HOST, QUrl.fromLocalFile(str(root/'shell'/'ControlCenterTest.qml')))
    host, = engine.rootObjects()
    assert QTest.qWaitForWindowActive(host)
    popup = host.property('popup')

    def center(item):
        return item.mapToScene(item.boundingRect().center()).toPoint()

    def redraw():
        # Wait for the layout after a re-open, resize or inline error.
        frame = QSignalSpy(menu.frameSwapped)
        menu.update()
        assert frame.wait(2000)
        app.processEvents()  # Process revealFocusedControl deferred by the new page height.

    def in_view(item):
        page = popup.property('contentItem')
        bounds = item.mapRectToItem(page, item.boundingRect())
        assert item.isVisible() and page.boundingRect().contains(bounds), (item, bounds, page.boundingRect())

    def selected(mode):
        assert theme.mode == mode
        for name, item in options.items():
            interface = QAccessible.queryAccessibleInterface(item)
            assert interface.role() == QAccessible.Role.RadioButton
            state = interface.state()
            assert state.checkable and state.checked == (name == mode), (name, mode, state.checked)
            assert item.property('checked') == (name == mode)

    def feedback(item):
        QTest.mouseMove(menu, QPoint(4, 4))
        face = item.property('background')
        idle = face.property('color')
        QTest.mouseMove(menu, center(item))
        hover = face.property('color')
        QTest.mousePress(menu, Qt.LeftButton, pos=center(item))
        down = face.property('color')
        assert item.property('down') and idle != hover != down and idle != down, (idle, hover, down)
        QTest.mouseMove(menu, QPoint(4, 4))
        QTest.mouseRelease(menu, Qt.LeftButton, pos=QPoint(4, 4))

    for width, height, initial in ((304, 405, 'light'), (260, 150, 'dark')):
        host.setProperty('outputWidth', width)
        host.setProperty('outputHeight', height)
        opened = QSignalSpy(popup.opened)
        popup.open()
        assert opened.count() or opened.wait(2000)
        menu = popup.property('nativeMenuWindow')
        assert isinstance(menu, QQuickWindow) and menu != host
        menu.requestActivate()
        assert QTest.qWaitForWindowActive(menu)
        redraw()
        options = {}
        for mode in ('light', 'dark', 'auto'):
            QTest.keyClick(menu, Qt.Key_Tab)
            item = menu.activeFocusItem()
            assert item.property('modelData') == mode and item.property('visualFocus'), (width, mode, item)
            in_view(item)
            options[mode] = item
        selected(initial)
        QTest.keyClick(menu, Qt.Key_Tab)
        motion = menu.activeFocusItem()
        assert motion.property('text') == 'Reduce motion'
        feedback(motion)
        feedback(options['dark'])
        feedback(options['light'])
        selected(initial)

        if initial == 'light':
            # A stationary pointer receives no mouse move as the header wraps.
            for item in (options['dark'], motion):
                origin = center(item)
                QTest.mousePress(menu, Qt.LeftButton, pos=origin)
                host.setProperty('outputWidth', 260)
                redraw()
                assert not item.contains(item.mapFromScene(origin))
                QTest.mouseRelease(menu, Qt.LeftButton, pos=origin)
                assert theme.mode == 'light' and not theme.reduceMotion
                host.setProperty('outputWidth', width)
                redraw()
            options['light'].forceActiveFocus(Qt.TabFocusReason)
            QTest.keyClick(menu, Qt.Key_Left)
            assert menu.activeFocusItem() == options['auto']
            selected('auto')
            QTest.keyClick(menu, Qt.Key_Right)
            selected('light')
            with patch.object(theme, 'save_preference', return_value=False) as save:
                QTest.mouseClick(menu, Qt.LeftButton, pos=center(options['dark']))
                save.assert_called_once_with(mode='dark')
                selected('light')
            QTest.keyClick(menu, Qt.Key_Space)
            selected('dark')
            assert theme.chooseHighContrast(True)
        else:
            error = next(i for i in popup.property('activePage').childItems()
                         if i.property('text') == 'Couldn’t save appearance. Try again.')
            with patch.object(theme, 'save_preference', return_value=False):
                for item in (options['light'], motion):
                    item.forceActiveFocus(Qt.TabFocusReason)
                    QTest.keyClick(menu, Qt.Key_Space)
                    redraw()
                    in_view(item)
                    in_view(error)
                    selected('dark')
                    assert not theme.reduceMotion
            QTest.mousePress(menu, Qt.LeftButton, pos=center(motion))
            host.setProperty('opening', 'second')
            QTest.mouseRelease(menu, Qt.LeftButton, pos=center(motion))
            assert not theme.reduceMotion
            QTest.mouseClick(menu, Qt.LeftButton, pos=center(motion))
            assert theme.reduceMotion
            assert not error.isVisible()
            QTest.keyClick(menu, Qt.Key_Space)
            assert not theme.reduceMotion
            actions = QAccessible.queryAccessibleInterface(options['light']).actionInterface()
            actions.doAction(QAccessibleActionInterface.pressAction())
            selected('light')
        closed = QSignalSpy(popup.closed)
        popup.close()
        assert closed.count() or closed.wait(2000)
    assert not warnings, warnings
    host.close()


# Only the shell's receipt protocol and empty service views are needed to open the real popup.
HOST = b"""
import QtQuick
import QtQuick.Controls
import "."

Window {
    id: host
    width: 640; height: 450; visible: true
    property var popup: center
    property string opening: "first"
    property int outputWidth: 260
    property int outputHeight: 405
    property var directory: ({ ready: false, settingsActions: {} })
    property var shortcutLabels: ({ lock_session: "", stop_sharing: "" })
    property var panelDisplays: []
    property string screenSharingGeneration: ""
    property bool sessionLockAvailable: false
    property bool remoteSession: false
    property bool headlessPreview: false
    property var clipboardHistory: offline
    signal sessionLockFinished(string action, bool applied)
    signal launchActionFinished(string actionId, bool accepted, string reason)
    function captureInput() { return "press" }
    function windowMenuOpening() { return opening }
    function windowMenuFocused() { return true }
    function registerPopup() {}
    function repositionPopup() {}
    function setPopupRadius() {}
    function invalidateLaunchItem() {}

    QtObject {
        id: offline
        property var view: ({ available: false, configured: false, name: "", active: "",
            status: "unavailable", revision: "", count: 0, volume: 0, muted: false,
            changing: false, error: "", adapterCount: 0, names: [], offered: [], rows: [],
            enabled: false, writable: false, adapters: [], savedAdapters: [], saved: [] })
        property var wifi: view
        property bool canManageSavedWifi: false
        property var networks: offline
        property bool enterpriseTrustAvailable: false
        property var outputs: []
        property var entries: []
        property var devices: []
        property var pairedDevices: []
        property var adapters: []
        property var discovery: ({ count: 0, active: false, retry: false, state: "", path: "", serial: 0 })
        property var pairing: ({ busy: false, challenge: "", name: "", state: "", code: "", serial: 0 })
        property var management: ({ busy: false, count: 0, name: "", state: "", target: {} })
        property bool centerAvailable: false
        property bool doNotDisturb: false
        property double quietUntilMs: 0
        signal changed()
        signal copied()
        signal pairChanged()
        function watch() {}
        function watchSaved() {}
        function watchPanel() {}
        function cancelForget() {}
        function clearPairing() {}
        function clearManagement() {}
        function clearDiscovery() {}
    }
    ControlCenter {
        id: center
        parent: host.contentItem
        parentPosition: Qt.point(0, 30)
        bottomLimit: host.outputHeight
        bridge: host
        audio: offline
        network: offline
        bluetooth: offline
        power: offline
        profiles: offline
        notificationController: offline
    }
}
"""


if __name__ == '__main__':
    if sys.argv[1:] == ['--probe']:
        probe()
    else:
        unittest.main()
