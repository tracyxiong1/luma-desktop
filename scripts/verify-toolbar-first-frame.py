"""Compare the first and settled image of each Files toolbar and sidebar glyph."""
import os
from pathlib import Path

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')

from PySide6.QtCore import QUrl
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

FILES = Path(__file__).resolve().parents[1]/'files'
SYMBOLS = """
tabs restoreTab sidebar sidebarClosed back forward location parent refresh
ascending descending visible hidden addTab inlineCloseTab closeTab window folder
more undo queue history search clearText clear grid list
""".split()


PLACES = 'Star StarFilled Remove Disclosure Folder Grip Home Desktop Documents Downloads Filesystem'.split()


def check(component, size, **properties):
    symbol = properties.get("symbol") or properties["location"]
    view = QQuickView()
    view.setColor(QColor('white'))
    view.setInitialProperties(dict(ink=QColor('black'), **properties))
    view.setSource(QUrl.fromLocalFile(str(FILES/component)))
    assert view.rootObject(), view.errors()
    # Keep the backing window integral at quarter scales. A 17px root at
    # 1.5x otherwise leaves a partially covered row and column on the host.
    view.resize(20, 20)
    assert view.rootObject().width() == view.rootObject().height() == size
    view.show()
    # No event loop turn before this capture. A deferred Canvas would be blank.
    first = view.grabWindow()
    scale = view.devicePixelRatio()
    assert first.width() == first.height() == round(20 * scale)
    ink = sum(first.pixelColor(x, y).red() < 160
              for x in range(first.width()) for y in range(first.height()))
    minimum = 10 if symbol == "Disclosure" else 15
    assert ink >= minimum * scale**2, (symbol, scale, ink)
    QTest.qWait(30)
    assert view.grabWindow() == first, (symbol, scale)
    view.close()


if __name__ == '__main__':
    app = QGuiApplication([])
    for symbol in SYMBOLS:
        check('ToolbarGlyph.qml', 20, symbol=symbol, cutout=QColor('white'))
    for place in PLACES:
        check('PlaceSymbol.qml', 17, location=place)
    print(len(SYMBOLS), 'toolbar and', len(PLACES), 'place symbols match their first frame')
