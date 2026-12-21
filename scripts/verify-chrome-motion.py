"""Check inactive traffic-light colors against the real symbol animation."""
import json
import os
from pathlib import Path

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')

from PySide6.QtCore import QPointF, Qt, QUrl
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
    # Leave room for the focus ring outside the 21 px control at fractional DPR.
    view.resize(24, 28)
    if shape == 'close':
        button.setProperty('documentModified', True)
    view.show()
    def check_first_frame(window, expected):
        # Capture before processing deferred paint events.
        first = window.grabWindow()
        scale = window.devicePixelRatio()
        x = window.rootObject().property('centerX')
        y = first.height() // 2
        for dx in (-3, 3):
            pixel = first.pixelColor(int((x + dx) * scale), y)
            assert pixel.name() == expected.name(), (scheme, shape, pixel.name(), expected.name())

    check_first_frame(view, neutral)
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
    button.setProperty("down", False)
    button.setProperty("opticalOffset", {"close": 1, "minimize": 0, "expand": -1}[shape])
    button.forceActiveFocus(Qt.TabFocusReason)
    scale = view.devicePixelRatio()

    def focus_pixel(dx, dy):
        x = int((button.property("centerX") + dx) * scale)
        y = int((button.height()/2 + dy) * scale)
        actual = image.pixelColor(x, y).getRgb()
        # The circular outer edge is antialiased at 1x.
        return max(abs(a-b) for a, b in zip(actual, expected)) <= 18

    for contrast in (True, False):
        palette = tokens["highContrastColors"][scheme] if contrast else colors
        expected = QColor(palette["focus"]).getRgb()
        button.setProperty("appearance", dict(appearance, highContrast=contrast, tokens=dict(tokens, colors=palette)))
        QTest.qWait(40)
        assert button.property("visualFocus")
        image = view.grabWindow()
        for sign in (-1, 1):
            assert focus_pixel(0, sign * 9), (scheme, shape, sign, scale)
            assert focus_pixel(sign * 9, 0), (scheme, shape, sign, scale)
            assert not focus_pixel(sign * 8, sign * 8)
    view.close()

    focused = QQuickView()
    focused.setInitialProperties(dict(indicatorColor=active, appearance=appearance, symbol=shape,
                                      windowActive=True, opticalOffset=button.property('opticalOffset')))
    focused.setSource(view.source())
    focused.resize(24, 28)
    focused.show()
    check_first_frame(focused, active)
    first = focused.grabWindow()
    QTest.qWait(40)
    assert first == focused.grabWindow(), (scheme, shape, 'resting disc changed after first frame')
    control = focused.rootObject()
    control.setProperty('appearance', dict(appearance, reduceMotion=True))
    control.setProperty('groupHovered', True)
    for glyph in (('expand', 'restore', 'zoom') if shape == 'expand' else (shape,)):
        control.setProperty('symbol', glyph)
        frame = focused.grabWindow()
        QTest.qWait(35)
        assert frame == focused.grabWindow(), (scheme, glyph, 'delayed glyph')
        scale = focused.devicePixelRatio()
        cx = control.property('centerX') * scale
        cy = frame.height() / 2
        pixels = [frame.pixelColor(x, y) for x in range(int(cx-4*scale), int(cx+4*scale))
                  for y in range(int(cy-4*scale), int(cy+4*scale))]
        assert min(c.lightness() for c in pixels) < active.lightness() - 35, (scheme, glyph)
    focused.close()
    print(scheme, shape, shade.name(), 'reversal and instant modes passed')



def check_header():
    from PySide6.QtQml import QQmlComponent
    view = QQuickView()
    source = QUrl.fromLocalFile(str(ROOT/'ui/Luma/FocusProbe.qml'))
    probe = QQmlComponent(view.engine())
    probe.setData(b"""
import QtQuick
Item {
    width: 640; height: 400
    required property var paletteData
    property alias owner: title.menuBarOwner
    property alias contrast: style.highContrast
    property alias reduced: style.reduceMotion
    readonly property real groupOpacity: group.opacity
    readonly property real progress: title.emphasis
    readonly property color ink: title.captionInk
    readonly property color selection: title.sidebarHighlight(paletteData.colors.selection)
    readonly property bool inSync: title.closeButton.activation === title.minimizeButton.activation
        && title.closeButton.activation === title.fullscreenButton.activation
        && title.closeButton.activation.value === title.resizeFrame.emphasis
    ToolbarSurface {
        id: group
        width: 96
        appearance: style
        emphasis: title.emphasis
    }
    Window { id: inactive; width: 640; height: 400 }
    WindowTitleBar {
        id: title
        width: parent.width
        targetWindow: inactive
        sidebarSize: Qt.size(170, 400)
        radius: paletteData.radius.window
        appearance: QtObject {
            id: style
            property var tokens: paletteData
            property string scheme: "light"
            property bool highContrast: false
            property bool reduceMotion: false
            property bool applicationBlur: false
            signal menuDecorationChanged(var window, var presented)
            signal titleAltChanged(var window, bool held)
            signal windowMaterialChanged()
            function observeTitleKeys(window) {}
            function updateWindowMaterial() { return false }
        }
    }
}
""", source)
    colors = tokens['colors']['light']
    item = probe.createWithInitialProperties(dict(paletteData=dict(tokens, colors=colors)))
    assert item, probe.errorString()
    view.setContent(source, probe, item)
    view.setColor(QColor('#20242a'))
    view.show()
    first = view.grabWindow()
    QTest.qWait(30)
    settled = view.grabWindow()
    scale = view.devicePixelRatio()
    # The two inset corners must cover the sidebar right up to the white frame.
    for y in (6, 393):
        for frame in (first, settled):
            edge = frame.pixelColor(int(163*scale), int(y*scale))
            inside = frame.pixelColor(int(151*scale), int(y*scale))
            assert edge == QColor(colors['window']) and edge != inside, (y, edge, inside)

    assert item.property('ink') == QColor(colors['muted'])
    assert item.property('groupOpacity') == 0.55
    resting = item.property('selection')
    assert resting == QColor('#22000000')
    item.setProperty('owner', True)
    for _ in range(50):
        QTest.qWait(5)
        progress = item.property('progress')
        if 0 < progress < 1:
            break
    assert 0 < progress < 1 and item.property('inSync')
    opacity = item.property('groupOpacity')
    assert abs(opacity - (0.55 + 0.45 * progress)) < 1e-6
    selection = item.property('selection')
    assert resting.alpha() < selection.alpha() < 255, selection
    ink = item.property('ink')
    for a, b, actual in zip(QColor(colors['muted']).getRgb(), QColor(colors['text']).getRgb(), ink.getRgb()):
        assert abs(a + (b-a)*progress - actual) <= 1
    item.setProperty('owner', False)
    assert item.property('groupOpacity') == opacity
    assert item.property('ink') == ink and item.property('selection') == selection
    QTest.qWait(tokens['motion']['control'] + 80)
    assert item.property('ink') == QColor(colors['muted'])
    assert item.property('selection') == resting
    assert item.property('groupOpacity') == 0.55
    item.setProperty('reduced', True)
    item.setProperty('owner', True)
    assert item.property('groupOpacity') == 1
    item.setProperty('owner', False)
    assert item.property('groupOpacity') == 0.55
    item.setProperty('contrast', True)
    assert item.property('groupOpacity') == 1
    view.close()
    print('window frame, toolbar, caption and all three controls share focus progress')


if __name__ == '__main__':
    app = QGuiApplication([])
    check_header()
    for scheme in ('light', 'dark'):
        for shape, key in [('close', 'chromeClose'), ('minimize', 'chromeMinimize'), ('expand', 'chromeFullscreen')]:
            check(scheme, shape, key)
