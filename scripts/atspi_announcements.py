"""Track explicit announcement subscriptions on the session AT-SPI bus."""
import json

from PySide6.QtCore import QObject, QProcess, SLOT, Slot
from PySide6.QtDBus import QDBusConnection, QDBusMessage, QDBusPendingCallWatcher, QDBusServiceWatcher


BUS = 'org.a11y.Bus'
REGISTRY = 'org.a11y.atspi.Registry'
REGISTRY_PATH = '/org/a11y/atspi/registry'


def announcement_listeners(app):
    """Share the accessibility connection across the windows in one application."""
    listeners = getattr(app, '_luma_announcement_listeners', None)
    if listeners is None:
        listeners = AnnouncementListeners(app)
        app._luma_announcement_listeners = listeners
        app.aboutToQuit.connect(listeners.close)
    return listeners


class AnnouncementListeners(QObject):
    def __init__(self, parent):
        super().__init__(parent)
        self._subscribers = set()
        self._departed = set()
        self._address = None
        self._registry = None
        self._registry_watcher = None
        self._address_request = None
        self._query = None
        self._query_again = False
        self._session = QDBusConnection.sessionBus()
        self._bus_watcher = QDBusServiceWatcher(BUS, self._session, parent=self)
        self._bus_watcher.serviceOwnerChanged.connect(self._bus_owner_changed)
        self._resolve_address()

    @property
    def session_bus(self):
        return self._session

    @property
    def available(self):
        return bool(self._subscribers)

    @Slot(str, str, str)
    def _bus_owner_changed(self, _service, _old_owner, new_owner):
        self.close()
        if new_owner:
            self._resolve_address()

    def _resolve_address(self):
        message = QDBusMessage.createMethodCall(BUS, '/org/a11y/bus', BUS, 'GetAddress')
        message.setAutoStartService(False)
        request = QDBusPendingCallWatcher(self._session.asyncCall(message, 1000), self)
        self._address_request = request
        request.finished.connect(self._address_ready)

    def _address_ready(self, request):
        arguments = request.reply().arguments() if not request.isError() else []
        request.deleteLater()
        if request != self._address_request:
            return
        self._address_request = None
        if len(arguments) != 1 or not isinstance(arguments[0], str) or not arguments[0]:
            return
        self._address = arguments[0]
        self._registry = QDBusConnection.connectToBus(self._address, 'luma-atspi-announcements')
        self._registry_watcher = QDBusServiceWatcher(REGISTRY, self._registry, parent=self)
        self._registry_watcher.serviceOwnerChanged.connect(self._registry_owner_changed)
        for signal in ('EventListenerRegistered', 'EventListenerDeregistered'):
            self._registry.connect(REGISTRY, REGISTRY_PATH, REGISTRY, signal, self,
                                   SLOT('_listeners_changed(QDBusMessage)'))
        self._refresh()

    @Slot(str, str, str)
    def _registry_owner_changed(self, _service, _old_owner, new_owner):
        self._subscribers.clear()
        self._discard_query()
        if new_owner:
            self._refresh()

    @Slot(QDBusMessage)
    def _listeners_changed(self, message):
        args = message.arguments()
        if len(args) < 2 or not all(isinstance(value, str) for value in args[:2]):
            return
        owner, event = args[:2]
        event = event.casefold().rstrip(':')
        if message.member() == 'EventListenerRegistered':
            if event == 'object:announcement':
                self._refresh()
        elif not event:
            # The registry emits this on every client exit, including busctl.
            self._subscribers.discard(owner)
            if self._query is not None:
                self._departed.add(owner)
        elif event in ('object', 'object:announcement'):
            self._refresh()

    def _refresh(self):
        if self._address is None:
            return
        if self._query is not None:
            self._query_again = True
            return
        # Qt's Python bindings do not demarshal the registry's array of structs.
        # Read the public reply as JSON without blocking the UI thread.
        query = QProcess(self)
        self._query = query
        query.finished.connect(lambda code, status: self._query_finished(query, code == 0 and status == QProcess.NormalExit))
        query.errorOccurred.connect(lambda error: self._query_finished(query, False)
                                    if error == QProcess.FailedToStart else None)
        query.start('/usr/bin/busctl', ['--address=' + self._address, '--timeout=1', '--json=short',
                                        'call', REGISTRY, REGISTRY_PATH, REGISTRY, 'GetRegisteredEvents'])

    def _query_finished(self, query, success):
        if query != self._query:
            return
        self._query = None
        raw = bytes(query.readAllStandardOutput())
        query.deleteLater()
        try:
            rows, = json.loads(raw)['data'] if success else [[]]
            self._subscribers = {owner for owner, event in rows if event.casefold().rstrip(':') == 'object:announcement'}
            self._subscribers.difference_update(self._departed)
        except (TypeError, ValueError, KeyError, AttributeError):
            self._subscribers.clear()
        self._departed.clear()
        if self._query_again:
            self._query_again = False
            self._refresh()

    def _discard_query(self):
        query, self._query = self._query, None
        self._query_again = False
        self._departed.clear()
        if query is not None:
            query.kill()
            query.waitForFinished(100)
            query.deleteLater()

    def close(self):
        self._subscribers.clear()
        self._address = None
        self._discard_query()
        if self._address_request is not None:
            self._address_request.deleteLater()
            self._address_request = None
        if self._registry_watcher is not None:
            self._registry_watcher.deleteLater()
            self._registry_watcher = None
        if self._registry is not None:
            self._registry = None
            QDBusConnection.disconnectFromBus('luma-atspi-announcements')
