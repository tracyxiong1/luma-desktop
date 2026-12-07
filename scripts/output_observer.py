"""Read-only current-session output subscription for Luma-owned Qt clients."""
import json
import os
from pathlib import Path

from PySide6.QtCore import QObject, Property, QSize, Signal, QTimer
from PySide6.QtGui import QWindow
from PySide6.QtNetwork import QLocalSocket

from control_frames import ControlFrames


def show_window_with_work_area(window, changed, work_area, *, on_show=None, fallback_size=(0, 0)):
    """Fit the first buffer, and recover an untouched fallback when the area arrives."""
    preferred = None
    fallback = None
    fallback_connections = []
    timeout = QTimer(window)
    timeout.setSingleShot(True)

    def size_for(requested, area):
        width, height = fallback_size if fallback_size is not None else (requested.width(), requested.height())
        return QSize(
            min(requested.width(), max(window.minimumWidth(), area.get('width', width))),
            min(requested.height(), max(window.minimumHeight(), area.get('height', height))),
        )

    def detach_area(*_):
        QObject.disconnect(area_connection)

    def finish(*_):
        detach_area()
        QObject.disconnect(destroyed_connection)
        for connection in fallback_connections:
            QObject.disconnect(connection)
        timeout.stop()
        timeout.deleteLater()

    def show(size):
        window.resize(size)
        window.show()
        if fallback is not None:
            # Once shown, a size or visibility change supersedes startup sizing.
            for signal in (window.widthChanged, window.heightChanged, window.visibilityChanged):
                fallback_connections.append(signal.connect(finish))
        if on_show is not None:
            on_show(window)

    def fit():
        area = work_area()
        if not area:
            return False
        finish()
        if fallback is None:
            show(size_for(window.size(), area))
        elif window.visibility() == QWindow.Visibility.Windowed and window.size() == fallback:
            window.resize(size_for(preferred, area))
        return True

    def show_fallback():
        nonlocal preferred, fallback
        if not fit():
            preferred = window.size()
            fallback = size_for(preferred, {})
            show(fallback)

    area_connection = changed.connect(fit)
    destroyed_connection = window.destroyed.connect(detach_area)
    timeout.timeout.connect(show_fallback)
    timeout.start(500)
    fit()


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

    def show_fitted_window(self, window, *, compositor_fit=False):
        def work_area():
            screen = window.screen()
            return self._areas.get(screen.name(), self._area) if screen else self._area

        # Luma can fit an ordinary toplevel before it presents the first buffer.
        fallback = None if compositor_fit else self._fallback_size
        show_window_with_work_area(window, self.workAreasChanged, work_area, fallback_size=fallback)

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
