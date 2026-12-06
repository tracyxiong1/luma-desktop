from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot


_EMPTY = dict(available=False, enabled=False, images_enabled=False, formatting_enabled=False, count=0, rows=[])


class ClipboardHistory(QObject):
    changed = Signal()
    copied = Signal()

    def __init__(self, bridge, entries):
        super().__init__(bridge)
        self.bridge = bridge
        self._entries = entries
        self._watching = False
        self._query = ''
        self._history = _EMPTY
        self._loaded = False
        self._failed = False
        self._search_pending = False
        self._requests = {}
        self._last_reply = 0
        self.timer = QTimer(self, interval=450)
        self.timer.timeout.connect(self.refresh)
        bridge.changed.connect(self.transport_changed)

    @Property('QVariantMap', notify=changed)
    def view(self):
        return dict(self._history, loaded=self._loaded, failed=self._failed, search_pending=self._search_pending)

    @Property(QObject, constant=True)
    def entries(self):
        return self._entries

    def publish(self, value, loaded, failed, *, search_pending=False):
        if (value, loaded, failed, search_pending) != (self._history, self._loaded, self._failed, self._search_pending):
            self._history, self._loaded, self._failed = value, loaded, failed
            self._search_pending = search_pending
            self._entries.update(value['rows'])
            self.changed.emit()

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
        self._requests.clear()
        self.publish(_EMPTY, False, False)

    def transport_changed(self):
        if self._watching and not self.bridge.ready and (self._loaded or self._requests):
            self.reset()

    @Slot(str)
    def search(self, query):
        if not self._watching or query == self._query:
            return
        self._query = query
        self.publish(dict(self._history, rows=[]), self._loaded, self._failed, search_pending=True)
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

    @Slot(bool)
    def configureImages(self, enabled):
        self.send('configure_images', enabled=enabled)

    @Slot(bool)
    def configureFormatting(self, enabled):
        self.send('configure_formatting', enabled=enabled)

    @Slot()
    def clear(self):
        self.send('clear')

    @Slot(str)
    def copy(self, entry):
        if any(row['id'] == entry for row in self._history['rows']) and not any(
                operation == 'copy' for operation, _query in self._requests.values()):
            self.send('copy', entry=entry)

    @Slot(str)
    def remove(self, entry):
        if any(row['id'] == entry for row in self._history['rows']) and not any(
                operation == 'remove' for operation, _query in self._requests.values()):
            self.send('remove', entry=entry)

    def reply(self, message):
        request = message['id']
        original = self._requests.pop(request, None)
        if original is None or request <= self._last_reply:
            return
        self._last_reply = request
        operation, query = original
        if operation == 'list' and query != self._query:
            self.refresh()
            return
        if message.get('status') != 'accepted':
            pending = self._search_pending and operation != 'list'
            self.publish(self._history, self._loaded, True, search_pending=pending)
            if pending:
                self.refresh()
        elif operation == 'copy':
            self.copied.emit()
        elif query == self._query:
            value = message['history']
            failed = self._failed if operation == 'list' else False
            self.publish(value, True, failed)
        else:
            self.refresh()
