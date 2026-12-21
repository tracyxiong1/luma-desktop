"""Check inactive traffic-light colors against the real symbol animation."""
import json
import os
from pathlib import Path

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')

from PySide6.QtCore import QPointF, QUrl
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

ROOT = Path(__file__).resolve().parents[1]
tokens = json.loads((ROOT/'ui/tokens.json').read_text())


def check(scheme, shape, key):
    colors = tokens['colors'][scheme]
    neutral = QColor(colors['chromeInactive'])
    active = QColor(colors[key])
    appearance = dict(tokens=dict(tokens, colors=colors), scheme=scheme,
                      highContrast=False, reduceMotion=False)
    view = QQuickView()
    view.setInitialProperties(dict(indicatorColor=active, appearance=appearance, symbol=shape))
    view.setSource(QUrl.fromLocalFile(str(ROOT/'ui/Luma/ChromeButton.qml')))
    button = view.rootObject()
    assert button, view.errors()
    # Drive group hover explicitly without opening a tooltip over the tiny test window.
    button.setProperty("hoverEnabled", False)
    if shape == 'close':
        button.setProperty('documentModified', True)
    view.show()
    QTest.qWait(30)
    assert button.property('fill') == neutral
    button.setProperty('groupHovered', True)
    motion = next(child for child in button.children() if child.property('targetValue') == 1)
    for _ in range(50):
        QTest.qWait(5)
        progress = motion.property('value')
        if 0 < progress < 1:
            break
    assert 0 < progress < 1, progress
    glyph = button.property('contentItem')
    center = glyph.mapToItem(button, QPointF(button.property('centerX'), glyph.height()/2))
    assert center == QPointF(button.property('centerX'), button.height()/2), center
    if shape == 'close':
        marker = next(item for item in button.property('background').childItems()
                      if item.property('neutralInk') is not None)
        ink = marker.property('color')
        for start, end, actual in zip(marker.property('neutralInk').getRgb(),
                                      button.property('symbolInk').getRgb(), ink.getRgb()):
            assert abs(start + (end-start)*progress - actual) <= 1
    shade = button.property('fill')
    for start, end, actual in zip(neutral.getRgb(), active.getRgb(), shade.getRgb()):
        assert abs(start + (end-start)*progress - actual) <= 1
    button.setProperty('groupHovered', False)
    assert motion.property('startValue') == progress and button.property('fill') == shade
    if shape == 'close':
        assert marker.property('color') == ink
        button.setProperty('documentModified', False)
    QTest.qWait(tokens['motion']['control'] + 80)
    assert button.property('fill') == neutral
    assert button.property('reflectionStrength') == 0
    if shape == 'close':
        button.setProperty('documentModified', True)
    button.setProperty('windowActive', True)
    for _ in range(50):
        QTest.qWait(5)
        strength = button.property('reflectionStrength')
        if 0 < strength < 1:
            break
    assert 0 < strength < 1
    intermediate = button.property('fill')
    assert intermediate != active and intermediate != neutral
    if shape == 'close':
        marker_ink = marker.property('color')
        assert marker_ink not in (marker.property('neutralInk'), button.property('symbolInk'))
    button.setProperty('windowActive', False)
    assert button.property('fill') == intermediate
    assert button.property('reflectionStrength') == strength
    if shape == 'close':
        assert marker.property('color') == marker_ink
        button.setProperty('documentModified', False)
    QTest.qWait(tokens['motion']['control'] + 80)
    assert button.property('fill') == neutral
    button.setProperty('windowActive', True)
    QTest.qWait(tokens['motion']['control'] + 80)
    assert button.property('reflectionStrength') == 1
    button.setProperty('groupHovered', True)
    for _ in range(50):
        QTest.qWait(5)
        shine = button.property('reflectionStrength')
        if 0 < shine < 1:
            break
    assert 0 < shine < 1 and shine == 1 - motion.property('value')
    button.setProperty('groupHovered', False)
    assert button.property('reflectionStrength') == shine
    QTest.qWait(tokens['motion']['control'] + 80)
    assert button.property('reflectionStrength') == 1
    def highlight():
        image = view.grabWindow()
        # Offscreen grabs may report DPR 1 even for a scaled backing store.
        scale = view.devicePixelRatio()
        return image.pixelColor(int(button.property('centerX') * scale),
                                int((view.height() / 2 - 4.5) * scale)).lightness()

    resting = highlight()
    button.setProperty('groupHovered', True)
    QTest.qWait(tokens['motion']['control'] + 80)
    flat = highlight()
    assert resting > flat, (shape, resting, flat)
    button.setProperty('groupHovered', False)
    QTest.qWait(tokens['motion']['control'] + 80)
    assert highlight() == resting
    button.setProperty('windowActive', False)
    for option in ('reduceMotion', 'highContrast'):
        button.setProperty('appearance', dict(appearance, **{option: True}))
        button.setProperty('windowActive', True)
        assert button.property('fill') == active
        button.setProperty('windowActive', False)
        assert button.property('fill') == neutral
        for hovered in (True, False):
            button.setProperty('groupHovered', hovered)
            assert not motion.property('running')
            assert button.property('fill') == (active if hovered else neutral)
    button.setProperty("documentModified", True)
    assert motion.property("value") == 0
    button.setProperty("groupHovered", True)
    assert motion.property("value") == 1
    button.setProperty("groupHovered", False)
    assert motion.property("value") == 0
    button.setProperty("down", True)
    assert button.property("fill") == active
    view.close()
    print(scheme, shape, shade.name(), 'reversal and instant modes passed')


if __name__ == '__main__':
    app = QGuiApplication([])
    for scheme in ('light', 'dark'):
        for shape, key in [('close', 'chromeClose'), ('minimize', 'chromeMinimize'), ('expand', 'chromeFullscreen')]:
            check(scheme, shape, key)
