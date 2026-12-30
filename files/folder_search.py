"""Ephemeral, read-only search results, kept separate from a Files tab's rows."""
import os
from pathlib import Path

from PySide6.QtCore import QObject, Property, QProcess, QTimer, Signal, Slot

from search_locations import SearchLocations
from standard_folders import standard_folders


class FolderSearch(QObject):
    changed = Signal()
    located = Signal()

    def __init__(self, browser):
        super().__init__(browser)
        self.browser = browser
        self._state = ''
        self._rows = {}
        self._revision = 0
        self._request = self._reader = self._locations = None
        self.delay = QTimer(self, singleShot=True, interval=180)
        self.delay.timeout.connect(self.launch)
        self.deadline = QTimer(self, singleShot=True, interval=8000)
        self.deadline.timeout.connect(self.timeout)
        browser.pathChanged.connect(self.close)
        browser.nameFilterChanged.connect(self.edited)

    @Property(bool, notify=changed)
    def active(self):
        return bool(self._state)

    @property
    def reader_pid(self):
        return self._reader.processId() if self._reader else None

    @Property(str, notify=changed)
    def state(self):
        return self._state

    @Property('QVariantList', notify=changed)
    def rows(self):
        return [dict(key=key, name=row['name'], detail=row['detail'], folder=row['folder'])
                for key, row in self._rows.items()]

    def reset(self, state):
        self._revision += 1
        self._request = None
        self.delay.stop()
        self.deadline.stop()
        if self._reader:
            self._reader.kill()
        self._rows.clear()
        self._state = state

    @Slot()
    def close(self):
        if self.active:
            self.reset('')
            if self._locations:
                self._locations.changed.disconnect(self.edited)
                self._locations.deleteLater()
                self._locations = None
            self.changed.emit()

    def timeout(self):
        self.reset('unavailable')
        self.changed.emit()

    def edited(self):
        if self.active:
            self.start()

    @Slot()
    def start(self):
        if self.browser._closing:
            return
        if not self._locations and os.environ.get('XDG_CONFIG_HOME'):
            self._locations = SearchLocations(self)
            self._locations.changed.connect(self.edited)
        self.schedule()

    @Slot(str)
    def reveal(self, key):
        # The delegate provides only the opaque key from this result snapshot.
        if not self.browser._closing and (row := self._rows.get(key)):
            self.schedule(dict(path=row['path'], identity=row['identity']))

    def schedule(self, target=None):
        self.reset('searching')
        tab = self.browser.current
        if not tab.name_filter.strip():
            self._state = 'empty'
        elif (not tab.directory_identity or not self._locations or self._locations.message
              or not Path(tab.path).is_relative_to(Path.home())):
            self._state = 'unavailable'
        else:
            excluded = [path for label, path in standard_folders().items()
                        if label.lower() not in self._locations.enabled]
            self._request = dict(query=tab.name_filter, directory_identity=tab.directory_identity,
                                 exclude=excluded, target=target)
            self.deadline.start()
            if target:
                self.launch()
            else:
                self.delay.start()
        self.changed.emit()

    def launch(self):
        # A slow mount can delay termination. Keep at most one reader per
        # window and launch just the latest query when it has been reaped.
        request = self._request
        if self._reader or not request or self.browser._closing:
            return
        root = self.browser.current.path
        self._reader = QProcess(self.browser)
        self._reader.started.connect(self.browser.record)

        def completed(reply):
            self._reader = None
            self.browser.record()
            if request is not self._request or self.browser._closing:
                if not self.delay.isActive():
                    self.launch()
                return
            self.deadline.stop()
            self._request = None
            if (not reply or reply.get('unavailable') or self.browser.current.path != root
                    or self.browser.current.directory_identity != request['directory_identity']):
                self._state = 'unavailable'
            elif target := request['target']:
                if reply.get('matches'):
                    self.browser.reveal_address_entry(target['path'], target['identity'])
                    self.located.emit()
                    return
                self._state = 'changed'
            else:
                self._rows = {f'{self._revision}-{i}': row for i, row in enumerate(reply['rows'])}
                self._state = 'limited' if reply['limited'] else 'ready'
            self.changed.emit()

        self.browser.start_metadata_reader(self._reader, root, 'folder_search',
                                           lambda: request is self._request, completed, **request)
