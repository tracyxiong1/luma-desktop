"""Watch the session's normalized wallpaper and import a user-selected image."""
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

from PySide6.QtCore import QObject, Property, QProcess, QTimer, QUrl, Signal, Slot

from application_content import current_identity
from preference_watch import PreferenceWatch
from profile_record import read_private_json, write_private_json
from wallpaper_import import MAX_BYTES

DEFAULT_FIT = 'fill'
FITS = (DEFAULT_FIT, 'fit', 'stretch')


class Wallpaper(QObject):
    changed = Signal()
    outputChanged = Signal()

    def __init__(self, parent, output, *, editable=False):
        super().__init__(parent)
        self._output = output
        name = output['name']
        filename = ('wallpaper.png' if name == 'winit' else
                    f'wallpaper-output-{hashlib.sha256(name.encode()).hexdigest()}.png')
        self.path = Path(os.environ['XDG_CONFIG_HOME'])/filename
        self.fit_path = self.path.with_suffix('.layout.json')
        self.editable = editable
        self.worker = self.candidate = None
        self.timed_out = False
        self.message_text = ''
        self.fit_message = ''
        self.fit = DEFAULT_FIT
        self.identity = None
        self.url = QUrl()
        self.watcher = PreferenceWatch(self, self.path, topic='Wallpaper')
        self.watcher.changed.connect(self.reload)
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
        return self.message_text or self.fit_message

    @Property(str, notify=changed)
    def imageFit(self):
        return self.fit

    @Property('QVariantMap', notify=outputChanged)
    def output(self):
        return self._output

    @Property(str, constant=True)
    def name(self):
        return self._output['name']

    def update_output(self, output):
        if output != self._output:
            self._output = output
            self.outputChanged.emit()

    def reload(self):
        identity = None
        try:
            info = self.path.lstat()
            # An atomic replacement can unlink the old inode during lookup.
            # Recheck once. If that also races, keep the current image
            # until the directory notification for the pending change.
            if info.st_nlink == 0:
                info = self.path.lstat()
                if info.st_nlink == 0:
                    return
            if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                    and 0 < info.st_size <= MAX_BYTES):
                identity = current_identity(info)
        except OSError:
            pass
        fit, message = self.read_fit()
        if (identity, fit, message) != (self.identity, self.fit, self.fit_message):
            self.identity = identity
            self.fit, self.fit_message = fit, message
            self.url = QUrl.fromLocalFile(str(self.path)) if identity else QUrl()
            if identity:
                self.url.setQuery('revision=' + '-'.join(str(identity[index]) for index in (1, 4, 5)))
            self.changed.emit()

    def read_fit(self):
        try:
            value = read_private_json(self.fit_path, 256)
            if (not isinstance(value, dict) or type(value.get('version')) is not int
                    or value['version'] != 1 or value.get('fit') not in FITS):
                raise ValueError('Invalid wallpaper layout')
            return value['fit'], ''
        except FileNotFoundError:
            return DEFAULT_FIT, ''
        except (OSError, ValueError):
            return self.fit, 'The wallpaper scaling preference could not be read.'

    @Slot(str)
    def setImageFit(self, fit):
        if not self.editable or self.busy or not self.configured or fit not in FITS:
            return
        if fit == self.fit and not self.fit_message:
            return
        self.message_text = ''
        try:
            write_private_json(self.fit_path, dict(version=1, fit=fit))
        except OSError:
            self.message_text = 'The wallpaper scaling preference could not be saved.'
            self.reload()
            self.changed.emit()
        else:
            self.watcher.published()
            self.reload()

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
                self.watcher.published()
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
            self.watcher.published()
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


class Wallpapers(QObject):
    """Keep the observer and import destination stable across output resizes."""

    changed = Signal()

    def __init__(self, parent, *, editable=False):
        super().__init__(parent)
        self.editable = editable
        self.outputs = {}
        self.entries = []

    @Property('QVariantList', notify=changed)
    def displays(self):
        return self.entries

    @Property(QUrl, constant=True)
    def homeFolder(self):
        return QUrl.fromLocalFile(str(Path.home()))

    @Slot(str, result=QObject)
    def get(self, name):
        return self.outputs.get(name)

    def update(self, outputs):
        names = {output['name'] for output in outputs}
        for name in self.outputs.keys() - names:
            removed = self.outputs.pop(name)
            removed.close()
            removed.deleteLater()
        entries = []
        for output in outputs:
            name = output['name']
            if name in self.outputs:
                self.outputs[name].update_output(output)
            else:
                self.outputs[name] = Wallpaper(self, output, editable=self.editable)
            label = 'Primary display' if output.get('primary') else 'Secondary display'
            entries.append(dict(name=name, label=label))
        if entries != self.entries:
            self.entries = entries
            self.changed.emit()

    def close(self):
        for output in self.outputs.values():
            output.close()
