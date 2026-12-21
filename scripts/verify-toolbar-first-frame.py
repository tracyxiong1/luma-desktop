"""Compare the first and settled image of each Files toolbar glyph."""
import os
from pathlib import Path

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')

from PySide6.QtCore import QUrl
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

SOURCE = Path(__file__).resolve().parents[1]/'files/ToolbarGlyph.qml'
SYMBOLS = """
tabs restoreTab sidebar sidebarClosed back forward location parent refresh
ascending descending visible hidden addTab inlineCloseTab closeTab window folder
more undo queue history search clearText clear grid list
""".split()


def check(symbol):
    view = QQuickView()
    view.setColor(QColor('white'))
    view.setInitialProperties(dict(symbol=symbol, ink=QColor('black'), cutout=QColor('white')))
    view.setSource(QUrl.fromLocalFile(str(SOURCE)))
    assert view.rootObject(), view.errors()
    view.show()
    # No event loop turn before this capture. A deferred Canvas would be blank.
    first = view.grabWindow()
    scale = view.devicePixelRatio()
    assert first.width() == first.height() == round(20 * scale)
    ink = sum(first.pixelColor(x, y).red() < 160
              for x in range(first.width()) for y in range(first.height()))
    assert ink >= 15 * scale**2, (symbol, scale, ink)
    QTest.qWait(30)
    assert view.grabWindow() == first, (symbol, scale)
    view.close()


if __name__ == '__main__':
    app = QGuiApplication([])
    for symbol in SYMBOLS:
        check(symbol)
    print(len(SYMBOLS), 'toolbar symbols match their first frame')
