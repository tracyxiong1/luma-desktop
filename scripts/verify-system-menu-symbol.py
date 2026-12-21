"""Check the system and Dock menu symbols before Qt processes any deferred paint events."""
import os
from pathlib import Path

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')

from PySide6.QtCore import QUrl
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

SOURCE = Path(__file__).resolve().parents[1]/'shell/SystemMenuSymbol.qml'


def check_symbols():
    view = QQuickView()
    view.setColor(QColor('black'))
    view.setInitialProperties(dict(action='Home', ink=QColor('white'), desktopItemOrder='name'))
    view.setSource(QUrl.fromLocalFile(str(SOURCE)))
    icon = view.rootObject()
    assert icon, view.errors()
    view.resize(20, 20)
    view.show()
    scale = view.devicePixelRatio()
    frames = {}

    def check(action, vertical=False, empty=False):
        icon.setProperty('verticalDock', vertical)
        icon.setProperty('action', action)
        frame = view.grabWindow()
        count = sum(frame.pixelColor(x, y).red() > 100
                    for x in range(frame.width()) for y in range(frame.height()))
        assert (count == 0 if empty else count >= 14 * scale**2), (action, scale, count)
        QTest.qWait(25)
        assert frame == view.grabWindow(), (action, vertical, scale)
        for key, previous in frames.items():
            assert previous != frame, (key, action, vertical, scale)
        frames[action, vertical] = frame

    for action in ('Home', 'folder', 'steps', 'OpenDesktop', 'OpenDocuments', 'OpenDownloads',
                   'OpenFilesystem', 'openApp', 'pin', 'unpin', 'NewWindow', 'OpenTrash',
                   'ReviewEmptyTrash', '', 'system:session.lock', 'submenu:order',
                   'system:desktop.show', 'system:dnd.on', 'system:dnd.off',
                   'system:desktop_items.on', 'system:desktop_calendar.on', 'fallback'):
        check(action)
    for action in ('shiftForward', 'shiftBack', 'shiftEdgeForward', 'shiftEdgeBack'):
        for vertical in (False, True):
            check(action, vertical)
    check('system:desktop_order.name')
    check('system:desktop_order.type', empty=True)
    icon.setProperty('desktopItemOrder', 'type')
    assert view.grabWindow() == frames['system:desktop_order.name', False]
    view.close()
    print(f'{len(frames)} distinct first-frame menu symbols at {scale}x')


if __name__ == '__main__':
    app = QGuiApplication([])
    check_symbols()
