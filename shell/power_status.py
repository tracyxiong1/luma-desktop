"""Read the system's UPower display device while Control Center is open."""
import math

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot
from PySide6.QtDBus import (QDBusConnection, QDBusMessage, QDBusPendingCallWatcher,
                            QDBusServiceWatcher, QDBusVariant)

SERVICE = 'org.freedesktop.UPower'
DEVICE = f'{SERVICE}.Device'
DISPLAY = '/org/freedesktop/UPower/devices/DisplayDevice'
DBUS = 'org.freedesktop.DBus'
PROPERTIES = ('IsPresent', 'Type', 'State', 'Percentage', 'WarningLevel')


class PowerStatus(QObject):
    changed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self._bus = None
        self._watcher = None
        self._active = False
        self._pending = {}
        self._values = {}
        self._view = {'status': 'loading'}
        self._timer = QTimer(self, interval=2000)
        self._timer.timeout.connect(self._refresh)

    @Property('QVariantMap', notify=changed)
    def view(self):
        return self._view

    @Slot(bool)
    def watch(self, active):
        if self._active == active:
            return
        self._active = active
        if active:
            if self._bus is None:
                self._bus = QDBusConnection.systemBus()
                self._watcher = QDBusServiceWatcher(SERVICE, self._bus, parent=self)
                self._watcher.serviceOwnerChanged.connect(self._owner_changed)
            self._timer.start()
            self._refresh()
        else:
            self._timer.stop()
            self._discard_pending()
            self._publish(status='loading')

    def _discard_pending(self):
        for watcher in self._pending.values():
            watcher.deleteLater()
        self._pending.clear()
        self._values.clear()

    @Slot(str, str, str)
    def _owner_changed(self, service, old_owner, new_owner):
        if self._active:
            self._discard_pending()
            self._publish(status='loading' if new_owner else 'unavailable')
            if new_owner:
                self._refresh()

    def _refresh(self):
        if self._active and not self._pending:
            self._call('owner', DBUS, '/org/freedesktop/DBus', DBUS, 'GetNameOwner', [SERVICE])

    def _call(self, name, service, path, interface, method, arguments):
        message = QDBusMessage.createMethodCall(service, path, interface, method)
        message.setArguments(arguments)
        message.setAutoStartService(False)
        watcher = QDBusPendingCallWatcher(self._bus.asyncCall(message, 1000), self)
        self._pending[name] = watcher
        watcher.finished.connect(lambda call: self._finished(name, call))

    def _finished(self, name, watcher):
        if self._pending.get(name) is not watcher:
            return
        del self._pending[name]
        message = watcher.reply()
        watcher.deleteLater()
        arguments = message.arguments()
        value = arguments[0] if message.type() == QDBusMessage.ReplyMessage and len(arguments) == 1 else None
        if name == 'owner':
            if isinstance(value, str) and value.startswith(':'):
                # Pin all requests in this refresh to the same service instance.
                for prop in PROPERTIES:
                    self._call(prop, value, DISPLAY, f'{DBUS}.Properties', 'Get', [DEVICE, prop])
            else:
                self._publish(status='unavailable')
            return
        self._values[name] = value.variant() if isinstance(value, QDBusVariant) else None
        if not self._pending:
            self._publish_device(self._values)
            self._values.clear()

    def _publish_device(self, values):
        present, kind = values['IsPresent'], values['Type']
        if present is False:
            self._publish(status='absent')
        elif present is not True or kind not in (2, 3):
            self._publish(status='unavailable')
        else:
            level = values['Percentage']
            percentage = math.floor(level + .5) if type(level) is float and 0 <= level <= 100 else -1
            state, warning = values['State'], values['WarningLevel']
            self._publish(status='ready', ups=kind == 3, percentage=percentage,
                          state=state if type(state) is int and 1 <= state <= 6 else 0,
                          warning=warning if type(warning) is int and 3 <= warning <= 5 else 0)

    def _publish(self, **view):
        if self._view != view:
            self._view = view
            self.changed.emit()
