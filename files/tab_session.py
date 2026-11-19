"""Save each managed Files window's tabs in the leased session profile."""
import os
from pathlib import Path
import re
import uuid

from PySide6.QtCore import QObject, Signal

from profile_record import read_private_json, write_private_json


MAX_TABS = 16
MAX_WINDOWS = 8
MAX_PATH_BYTES = 4096
MAX_RECORD_BYTES = MAX_WINDOWS * 512 * 1024
WINDOW_IDENTITY = re.compile('[0-9a-f]{32}')


def valid_path(path):
    if not isinstance(path, str) or not path.startswith('/') or '\0' in path:
        return False
    try:
        return len(os.fsencode(path)) < MAX_PATH_BYTES
    except UnicodeError:
        return False


def read_tabs(state):
    paths, active = state['paths'], state['active']
    if (not isinstance(paths, list) or not 1 <= len(paths) <= MAX_TABS
            or not all(map(valid_path, paths)) or type(active) is not int or not 0 <= active < len(paths)):
        raise ValueError('Invalid Files tab state')
    return paths, active


class TabSession(QObject):
    changed = Signal()

    def __init__(self, path, *, restore):
        super().__init__()
        self.path = Path(path)
        self.saved = {}
        self.saved_identities = {}
        self.error = ''
        self.writable = True
        self.unsaved = set()
        try:
            self.saved, self.saved_identities = self.load()
        except (OSError, ValueError, RecursionError):
            self.error = 'The saved Files tabs could not be read. The original record was kept.'
            self.writable = False
        self.windows = dict(self.saved) if restore else {}
        self.identities = dict(self.saved_identities) if restore else {}
        for slot in self.windows:
            self.identity(slot, legacy_primary=slot == 1)

    def load(self):
        try:
            value = read_private_json(self.path, MAX_RECORD_BYTES)
        except FileNotFoundError:
            return {}, {}
        version = value.get('version') if isinstance(value, dict) else None
        if type(version) is not int:
            raise ValueError('Unknown Files tab record format')
        if version == 1 and set(value) == {'version', 'paths', 'active'}:
            return {1: read_tabs(value)}, {1: ''}
        if version not in (2, 3) or set(value) != {'version', 'windows'}:
            raise ValueError('Unknown Files tab record format')
        windows = value['windows']
        if not isinstance(windows, list) or len(windows) > MAX_WINDOWS:
            raise ValueError('Invalid Files window list')
        result, identities = {}, {}
        fields = {'slot', 'paths', 'active'}
        if version == 3:
            fields.add('identity')
        for window in windows:
            if not isinstance(window, dict) or set(window) != fields:
                raise ValueError('Invalid Files window record')
            slot = window['slot']
            if type(slot) is not int or not 1 <= slot <= MAX_WINDOWS or slot in result:
                raise ValueError('Invalid Files window slot')
            identity = window.get('identity', '')
            if version == 3 and (not isinstance(identity, str)
                                 or not ((slot == 1 and identity == '') or WINDOW_IDENTITY.fullmatch(identity))):
                raise ValueError('Invalid Files window identity')
            if identity or slot == 1:
                identities[slot] = identity
            result[slot] = read_tabs(window)
        return result, identities

    def identity(self, slot, *, legacy_primary):
        if slot not in self.identities:
            self.identities[slot] = '' if legacy_primary else uuid.uuid4().hex
        return self.identities[slot]

    def report(self, error):
        if error != self.error:
            self.error = error
            self.changed.emit()

    def warning(self, slot):
        if slot in self.unsaved:
            return 'A folder path is too long to save the tabs for this Files window.'
        return self.error

    def update(self, slot, paths, active):
        if not self.writable:
            return
        if not all(map(valid_path, paths)):
            self.unsaved.add(slot)
            return
        self.unsaved.discard(slot)
        self.windows[slot] = (paths, active)
        self.save()

    def close(self, slot):
        self.unsaved.discard(slot)
        self.identities.pop(slot, None)
        if self.writable and slot in self.windows:
            del self.windows[slot]
            self.save()

    def save(self):
        identities = {slot: self.identities[slot] for slot in self.windows}
        if self.windows == self.saved and identities == self.saved_identities and not self.error:
            return
        if list(self.windows) == [1] and not identities[1]:
            paths, active = self.windows[1]
            value = dict(version=1, paths=paths, active=active)
        elif self.windows:
            value = dict(version=3, windows=[dict(slot=slot, paths=paths, active=active, identity=identities[slot])
                                             for slot, (paths, active) in self.windows.items()])
        else:
            value = dict(version=2, windows=[])
        try:
            write_private_json(self.path, value)
        except OSError:
            self.report('The Files windows and tabs could not be saved.')
        else:
            self.saved = dict(self.windows)
            self.saved_identities = identities
            self.report('')
