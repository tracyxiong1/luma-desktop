"""Check the network indicator before Qt processes any deferred paint events."""
import os
from pathlib import Path

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')

from PySide6.QtCore import QUrl
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

SOURCE = Path(__file__).resolve().parents[1]/'shell/NetworkSymbol.qml'


def check(kind, level):
    view = QQuickView()
    view.setColor(QColor('black'))
    view.setInitialProperties(dict(glyph=kind, signalPercent=level, ink=QColor('white')))
    view.setSource(QUrl.fromLocalFile(str(SOURCE)))
    assert view.rootObject(), view.errors()
    view.resize(20, 20)
    view.show()
    first = view.grabWindow()
    scale = view.devicePixelRatio()

    def sample(x, y):
        return first.pixelColor(int(x * scale), int(y * scale)).red()

    if kind == 'wifi':
        values = [sample(9, y) for y in (3, 6.5, 10)]
        expected = [threshold <= level <= 100 for threshold in (67, 34, 0)]
        assert [v > 150 for v in values] == expected, (scale, level, values)
        assert all(v > 25 for v in values) and sample(9, 14) > 150, (scale, level)
    else:
        values = [sample(x, 9) for x in (1, 6, 9, 12, 17)]
        assert min(values) > 120, (scale, values)
    QTest.qWait(30)
    assert first == view.grabWindow(), (kind, level, scale)
    view.close()


if __name__ == '__main__':
    app = QGuiApplication([])
    for strength in (-1, 0, 33, 34, 66, 67, 100, 255):
        check('wifi', strength)
    check('ethernet', -1)
    print('Wi-Fi thresholds, unknown signal and Ethernet match the first frame')
