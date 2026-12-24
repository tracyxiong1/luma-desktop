#!/usr/bin/env python3
"""Exercise the shared vertical scroll handler with Qt wheel events."""
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')
from PySide6.QtCore import QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QGuiApplication, QWheelEvent
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

app = QGuiApplication([])
with TemporaryDirectory() as temp:
    path = Path(temp)/'Test.qml'
    path.write_text('''import QtQuick
import "''' + (Path(__file__).resolve().parents[1]/'ui/Luma').as_uri() + '''" as Luma
Flickable {
    id: list
    width: 320; height: 240; contentHeight: 640
    property bool reduced: false
    property alias stretchLimit: handler.stretchLimit
    readonly property bool scrolling: handler.scrolling
    Luma.PixelScroll { id: handler; view: list; reduceMotion: list.reduced }
}''')
    window = QQuickView()
    window.setSource(QUrl.fromLocalFile(str(path)))
    window.show()
    QTest.qWait(80)
    view = window.rootObject()

    def position():
        return view.property('contentY')

    def wheel(pixels, angle=0):
        event = QWheelEvent(QPointF(80, 80), QPointF(80, 80), QPoint(0, pixels),
                            QPoint(0, angle), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        app.sendEvent(window, event)
        app.processEvents()
        return position()

    assert -12 < wheel(12) < 0, position()
    for _ in range(30):
        assert -40 <= wheel(30) < 0, position()
    QTest.qWait(700)
    assert position() == 0, position()
    assert wheel(40) < 0
    QTest.qWait(140)
    assert -16 < position() < 0, position()
    assert wheel(-12) == 12, position()
    QTest.qWait(400)
    assert position() == 12, position()
    assert wheel(0, 120) == 0
    assert wheel(0, -120) == 48
    view.setProperty('contentY', 400)
    assert 400 < wheel(-18) < 418
    assert wheel(12) == 388, position()
    view.setProperty('contentY', 400)
    assert wheel(-18) > 400
    view.setProperty('reduced', True)
    assert position() == 400 and wheel(-18) == 400
    assert wheel(12) == 388
    view.setProperty('reduced', False)
    view.setProperty('contentY', 0)
    view.setProperty('contentHeight', 100)
    assert wheel(-18) == 0 and wheel(18) == 0
    # Align only the elastic displacement. A fractional endpoint and
    # subpixel wheel travel in an unaligned view must remain exact.
    view.setProperty('contentHeight', 640.25)
    view.setProperty('contentY', 100)
    assert abs(wheel(0, -1) - 100.4) < 1e-6
    view.setProperty('contentY', 400.25)
    assert wheel(-47) == 419.25
    offsets = []
    for _ in range(40):
        offsets.append(position() - 400.25)
        QTest.qWait(10)
    assert all(y == round(y) for y in offsets) and offsets[-1] == 0, offsets
    assert wheel(6) == 394.25
    # The launcher grid snaps its elastic displacement to whole pixels
    # so software-rendered icons keep the same raster during reversals.
    view.setProperty('contentHeight', 640)
    assert view.setProperty('pixelAligned', True)
    for edge, direction in ((0, 1), (400, -1)):
        view.setProperty('contentY', edge)
        for amount in (9, 12, 6, 18, 7):
            y = wheel(direction * amount)
            assert y == round(y) and 0 < (edge - y) * direction <= 40, y
        assert wheel(-direction * 9) == edge + direction * 9, position()
        view.setProperty('contentY', edge)
        wheel(direction * 9)
        QTest.qWait(700)
        assert position() == edge, position()
    # Record the visible, pixel-aligned return, including the idle wait.
    # Check both edges, since the bottom also depends on content height.
    for edge, direction in ((0, 1), (400, -1)):
        view.setProperty('contentY', edge)
        for _ in range(6):
            wheel(40 * direction)
        start = time.monotonic()
        samples = []
        while time.monotonic() - start < .5:
            offset = (edge - position()) * direction
            if not samples or samples[-1][1] != offset:
                samples.append((round(1000 * (time.monotonic() - start)), offset))
            if not offset:
                break
            QTest.qWait(4)
        print('edge', edge, samples)
        assert len(samples) >= 8 and samples[1][0] < 115, samples
        assert samples[-1][1] == 0 and samples[-1][0] < 340, samples
        assert all(a[1] > b[1] >= 0 for a, b in zip(samples, samples[1:])), samples
        for interruption in ('reverse', 'jump', 'reduce'):
            view.setProperty('contentY', edge)
            wheel(50 * direction)
            QTest.qWait(110)
            assert view.property("scrolling")
            assert 0 < (edge - position()) * direction < 20, position()
            if interruption == 'reverse':
                expected = edge + 12 * direction
                assert wheel(-12 * direction) == expected
            elif interruption == 'jump':
                expected = 160
                view.setProperty('contentY', expected)
            else:
                expected = edge
                view.setProperty('reduced', True)
            QTest.qWait(240)
            assert position() == expected, (interruption, edge, position())
            assert not view.property("scrolling")
            view.setProperty('reduced', False)
    # Files must not hold a blank strip as trackpad momentum drains.
    view.setProperty('stretchLimit', 10)
    for edge, direction in ((0, 1), (400, -1)):
        view.setProperty('contentY', edge)
        offsets = []
        for _ in range(24):
            offsets.append((edge - wheel(12 * direction)) * direction)
            QTest.qWait(24)
        assert 0 < max(offsets) <= 10 and min(offsets) >= 0, offsets
        assert offsets[-5:] == [0] * 5, offsets
        assert wheel(-direction * 6) == edge + direction * 6
    view.setProperty('stretchLimit', 40)
    # Fine trackpad momentum may never reach the stretch cap. It must
    # still return to rest while the device is sending outward events.
    tails = []
    for limit, step in ((10, 1), (40, 2)):
        view.setProperty('stretchLimit', limit)
        for edge, direction in ((0, 1), (400, -1)):
            view.setProperty('contentY', edge)
            offsets = []
            for _ in range(36):
                offsets.append((edge - wheel(step * direction)) * direction)
                QTest.qWait(16)
            print('fine tail', limit, edge, offsets)
            tails.append(offsets)
            assert 0 < max(offsets) <= limit and min(offsets) >= 0, offsets
            assert wheel(-direction * 6) == edge + direction * 6
    assert all(row[-5:] == [0] * 5 for row in tails), tails
    # Splitting a wheel notch must preserve its total travel.
    for count in (8, 10, 12, 24, 120):
        view.setProperty('contentY', 100)
        for sign, expected in ((-1, 148), (1, 100)):
            for _ in range(count):
                wheel(0, sign * (120 // count))
            assert position() == expected, (count, sign, position())
    # Mixed magnitudes and quick reversals retain the signed distance.
    total = 0
    for angle in (-1, -2, 1, -3, 7, -11, 9, 2, -2):
        total += angle
        assert wheel(0, angle) == round(100 - total * 0.4), (total, position())
    assert total == 0
    assert wheel(0, -1) == 100
    view.setProperty('contentY', 200)
    assert wheel(0, -1) == 200
    assert wheel(-1) == 201
    assert wheel(0, -1) == 201
    QTest.qWait(300)
    assert wheel(0, -1) == 201
    view.setProperty('contentY', 400)
    assert wheel(0, -1) == 400
    assert wheel(0, 1) == 400
    assert wheel(0, 1) == 399
    # Tiny trackpad deltas should build up even on a pixel-aligned grid.
    for edge, direction in ((0, 1), (400, -1)):
        view.setProperty('contentY', edge)
        offsets = [(edge - wheel(direction)) * direction for _ in range(10)]
        assert offsets == sorted(offsets) and 3 <= offsets[-1] <= 4, offsets
        assert wheel(-direction) == edge + direction, position()
    # A rounded-away first step must expire on idle or reduced motion.
    view.setProperty('contentY', 0)
    assert wheel(1) == 0
    QTest.qWait(180)
    assert wheel(1) == 0
    view.setProperty('reduced', True)
    view.setProperty('reduced', False)
    assert wheel(1) == 0, position()
    assert wheel(1) == -1, position()
    view.setProperty('contentY', 10)
    assert wheel(1) == 9, position()
    # A short menu can cross both edges in one reversal. Stretch only
    # for the excess at the new edge.
    view.setProperty('contentHeight', 250)
    view.setProperty('contentY', 0)
    assert wheel(60) == -24
    assert wheel(-15) == 12, position()
    assert wheel(15) == -2, position()
    print('edge resistance, return, reversal, split wheel notches and reduced motion passed')
    window.close()
