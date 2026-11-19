"""Read-only, session-scoped recovery results for System Settings."""
import json
import os
from pathlib import Path

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot
from PySide6.QtNetwork import QLocalSocket


class SessionRecovery(QObject):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.runtime = Path(os.environ['XDG_RUNTIME_DIR'])
        self.active = False
        self.epoch = None
        self.revision = -1
        self.buffer = bytearray()
        self._report = {}
        self.socket = QLocalSocket(self)
        self.socket.connected.connect(self.hello)
        self.socket.readyRead.connect(self.receive)
        self.socket.disconnected.connect(self.disconnected)
        self.timer = QTimer(self, interval=500)
        self.timer.timeout.connect(self.connect)

    @Property('QVariantMap', notify=changed)
    def report(self):
        return self._report

    @Slot(bool)
    def activate(self, visible):
        if visible == self.active:
            return
        self.active = visible
        if visible:
            self.timer.start()
            self.connect()
        else:
            self.timer.stop()
            self.socket.abort()
            self.disconnected()

    def connect(self):
        if self.active and self.socket.state() == QLocalSocket.UnconnectedState:
            self.socket.connectToServer(str(self.runtime/'applications.sock'))

    def hello(self):
        try:
            token = (self.runtime/'control.token').read_text()
        except OSError:
            self.socket.abort()
            return
        request = dict(id=1, command='hello', version=1, scope='recovery', token=token)
        encoded = json.dumps(request).encode()+b'\n'
        if self.socket.write(encoded) != len(encoded):
            self.socket.abort()

    def disconnected(self):
        self.epoch, self.revision = None, -1
        self.buffer.clear()
        if self._report:
            self._report = {}
            self.changed.emit()

    def receive(self):
        self.buffer.extend(bytes(self.socket.readAll()))
        if len(self.buffer) > 1024 * 1024:
            self.socket.abort()
            return
        while b'\n' in self.buffer:
            line, _, self.buffer = self.buffer.partition(b'\n')
            try:
                message = json.loads(line)
                if (self.epoch is None and message['event'] == 'reply'
                        and message['id'] == 1 and message['status'] == 'accepted' and message['version'] == 1):
                    self.epoch = message['epoch']
                elif (self.epoch is not None and message['event'] == 'recovery'
                      and message['epoch'] == self.epoch and message['revision'] > self.revision):
                    self.revision = message['revision']
                    report = message['report']
                    if report != self._report:
                        self._report = report
                        self.changed.emit()
                else:
                    self.socket.abort()
                    return
            except (ValueError, UnicodeError, KeyError, TypeError):
                self.socket.abort()
                return
