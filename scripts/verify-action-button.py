#!/usr/bin/env python3
"""Render desktop and Settings buttons under real Qt input, for every palette."""
import json
import os
from pathlib import Path

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')
from PySide6.QtCore import QPoint, Qt, QUrl
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine
from PySide6.QtQuick import QQuickItem, QQuickWindow
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtTest import QSignalSpy, QTest


ROOT = Path(__file__).resolve().parents[1]
SOURCE = b'''import QtQuick
import QtQuick.Controls
import "ui/Luma" as Luma
import "settings" as Settings
Window {
    width: 224; height: 130
    property bool pageInMotion: false
    color: theme.tokens.colors.window
    Luma.ActionButton {
        objectName: "find"; x: 8; y: 12; width: 96
        appearance: theme; primary: true; text: "Find"
    }
    Luma.ActionButton {
        objectName: "cancel"; x: 120; y: 12; width: 96
        appearance: theme; text: "Cancel"
    }
    Settings.PreferenceButton {
        objectName: "save"; x: 8; y: 50; width: 96
        highlighted: true; text: "Save"
    }
    Settings.PreferenceButton {
        objectName: "clear"; x: 120; y: 50; width: 96
        text: "Clear"
    }
    Luma.ActionButton {
        objectName: "choice"; x: 8; y: 88; width: 96
        appearance: theme; text: "A4"
        checkable: true; autoExclusive: true; checked: true
    }
    Luma.ActionButton {
        objectName: "custom"; x: 120; y: 88; width: 96
        appearance: theme
        contentItem: Text { text: "Custom"; color: theme.tokens.colors.muted }
    }
    Luma.ActionButton {
        objectName: "transparent"; visible: false
        appearance: theme; palette.buttonText: "transparent"
    }
    Button {
        objectName: "native"; visible: false
        palette.buttonText: theme.tokens.colors.text
    }
}'''


def luminance(color):
    channels = color.getRgbF()[:3]
    linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in channels]
    return sum(v * weight for v, weight in zip(linear, (.2126, .7152, .0722)))


def exercise(window: QQuickWindow, colors, contrast):
    window.show()
    assert QTest.qWaitForWindowActive(window)
    buttons = [window.findChild(QQuickItem, name) for name in ('find', 'cancel', 'save', 'clear')]

    def sample(button, offset=12):
        frame = window.grabWindow()
        scale = window.devicePixelRatio()
        return frame.pixelColor(int((button.x() + offset + .5) * scale),
                                int((button.y() + button.height() / 2) * scale))

    def face(button, role=None):
        fill = sample(button)
        if role:
            assert fill.name() == colors[role].lower(), (button.objectName(), role, fill.name())
        ink = button.property('contentItem').property('color')
        if button.isEnabled():
            low, high = sorted((luminance(ink), luminance(fill)))
            ratio = (high + .05) / (low + .05)
            assert ratio >= (7 if contrast else 4.5), (button.objectName(), role, ratio)
        else:
            assert ink == QColor(colors['disabled']), (button.objectName(), ink)
        return fill

    outside = QPoint(1, 1)
    QTest.mouseMove(window, outside)
    for button in buttons:
        QTest.keyClick(window, Qt.Key_Tab)
        assert button.property('visualFocus'), button.objectName()
        assert sample(button, -2).name() == colors['focus'].lower(), button.objectName()
        if button is buttons[0]:
            assert sample(button, 0).name() == colors['focusContrast'].lower()
        activated = QSignalSpy(button.clicked)
        QTest.keyClick(window, Qt.Key_Space)
        assert activated.count() == 1

    choice = window.findChild(QQuickItem, 'choice')
    QTest.keyClick(window, Qt.Key_Tab)
    assert choice.property('visualFocus') and sample(choice, -2).name() == colors['focus'].lower()
    idle = face(choice, 'selection')
    point = choice.mapToScene(choice.boundingRect().center()).toPoint()
    QTest.mouseMove(window, point)
    hover = face(choice)
    QTest.mousePress(window, Qt.LeftButton, pos=point)
    pressed = face(choice)
    assert hover != idle and pressed != hover and pressed != idle
    QTest.mouseRelease(window, Qt.LeftButton, pos=point)
    QTest.mouseMove(window, outside)
    assert choice.property('checked') and face(choice) == idle
    choice.setEnabled(False)
    face(choice, 'panel')
    choice.setEnabled(True)
    assert face(choice) == idle

    for i, button in enumerate(buttons):
        primary = i % 2 == 0
        settings = i >= 2
        size = (button.implicitWidth(), button.implicitHeight())
        minimum = (80, 30) if settings else (64, 24)
        # Some opt-in styles add insets or use larger text metrics.
        if QQuickStyle.name() in ('Basic', 'Fusion'):
            assert size == minimum, size
        else:
            assert size[0] >= minimum[0] and size[1] >= minimum[1], size
        if not settings:
            label = button.property('text')
            button.setProperty('text', 'Save Another Copy 保存另一份副本')
            required = sum(button.property(name) for name in ('implicitContentWidth', 'leftPadding', 'rightPadding'))
            assert button.implicitWidth() == required > size[0], button.implicitWidth()
            button.setProperty('text', label)
            assert button.implicitWidth() == size[0]
        center = QPoint(int(button.x() + button.width() / 2), int(button.y() + button.height() / 2))
        activated = QSignalSpy(button.clicked)
        # The new focus ring must not extend the pointer target.
        QTest.mouseClick(window, Qt.LeftButton, pos=QPoint(int(button.x()) - 2, center.y()))
        idle = face(button, 'accent' if primary else 'surface')
        QTest.mouseMove(window, center)
        assert button.property('hovered'), button.objectName()
        hover = face(button, None if primary else 'header')
        assert hover != idle, button.objectName()
        if settings:
            window.setProperty('pageInMotion', True)
            assert face(button) == idle
            window.setProperty('pageInMotion', False)
            assert face(button) == hover
        QTest.mousePress(window, Qt.LeftButton, pos=center)
        pressed = face(button, 'accentPressed' if primary else 'selection')
        assert pressed != hover
        QTest.mouseMove(window, outside)
        assert face(button) == idle
        QTest.mouseRelease(window, Qt.LeftButton, pos=outside)
        assert activated.count() == 0
        QTest.mouseMove(window, center)
        QTest.mouseClick(window, Qt.LeftButton, pos=center)
        assert activated.count() == 1
        assert face(button) == hover
        QTest.mouseMove(window, outside)
        assert face(button) == idle
        button.setEnabled(False)
        QTest.mouseClick(window, Qt.LeftButton, pos=center)
        face(button, 'panel')
        assert activated.count() == 1
        assert size == (button.implicitWidth(), button.implicitHeight())
        QTest.mouseMove(window, outside)
        button.setEnabled(True)
        assert face(button) == idle

    # Custom labels and style-specific states retain their own colors.
    custom = window.findChild(QQuickItem, 'custom')
    transparent = window.findChild(QQuickItem, 'transparent')
    native = window.findChild(QQuickItem, 'native')
    secondary = buttons[1]
    for state in ('flat', 'highlighted'):
        for button in (secondary, native):
            button.setProperty(state, True)
            assert button.property(state)
        for enabled in (True, False, True):
            for button in (custom, transparent, secondary, native):
                button.setEnabled(enabled)
            assert custom.property('contentItem').property('color') == QColor(colors['muted'])
            assert transparent.property('contentItem').property('color').alpha() == 0
            reference = native.property('contentItem').property('color')
            assert secondary.property('contentItem').property('color') == reference
        for button in (secondary, native):
            button.setProperty(state, False)
    window.close()


app = QGuiApplication([])
tokens = json.loads((ROOT/'ui/tokens.json').read_text())
engine = QQmlEngine()
component = QQmlComponent(engine)
component.setData(SOURCE, QUrl.fromLocalFile(str(ROOT/'Actions.qml')))
assert component.isReady(), component.errors()
for contrast in (False, True):
    key = 'highContrastColors' if contrast else 'colors'
    for mode in ('light', 'dark'):
        for variant in tokens['accents'].values():
            colors = tokens[key][mode] | variant.get(key, {}).get(mode, {})
            style = dict(highContrast=contrast, tokens=dict(tokens, colors=colors))
            engine.rootContext().setContextProperty('theme', style)
            window = component.create()
            assert window, component.errors()
            exercise(window, colors, contrast)
            window.deleteLater()
        print(mode, key, len(tokens['accents']), 'accent palettes passed')
