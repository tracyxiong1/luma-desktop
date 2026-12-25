"""Read and update the current profile's usage-time settings."""
import os
from pathlib import Path
import sqlite3

from PySide6.QtCore import QAbstractListModel, QModelIndex, QObject, Property, QTimer, Qt, Signal, Slot

from usage_store import MAX_REMINDER_MINUTES, UsageStore, can_limit_launches


class UsageRows(QAbstractListModel):
    EntryRole = int(Qt.UserRole) + 1

    def __init__(self, parent):
        super().__init__(parent)
        self.entries = []

    def roleNames(self):
        return {self.EntryRole: b'usageEntry'}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.entries)

    def data(self, index, role=Qt.DisplayRole):
        if index.isValid() and role == self.EntryRole and 0 <= index.row() < len(self.entries):
            return self.entries[index.row()]
        return None

    def update(self, entries):
        wanted = {entry['id'] for entry in entries}
        root = QModelIndex()
        for row in range(len(self.entries) - 1, -1, -1):
            if self.entries[row]['id'] not in wanted:
                self.beginRemoveRows(root, row, row)
                self.entries.pop(row)
                self.endRemoveRows()
        for row, entry in enumerate(entries):
            source = next((index for index in range(row, len(self.entries))
                           if self.entries[index]['id'] == entry['id']), None)
            if source is None:
                self.beginInsertRows(root, row, row)
                self.entries.insert(row, entry)
                self.endInsertRows()
                continue
            if source != row:
                self.beginMoveRows(root, source, source, root, row)
                self.entries.insert(row, self.entries.pop(source))
                self.endMoveRows()
            if self.entries[row] != entry:
                self.entries[row] = entry
                index = self.index(row, 0)
                self.dataChanged.emit(index, index, [self.EntryRole])


class UsageTime(QObject):
    changed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.available_flag = os.environ.get('LUMA_USAGE_TIME') == '1'
        self.store = None
        self.days = 1
        self._rows = UsageRows(self)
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

    @Property(QObject, constant=True)
    def rows(self):
        return self._rows

    @Property(int, constant=True)
    def maximumReminderMinutes(self):
        return MAX_REMINDER_MINUTES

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
            self._rows.update(state['rows'])
            self.changed.emit()

    def refresh(self):
        try:
            store = self.open()
            enabled, _ = store.mode()
            rows = store.report(self.days)
            reminders = store.reminders()
            limits = store.launch_limits()
            shown = {row['id'] for row in rows}
            for app in sorted((reminders.keys() | limits.keys()) - shown):
                rule = reminders.get(app) or limits[app]
                rows.append(dict(id=app, name=rule['name'], milliseconds=0))
            for row in rows:
                app = row['id']
                limit = limits.get(app, {})
                row.update(reminderMinutes=reminders.get(app, {}).get('minutes', 0),
                           launchLimitMinutes=limit.get('minutes', 0),
                           launchException=limit.get('exception', False),
                           temporaryLaunch=limit.get('temporary', False),
                           canLimitLaunches=can_limit_launches(app), launchBlocked=limit.get('blocked', False))
            ready = (Path(os.environ['XDG_RUNTIME_DIR'])/'usage-time.ready').exists()
            self.publish(self.view(enabled, rows, ready, True,
                                   '' if ready else 'The usage collector is unavailable.'))
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            code = getattr(error, 'sqlite_errorcode', 0) & 0xff
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return  # The next poll can refresh without replacing the current rows.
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

    @Slot(str, int)
    def setReminder(self, app, minutes):
        self.update(UsageStore.set_reminder, app, minutes)

    @Slot(str, int)
    def setLaunchLimit(self, app, minutes):
        self.update(UsageStore.set_launch_limit, app, minutes)

    @Slot(str)
    def allowLaunchBriefly(self, app):
        self.update(UsageStore.allow_launch_briefly, app)

    @Slot(str, bool)
    def setLaunchException(self, app, allowed):
        self.update(UsageStore.set_launch_exception, app, allowed)

    def close(self):
        self.timer.stop()
        if self.store is not None:
            self.store.close()
