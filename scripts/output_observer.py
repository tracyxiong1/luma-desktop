"""Read-only current-session output subscription for Luma-owned Qt clients."""
import json
import os
from pathlib import Path

from PySide6.QtCore import QObject, Property, Signal, QTimer
from PySide6.QtNetwork import QLocalSocket


class OutputObserver(QObject):
    changed = Signal()
    workAreasChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._area, self._areas, self._epoch, self._buffer = {}, {}, None, bytearray()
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
        self._epoch, self._buffer = None, bytearray()
        try:
            token = (Path(os.environ['XDG_RUNTIME_DIR'])/'control.token').read_text()
            self.write(dict(command='hello', id=1, version=1, token=token))
        except OSError:
            self.socket.abort()

    def write(self, message):
        raw = (json.dumps(message)+'\n').encode()
        if self.socket.write(raw) != len(raw): self.socket.abort()

    def disconnected(self):
        self.update_areas([])
        self._epoch = None
        self.retry.start()

    def receive(self):
        self._buffer.extend(bytes(self.socket.readAll()))
        while b'\n' in self._buffer:
            line, _, remaining = self._buffer.partition(b'\n')
            self._buffer = bytearray(remaining)
            if len(line)>131072:
                self.socket.abort()
                return
            try:
                value = json.loads(line)
                if value.get('event') == 'reply' and value.get('id') == 1:
                    if value.get('status') != 'accepted':
                        self.socket.abort()
                        return
                    self._epoch = value['epoch']
                    self.write(dict(command='subscribe', id=2, epoch=self._epoch))
                elif value.get('event') == 'snapshot' and value.get('epoch') == self._epoch:
                    self.update_areas(value['state']['outputs'])
            except (ValueError, KeyError, TypeError):
                self.socket.abort()
                return
        if len(self._buffer)>131072: self.socket.abort()
