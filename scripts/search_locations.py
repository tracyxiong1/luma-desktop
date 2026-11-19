"""Versioned search scope shared by System Settings and the Launcher."""
import fcntl
import json
import os
from pathlib import Path
import stat

from PySide6.QtCore import QFileSystemWatcher, QIODevice, QObject, Property, QSaveFile, Signal, Slot


LOCATIONS = ('desktop', 'documents', 'downloads')
READ_ERROR = 'Search locations could not be read. Choose which folders to include.'
WRITE_ERROR = 'Search locations could not be saved. Please try again.'


def read_locations(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return LOCATIONS
    with os.fdopen(fd, 'rb') as settings:
        metadata = os.fstat(settings.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 1024:
            raise ValueError('Invalid search settings file')
        value = json.loads(settings.read(1025))
    if (not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] != 1
            or not isinstance(keys := value.get('locations'), list) or len(keys) > len(LOCATIONS)
            or any(key not in LOCATIONS for key in keys) or len(set(keys)) != len(keys)):
        raise ValueError('Invalid search settings')
    return tuple(key for key in LOCATIONS if key in keys)


class SearchLocations(QObject):
    changed = Signal()

    def __init__(self, parent, *, editable=False):
        super().__init__(parent)
        self.path = Path(os.environ['XDG_CONFIG_HOME'])/'file-search.json'
        self.editable = editable
        self.enabled = ()
        self.error = ''
        self.watcher = QFileSystemWatcher([str(self.path.parent)], self)
        self.watcher.directoryChanged.connect(self.reload)
        self.watcher.fileChanged.connect(self.reload)
        self.reload()

    @Property('QStringList', notify=changed)
    def enabledLocations(self):
        return list(self.enabled)

    @Property(str, notify=changed)
    def message(self):
        return self.error

    def publish(self, enabled, error=''):
        if (enabled, error) != (self.enabled, self.error):
            self.enabled, self.error = enabled, error
            self.changed.emit()

    def reload(self):
        path = str(self.path)
        try:
            if path not in self.watcher.files() and stat.S_ISREG(self.path.lstat().st_mode):
                self.watcher.addPath(path)
        except OSError:
            pass
        try:
            enabled = read_locations(self.path)
        except (OSError, ValueError):
            self.publish((), READ_ERROR)
        else:
            self.publish(enabled)

    @Slot(str, bool)
    def setIncluded(self, location, included):
        if not self.editable or location not in LOCATIONS:
            return
        try:
            lock = os.open(self.path.with_suffix('.lock'),
                           os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(lock, 'rb+') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    selected = read_locations(self.path)
                except ValueError:
                    selected = ()
                enabled = [key for key in LOCATIONS if (included if key == location else key in selected)]
                data = (json.dumps(dict(version=1, locations=enabled))+'\n').encode()
                output = QSaveFile(str(self.path))
                if not (output.open(QIODevice.WriteOnly) and output.write(data) == len(data) and output.commit()):
                    raise OSError('Could not save search locations')
        except OSError:
            self.publish(self.enabled, WRITE_ERROR)
        else:
            self.reload()
