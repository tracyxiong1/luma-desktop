"""Save the navigation state of the managed Files window in a Luma profile."""
import json
import os
from pathlib import Path
import stat

from task_worker import save


MAX_TABS = 16
MAX_PATH_BYTES = 4096
MAX_RECORD_BYTES = 512 * 1024


def valid_path(path):
    if not isinstance(path, str) or not path.startswith('/') or '\0' in path:
        return False
    try:
        return len(os.fsencode(path)) < MAX_PATH_BYTES
    except UnicodeError:
        return False


class TabSession:
    def __init__(self, path, *, restore):
        self.path = Path(path)
        self.saved = None
        self.error = ''
        self.writable = True
        try:
            self.saved = self.load()
        except (OSError, ValueError, RecursionError):
            self.error = 'The saved Files tabs could not be read. The original record was kept.'
            self.writable = False
        self.restored = self.saved if restore else None

    def load(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError('Files tab record is not private')
            data = stream.read(MAX_RECORD_BYTES + 1)
        if len(data) > MAX_RECORD_BYTES:
            raise ValueError('Files tab record is too large')
        value = json.loads(data)
        if (not isinstance(value, dict) or set(value) != {'version', 'paths', 'active'}
                or type(value['version']) is not int or value['version'] != 1):
            raise ValueError('Unknown Files tab record format')
        paths, active = value['paths'], value['active']
        if (not isinstance(paths, list) or not 1 <= len(paths) <= MAX_TABS
                or not all(map(valid_path, paths)) or type(active) is not int or not 0 <= active < len(paths)):
            raise ValueError('Invalid Files tab state')
        return paths, active

    def update(self, paths, active):
        state = (paths, active)
        if not self.writable:
            return
        if state == self.saved:
            self.error = ''
            return
        if not all(map(valid_path, paths)):
            self.error = 'A folder path is too long to save the Files tabs.'
            return
        try:
            save(self.path, dict(version=1, paths=paths, active=active))
        except OSError:
            self.error = 'The Files tabs could not be saved.'
        else:
            self.saved = state
            self.error = ''
