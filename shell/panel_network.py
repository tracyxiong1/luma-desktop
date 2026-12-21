"""Observe the primary link and its active Wi-Fi signal, independent of Control Center lifetime."""
import os

from PySide6.QtCore import QTimer, SLOT, Slot
from PySide6.QtDBus import QDBusArgument, QDBusObjectPath

from system_service_status import DBUS, SystemServiceStatus

# Keep the asynchronous Wi-Fi stack deferred until Control Center opens.
SERVICE = 'org.freedesktop.NetworkManager'
ROOT = '/org/freedesktop/NetworkManager'
PROPERTIES = f'{DBUS}.Properties'


class PanelNetwork(SystemServiceStatus):
    def __init__(self, parent):
        super().__init__(SERVICE, parent, address=os.environ.get('LUMA_NETWORK_MANAGER_ADDRESS'))
        self._timer.setInterval(30000)
        self._retry = QTimer(self, interval=2000, singleShot=True)
        self._retry.timeout.connect(self._refresh)
        self._paths = set()
        self.watch(True)
        self._bus.connect(SERVICE, ROOT, PROPERTIES, 'PropertiesChanged', self, SLOT("_invalidate()"))

    @Slot()
    def _invalidate(self):
        # Replace an in-flight snapshot if the route changes during the read.
        self._discard_pending()
        self._refresh()

    def refresh_service(self):
        self.read_properties(ROOT, SERVICE, ('State', 'PrimaryConnectionType'), self._link)

    def _link(self, values):
        # A resumed daemon need not emit PropertiesChanged for an unchanged route.
        # Retry incomplete reads promptly without polling disconnected links faster.
        if values['State'] is None or values['PrimaryConnectionType'] is None:
            self._retry.start()
        else:
            self._retry.stop()
        kind = {'802-3-ethernet': 'ethernet', '802-11-wireless': 'wifi'}.get(values['PrimaryConnectionType'])
        if kind == 'wifi' and values['State'] in (50, 60, 70):
            self.read_properties(ROOT, SERVICE, ('PrimaryConnection',), self._primary)
            return
        self._observe(set())
        if kind and values['State'] in (50, 60, 70):
            self._publish(status='active', kind=kind)
        else:
            self._publish(status='inactive')

    def _observe(self, paths):
        for path in self._paths - paths:
            self._bus.disconnect(SERVICE, path, PROPERTIES, 'PropertiesChanged', self, SLOT("_invalidate()"))
        for path in paths - self._paths:
            self._bus.connect(SERVICE, path, PROPERTIES, 'PropertiesChanged', self, SLOT("_invalidate()"))
        self._paths = paths

    def _primary(self, values):
        connection = values['PrimaryConnection']
        if isinstance(connection, QDBusObjectPath) and connection.path() != '/':
            self.read_properties(connection.path(), SERVICE+'.Connection.Active', ('Devices',), self._devices)
        else:
            self._signal({}, set())

    def _devices(self, values):
        devices = values['Devices']
        if isinstance(devices, QDBusArgument) and devices.currentSignature() == 'ao':
            # Read from a disposable cursor. PySide binds endArray() to the writer.
            devices = QDBusArgument(devices)
            devices.beginArray()
            first = None if devices.atEnd() else devices.asVariant()
            single = devices.atEnd()
            devices = [first] if single else []
        if isinstance(devices, list) and len(devices) == 1 and isinstance(devices[0], QDBusObjectPath):
            device = devices[0].path()
            self.read_properties(device, SERVICE+'.Device.Wireless', ('ActiveAccessPoint',),
                                 lambda props: self._access_point(device, props))
        else:
            self._signal({}, set())

    def _access_point(self, device, values):
        point = values['ActiveAccessPoint']
        if isinstance(point, QDBusObjectPath) and point.path() != '/':
            self.read_properties(point.path(), SERVICE+'.AccessPoint', ('Strength',),
                                 lambda props: self._signal(props, {device, point.path()}))
        else:
            self._signal({}, {device})

    def _signal(self, values, paths):
        self._observe(paths)
        strength = values.get('Strength')
        if type(strength) is int and 0 <= strength <= 100:
            self._publish(status='active', kind='wifi', strength=strength)
        else:
            self._publish(status='active', kind='wifi')
