"""Construct first-connection settings for Wi-Fi networks."""
import re
from uuid import uuid4

from system_bus import Variant

RSN_PSK = 0x100
RSN_SAE = 0x400
RSN_OWE = 0x800


def join_mode(point):
    if not point.infrastructure or point.connected:
        return ''
    if point.rsn & RSN_SAE:
        return 'sae'
    if point.rsn & RSN_PSK:
        return 'wpa-psk'
    # A transition advertisement alone is not an OWE access point.
    if point.rsn & RSN_OWE:
        return 'owe'
    if not (point.privacy or point.wpa or point.rsn):
        return 'open'
    return ''


def valid_password(mode, password):
    if mode == 'wpa-psk':
        return bool(re.fullmatch(r'[ -~]{8,63}|[0-9a-fA-F]{64}', password))
    if mode == 'sae':
        return bool(password) and password.isprintable()
    return mode in ('open', 'owe') and not password


def hidden_ssid(name):
    try:
        data = name.encode('utf-8')
    except UnicodeEncodeError:
        return None
    if 1 <= len(data) <= 32 and b'\0' not in data:
        return data


def supports_mode(point, mode):
    if not point.infrastructure:
        return False
    if mode == 'open':
        return not (point.privacy or point.wpa or point.rsn)
    return bool(point.rsn & {'wpa-psk': RSN_PSK, 'sae': RSN_SAE, 'owe': RSN_OWE}.get(mode, 0))


def connection_settings(ssid, name, mode, password, remember, *, hidden=False):
    uuid = str(uuid4())
    settings = {
        'connection': {
            'id': Variant('s', name),
            'uuid': Variant('s', uuid),
            'type': Variant('s', '802-11-wireless'),
            'autoconnect': Variant('b', remember),
        },
        '802-11-wireless': {
            'ssid': Variant('ay', ssid),
            'mode': Variant('s', 'infrastructure'),
        },
    }
    if hidden:
        settings['802-11-wireless']['hidden'] = Variant('b', True)
    if mode != 'open':
        security = {'key-mgmt': Variant('s', mode), 'proto': Variant('as', ['rsn'])}
        if mode in ('wpa-psk', 'sae'):
            security['psk'] = Variant('s', password)
        settings['802-11-wireless-security'] = security
    options = {'persist': Variant('s', 'disk' if remember else 'volatile')}
    return uuid, settings, options
