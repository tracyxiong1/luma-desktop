from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot


_EMPTY = dict(available=False, enabled=False, count=0, rows=[])


class ClipboardHistory(QObject):
    changed = Signal()
    copied = Signal()

    def __init__(self, bridge):
        super().__init__(bridge)
        self.bridge = bridge
        self._watching = False
        self._query = ''
        self._history = _EMPTY
        self._loaded = False
        self._failed = False
        self._requests = {}
        self._last_reply = 0
        self.timer = QTimer(self, interval=450)
        self.timer.timeout.connect(self.refresh)
        bridge.changed.connect(self.transport_changed)

    @Property('QVariantMap', notify=changed)
    def view(self):
        return dict(self._history, loaded=self._loaded, failed=self._failed)

    @Slot(bool)
    def watch(self, active):
        if self._watching == active:
            return
        self._watching = active
        if active:
            self.timer.start()
            self.refresh()
        else:
            self.timer.stop()
            self._query = ''
            self.reset()

    def reset(self):
        self._history = _EMPTY
        self._loaded = self._failed = False
        self._requests.clear()
        self.changed.emit()

    def transport_changed(self):
        if self._watching and not self.bridge.ready and (self._loaded or self._requests):
            self.reset()

    @Slot(str)
    def search(self, query):
        if not self._watching or query == self._query:
            return
        self._query = query
        if self._history['rows']:
            self._history = dict(self._history, rows=[])
            self.changed.emit()
        self.refresh()

    def refresh(self):
        if not self._requests:
            self.send('list')

    def send(self, operation, **fields):
        if self._watching and self.bridge.ready:
            request = self.bridge.command('clipboard_history', operation=operation, query=self._query, **fields)
            self._requests[request] = (operation, self._query)

    @Slot(bool)
    def configure(self, enabled):
        self.send('configure', enabled=enabled)

    @Slot()
    def clear(self):
        self.send('clear')

    @Slot(str)
    def copy(self, entry):
        self.send('copy', entry=entry)

    def reply(self, message):
        request = message['id']
        original = self._requests.pop(request, None)
        if original is None or request <= self._last_reply:
            return
        self._last_reply = request
        operation, query = original
        if message.get('status') != 'accepted':
            self._failed = True
            self.changed.emit()
        elif operation == 'copy':
            self.copied.emit()
        elif query == self._query:
            value = message['history']
            failed = self._failed if operation == 'list' else False
            if (value, True, failed) != (self._history, self._loaded, self._failed):
                self._history, self._loaded, self._failed = value, True, failed
                self.changed.emit()
        else:
            self.refresh()
