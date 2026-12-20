"""Observe just the primary link type, independent of Control Center lifetime."""
import os

from PySide6.QtCore import SLOT, Slot

from system_service_status import DBUS, SystemServiceStatus

# Keep the asynchronous Wi-Fi stack deferred until Control Center opens.
SERVICE = 'org.freedesktop.NetworkManager'
ROOT = '/org/freedesktop/NetworkManager'
PROPERTIES = f'{DBUS}.Properties'


class PanelNetwork(SystemServiceStatus):
    def __init__(self, parent):
        super().__init__(SERVICE, parent, address=os.environ.get('LUMA_NETWORK_MANAGER_ADDRESS'))
        self._timer.setInterval(30000)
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
        kind = {'802-3-ethernet': 'ethernet', '802-11-wireless': 'wifi'}.get(values['PrimaryConnectionType'])
        if kind and values['State'] in (50, 60, 70):
            self._publish(status='active', kind=kind)
        else:
            self._publish(status='inactive')
