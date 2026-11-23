"""Asynchronous snapshots of services on the system D-Bus."""
from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot
from PySide6.QtDBus import (QDBusConnection, QDBusMessage, QDBusPendingCallWatcher,
                            QDBusServiceWatcher, QDBusVariant)

DBUS = 'org.freedesktop.DBus'


class SystemServiceStatus(QObject):
    changed = Signal()

    def __init__(self, service, parent, *, address=None):
        super().__init__(parent)
        self._service = service
        self._address = address
        self._owner = None
        self._bus = None
        self._watcher = None
        self._active = False
        self._pending = set()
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
                self._bus = (QDBusConnection.connectToBus(self._address, 'luma:'+self._service)
                             if self._address else QDBusConnection.systemBus())
                self._watcher = QDBusServiceWatcher(self._service, self._bus, parent=self)
                self._watcher.serviceOwnerChanged.connect(self._owner_changed)
            self._timer.start()
            self._refresh()
        else:
            self._timer.stop()
            self._discard_pending()
            self._publish(status='loading')

    def _discard_pending(self):
        for watcher in self._pending:
            watcher.deleteLater()
        self._pending.clear()
        self._owner = None

    @Slot(str, str, str)
    def _owner_changed(self, service, old_owner, new_owner):
        if self._active:
            self._discard_pending()
            self._publish(status='loading' if new_owner else 'unavailable')
            if new_owner:
                self._refresh()

    def _refresh(self):
        if self._active and not self._pending:
            self._call(DBUS, '/org/freedesktop/DBus', DBUS, 'GetNameOwner', [self._service], self._resolved)

    def _resolved(self, owner):
        if isinstance(owner, str) and owner.startswith(':'):
            # All calls in this refresh target the same service instance.
            self._owner = owner
            self.refresh_service()
        else:
            self._publish(status='unavailable')

    def read_properties(self, path, interface, properties, finished):
        values = {}

        def receive(prop, value):
            values[prop] = value.variant() if isinstance(value, QDBusVariant) else None
            if len(values) == len(properties):
                finished(values)

        for prop in properties:
            self._call(self._owner, path, f'{DBUS}.Properties', 'Get', [interface, prop],
                       lambda value, prop=prop: receive(prop, value))

    def _call(self, service, path, interface, method, arguments, finished):
        def receive(message):
            arguments = message.arguments()
            finished(arguments[0] if message.type() == QDBusMessage.ReplyMessage and len(arguments) == 1 else None)

        self._call_reply(service, path, interface, method, arguments, receive)

    def _call_reply(self, service, path, interface, method, arguments, finished, *,
                    timeout=1000, interactive=False):
        message = QDBusMessage.createMethodCall(service, path, interface, method)
        message.setArguments(arguments)
        message.setAutoStartService(False)
        message.setInteractiveAuthorizationAllowed(interactive)
        watcher = QDBusPendingCallWatcher(self._bus.asyncCall(message, timeout), self)
        self._pending.add(watcher)
        watcher.finished.connect(lambda call: self._finished(call, finished))

    def _finished(self, watcher, finished):
        if watcher not in self._pending:
            return
        self._pending.remove(watcher)
        message = watcher.reply()
        watcher.deleteLater()
        finished(message)

    def _publish(self, **view):
        if self._view != view:
            self._view = view
            self.changed.emit()
