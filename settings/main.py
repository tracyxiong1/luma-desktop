"""Native display settings for the current Luma session."""
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from qt_runtime import preload_python_gui

preload_python_gui()

from PySide6.QtCore import QObject, Property, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtQml import QQmlApplicationEngine

SCALES = (1.0, 1.25, 1.5, 2.0)


class Displays(QObject):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.socket = QLocalSocket(self)
        self.socket.connected.connect(self.hello)
        self.socket.readyRead.connect(self.receive)
        self.socket.disconnected.connect(self.disconnected)
        self.socket.errorOccurred.connect(lambda _: self.disconnected())
        self.buffer = bytearray()
        self.sequence = 0
        self.requests = {}
        self.epoch = None
        self.ready = False
        self.remote = None
        self.output = {}
        self.windows = []
        self.draft = {'width': 1280, 'height': 800, 'scale': 1.0}
        self.dirty = False
        self.pending = None
        self.deadline = None
        self.message = 'Connecting to your desktop…'
        self.error = False
        self.ui = {}
        self.events = []
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.tick)
        self.timer.start()
        self.connect()

    def connect(self):
        if self.socket.state() == QLocalSocket.UnconnectedState:
            self.socket.connectToServer(str(Path(os.environ['XDG_RUNTIME_DIR']) / 'control.sock'))

    def send(self, command, **values):
        self.sequence += 1
        self.requests[self.sequence] = command
        encoded = (json.dumps(dict(command=command, id=self.sequence, epoch=self.epoch, **values)) + '\n').encode()
        if self.socket.write(encoded) != len(encoded):
            self.socket.abort()
        elif command == 'configure_output':
            self.audit(dict(event='queued', request=dict(id=self.sequence, **values)))
        return self.sequence

    def hello(self):
        self.buffer.clear()
        self.requests.clear()
        try:
            token = (Path(os.environ['XDG_RUNTIME_DIR']) / 'control.token').read_text()
            self.send('hello', version=1, token=token)
        except OSError:
            self.socket.abort()

    def disconnected(self):
        was_pending = self.pending is not None
        self.ready = False
        self.remote = None
        self.requests.clear()
        self.pending = self.deadline = None
        self.message = ('Connection lost. Reconnecting to check the actual display state…'
                        if was_pending else 'Reconnecting to your desktop…')
        self.error = True
        self.publish()

    def tick(self):
        self.connect()
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self.requests.pop(self.pending['request'], None)
            self.pending = self.deadline = None
            self.message = 'The display did not finish updating. Check its current size before applying again.'
            self.error = True
            self.publish()

    def receive(self):
        self.buffer.extend(bytes(self.socket.readAll()))
        if len(self.buffer) > 131072:
            self.socket.abort()
            return
        while b'\n' in self.buffer:
            line, _, rest = self.buffer.partition(b'\n')
            self.buffer = bytearray(rest)
            try:
                value = json.loads(line)
                self.process(value)
            except (ValueError, KeyError, TypeError):
                self.socket.abort()
                return

    def process(self, value):
        if value.get('event') == 'snapshot':
            if value.get('epoch') != self.epoch:
                return
            state = value['state']
            self.windows = state['windows']
            self.output = state['outputs'][0] if state['outputs'] else {}
            if self.output and not self.dirty and self.pending is None:
                self.draft = {key: self.output[key] for key in ('width', 'height', 'scale')}
            self.settle()
            self.publish()
            return
        if value.get('event') != 'reply':
            return
        command = self.requests.pop(value.get('id'), None)
        if command == 'hello':
            if value.get('status') != 'accepted' or (self.epoch and value.get('epoch') != self.epoch):
                self.socket.abort()
                return
            self.epoch = value['epoch']
            self.send('subscribe')
            self.send('metrics')
        elif command == 'metrics':
            if value.get('status') == 'accepted':
                self.remote = bool(value['remote_input']['enabled'])
                self.ready = bool(self.output)
                self.error = False
                self.message = ('Use the display options in your browser to resize this remote desktop.'
                                if self.remote else '')
                self.publish()
        elif command == 'configure_output':
            self.audit(dict(event='reply', reply={key: value.get(key) for key in
                ('id', 'status', 'reason', 'configuration_id')}))
            if self.pending is None or value.get('id') != self.pending['request']:
                return
            if value.get('status') != 'accepted':
                self.pending = self.deadline = None
                self.error = True
                self.message = 'This display change was not accepted. Its current size is shown above.'
            else:
                self.pending['configuration_id'] = value['configuration_id']
                self.message = 'Updating display and application layouts…'
                self.settle()
            self.publish()

    def settle(self):
        if not self.pending or 'configuration_id' not in self.pending or not self.output:
            return
        expected = self.pending['configuration_id']
        actual = self.output['configuration_id']
        if actual < expected:
            return
        if actual > expected:
            self.pending = self.deadline = None
            self.message = 'The display was changed by another operation. Review its current size.'
            self.error = True
            return
        if any(self.output[key] != self.pending[key] for key in ('width', 'height', 'scale')):
            return
        if any(window['layout_pending'] for window in self.windows if window['mapped']):
            return
        self.pending = self.deadline = None
        self.dirty = False
        self.error = False
        self.draft = {key: self.output[key] for key in ('width', 'height', 'scale')}
        self.message = 'Display settings applied.'

    @Property('QVariantMap', notify=changed)
    def model(self):
        maximum = self.output.get('max_physical_size', [1280, 800])
        scale = self.draft['scale']
        maximum_width = min(3200, int(maximum[0] / scale) // 4 * 4)
        maximum_height = min(2400, int(maximum[1] / scale) // 4 * 4)
        valid = (640 <= self.draft['width'] <= maximum_width and self.draft['width'] % 4 == 0
                 and 480 <= self.draft['height'] <= maximum_height and self.draft['height'] % 4 == 0)
        return dict(ready=self.ready, remote=self.remote is True, output=self.output,
                    draft=self.draft, dirty=self.dirty, busy=self.pending is not None,
                    can_edit=self.ready and self.remote is False and self.pending is None,
                    can_apply=self.ready and self.remote is False and self.pending is None and self.dirty and valid,
                    max_width=maximum_width, max_height=maximum_height,
                    supported_scales=[s for s in SCALES if 640*s <= maximum[0] and 480*s <= maximum[1]],
                    message=self.message, error=self.error)

    @Slot(int, int, float)
    def edit(self, width, height, scale):
        if not self.model['can_edit'] or scale not in self.model['supported_scales']:
            return
        maximum = self.output['max_physical_size']
        width = max(640, min(width, min(3200, int(maximum[0] / scale)) // 4 * 4))
        height = max(480, min(height, min(2400, int(maximum[1] / scale)) // 4 * 4))
        self.draft = dict(width=width, height=height, scale=scale)
        self.dirty = any(self.output.get(key) != val for key, val in self.draft.items())
        self.message = ''
        self.error = False
        if width % 4 or height % 4:
            self.message = 'Use desktop dimensions in steps of 4 pixels.'
            self.error = True
        self.publish()

    @Slot()
    def reset(self):
        if not self.model['can_edit']:
            return
        self.draft = {key: self.output[key] for key in ('width', 'height', 'scale')}
        self.dirty = False
        self.error = False
        self.message = ''
        self.publish()

    @Slot()
    def apply(self):
        if not self.model['can_apply']:
            return
        # Exactly one user request; never replay it after timeout or reconnect.
        self.pending = dict(self.draft)
        self.pending['request'] = self.send('configure_output', **self.draft)
        self.deadline = time.monotonic() + 10
        self.message = 'Requesting display change…'
        self.error = False
        self.publish()

    @Slot('QVariantMap')
    def recordUi(self, value):
        self.ui = value
        self.record()

    def audit(self, value):
        self.events.append(value)
        self.events = self.events[-64:]
        self.record()

    def publish(self):
        self.changed.emit()
        self.record()

    def record(self):
        destination = os.environ.get('LUMA_SETTINGS_STATE_LOG')
        if destination:
            path = Path(destination)
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(dict(model=self.model, ui=self.ui, pending=self.pending, events=self.events)))
            temporary.replace(path)


def main():
    app = QGuiApplication(sys.argv)
    app.setApplicationName('Luma Settings')
    app.setDesktopFileName('org.luma.Settings')
    app.setApplicationDisplayName('System Settings')
    displays = Displays()
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty('displays', displays)
    engine.load(QUrl.fromLocalFile(str(Path(__file__).with_name('Displays.qml'))))
    if not engine.rootObjects():
        return 1
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
