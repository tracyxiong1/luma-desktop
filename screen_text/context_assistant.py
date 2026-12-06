"""An ephemeral context session with sources that can be independently withdrawn."""
import os
from pathlib import Path

from PySide6.QtCore import QObject, Property, QProcess, QProcessEnvironment, QTimer, QUrl, Signal, Slot

from assistant_search import find_passages
from assistant_source import MAX_SOURCE_BYTES, decode_text
from automation_draft import send_draft


MAX_SOURCES = 4
MAX_QUESTION = 240


class ContextAssistant(QObject):
    changed = Signal()

    def __init__(self, reader, parent):
        super().__init__(parent)
        self.reader = reader
        self.reader.changed.connect(self.sync_capture)
        self.capture_available = reader.path.is_socket()
        self.capture_label = 'Screen selection'
        self.entries = []
        self.sequence = 0
        self.matches = []
        self.feedback = ''
        self.worker = None
        self.watchdog = QTimer(self, interval=3500, singleShot=True)
        self.watchdog.timeout.connect(self.import_timed_out)

    @Property(bool, constant=True)
    def captureAvailable(self):
        return self.capture_available

    @Property(QUrl, constant=True)
    def home(self):
        return QUrl.fromLocalFile(str(Path.home()))

    @Property('QVariantList', notify=changed)
    def sources(self):
        return [{key: entry[key] for key in ('id', 'label', 'kind', 'included')} for entry in self.entries]

    @Property('QVariantList', notify=changed)
    def results(self):
        return self.matches

    @Property(str, notify=changed)
    def message(self):
        return self.feedback

    @Property(bool, notify=changed)
    def canAdd(self):
        return len(self.entries) < MAX_SOURCES and self.worker is None and not self.reader.waiting

    @Property(bool, notify=changed)
    def canCapture(self):
        return self.capture_available and (self.canAdd or (
            self.lease_source() is not None and self.worker is None and not self.reader.waiting))

    def lease_source(self):
        return next((entry for entry in self.entries if entry['leased']), None)

    def update(self, message=''):
        self.matches = []
        self.feedback = message
        self.changed.emit()

    def add(self, label, kind, text, *, leased=False):
        if len(self.entries) >= MAX_SOURCES:
            self.update('Remove a source before adding another.')
            return
        self.sequence += 1
        if any(entry['label'] == label for entry in self.entries):
            label = f'{label} ({self.sequence})'
        self.entries.append(dict(id=self.sequence, label=label, kind=kind,
                                 text=text, included=True, leased=leased))
        self.update()

    @Slot(bool)
    def capture(self, window):
        if not self.canCapture:
            return
        self.capture_label = 'Window selection' if window else 'Screen selection'
        if window:
            self.reader.readWindow()
        else:
            self.reader.readScreen()

    def sync_capture(self):
        existing = self.lease_source()
        if self.reader.text:
            if existing is None:
                self.add(self.capture_label, 'Live capture', self.reader.text, leased=True)
            return
        if existing is not None:
            self.entries.remove(existing)
        # A timeout, lock or closed source clears derived data in the same UI event.
        self.update(self.reader.message if self.reader.status != 'idle' else '')

    @Slot(str)
    def addPasted(self, value):
        if not self.canAdd:
            return
        try:
            text = decode_text(value.encode('utf-8'))
        except ValueError as error:
            self.update(str(error))
            return
        self.add(f'Pasted text {self.sequence+1}', 'Pasted text', text)

    @Slot(QUrl)
    def importFile(self, url):
        if not self.canAdd or not url.isLocalFile():
            return
        path = Path(url.toLocalFile())
        if path.suffix.lower() not in ('.txt', '.md'):
            self.update('Choose a .txt or .md file.')
            return
        process = QProcess(self)
        self.worker = process
        environment = QProcessEnvironment()
        environment.insert('LANG', 'C.UTF-8')
        process.setProcessEnvironment(environment)
        process.setWorkingDirectory('/')
        process.setStandardErrorFile(os.devnull)
        process.finished.connect(lambda code, _status: self.import_finished(process, path.name, code))
        process.errorOccurred.connect(lambda error: self.import_error(process, error))
        self.update('Reading selected file…')
        process.start('/usr/bin/python3', ['-IB', str(Path(__file__).with_name('assistant_source.py')),
                                           str(os.getpid()), str(path)])
        self.watchdog.start()

    def import_error(self, process, error):
        if error == QProcess.FailedToStart:
            self.import_finished(process, '', 1)

    def import_finished(self, process, name, code):
        data = bytes(process.readAllStandardOutput())
        process.deleteLater()
        if process is not self.worker:
            return
        self.worker = None
        self.watchdog.stop()
        try:
            if code:
                raise ValueError
            text = decode_text(data)
        except ValueError:
            self.update('Could not read the selected UTF-8 file of up to 64 KiB.')
            return
        self.add(name, 'Local file', text)

    def stop_import(self):
        process, self.worker = self.worker, None
        self.watchdog.stop()
        if process is not None:
            process.kill()

    def import_timed_out(self):
        self.stop_import()
        self.update('Reading the selected file timed out.')

    @Slot(int, bool)
    def include(self, identifier, included):
        for entry in self.entries:
            if entry['id'] == identifier and entry['included'] != included:
                entry['included'] = included
                self.update()
                return

    @Slot(int)
    def remove(self, identifier):
        for entry in self.entries:
            if entry['id'] != identifier:
                continue
            self.entries.remove(entry)
            if entry['leased']:
                self.reader.clear()
            else:
                self.update()
            return

    @Slot()
    def invalidateAnswer(self):
        if self.matches:
            self.update()

    @Slot(str)
    def ask(self, question):
        if self.reader.waiting:
            return
        if not question.strip() or len(question) > MAX_QUESTION:
            self.update('Enter a question of up to 240 characters.')
            return
        if not any(entry['included'] for entry in self.entries):
            self.update('Include a source before asking a question.')
            return
        self.matches = find_passages(self.entries, question)
        self.feedback = '' if self.matches else 'No matching passages in the included sources.'
        self.changed.emit()

    @Slot(str)
    def sendPlan(self, instructions):
        try:
            send_draft(instructions)
            self.feedback = 'Draft sent. Open Launcher and choose Review assistant draft.'
        except ValueError as error:
            self.feedback = str(error)
        except OSError:
            self.feedback = 'Could not send the plan draft to Launcher.'
        self.changed.emit()

    @Slot()
    def close(self):
        self.stop_import()
        self.entries.clear()
        self.reader.clear()
