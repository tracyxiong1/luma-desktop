"""Read-only current-session output subscription for Luma-owned Qt clients."""
import json
import os
from pathlib import Path

from PySide6.QtCore import QObject, Property, Signal, QTimer
from PySide6.QtNetwork import QLocalSocket

from control_frames import ControlFrames


def show_window_with_work_area(window, changed, work_area, *, on_show=None, fallback_size=(0, 0)):
    """Fit the first buffer to the work area, with a bounded compact fallback."""
    timeout = QTimer(window)
    timeout.setSingleShot(True)

    def show(fallback=False):
        area = work_area()
        if not area and not fallback:
            return
        timeout.stop()
        changed.disconnect(show)
        window.resize(
            min(window.width(), max(window.minimumWidth(), area.get('width', fallback_size[0]))),
            min(window.height(), max(window.minimumHeight(), area.get('height', fallback_size[1]))),
        )
        window.show()
        if on_show is not None:
            on_show(window)

    changed.connect(show)
    timeout.timeout.connect(lambda: show(fallback=True))
    timeout.start(500)
    show()


class OutputObserver(QObject):
    changed = Signal()
    workAreasChanged = Signal()

    def __init__(self, parent=None, *, fallback_size=(0, 0)):
        super().__init__(parent)
        self._area, self._areas, self._epoch = {}, {}, None
        self._fallback_size = fallback_size
        self._frames = ControlFrames()
        self.socket = QLocalSocket(self)
        self.retry = QTimer(self)
        self.retry.setSingleShot(True)
        self.retry.setInterval(1000)
        self.retry.timeout.connect(self.connect)
        self.socket.connected.connect(self.hello)
        self.socket.readyRead.connect(self.receive)
        self.socket.disconnected.connect(self.disconnected)
        self.socket.errorOccurred.connect(lambda _: self.disconnected())
        self.connect()

    @Property('QVariantMap', notify=changed)
    def workArea(self): return self._area

    @Property('QVariantMap', notify=workAreasChanged)
    def workAreas(self): return self._areas

    def show_fitted_window(self, window):
        def work_area():
            screen = window.screen()
            return self._areas.get(screen.name(), self._area) if screen else self._area

        show_window_with_work_area(window, self.workAreasChanged, work_area, fallback_size=self._fallback_size)

    def update_areas(self, outputs):
        area = outputs[0].get('work_area', {}) if outputs else {}
        areas = {output['name']: output['work_area'] for output in outputs if 'work_area' in output}
        primary_changed = area != self._area
        areas_changed = areas != self._areas
        self._area, self._areas = area, areas
        if primary_changed:
            self.changed.emit()
        if areas_changed:
            self.workAreasChanged.emit()

    def connect(self):
        runtime = os.environ.get('XDG_RUNTIME_DIR')
        if runtime and self.socket.state() == QLocalSocket.UnconnectedState:
            self.socket.connectToServer(str(Path(runtime)/'control.sock'))

    def hello(self):
        self._epoch = None
        self._frames.clear()
        try:
            token = (Path(os.environ['XDG_RUNTIME_DIR'])/'control.token').read_text()
            self.write(dict(command='hello', id=1, version=1, snapshot_streams=True, token=token))
        except OSError:
            self.socket.abort()

    def write(self, message):
        raw = (json.dumps(message)+'\n').encode()
        if self.socket.write(raw) != len(raw): self.socket.abort()

    def disconnected(self):
        self.update_areas([])
        self._epoch = None
        self._frames.clear()
        self.retry.start()

    def receive(self):
        while True:
            try:
                value = self._frames.read(self.socket.read)
                if value is None:
                    return
                if value.get('event') == 'reply' and value.get('id') == 1:
                    if value.get('status') != 'accepted':
                        self.socket.abort()
                        return
                    self._epoch = value['epoch']
                    self.write(dict(command='subscribe', id=2, epoch=self._epoch))
                elif value.get('event') == 'snapshot' and value.get('epoch') == self._epoch:
                    self.update_areas(value['state']['outputs'])
            except (ValueError, RecursionError, KeyError, TypeError):
                self.socket.abort()
                return
