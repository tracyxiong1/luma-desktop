"""Check the battery indicator before Qt processes any deferred paint events."""
import os
from pathlib import Path

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')

from PySide6.QtCore import QUrl
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

SOURCE = Path(__file__).resolve().parents[1]/'shell/BatterySymbol.qml'


def check(percent, charging=False, warning=False, contrast=False):
    view = QQuickView()
    view.setColor(QColor('black'))
    level = dict(percentage=percent, state=1 if charging else 2, warning=warning)
    view.setInitialProperties(dict(level=level, contrast=contrast, ink=QColor('white')))
    view.setSource(QUrl.fromLocalFile(str(SOURCE)))
    assert view.rootObject(), view.errors()
    view.resize(28, 16)
    view.show()
    frame = view.grabWindow()
    scale = view.devicePixelRatio()

    def rgb(x, y):
        return frame.pixelColor(int(x * scale), int(y * scale)).getRgb()[:3]

    assert min(rgb(24, 7)) >= 120, (level, scale, rgb(24, 7))
    if charging or warning:
        assert min(rgb(11, 6)) >= 150, (level, scale, rgb(11, 6))
    if percent >= 40:
        r, g, b = rgb(4, 6)
        if charging and not contrast:
            assert g > r + 90 and g > b + 80, (level, scale, r, g, b)
        else:
            assert min(r, g, b) >= 200
    if percent == 0:
        assert max(rgb(4, 6)) < 10
    if percent == 1:
        # A subpixel clip can disappear entirely on the software backend.
        # Check colored pixels as well as white ones beyond the first bar.
        # Sample the middle of the sliver, not its left edge, at fractional scales.
        r, g, _ = rgb(3.5, 6)
        assert (g - r if charging else r - g) > 90, (level, scale, r, g)
        assert max(rgb(5, 6)) < 10 and max(rgb(18, 7)) < 10, (level, scale, rgb(18, 7))
    if percent == 15 and warning:
        assert rgb(4, 6)[0] > rgb(4, 6)[1] + 90
    right = rgb(18, 7)
    if percent == 100 and charging and not contrast:
        assert right[1] > max(right[0], right[2]) + 80, (level, scale, right)
    else:
        assert (min(right) > 150) == (percent == 100), (level, scale, right)
    if percent == 100:
        # The battery body runs from x=1 to x=22, excluding its terminal.
        # Compare the outer edges of its fill across the horizontal midline.
        lit = [x for x in range(round(2 * scale), round(21 * scale))
               if frame.pixelColor(x, int(7 * scale)).green() > 128]
        center = (lit[0] + lit[-1] + 1) / 2
        assert abs(center - 11.5 * scale) < 0.5, (level, scale, lit)
    QTest.qWait(30)
    assert frame == view.grabWindow(), (level, scale)
    # The same menu item survives unplugging and reconnecting the charger.
    symbol = view.rootObject()
    symbol.setProperty('level', dict(percentage=33, state=2, warning=False))
    QTest.qWait(30)
    assert frame != view.grabWindow(), (level, scale)
    symbol.setProperty('level', level)
    QTest.qWait(30)
    assert frame == view.grabWindow(), (level, scale)
    view.close()


if __name__ == '__main__':
    app = QGuiApplication([])
    check(0, warning=True)
    check(1, warning=True)
    check(1, charging=True)
    check(15, warning=True)
    check(50)
    check(64, charging=True)
    check(64, charging=True, contrast=True)
    check(100)
    check(100, charging=True)
    check(100, charging=True, contrast=True)
    print('Battery levels, warning and charging match the first frame')
