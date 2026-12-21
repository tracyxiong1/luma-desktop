"""Check the workspace menu symbols before Qt processes any deferred paint events."""
import os
from pathlib import Path

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')

from PySide6.QtCore import QUrl
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

SOURCE = Path(__file__).resolve().parents[1]/'shell/WorkspaceSymbol.qml'


def check(operation, current=False):
    view = QQuickView()
    view.setColor(QColor('black'))
    view.setInitialProperties(dict(glyph=operation, currentDesktop=current, ink=QColor('white')))
    view.setSource(QUrl.fromLocalFile(str(SOURCE)))
    assert view.rootObject(), view.errors()
    view.show()
    first = view.grabWindow()
    scale = view.devicePixelRatio()
    points = [(x, y) for y in range(first.height()) for x in range(first.width())]

    def coverage(frame, channel):
        return sum(channel(frame.pixelColor(x, y)) > 100 for x, y in points)

    marked = operation != 'switch' or current
    pixels = coverage(first, QColor.red)
    assert pixels >= 12 * scale ** 2 if marked else pixels == 0, (operation, scale, pixels)
    QTest.qWait(30)
    assert first == view.grabWindow(), (operation, scale)
    icon = view.rootObject()
    if operation == 'switch':
        icon.setProperty('currentDesktop', not current)
        assert (coverage(view.grabWindow(), QColor.red) > 0) != current
    elif marked:
        icon.setProperty('ink', QColor('blue'))
        selected = view.grabWindow()
        assert coverage(selected, QColor.red) == 0 and coverage(selected, QColor.blue) == pixels
    view.close()
    return first


if __name__ == '__main__':
    app = QGuiApplication([])
    frames = [check(name) for name in ('create', 'edit_desktop_name', 'show_desktop', 'hide_desktop',
              'show_window_overview', 'show_application_overview', 'move', 'close', 'rename', 'switch')]
    assert all(frame != other for i, frame in enumerate(frames) for other in frames[:i])
    assert check('switch', True) == frames[-2]
    assert check('cancel_desktop_name') == frames[-3]
    print('Workspace symbols, selection ink and current desktop match the first frame')
