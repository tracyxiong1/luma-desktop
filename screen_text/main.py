"""Native UI for locally recognizing text in a user-authorized selection."""
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'scripts'), str(ROOT/'shell')]
from qt_runtime import preload_python_gui

preload_python_gui()

from appearance import Appearance
from PySide6.QtCore import QObject, Property, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtQml import QQmlApplicationEngine


MAX_REPLY = 64 * 1024
MESSAGES = {
    'idle': 'Choose a screen area to read its text on this device.',
    'waiting': 'Waiting for a screen selection…',
    'ready': '',
    'empty': 'No text was recognized in the selected area.',
    'canceled': 'Screen selection canceled.',
    'expired': 'The result expired.',
    'revoked': 'The screen capture permission ended.',
    'busy': 'Another screen capture is in progress.',
    'unavailable': 'Screen text recognition is unavailable.',
}


class ScreenText(QObject):
    changed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.path = Path(os.environ['XDG_RUNTIME_DIR'])/'screen-text.sock'
        self.status = 'idle'
        self.result = ''
        self.hide_while_waiting = False
        self.socket = None
        self.data = bytearray()

    @Property(str, notify=changed)
    def message(self):
        return MESSAGES[self.status]

    @Property(bool, notify=changed)
    def waiting(self):
        return self.status == 'waiting'

    @Property(bool, notify=changed)
    def hiddenForCapture(self):
        return self.waiting and self.hide_while_waiting

    @Property(str, notify=changed)
    def text(self):
        return self.result

    def publish(self, status, text=''):
        self.status, self.result = status, text
        self.changed.emit()

    def detach(self):
        channel, self.socket = self.socket, None
        self.data.clear()
        if channel is not None:
            channel.abort()
            channel.deleteLater()

    def fail(self, channel):
        if channel is self.socket:
            status = 'unavailable' if self.waiting else 'revoked'
            self.detach()
            self.publish(status)

    def receive(self, channel):
        if channel is not self.socket:
            return
        self.data.extend(bytes(channel.readAll()))
        if len(self.data) > MAX_REPLY:
            self.fail(channel)
            return
        while b'\n' in self.data:
            line, _, rest = self.data.partition(b'\n')
            self.data[:] = rest
            try:
                message = json.loads(line)
                status = message['status']
                if status == 'ready':
                    text = message['text']
                    if not isinstance(text, str) or len(text.encode('utf-8')) > 16 * 1024:
                        raise ValueError('Invalid result')
                    self.publish('ready' if text else 'empty', text)
                    continue
                if status not in ('canceled', 'expired', 'revoked', 'busy', 'unavailable'):
                    raise ValueError('Invalid status')
                self.detach()
                self.publish(status)
                return
            except (ValueError, KeyError, TypeError, RecursionError):
                self.fail(channel)
                return

    @Slot()
    def readScreen(self):
        self.request(b'T')

    @Slot()
    def readWindow(self):
        self.request(b'W')

    def request(self, mode):
        self.detach()
        self.hide_while_waiting = mode == b'T'
        channel = QLocalSocket(self)
        self.socket = channel
        channel.setReadBufferSize(MAX_REPLY + 1)
        channel.connected.connect(lambda: channel.write(mode))
        channel.readyRead.connect(lambda: self.receive(channel))
        channel.disconnected.connect(lambda: self.fail(channel))
        channel.errorOccurred.connect(lambda _error: self.fail(channel))
        self.publish('waiting')
        channel.connectToServer(str(self.path))

    @Slot()
    def clear(self):
        self.detach()
        self.publish('idle')


def main():
    for_assistant = sys.argv[1:] == ['--assistant']
    app = QGuiApplication(sys.argv[:1] if for_assistant else sys.argv)
    app.setApplicationName('Context Assistant' if for_assistant else 'Screen Text')
    app.setDesktopFileName('org.luma.ContextAssistant' if for_assistant else 'org.luma.ScreenText')
    reader = ScreenText(app)
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty('reader', reader)
    engine.rootContext().setContextProperty('theme', Appearance(app))
    assistant = None
    if for_assistant:
        from context_assistant import ContextAssistant
        assistant = ContextAssistant(reader, app)
        engine.rootContext().setContextProperty('assistant', assistant)
    view = 'ContextAssistant.qml' if for_assistant else 'ScreenText.qml'
    engine.load(QUrl.fromLocalFile(str(Path(__file__).with_name(view))))
    if not engine.rootObjects():
        return 1
    try:
        return app.exec()
    finally:
        if assistant:
            assistant.close()
        else:
            reader.detach()


if __name__ == '__main__':
    raise SystemExit(main())
