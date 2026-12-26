"""Observe selected native QWindow events without intercepting their delivery."""
import argparse
import ctypes
import json
import os
from pathlib import Path
import signal

from qt_bootstrap import prepare_python_qt

prepare_python_qt()
from PySide6.QtCore import QEvent, QObject, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine


class Observer(QObject):
    def __init__(self, app, window, output):
        super().__init__(app)
        self.window = window
        self.output = output
        self.double_click_interval = app.styleHints().mouseDoubleClickInterval()
        self.events = []
        window.installEventFilter(self)
        window.hoveringChanged.connect(self.record)
        window.clicksChanged.connect(self.record)
        self.record()

    @Slot()
    def record(self):
        temporary = self.output.with_suffix('.tmp')
        value = dict(hovered=self.window.property('hovering'), clicks=self.window.property('clicks'),
                     double_click_interval=self.double_click_interval, events=self.events)
        temporary.write_text(json.dumps(value) + '\n')
        temporary.replace(self.output)

    def eventFilter(self, source, event):
        kind = event.type()
        native_types = (QEvent.Type.Enter, QEvent.Type.Leave, QEvent.Type.MouseMove,
                        QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                        QEvent.Type.MouseButtonDblClick, QEvent.Type.Wheel)
        if kind in native_types and event.spontaneous():
            point = event.position() if hasattr(event, 'position') else None
            value = dict(kind=kind.name, point=[point.x(), point.y()] if point is not None else None)
            if kind == QEvent.Type.Wheel:
                angle, pixel = event.angleDelta(), event.pixelDelta()
                value.update(angle=[angle.x(), angle.y()], pixel=[pixel.x(), pixel.y()], inverted=event.inverted())
            self.events.append(value)
            self.record()
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--drag-serial', action='store_true')
    args = parser.parse_args()
    parent = os.getppid()
    if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != parent:
        return 1
    app = QGuiApplication([])
    engine = QQmlApplicationEngine()
    if args.drag_serial:
        engine.setInitialProperties({'dragProbe': True})
    engine.load(str(Path(__file__).with_suffix('.qml')))
    if not engine.rootObjects():
        return 2
    observer = Observer(app, engine.rootObjects()[0], args.output)
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
