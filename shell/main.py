"""Independent Qt Quick process; Wayland owns all native surfaces and input."""
import argparse
import json
import os
from pathlib import Path
import sys

from PySide6.QtCore import QObject, Slot, QUrl, Property, Signal, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtNetwork import QLocalSocket


class Desktop(QObject):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self._windows = []
        self._connected = False
        self.epoch = None
        self.revision = -1
        self.sequence = 0
        self.pending = {}
        self.buffer = bytearray()
        self.token = os.environ.pop("LUMA_CONTROL_TOKEN")
        self.socket = QLocalSocket(self)
        self.socket.connected.connect(self.hello)
        self.socket.readyRead.connect(self.receive)
        self.socket.disconnected.connect(self.disconnected)
        self.socket.connectToServer(str(Path(os.environ["XDG_RUNTIME_DIR"]) / "control.sock"))

    @Property("QVariantList", notify=changed)
    def windows(self):
        return self._windows

    @Property(bool, notify=changed)
    def connected(self):
        return self._connected

    def command(self, name, **values):
        self.sequence += 1
        request = dict(command=name, id=self.sequence, epoch=self.epoch, **values)
        self.pending[self.sequence] = name
        self.socket.write((json.dumps(request) + "\n").encode())

    def hello(self):
        self.command("hello", version=1, token=self.token)

    def receive(self):
        self.buffer.extend(bytes(self.socket.readAll()))
        if len(self.buffer) > 65536:
            self.socket.abort()
            return
        while b"\n" in self.buffer:
            line, _, self.buffer = self.buffer.partition(b"\n")
            try:
                message = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                self.socket.abort()
                return
            if message.get("event") == "reply":
                command = self.pending.pop(message.get("id"), None)
                if command == "hello" and message.get("status") == "accepted":
                    self.epoch = message["epoch"]
                    self.command("subscribe")
                    self.command("register_shell")
                elif message.get("status") == "rejected":
                    print("Control request rejected:", command, message.get("reason"), flush=True)
            elif message.get("event") == "snapshot" and message.get("epoch") == self.epoch:
                if message["revision"] < self.revision:
                    continue
                self.revision = message["revision"]
                self._windows = [w for w in message["state"]["windows"]
                                 if w["role"] == "application" and w.get("mapped", True)]
                self._connected = True
                self.changed.emit()
                if os.environ.get("LUMA_SHELL_STATE_LOG"):
                    destination = Path(os.environ["LUMA_SHELL_STATE_LOG"])
                    temporary = destination.with_suffix(".tmp")
                    temporary.write_text(json.dumps(message))
                    temporary.replace(destination)

    def disconnected(self):
        self._connected = False
        self._windows = []
        self.epoch = None
        self.revision = -1
        self.pending.clear()
        self.buffer.clear()
        self.changed.emit()
        QTimer.singleShot(500, lambda: self.socket.connectToServer(str(Path(os.environ["XDG_RUNTIME_DIR"]) / "control.sock")))

    @Slot(int)
    def activate(self, window_id):
        if self._connected:
            self.command("activate", window=window_id)


class Probe(QObject):
    def __init__(self):
        super().__init__()
        self.text = self.preedit_text = ''
        self.focused = False
        self.selection_start = self.selection_end = 0

    def record_ime(self):
        if os.environ.get('LUMA_IME_STATE_LOG'):
            destination = Path(os.environ['LUMA_IME_STATE_LOG'])
            temporary = destination.with_suffix('.tmp')
            temporary.write_text(json.dumps({'text':self.text, 'preedit':self.preedit_text,
                                             'focused': self.focused,
                                             'selection': [self.selection_start, self.selection_end]}, ensure_ascii=False))
            temporary.replace(destination)

    @Slot(str)
    def preedit(self, text):
        self.preedit_text = text
        self.record_ime()

    @Slot(int, int)
    def selection(self, start, end):
        self.selection_start, self.selection_end = start, end
        self.record_ime()

    @Slot(bool)
    def focus(self, focused):
        self.focused = focused
        self.record_ime()

    @Slot(str)
    def record(self, text):
        # This is the dedicated input fixture, never ordinary application content.
        if os.environ.get("LUMA_TEST_INPUT_LOG"):
            Path(os.environ["LUMA_TEST_INPUT_LOG"]).write_text(text)
        self.text = text
        self.record_ime()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    app = QGuiApplication(sys.argv)
    app.setDesktopFileName("org.luma.Probe" if args.demo else "org.luma.Shell")
    app.setApplicationName("Luma Notes" if args.demo else "Luma")
    engine = QQmlApplicationEngine()
    probe = Probe()
    engine.rootContext().setContextProperty("probe", probe)
    desktop = None if args.demo else Desktop()
    if desktop:
        engine.rootContext().setContextProperty("desktop", desktop)
    engine.load(QUrl.fromLocalFile(str(Path(__file__).with_name("Probe.qml" if args.demo else "Shell.qml"))))
    if not engine.rootObjects():
        return 1
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
