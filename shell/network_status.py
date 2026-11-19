"""Report NetworkManager connectivity and the current primary profile."""
from PySide6.QtDBus import QDBusObjectPath

from system_service_status import SystemServiceStatus

SERVICE = 'org.freedesktop.NetworkManager'
ROOT = '/org/freedesktop/NetworkManager'
ACTIVE = f'{SERVICE}.Connection.Active'
PROPERTIES = ('State', 'NetworkingEnabled', 'Connectivity', 'ConnectivityCheckEnabled', 'PrimaryConnection')
SUMMARY = {0: 'unknown', 10: 'suspended', 20: 'offline', 30: 'disconnecting',
           40: 'connecting', 50: 'local', 60: 'limited', 70: 'connected'}
KINDS = {'802-3-ethernet': 'ethernet', '802-11-wireless': 'wifi', 'bluetooth': 'bluetooth',
         'gsm': 'mobile', 'cdma': 'mobile', 'vpn': 'vpn', 'wireguard': 'vpn'}


def object_path(value):
    return value.path() if isinstance(value, QDBusObjectPath) else None


class NetworkStatus(SystemServiceStatus):
    def __init__(self, parent):
        super().__init__(SERVICE, parent)

    def refresh_service(self):
        self.read_properties(ROOT, SERVICE, PROPERTIES, self._read_primary)

    def _read_primary(self, values):
        state, enabled = values['State'], values['NetworkingEnabled']
        primary = object_path(values['PrimaryConnection'])
        if type(state) is not int or type(enabled) is not bool:
            self._publish(status='unavailable')
            return
        if not enabled:
            self._publish(status='off')
            return
        summary = SUMMARY.get(state, 'unknown')
        connectivity = values['Connectivity']
        if summary in ('limited', 'connected'):
            if values['ConnectivityCheckEnabled'] is True:
                summary = {2: 'portal', 3: 'limited', 4: 'internet'}.get(connectivity, summary)
        if not primary or primary == '/' or summary not in ('local', 'limited', 'portal', 'connected', 'internet'):
            self._publish(status=summary)
            return

        def profile(info):
            name = info['Id']
            if info['State'] != 2 or not isinstance(name, str) or not name.strip():
                self._publish(status=summary)
                return

            def confirm(current):
                if object_path(current['PrimaryConnection']) == primary:
                    self._publish(status=summary, name=' '.join(name.split())[:256],
                                  kind=KINDS.get(info['Type'], 'other') if isinstance(info['Type'], str) else 'other')
                else:
                    self._publish(status=summary)

            self.read_properties(ROOT, SERVICE, ('PrimaryConnection',), confirm)

        self.read_properties(primary, ACTIVE, ('Id', 'Type', 'State'), profile)
