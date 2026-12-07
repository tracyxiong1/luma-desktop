"""Keep the profile's Files favorites in sync across application instances."""
import fcntl
import os

from PySide6.QtCore import QFileSystemWatcher, QObject, QTimer, Signal

from profile_record import read_private_json, write_private_json
from tab_session import MAX_PATH_BYTES


MAX_FAVORITES = 32
MAX_RECORD_BYTES = MAX_FAVORITES * (6 * MAX_PATH_BYTES + 4) + 128
READ_ERROR = 'Saved favorites could not be read.'


def valid_path(path):
    return (isinstance(path, str) and os.path.isabs(path) and path == os.path.abspath(path)
            and '\0' not in path and len(os.fsencode(path)) < MAX_PATH_BYTES)


class Favorites(QObject):
    changed = Signal()

    def __init__(self, path, parent=None):
        super().__init__(parent)
        self.path = path
        self.paths = ()
        self.warning = ''
        self.watcher = QFileSystemWatcher(self)
        self.reload_timer = QTimer(self, singleShot=True, interval=50)
        self.reload_timer.timeout.connect(self.reload)
        self.watcher.fileChanged.connect(self.schedule_reload)
        self.watcher.directoryChanged.connect(self.schedule_reload)
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            self.warning = 'The favorites folder could not be opened.'
        else:
            self.watcher.addPath(str(path.parent))
            self.reload()

    def schedule_reload(self, _path):
        if not self.reload_timer.isActive():
            self.reload_timer.start()

    def read(self):
        try:
            record = read_private_json(self.path, MAX_RECORD_BYTES)
        except FileNotFoundError:
            return ()
        if (not isinstance(record, dict) or set(record) != {'version', 'paths'}
                or type(record['version']) is not int or record['version'] != 1):
            raise ValueError('Invalid Files favorites record')
        paths = record['paths']
        if (not isinstance(paths, list) or len(paths) > MAX_FAVORITES
                or not all(valid_path(path) for path in paths) or len(set(paths)) != len(paths)):
            raise ValueError('Invalid Files favorites paths')
        return tuple(paths)

    def reload(self):
        filename = str(self.path)
        if filename not in self.watcher.files() and self.path.is_file():
            self.watcher.addPath(filename)
        try:
            self.publish(self.read())
        except (OSError, ValueError, RecursionError):
            self.publish(self.paths, READ_ERROR)

    def publish(self, paths, warning=''):
        if paths != self.paths or warning != self.warning:
            self.paths, self.warning = paths, warning
            self.changed.emit()

    def set_favorite(self, path, present):
        if not valid_path(path):
            return 'This folder path cannot be saved as a favorite.'

        def change(paths):
            if present and path not in paths:
                if len(paths) >= MAX_FAVORITES:
                    return paths, f'You can save up to {MAX_FAVORITES} favorite folders.'
                return (*paths, path), ''
            if not present and path in paths:
                return tuple(entry for entry in paths if entry != path), ''
            return paths, ''

        return self.edit(change)

    def move_favorite(self, path, neighbor, step):
        def move(paths):
            if path in paths:
                index = paths.index(path)
                destination = index + step
                if 0 <= destination < len(paths) and paths[destination] == neighbor:
                    ordered = list(paths)
                    ordered[index], ordered[destination] = ordered[destination], ordered[index]
                    return tuple(ordered), ''
            return paths, 'The favorites order changed. Please try again.'

        return self.edit(move)

    def move_before(self, path, before, expected):
        def move(paths):
            if paths != expected:
                return paths, 'The favorites order changed. Please try again.'
            if before == path:
                return paths, ''
            ordered = list(paths)
            ordered.remove(path)
            destination = ordered.index(before) if before is not None else len(ordered)
            ordered.insert(destination, path)
            return tuple(ordered), ''

        return self.edit(move)

    def edit(self, change):
        flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
        try:
            with os.fdopen(os.open(self.path.with_suffix('.lock'), flags, 0o600), 'rb+') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    paths = self.read()
                except (OSError, ValueError, RecursionError):
                    return READ_ERROR
                updated, warning = change(paths)
                if updated != paths:
                    write_private_json(self.path, dict(version=1, paths=updated))
        except BlockingIOError:
            return 'Favorites are being updated. Please try again.'
        except OSError:
            return 'Favorites could not be saved.'
        self.publish(updated)
        return warning
