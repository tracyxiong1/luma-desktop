"""Run the file index only while its Launcher mode is open."""
import hashlib
import json
import os
from pathlib import Path
import sys

from PySide6.QtCore import QObject, QProcess, QStandardPaths, QTimer, Signal

from application_icons import icon_url
from search_locations import SearchLocations
from search_preferences import LOCATIONS


WORKER = Path(__file__).resolve().parents[1]/'scripts/file_search_worker.py'
ICONS = {folder: icon_url(str(WORKER.parents[1]/'ui/icons'/name))
         for folder, name in ((False, 'document.png'), (True, 'folder.png'))}
SOURCE_FIELDS = ('uri', 'identity', 'target_identity')
ROOTS = dict(zip(LOCATIONS, (QStandardPaths.DesktopLocation, QStandardPaths.DocumentsLocation,
                            QStandardPaths.DownloadLocation), strict=True))
MAX_MESSAGE = 4 * 1024 * 1024


class FileSearch(QObject):
    changed = Signal()
    scopeReduced = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.query = None
        self.contents = False
        self.request = 0
        self.process = None
        self.stopping = False
        self.deadline = QTimer(self, singleShot=True, interval=8000)
        self.deadline.timeout.connect(self.failed)
        self.rows, self.sources = {}, {}
        self.press = None
        self.busy = self.limited = self.error = False
        self.cache_hits = 0
        self.cache_saved = False
        self.locations = SearchLocations(self)
        self.active_locations = self.locations.enabled
        self.locations.changed.connect(self.locations_changed)

    @property
    def message(self):
        return self.feedback(lambda message: message)

    def feedback(self, translate):
        if self.locations.message:
            return translate('Search locations could not be read. Review System Settings → Search.')
        if not self.locations.enabled:
            return translate('Choose folders in System Settings → Search to search files.')
        if not self.query:
            if self.contents:
                return translate('Search plain text, PDF, Office and OpenDocument files.')
            return translate('Search filenames or type ?? to search document text.')
        if self.error:
            return translate('File search is unavailable. Close and reopen the Launcher to retry.')
        if self.busy:
            return translate('Searching document text…' if self.contents else 'Searching files…')
        count = len(self.rows)
        label = translate('%1 results' if count > 1 else '1 result' if count else 'No files found')
        return label.replace('%1', str(count)) + (' · ' + translate('Search limits reached') if self.limited else '')

    def search(self, query, *, contents=False):
        if query is not None:
            query = query.strip()[:512]
        if (query, contents) == (self.query, self.contents):
            return
        changed_mode = contents != self.contents
        self.query, self.contents = query, contents
        self.configure(restart=query is None or changed_mode)

    def locations_changed(self):
        removed = not set(self.active_locations).issubset(self.locations.enabled)
        self.active_locations = self.locations.enabled
        self.configure(restart=True)
        self.changed.emit()
        if removed:
            self.scopeReduced.emit()

    def configure(self, *, restart):
        self.request += 1
        self.clear()
        self.error = False
        self.deadline.stop()
        self.deadline.setInterval(22000 if self.contents else 8000)
        if restart:
            self.stop()
        if self.query is None or not self.locations.enabled:
            return
        if self.query and self.process is None:
            self.start()
        elif self.query and self.stopping:
            self.deadline.start()
        elif not self.stopping:
            self.send()

    def clear(self):
        self.rows, self.sources = {}, {}
        self.press = None
        self.busy = bool(self.query and self.locations.enabled)
        self.limited = False
        self.cache_hits = 0
        self.cache_saved = False

    def start(self):
        process = QProcess(self)
        process.setStandardErrorFile(QProcess.nullDevice())
        process.started.connect(self.send)
        process.readyReadStandardOutput.connect(lambda: self.receive(process))
        process.finished.connect(lambda *_: self.finished(process))
        process.errorOccurred.connect(
            lambda error: self.finished(process) if error == QProcess.FailedToStart else None)
        self.process = process
        self.deadline.start()
        roots = [QStandardPaths.writableLocation(ROOTS[key]) for key in self.locations.enabled]
        excluded = [QStandardPaths.writableLocation(location) for key, location in ROOTS.items()
                    if key not in self.locations.enabled]
        mode = 'contents' if self.contents else 'names'
        args = [str(WORKER), str(os.getpid()), str(Path.home()), mode, *roots, '--exclude', *excluded]
        if self.contents and self.locations.keepIndex:
            args += ['--cache-policy', json.dumps(self.locations.preference.document())]
        process.start(sys.executable, args)

    def send(self):
        process = self.process
        if (process is None or self.stopping or self.query is None
                or process.state() != QProcess.Running):
            return
        data = (json.dumps(dict(id=self.request, query=self.query), ensure_ascii=True)+'\n').encode()
        if process.bytesToWrite() > 65536 or process.write(data) != len(data):
            self.failed()
        elif self.query:
            self.deadline.start()

    def receive(self, process):
        if process is not self.process or self.stopping:
            process.readAllStandardOutput()
            return
        if process.bytesAvailable() > MAX_MESSAGE:
            self.failed()
            return
        while process.canReadLine():
            try:
                value = json.loads(bytes(process.readLine()))
                if value['id'] != self.request:
                    continue
                rows, sources = {}, {}
                for result in value['rows']:
                    source = {key: result[key] for key in SOURCE_FIELDS}
                    target = 'file:' + hashlib.sha256(source['uri'].encode()).hexdigest()
                    fingerprint = hashlib.sha256(json.dumps(source, sort_keys=True).encode()).hexdigest()
                    rows[target] = dict(id=target, desktop_id=target, file_result=target,
                                        entry_fingerprint=fingerprint, name=result['name'], detail=result['detail'],
                                        folder=result['folder'], icon_url=ICONS[result['folder']])
                    sources[target] = source
                self.rows, self.sources = rows, sources
                self.busy, self.limited = value['busy'], value['limited']
                self.cache_hits = value.get('cache_hits', 0)
                self.cache_saved = value.get('cache_saved', False)
                if self.busy and self.query:
                    self.deadline.start()
                else:
                    self.deadline.stop()
                self.changed.emit()
            except (KeyError, TypeError, ValueError):
                self.failed()
                return

    def failed(self):
        self.clear()
        self.busy, self.error = False, True
        self.deadline.stop()
        self.stop()
        self.changed.emit()

    def stop(self):
        if self.process is not None and not self.stopping:
            self.stopping = True
            self.process.kill()

    def finished(self, process):
        if process is not self.process:
            return
        stopped = self.stopping
        self.process, self.stopping = None, False
        process.deleteLater()
        if self.query is not None and not stopped:
            self.failed()
        elif self.query and self.locations.enabled and not self.error:
            self.start()
        else:
            self.changed.emit()

    def close(self):
        self.search(None)
        if self.process is not None:
            self.process.waitForFinished(1000)
