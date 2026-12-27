"""Check control and catalog reconnects and launch expiry without polling an idle desktop."""
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shell'))
from main import ApplicationDirectory, Desktop
from PySide6.QtCore import QCoreApplication, QObject, QTimer
from PySide6.QtNetwork import QLocalServer
from PySide6.QtTest import QTest


def check_control(runtime):
    class Client(QObject):
        connect_control = Desktop.connect_control
        command = Desktop.command
        hello = Desktop.hello

        def receive(self):
            raise AssertionError('Unexpected reply before the test server sends one')

        disconnected = Desktop.disconnected

        def clear_control_state(self):
            self.pending.clear()

    client = Client()
    client.token, client.epoch, client.sequence = 'test', None, 0
    client.pending, client._retiring = {}, False
    Desktop.start_control(client)
    # Absence at the first connect and the first retry must both be recoverable.
    assert client._control_retry.isActive()
    QTest.qWait(650)
    assert client._control_retry.isActive() and not client.pending
    endpoint = str(runtime / 'control.sock')
    for attempt in (1, 2):
        server = QLocalServer()
        assert server.listen(endpoint), server.errorString()
        for _ in range(100):
            QTest.qWait(20)
            if server.hasPendingConnections():
                break
        peer = server.nextPendingConnection()
        assert peer and not client._control_retry.isActive()
        QTest.qWait(650)
        assert json.loads(bytes(peer.readAll()))['command'] == 'hello'
        assert client.pending == {attempt: 'hello'} and client.epoch is None
        assert not server.hasPendingConnections() and not client._control_retry.isActive()
        client._retiring = attempt == 2
        server.close()
        peer.abort()
        if not client._retiring:
            # A stale socket refuses the first retry after disconnection.
            with socket.socket(socket.AF_UNIX) as stale:
                stale.bind(endpoint)
                QTest.qWait(650)
                assert client._control_retry.isActive() and not client.pending
            Path(endpoint).unlink()
    QTest.qWait(650)
    assert not client.pending and not client._control_retry.isActive()


def check_catalog(runtime):
    directory = ApplicationDirectory('test')
    assert directory.timer.isActive()
    server = QLocalServer()
    assert server.listen(str(runtime / 'applications.sock')), server.errorString()
    for _ in range(2):
        for attempt in range(100):
            QTest.qWait(20)
            if server.hasPendingConnections():
                break
        peer = server.nextPendingConnection()
        assert peer and not directory.timer.isActive()
        QTest.qWait(50)
        assert json.loads(bytes(peer.readAll()))['command'] == 'hello'
        peer.abort()
        QTest.qWait(50)
        assert directory.timer.isActive()
    server.close()


def check_expiry():
    timer = QTimer()
    timer.setInterval(500)
    actions = SimpleNamespace(presses={'a': 1}, preparing={}, expire=lambda: [])
    desktop = SimpleNamespace(_launch_timer=timer, _launch_actions=actions)
    Desktop.watch_launch_expiry(desktop)
    original = timer.timerId()
    assert timer.isActive()
    Desktop.expire_launches(desktop)
    actions.presses.clear()
    actions.preparing['a'] = 1
    Desktop.watch_launch_expiry(desktop)
    Desktop.expire_launches(desktop)
    assert timer.timerId() == original
    actions.preparing.clear()
    Desktop.expire_launches(desktop)
    assert not timer.isActive()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as runtime:
        os.environ['XDG_RUNTIME_DIR'] = runtime
        app = QCoreApplication([])
        check_control(Path(runtime))
        check_catalog(Path(runtime))
        check_expiry()
        print('PASS control and catalog reconnect and launch expiry timers')
