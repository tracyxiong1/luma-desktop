"""Expose the shared search preferences to Settings and the Launcher."""
import json
import secrets
import stat

from PySide6.QtCore import QFileSystemWatcher, QIODevice, QObject, Property, QSaveFile, Signal, Slot

from search_preferences import (LOCATIONS, SearchPreferences, discard_cache, preference_lock,
                                preferences_path, read_preferences)

READ_ERROR = 'Search locations could not be read. Choose which folders to include.'
WRITE_ERROR = 'Search settings could not be saved. Please try again.'


class SearchLocations(QObject):
    changed = Signal()

    def __init__(self, parent, *, editable=False):
        super().__init__(parent)
        self.path = preferences_path()
        self.editable = editable
        self.preference = SearchPreferences(())
        self.error = ''
        self.watcher = QFileSystemWatcher([str(self.path.parent)], self)
        self.watcher.directoryChanged.connect(self.reload)
        self.watcher.fileChanged.connect(self.reload)
        self.reload()

    @property
    def enabled(self):
        return self.preference.enabled

    @Property('QStringList', notify=changed)
    def enabledLocations(self):
        return list(self.enabled)

    @Property(bool, notify=changed)
    def keepIndex(self):
        return bool(self.preference.cache_token)

    @Property(str, notify=changed)
    def message(self):
        return self.error

    def publish(self, preference, error=''):
        if (preference, error) != (self.preference, self.error):
            self.preference, self.error = preference, error
            self.changed.emit()

    def reload(self):
        path = str(self.path)
        try:
            if path not in self.watcher.files() and stat.S_ISREG(self.path.lstat().st_mode):
                self.watcher.addPath(path)
        except OSError:
            pass
        try:
            preference = read_preferences(self.path)
        except (OSError, ValueError):
            self.publish(SearchPreferences(()), READ_ERROR)
        else:
            self.publish(preference)

    @Slot(str, bool)
    def setIncluded(self, location, included):
        if location in LOCATIONS:
            self.save(location=location, included=included)

    @Slot(bool)
    def setKeepIndex(self, enabled):
        self.save(persist=enabled)

    def save(self, *, location='', included=False, persist=None):
        if not self.editable:
            return
        try:
            with preference_lock(self.path):
                try:
                    previous = read_preferences(self.path)
                    invalid = False
                except ValueError:
                    previous, invalid = SearchPreferences(()), True
                enabled = tuple(key for key in LOCATIONS if (included if key == location else key in previous.enabled))
                keep = bool(previous.cache_token) if persist is None else persist
                if invalid or (enabled, keep) != (previous.enabled, bool(previous.cache_token)):
                    if previous.cache_token or keep or invalid:
                        discard_cache()
                    preference = SearchPreferences(enabled, secrets.token_hex(16) if keep else '')
                    data = (json.dumps(preference.document())+'\n').encode()
                    output = QSaveFile(str(self.path))
                    if not (output.open(QIODevice.WriteOnly) and output.write(data) == len(data) and output.commit()):
                        raise OSError('Could not save search settings')
        except (OSError, RuntimeError):
            self.publish(self.preference, WRITE_ERROR)
        else:
            self.reload()
