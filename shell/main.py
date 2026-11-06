"""Independent Qt Quick process; Wayland owns all native surfaces and input."""
import argparse
import json
import os
from pathlib import Path
import sys

from PySide6.QtCore import QAbstractListModel, QModelIndex, QObject, Slot, QUrl, Property, Signal, QTimer, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtNetwork import QLocalSocket


class WindowModel(QAbstractListModel):
    """Keep delegate identity and creation order while live window data changes."""
    WindowRole = int(Qt.UserRole) + 1

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = []

    def roleNames(self):
        return {self.WindowRole: b"windowInfo"}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index, role=Qt.DisplayRole):
        if role == self.WindowRole and index.isValid() and 0 <= index.row() < len(self.rows):
            return self.rows[index.row()]
        return None

    def update(self, windows):
        windows = sorted(windows, key=lambda w: w['id'])
        ids = {w['id'] for w in windows}
        for row in range(len(self.rows)-1, -1, -1):
            if self.rows[row]['id'] not in ids:
                self.beginRemoveRows(QModelIndex(), row, row)
                self.rows.pop(row)
                self.endRemoveRows()
        for row, window in enumerate(windows):
            if row == len(self.rows) or self.rows[row]['id'] != window['id']:
                self.beginInsertRows(QModelIndex(), row, row)
                self.rows.insert(row, window)
                self.endInsertRows()
            elif self.rows[row] != window:
                self.rows[row] = window
                self.dataChanged.emit(self.index(row), self.index(row), [self.WindowRole])


class ApplicationModel(WindowModel):
    def roleNames(self):
        return {self.WindowRole: b"applicationInfo"}


class Desktop(QObject):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self._applications = ApplicationModel(self)
        self._window_models = {}
        self._next_dock_id = 0
        self._connected = False
        self._registered = False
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

    @Property(QObject, constant=True)
    def applications(self):
        return self._applications

    @Property(bool, notify=changed)
    def ready(self):
        return self._connected and self._registered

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
                elif command == "register_shell" and message.get("status") == "accepted":
                    self._registered = True
                    self.changed.emit()
                elif message.get("status") == "rejected":
                    print("Control request rejected:", command, message.get("reason"), flush=True)
            elif message.get("event") == "snapshot" and message.get("epoch") == self.epoch:
                if message["revision"] < self.revision:
                    continue
                self.revision = message["revision"]
                self.update_applications(message["state"])
                self._connected = True
                self.changed.emit()
                if os.environ.get("LUMA_SHELL_STATE_LOG"):
                    destination = Path(os.environ["LUMA_SHELL_STATE_LOG"])
                    temporary = destination.with_suffix(".tmp")
                    diagnostic = dict(message, dock_applications=[
                        {key: value for key, value in row.items() if key != 'windowsModel'}
                        for row in self._applications.rows])
                    temporary.write_text(json.dumps(diagnostic))
                    temporary.replace(destination)

    def disconnected(self):
        self._connected = False
        self._registered = False
        self._applications.update([])
        for model in self._window_models.values():
            model.deleteLater()
        self._window_models.clear()
        self.epoch = None
        self.revision = -1
        self.pending.clear()
        self.buffer.clear()
        self.changed.emit()
        QTimer.singleShot(500, lambda: self.socket.connectToServer(str(Path(os.environ["XDG_RUNTIME_DIR"]) / "control.sock")))

    def update_applications(self, state):
        windows = {w['id']: w for w in state['windows'] if w['role'] == 'application' and w['mapped']}
        rows, used = [], set()
        # Preserve the button when a previously unregistered window acquires a
        # launch identity. Merging groups keeps the oldest overlapping button.
        for application in sorted(state['applications'], key=lambda a: min(a['window_ids'])):
            members = [windows[identity] for identity in application['mapped_window_ids'] if identity in windows]
            if not members:
                continue
            old = next((r for r in self._applications.rows if r['id'] not in used
                        and r['application_id'] == application['id']), None)
            if old is None:
                old = next((r for r in self._applications.rows if r['id'] not in used
                            and set(r['window_ids']).intersection(application['window_ids'])), None)
            if old:
                dock_id = old['id']
            else:
                self._next_dock_id += 1
                dock_id = self._next_dock_id
            used.add(dock_id)
            if dock_id not in self._window_models:
                self._window_models[dock_id] = WindowModel(self)
            self._window_models[dock_id].update(members)
            name = application['name'] if application['desktop_id'] else (members[0]['title'] or application['name'])
            rows.append(dict(application, id=dock_id, application_id=application['id'], name=name,
                             window_count=len(members), windowsModel=self._window_models[dock_id]))
        self._applications.update(rows)
        for identity in list(self._window_models):
            if identity not in used:
                self._window_models.pop(identity).deleteLater()

    @Slot(int)
    def activateApplication(self, application_id):
        if self._connected:
            self.command("activate_application", application=application_id)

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
