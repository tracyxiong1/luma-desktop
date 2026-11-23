"""Observe NetworkManager connectivity and control its Wi-Fi radio."""
from dataclasses import dataclass
import os

from PySide6.QtCore import QObject, Property, Signal, Slot
from PySide6.QtDBus import QDBusMessage, QDBusObjectPath, QDBusVariant

from system_service_status import DBUS, SystemServiceStatus
from network_manager import ACTIVE, ROOT, SERVICE
from wifi_networks import WifiNetworks

PROPERTIES = ('State', 'NetworkingEnabled', 'Connectivity', 'ConnectivityCheckEnabled', 'PrimaryConnection')
WIFI_PROPERTIES = ('RadioFlags', 'WirelessEnabled', 'WirelessHardwareEnabled')
WLAN_AVAILABLE = 1
SUMMARY = {0: 'unknown', 10: 'suspended', 20: 'offline', 30: 'disconnecting',
           40: 'connecting', 50: 'local', 60: 'limited', 70: 'connected'}
KINDS = {'802-3-ethernet': 'ethernet', '802-11-wireless': 'wifi', 'bluetooth': 'bluetooth',
         'gsm': 'mobile', 'cdma': 'mobile', 'vpn': 'vpn', 'wireguard': 'vpn'}


def object_path(value):
    return value.path() if isinstance(value, QDBusObjectPath) else None


@dataclass(frozen=True)
class WifiRadio:
    owner: str
    enabled: bool
    hardware_enabled: bool


class NetworkStatus(SystemServiceStatus):
    wifiChanged = Signal()
    ownerChanged = Signal()

    def __init__(self, desktop):
        super().__init__(SERVICE, desktop, address=os.environ.get('LUMA_NETWORK_MANAGER_ADDRESS'))
        self.desktop = desktop
        self._wifi = None
        self._wifi_revision = 0
        self._wifi_changing = False
        self._wifi_error = ''
        self._networks = WifiNetworks(self, self._address)

    @Property(QObject, constant=True)
    def networks(self):
        return self._networks

    def radio(self):
        return self._wifi

    @Property(bool, notify=ownerChanged)
    def canManageSavedWifi(self):
        return self._owner is not None and self._writable()

    def _writable(self):
        return bool(self._address or self.desktop._dock_actions.native_accessibility)

    @Property('QVariantMap', notify=wifiChanged)
    def wifi(self):
        radio = self._wifi
        return dict(available=radio is not None, enabled=bool(radio and radio.enabled),
                    hardwareEnabled=bool(radio and radio.hardware_enabled), writable=self._writable(),
                    revision=str(self._wifi_revision), changing=self._wifi_changing, error=self._wifi_error)

    def _publish_wifi(self, radio, *, changing=False, error=''):
        if (radio, changing, error) != (self._wifi, self._wifi_changing, self._wifi_error):
            self._wifi, self._wifi_changing, self._wifi_error = radio, changing, error
            self._wifi_revision += 1
            self.wifiChanged.emit()

    def _discard_pending(self):
        had_owner = self._owner is not None
        super()._discard_pending()
        changed = self._active and (self._wifi_changing or self._wifi_error == 'changed')
        self._publish_wifi(None, error='changed' if changed else '')
        if had_owner:
            self.ownerChanged.emit()

    def _resolved(self, owner):
        if self._owner and owner != self._owner:
            self._discard_pending()
        previous = self._owner
        super()._resolved(owner)
        if self._owner != previous:
            self.ownerChanged.emit()

    def _read_wifi(self, finished):
        owner = self._owner

        def receive(values):
            flags, enabled, hardware = (values[name] for name in WIFI_PROPERTIES)
            available = (type(flags) is int and flags & WLAN_AVAILABLE
                         and type(enabled) is bool and type(hardware) is bool)
            finished(WifiRadio(owner, enabled, hardware) if available else None)

        self.read_properties(ROOT, SERVICE, WIFI_PROPERTIES, receive)

    def refresh_service(self):
        revision = self._wifi_revision

        def update_wifi(radio):
            if revision == self._wifi_revision and not self._wifi_changing:
                self._publish_wifi(radio, error=self._wifi_error if radio == self._wifi else '')

        self._read_wifi(update_wifi)
        self.read_properties(ROOT, SERVICE, PROPERTIES, self._read_primary)

    @Slot(QObject, str, bool)
    def toggleWifi(self, popup, revision, accessible):
        radio = self._wifi
        if (not self._active or not self._writable() or not radio or not radio.hardware_enabled
                or self._wifi_changing or str(self._wifi_revision) != revision
                or not self.desktop.windowMenuFocused(popup)):
            return
        opening = self.desktop.windowMenuOpening(popup)
        if not opening:
            return
        if accessible:
            if not self.desktop._dock_actions.native_accessibility:
                return
        elif not self.desktop.captureInput():
            return
        self._publish_wifi(radio, changing=True)
        self._read_wifi(lambda actual: self._set_wifi(popup, opening, radio, actual))

    def _set_wifi(self, popup, opening, expected, actual):
        if actual != expected:
            self._publish_wifi(actual, error='changed')
            return

        desired = not expected.enabled

        def set_if_current(owner):
            if owner != expected.owner:
                self._publish_wifi(None, error='changed')
                return
            if self.desktop.windowMenuOpening(popup) != opening or not self.desktop.windowMenuFocused(popup):
                self._publish_wifi(actual, error='changed')
                return
            self._call_reply(owner, ROOT, f'{DBUS}.Properties', 'Set',
                             [SERVICE, 'WirelessEnabled', QDBusVariant(desired)],
                             lambda reply: self._read_wifi(
                                 lambda radio: self._confirm_wifi(owner, desired, reply, radio)),
                             timeout=30000, interactive=True)

        self._call(DBUS, '/org/freedesktop/DBus', DBUS, 'GetNameOwner', [SERVICE], set_if_current)

    def _confirm_wifi(self, owner, desired, reply, radio):
        def confirm_owner(current):
            if current != owner:
                self._publish_wifi(None, error='changed')
                return
            error_name = reply.errorName().rsplit('.', 1)[-1]
            if error_name in ('AccessDenied', 'NotAuthorized', 'PermissionDenied'):
                error = 'denied'
            elif reply.type() != QDBusMessage.ReplyMessage or not radio or radio.enabled != desired:
                error = 'failed'
            else:
                error = ''
            self._publish_wifi(radio, error=error)

        self._call(DBUS, '/org/freedesktop/DBus', DBUS, 'GetNameOwner', [SERVICE], confirm_owner)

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
