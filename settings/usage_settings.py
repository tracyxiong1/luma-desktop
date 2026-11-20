"""Read and update the current profile's usage-time settings."""
import os
from pathlib import Path
import sqlite3

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot

from usage_store import UsageStore


class UsageTime(QObject):
    changed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.available_flag = os.environ.get('LUMA_USAGE_TIME') == '1'
        self.store = None
        self.days = 1
        self.state = self.view()
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.refresh)

    @Property(bool, constant=True)
    def available(self):
        return self.available_flag

    @Property('QVariantMap', notify=changed)
    def model(self):
        return self.state

    def view(self, enabled=False, rows=(), ready=False, usable=False, message=''):
        return dict(enabled=enabled, rows=list(rows), total=sum(row['milliseconds'] for row in rows),
                    ready=ready, usable=usable, days=self.days, message=message)

    def open(self):
        if self.store is None:
            self.store = UsageStore(os.environ['XDG_STATE_HOME'])
        return self.store

    def publish(self, state):
        if self.state != state:
            self.state = state
            self.changed.emit()

    def refresh(self):
        try:
            store = self.open()
            enabled, _ = store.mode()
            rows = store.report(self.days)
            ready = (Path(os.environ['XDG_RUNTIME_DIR'])/'usage-time.ready').exists()
            self.publish(self.view(enabled, rows, ready, True,
                                   '' if ready else 'The usage collector is unavailable.'))
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            self.publish(self.view(message='Could not open this profile’s usage history.'))

    @Slot(bool)
    def show(self, visible):
        if visible and self.available_flag:
            self.refresh()
            self.timer.start()
        else:
            self.timer.stop()

    @Slot(int)
    def setPeriod(self, days):
        if days in (1, 7) and self.available_flag:
            self.days = days
            self.refresh()

    def update(self, action, *args):
        if not self.available_flag:
            return
        try:
            action(self.open(), *args)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            self.publish(dict(self.state, message='The change could not be saved. Try again.'))
            return
        self.refresh()

    @Slot(bool)
    def setEnabled(self, enabled):
        self.update(UsageStore.enable, enabled)

    @Slot()
    def clearHistory(self):
        self.update(UsageStore.clear)

    def close(self):
        self.timer.stop()
        if self.store is not None:
            self.store.close()
