"""Compare the first and settled frames of toolbar surfaces and Files icons."""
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
sortPicker sizeSmall sizeMedium sizeLarge ascending descending visible hidden addTab inlineCloseTab closeTab window folder
more undo queue history search clearText clear grid list
""".split()


PLACES = 'Star StarFilled Remove Disclosure Folder Grip Home Desktop Documents Downloads Pictures Music Movies Filesystem'.split()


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
    return first


def check_surface(scheme, width):
    view = QQuickView()
    view.setColor(QColor('#202127' if scheme == 'dark' else '#f5f5f7'))
    view.setInitialProperties(dict(width=width, emphasis=1,
                                   appearance=dict(scheme=scheme, highContrast=False)))
    view.setSource(QUrl.fromLocalFile(str(FILES.parent/'ui/Luma/ToolbarSurface.qml')))
    assert view.rootObject(), view.errors()
    view.show()
    first = view.grabWindow()
    QTest.qWait(30)
    settled = view.grabWindow()
    x = first.width() // 2
    def samples(frame):
        return [frame.pixelColor(x, y).red() for y in (0, frame.height() // 2, frame.height() - 1)]
    assert first == settled, (scheme, width, samples(first), samples(settled))
    top, face, shadow = samples(first)
    assert top > face > shadow, (scheme, width, samples(first))
    view.close()


if __name__ == '__main__':
    app = QGuiApplication([])
    for scheme in ('light', 'dark'):
        for width in (32, 96):
            check_surface(scheme, width)
    print('Light and dark toolbar surfaces match their first frame')
    glyphs = {symbol: check('ToolbarGlyph.qml', 20, symbol=symbol, cutout=QColor('white'))
              for symbol in SYMBOLS}
    # Size changes must grow the square without shifting the dropdown arrow.
    sizes = [glyphs['size'+name] for name in ('Small', 'Medium', 'Large')]
    split = round(sizes[0].width() * .6)
    arrows = [frame.copy(split, 0, frame.width()-split, frame.height())
              for frame in [*sizes, glyphs['sortPicker']]]
    assert all(arrow == arrows[0] for arrow in arrows)
    assert any(arrows[0].pixelColor(x, y).red() < 160
               for x in range(arrows[0].width()) for y in range(arrows[0].height()))
    widths = []
    for frame in sizes:
        columns = [x for x in range(split) if any(frame.pixelColor(x, y).red() < 160
                   for y in range(frame.height()))]
        widths.append(max(columns) - min(columns) + 1)
    assert widths[0] < widths[1] < widths[2], widths
    for place in PLACES:
        check('PlaceSymbol.qml', 17, location=place)
    print(len(SYMBOLS), 'toolbar and', len(PLACES), 'place symbols match their first frame')
