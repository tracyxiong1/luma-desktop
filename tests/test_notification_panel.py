"""Keyboard search in the actual notification popup above a bottom Dock."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class NotificationPanelTest(unittest.TestCase):
    def test_search_focus(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home, XDG_RUNTIME_DIR=home, QT_QPA_PLATFORM='offscreen',
                       QT_QUICK_BACKEND='software', QML_DISABLE_DISK_CACHE='1', PYTHONOPTIMIZE='0')
            subprocess.run([sys.executable, '-B', __file__, '--probe'], env=env, timeout=15, check=True)


def probe():
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root/'shell'))
    from main import NotificationHistoryModel
    from notifications import Notifications
    from PySide6.QtCore import QPointF, Qt, QUrl
    from PySide6.QtGui import QAccessible, QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine, QQmlEngine
    from PySide6.QtQuick import QQuickWindow
    from PySide6.QtTest import QSignalSpy, QTest

    app = QGuiApplication([])
    tokens = json.loads((root/'ui/tokens.json').read_text())
    tokens['colors'] = tokens['colors']['light']
    theme = dict(tokens=tokens, scheme='light', highContrast=False, reduceMotion=True, translucentPopups=False)
    service = Notifications(None, NotificationHistoryModel(None))

    def notice(identity, title):
        return dict(id=identity, title=title, application='Mail', body='Upcoming delivery. ' * 6,
                    ticket=str(identity), heading=True, actions=[], history_ticket='', dismiss_ticket='')

    rows = [notice(1, 'Xylophone'), notice(2, 'Meeting')]
    service.set_view(dict(history=rows))
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty('theme', theme)
    engine.rootContext().setContextProperty('notifications', service)
    engine.loadData(b'''
import QtQuick
import QtQuick.Controls
import "."
ApplicationWindow {
    id: host
    width: 320
    height: 240
    visible: true
    property QtObject panel: NotificationCenter {
        parentPosition: Qt.point(0, 28)
        bottomLimit: host.height - 68
        controller: notifications
        bridge: QtObject {
            readonly property int outputWidth: host.width
            readonly property int outputHeight: host.height
            signal nativeFocusChanged()
            function registerPopup(popup) {}
            function repositionPopup(popup, w, h) {}
            function setPopupRadius(name, n) {}
            function windowMenuOpening(popup) { return "sample" }
            function windowMenuFocused(popup) { return popup.nativeMenuWindow?.active ?? false }
        }
    }
    Component.onCompleted: panel.open()
}
''', QUrl.fromLocalFile(str(root/'shell/NotificationProbe.qml')))
    host = engine.rootObjects()[0]
    panel = host.property('panel')
    window = panel.property('nativeMenuWindow')
    assert isinstance(window, QQuickWindow) and QTest.qWaitForWindowActive(window, 1000)
    assert panel.property('opened') or QSignalSpy(panel.opened).wait(1000)
    panel.prepareNativePopup()
    context = QQmlEngine.contextForObject(panel.property('contentItem'))
    scroll = context.objectForName('scroll')

    def focused(name):
        QTest.qWait(40)
        item = window.activeFocusItem()
        actual = QAccessible.queryAccessibleInterface(item).text(QAccessible.Text.Name)
        assert actual == name and item.isVisible(), (name, actual)
        top = item.mapToItem(scroll, QPointF()).y()
        assert 0 <= top <= scroll.height() - item.height(), (name, top, item.height(), scroll.height())

    def resize(width, height):
        item = window.activeFocusItem()
        host.resize(width, height)
        QTest.qWait(70)
        assert panel.property('scrollHeader') == (height == 240)
        assert window.activeFocusItem() == item and item.isVisible()

    assert panel.property('scrollHeader')
    focused('Do Not Disturb')
    QTest.keyClick(window, Qt.Key_F, Qt.ControlModifier)
    QTest.keyClick(window, Qt.Key_X)
    focused('Filter notifications')
    assert panel.property('recentCount') == 1
    # Reparent the header in both directions while editing.
    resize(1280, 800)
    QTest.keyClick(window, Qt.Key_Y)
    assert service.query == 'xy'
    resize(320, 240)
    focused('Filter notifications')
    QTest.keyClick(window, Qt.Key_Backspace)
    assert service.query == 'x'
    # The search shortcut has priority over standard Command editing.
    editor = window.activeFocusItem()
    QTest.keyClick(window, Qt.Key_A, Qt.MetaModifier)
    assert editor.property('selectedText') == 'x'
    QTest.keyClick(window, Qt.Key_C, Qt.MetaModifier)
    assert app.clipboard().text() == 'x' and service.query == 'x'
    QTest.keyClick(window, Qt.Key_X, Qt.MetaModifier)
    assert not service.query
    QTest.keyClick(window, Qt.Key_V, Qt.MetaModifier)
    assert service.query == 'x'
    QTest.keyClick(window, Qt.Key_Z, Qt.MetaModifier)
    assert not service.query
    QTest.keyClick(window, Qt.Key_Z, Qt.MetaModifier | Qt.ShiftModifier)
    QTest.keyClick(window, Qt.Key_Q, Qt.MetaModifier)
    assert service.query == 'x'
    QTest.keyClick(window, Qt.Key_F, Qt.MetaModifier)
    assert editor.property('selectedText') == 'x'
    # Leaving the field deliberately must keep focus on the message.
    QTest.keyClick(window, Qt.Key_Down)
    QTest.qWait(40)
    assert window.activeFocusItem() != context.objectForName('searchField')
    resize(1280, 800)
    resize(320, 240)
    # Scroll to the end of the message, then tab backwards into the header.
    flick = scroll.property('contentItem')
    flick.setProperty('contentY', flick.property('contentHeight') - flick.height())
    QTest.keyClick(window, Qt.Key_Backtab, Qt.ShiftModifier)
    focused('Clear search')
    resize(1280, 800)
    resize(320, 240)
    focused('Clear search')
    assert window.activeFocusItem().property('visualFocus')
    QTest.keyClick(window, Qt.Key_Backtab, Qt.ShiftModifier)
    focused('Filter notifications')
    QTest.keyClick(window, Qt.Key_Down)
    QTest.keyClick(window, Qt.Key_Tab)
    focused('Remove Xylophone')
    service.set_view(dict(history=rows[1:]))
    focused('Filter notifications')
    QTest.keyClick(window, Qt.Key_Y)
    assert service.query == 'xy'
    QTest.keyClick(window, Qt.Key_Escape)
    focused('Do Not Disturb')
    assert not service.query and panel.property('recentCount') == 1
    panel.close()
    host.close()


if __name__ == '__main__':
    if sys.argv[1:] == ['--probe']:
        probe()
    else:
        unittest.main()
