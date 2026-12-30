"""Luma application for explicit device pairing and transfers."""
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))

from appearance import Appearance
from dialog_translations import DialogTranslator
from PySide6.QtCore import QObject, Property, QProcess, QProcessEnvironment, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine


WORKER = Path(__file__).with_name('worker.py')
MESSAGES = {
    'create': 'Device identity created.',
    'export': 'Public key saved.',
    'pair': 'Device paired.',
    'forget': 'Device unpaired.',
    'send_text': 'Encrypted text transfer saved.',
    'send_file': 'Encrypted file transfer saved.',
    'save_file': 'Received file saved.',
}


class Transfer(QObject):
    changed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.device = ''
        self.peers = []
        self.reviewed = {}
        self.source = ''
        self.received = ''
        self.message = ''
        self.worker = None
        self.watchdog = QTimer(self)
        self.watchdog.setSingleShot(True)
        self.watchdog.setInterval(25000)
        self.watchdog.timeout.connect(self.timeout)

    @Property('QVariantMap', notify=changed)
    def state(self):
        return dict(identity=self.device, peers=self.peers, offer=self.reviewed, received=self.received,
                    status=self.message, busy=self.worker is not None)

    @Property(QUrl, constant=True)
    def home(self):
        return QUrl.fromLocalFile(os.environ['HOME'])

    def update(self, message):
        self.message = message
        self.changed.emit()

    def clear_offer(self):
        self.reviewed, self.source, self.received = {}, '', ''

    @Slot(str, 'QVariantMap')
    def run(self, action, options):
        if self.worker is not None:
            return
        options = dict(options)
        for key in ('path', 'output'):
            if key not in options:
                continue
            url = QUrl(options[key])
            if not url.isLocalFile():
                self.update('Choose a local file or folder.')
                return
            options[key] = url.toLocalFile()
        if 'fingerprint' in options:
            options['fingerprint'] = ''.join(options['fingerprint'].split()).upper()
        if action in ('review', 'forget'):
            self.clear_offer()
        if action in ('read_text', 'save_file'):
            if not self.reviewed:
                return
            options.update(path=self.source, digest=self.reviewed['digest'])
        request = json.dumps(dict(options, action=action)).encode()
        if len(request) > 220000:
            self.update('The selected text is too large.')
            return
        process = QProcess(self)
        environment = QProcessEnvironment()
        environment.insert('XDG_STATE_HOME', os.environ['XDG_STATE_HOME'])
        environment.insert('LC_ALL', 'C.UTF-8')
        process.setProcessEnvironment(environment)
        process.setWorkingDirectory('/')
        process.setStandardErrorFile(QProcess.nullDevice())
        process.started.connect(lambda: self.write_request(process, request))
        process.finished.connect(lambda code, _status: self.finished(process, action, options, code))
        process.errorOccurred.connect(lambda error: self.failed(process, action, options, error))
        self.worker = process
        self.update('Working…')
        process.start('/usr/bin/python3', ['-IB', str(WORKER)])
        self.watchdog.start()

    @staticmethod
    def write_request(process, request):
        process.write(request)
        process.closeWriteChannel()

    def failed(self, process, action, options, error):
        if error == QProcess.FailedToStart:
            self.finished(process, action, options, -1)

    def finished(self, process, action, options, code):
        process.deleteLater()
        if self.worker is not process:
            return
        self.worker = None
        self.watchdog.stop()
        try:
            if code != 0:
                raise ValueError
            response = json.loads(bytes(process.readAllStandardOutput()))
            if not response['ok']:
                self.update(response['error'])
                return
            self.device = response['identity']
            self.peers = response['peers']
            if action == 'review':
                self.reviewed, self.source = response['offer'], options['path']
            elif action == 'read_text':
                self.received = response['text']
            self.update(MESSAGES.get(action, ''))
        except (KeyError, TypeError, ValueError):
            self.update('The transfer process did not finish.')

    def timeout(self):
        if self.worker is not None:
            process, self.worker = self.worker, None
            process.terminate()
            QTimer.singleShot(1500, lambda: self.kill_if_running(process))
            self.update('The transfer process timed out.')

    @staticmethod
    def kill_if_running(process):
        from shiboken6 import isValid
        if isValid(process) and process.state() != QProcess.NotRunning:
            process.kill()

    @Slot()
    def copyReceived(self):
        if self.received and not self.worker and QGuiApplication.focusWindow() is not None:
            QGuiApplication.clipboard().setText(self.received)
            self.update('Text copied to the clipboard.')

    @Slot(result=QUrl)
    def suggestedDestination(self):
        if self.reviewed.get('kind') != 'file':
            return QUrl()
        return QUrl.fromLocalFile(str(Path(os.environ['HOME'])/self.reviewed['name']))


def main():
    # Luma draws the title bar and resize frame inside the window.
    os.environ["QT_WAYLAND_DISABLE_WINDOWDECORATION"] = "1"
    app = QGuiApplication(sys.argv)
    app.setApplicationName('Luma Transfer')
    app.setDesktopFileName('org.luma.Continuity')
    engine = QQmlApplicationEngine()
    transfer = Transfer(app)
    engine.rootContext().setContextProperty('transfer', transfer)
    Appearance(app, translator=DialogTranslator, display_name=('Continuity', 'Luma Transfer')).bind_engine(engine)
    engine.load(QUrl.fromLocalFile(str(Path(__file__).with_name('Continuity.qml'))))
    if not engine.rootObjects():
        return 1
    transfer.run('status', {})
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
