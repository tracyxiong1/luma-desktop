#!/usr/bin/env python3
"""Render action controls in each desktop palette and exercise real Qt input."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.update(QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')
from PySide6.QtCore import QPoint, Qt, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest


app = QGuiApplication([])
ui = Path(__file__).resolve().parents[1]/'ui'
tokens = json.loads((ui/'tokens.json').read_text())
with TemporaryDirectory() as directory:
    source = Path(directory)/'Actions.qml'
    source.write_text('''import QtQuick
import "''' + (ui/'Luma').as_uri() + '''" as Luma
Rectangle {
    id: root
    width: 220; height: 48
    property int commits: 0
    property alias available: primary.enabled
    readonly property bool focused: primary.visualFocus
    readonly property bool hovered: secondary.hovered
    color: style.tokens.colors.window
    Luma.ActionButton {
        id: primary
        x: 8; y: 12; width: 96; height: 24
        appearance: style; primary: true; text: "Find"
        onClicked: root.commits++
    }
    Luma.ActionButton {
        id: secondary
        x: 116; y: 12; width: 96; height: 24
        appearance: style; text: "Cancel"
    }
}''')
    for contrast in (False, True):
        for mode in ('light', 'dark'):
            colors = tokens['highContrastColors' if contrast else 'colors'][mode]
            window = QQuickView()
            style = dict(highContrast=contrast, tokens=dict(tokens, colors=colors))
            window.rootContext().setContextProperty('style', style)
            window.setSource(QUrl.fromLocalFile(str(source)))
            assert window.status() == QQuickView.Ready, window.errors()
            window.show()
            assert QTest.qWaitForWindowActive(window)
            root = window.rootObject()

            def check_color(x, role):
                QTest.qWait(35)
                actual = window.grabWindow().pixelColor(x, 24).name()
                assert actual == colors[role].lower(), (mode, contrast, role, actual)

            center = QPoint(56, 24)
            check_color(20, 'accent')
            check_color(128, 'surface')
            QTest.keyClick(window, Qt.Key_Tab)
            assert root.property('focused')
            check_color(8, 'focusContrast')
            QTest.keyClick(window, Qt.Key_Space)
            assert root.property('commits') == 1
            QTest.mousePress(window, Qt.LeftButton, pos=center)
            check_color(20, 'accentPressed')
            QTest.mouseRelease(window, Qt.LeftButton, pos=center)
            assert root.property('commits') == 2
            root.setProperty('available', False)
            check_color(20, 'panel')
            QTest.mouseClick(window, Qt.LeftButton, pos=center)
            assert root.property('commits') == 2
            QTest.mouseMove(window, QPoint(164, 24))
            assert root.property('hovered')
            check_color(128, 'header')
            window.close()
            print(mode, 'high contrast' if contrast else 'standard', 'passed')
