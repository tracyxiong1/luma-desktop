#!/usr/bin/env python3
"""Native Qt key receiver without an editable/IME-enabled item."""
import json
import os
from pathlib import Path

from qt_bootstrap import prepare_python_qt

prepare_python_qt()

from PySide6.QtCore import QObject, Slot, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine


class Sink(QObject):
    def __init__(self):
        super().__init__()
        self.text = ''
        self.pressed = set()
        self.focused = False
        self.events = 0
        self.destination = Path(os.environ['LUMA_KEY_SINK_LOG'])

    def save(self):
        temporary = self.destination.with_suffix('.tmp')
        temporary.write_text(json.dumps({'text': self.text, 'pressed_count': len(self.pressed),
                                         'focused': self.focused, 'events': self.events}) + '\n')
        temporary.replace(self.destination)

    @Slot(str, int, int, bool)
    def key(self, text, key, modifiers, down):
        self.events += 1
        if down:
            self.pressed.add(key)
            if not modifiers & (Qt.ControlModifier.value | Qt.AltModifier.value | Qt.MetaModifier.value):
                self.text += text
        else:
            self.pressed.discard(key)
        self.save()

    @Slot(bool)
    def focus(self, active):
        self.focused = active
        if not active:
            self.pressed.clear()
        self.save()


app = QGuiApplication([])
app.setDesktopFileName('org.luma.KeySink')
sink = Sink()
engine = QQmlApplicationEngine()
engine.rootContext().setContextProperty('sink', sink)
engine.loadData(b'''
import QtQuick
Window {
    visible: true; width: 500; height: 260; title: "Luma Key Sink"
    onActiveChanged: sink.focus(active)
    Item {
        focus: true; anchors.fill: parent
        Keys.onPressed: event => { sink.key(event.text, event.key, event.modifiers, true); event.accepted = true }
        Keys.onReleased: event => { sink.key(event.text, event.key, event.modifiers, false); event.accepted = true }
    }
}
''')
if not engine.rootObjects():
    raise SystemExit('Key sink did not load')
raise SystemExit(app.exec())
