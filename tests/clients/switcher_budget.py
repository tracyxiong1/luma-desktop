#!/usr/bin/env python3
"""Owned native Qt roots with explicit titles or worst-case UTF-8 titles."""
import json
import os
from pathlib import Path
import sys

from qt_bootstrap import prepare_python_qt

prepare_python_qt()

from PySide6.QtCore import QObject, QUrl, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine

from output_observer import OutputObserver


class Probe(QObject):
    def __init__(self, count):
        super().__init__()
        self.path = Path(os.environ['LUMA_SWITCHER_BUDGET_LOG'])
        self.windows = [dict(active=False, presses=0, releases=0) for _ in range(count)]
        self.observe_output = os.environ.get('LUMA_SWITCHER_BUDGET_OBSERVE_OUTPUT') == '1'
        self.outputs = None

    def save(self):
        temporary = self.path.with_suffix('.tmp')
        state = dict(windows=self.windows)
        if self.outputs is not None:
            state['work_area'] = self.outputs.workArea
        temporary.write_text(json.dumps(state)+'\n')
        temporary.replace(self.path)

    @Slot(int, bool)
    def active(self, index, active):
        self.windows[index]['active'] = active
        self.save()

    @Slot(int, bool)
    def key(self, index, pressed):
        self.windows[index]['presses' if pressed else 'releases'] += 1
        if pressed and self.observe_output and self.outputs is None:
            self.outputs = OutputObserver(self)
            self.outputs.changed.connect(self.save)
        self.save()


app = QGuiApplication([])
app.setDesktopFileName('org.luma.SwitcherBudget')
count = int(os.environ.get('LUMA_SWITCHER_BUDGET_WINDOWS', '18'))
if not 1 <= count <= 64:
    raise SystemExit('Fixture count must be between 1 and 64')
probe = Probe(count)
engine = QQmlEngine()
engine.rootContext().setContextProperty('probe', probe)
component = QQmlComponent(engine)
component.setData(b'''
import QtQuick
Window {
    property int probeIndex: 0
    width: 360; height: 240; visible: true
    color: probeIndex % 2 ? "#466384" : "#25384d"
    onActiveChanged: probe.active(probeIndex, active)
    Item {
        focus: true; anchors.fill: parent
        Keys.onPressed: event => { probe.key(probeIndex, true); event.accepted = true }
        Keys.onReleased: event => { probe.key(probeIndex, false); event.accepted = true }
    }
}
''', QUrl())
if component.isError():
    raise SystemExit('\n'.join(error.toString() for error in component.errors()))
titles = sys.argv[1:] or ['😀' * 512] * count
if len(titles) != count:
    raise SystemExit('Supply one title per fixture window')
windows = [component.createWithInitialProperties(dict(probeIndex=index, title=title))
           for index, title in enumerate(titles)]
if any(window is None for window in windows):
    raise SystemExit('Could not create all native fixture windows')
probe.save()
raise SystemExit(app.exec())
