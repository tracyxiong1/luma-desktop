"""Watch the session's normalized wallpaper and import a user-selected image."""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

from PySide6.QtCore import QFileSystemWatcher, QObject, Property, QProcess, QTimer, QUrl, Signal, Slot

from application_content import current_identity
from wallpaper_import import MAX_BYTES


class Wallpaper(QObject):
    changed = Signal()

    def __init__(self, parent, *, editable=False):
        super().__init__(parent)
        self.path = Path(os.environ['XDG_CONFIG_HOME'])/'wallpaper.png'
        self.editable = editable
        self.worker = self.candidate = None
        self.timed_out = False
        self.message_text = ''
        self.identity = None
        self.url = QUrl()
        self.watcher = QFileSystemWatcher([str(self.path.parent)], self)
        self.watcher.directoryChanged.connect(self.reload)
        self.timer = QTimer(self, interval=12000, singleShot=True)
        self.timer.timeout.connect(self.timeout)
        self.reload()

    @Property(QUrl, notify=changed)
    def source(self):
        return self.url

    @Property(bool, notify=changed)
    def configured(self):
        return not self.url.isEmpty()

    @Property(bool, notify=changed)
    def busy(self):
        return self.worker is not None

    @Property(str, notify=changed)
    def message(self):
        return self.message_text

    @Property(QUrl, constant=True)
    def homeFolder(self):
        return QUrl.fromLocalFile(str(Path.home()))

    def reload(self):
        identity = None
        try:
            info = self.path.lstat()
            if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                    and 0 < info.st_size <= MAX_BYTES):
                identity = current_identity(info)
        except OSError:
            pass
        if identity != self.identity:
            self.identity = identity
            self.url = QUrl.fromLocalFile(str(self.path)) if identity else QUrl()
            if identity:
                self.url.setQuery('revision=' + '-'.join(str(identity[index]) for index in (1, 4, 5)))
            self.changed.emit()

    @Slot(QUrl)
    def choose(self, url):
        if not self.editable or self.busy or not url.isLocalFile() or not Path(url.toLocalFile()).is_absolute():
            return
        try:
            fd, name = tempfile.mkstemp(prefix='.wallpaper-', suffix='.png', dir=self.path.parent)
            os.close(fd)
        except OSError:
            self.message_text = 'Could not prepare the wallpaper import.'
            self.changed.emit()
            return
        self.candidate = Path(name)
        self.message_text = ''
        self.timed_out = False
        worker = QProcess(self)
        self.worker = worker
        worker.finished.connect(lambda code, status: self.finish(worker, code == 0 and status == QProcess.NormalExit))
        worker.errorOccurred.connect(lambda error: self.finish(worker, False) if error == QProcess.FailedToStart else None)
        self.timer.start()
        self.changed.emit()
        worker.start(sys.executable, [str(Path(__file__).with_name('wallpaper_import.py')),
                                     str(os.getpid()), url.toLocalFile(), name])

    def timeout(self):
        if self.worker is not None:
            self.timed_out = True
            self.worker.kill()

    def sync_directory(self):
        fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def finish(self, worker, delivered):
        if worker is not self.worker:
            return
        self.timer.stop()
        self.worker = None
        candidate, self.candidate = self.candidate, None
        try:
            response = json.loads(bytes(worker.readAllStandardOutput())) if delivered else {}
            if response.get('ok') is not True:
                fallback = 'The wallpaper import timed out.' if self.timed_out else 'The image could not be imported.'
                self.message_text = response.get('message', fallback)
            else:
                candidate.replace(self.path)
                self.sync_directory()
                self.message_text = ''
        except (OSError, ValueError, AttributeError):
            self.message_text = 'The wallpaper could not be saved.'
        finally:
            self.cleanup(candidate)
            worker.deleteLater()
        self.reload()
        self.changed.emit()

    @staticmethod
    def cleanup(path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    @Slot()
    def clear(self):
        if not self.editable or self.busy:
            return
        try:
            self.path.unlink(missing_ok=True)
            self.sync_directory()
            self.message_text = ''
        except OSError:
            self.message_text = 'The wallpaper could not be cleared.'
        self.reload()
        self.changed.emit()

    def close(self):
        self.timer.stop()
        worker, self.worker = self.worker, None
        if worker is not None:
            worker.kill()
            worker.waitForFinished(1000)
            self.cleanup(self.candidate)
            self.candidate = None
