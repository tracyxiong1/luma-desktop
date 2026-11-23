"""Construct first-connection settings for Wi-Fi networks."""
from dataclasses import dataclass, field
from pathlib import Path
import re
from uuid import uuid4

from system_bus import Variant

RSN_PSK = 0x100
RSN_EAP = 0x200
RSN_SAE = 0x400
RSN_OWE = 0x800
ENTERPRISE = 'wpa-eap'
DNS_LABEL = r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?'
SYSTEM_CA_BUNDLES = (
    Path('/etc/ssl/certs/ca-certificates.crt'),
    Path('/etc/pki/tls/certs/ca-bundle.crt'),
    Path('/etc/ssl/cert.pem'),
)


@dataclass(frozen=True)
class EnterpriseLogin:
    identity: str = field(repr=False)
    server: str


def enterprise_login(identity, server):
    if (identity.strip() and len(identity) <= 512 and identity.isprintable()
            and len(server) <= 253 and re.fullmatch(fr'{DNS_LABEL}(\.{DNS_LABEL})+', server)
            and any(character.isalpha() for character in server.rsplit('.', 1)[1])):
        return EnterpriseLogin(identity, server.lower())


def enterprise_ca_bundle():
    return next((path for path in SYSTEM_CA_BUNDLES if path.is_file()), None)


def join_mode(point):
    if not point.infrastructure or point.connected:
        return ''
    if point.rsn & RSN_SAE:
        return 'sae'
    if point.rsn & RSN_PSK:
        return 'wpa-psk'
    if point.rsn & RSN_EAP:
        return ENTERPRISE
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
    if mode == ENTERPRISE:
        return 0 < len(password) <= 512 and password.isprintable()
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
    return bool(point.rsn & {'wpa-psk': RSN_PSK, ENTERPRISE: RSN_EAP, 'sae': RSN_SAE,
                             'owe': RSN_OWE}.get(mode, 0))


def connection_settings(ssid, name, mode, password, remember, *, hidden=False, enterprise=None):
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
    if mode == ENTERPRISE:
        ca_bundle = enterprise_ca_bundle()
        if not enterprise or not ca_bundle:
            return None
        settings['802-1x'] = {
            'eap': Variant('as', ['peap']),
            'phase2-auth': Variant('s', 'mschapv2'),
            'identity': Variant('s', enterprise.identity),
            'password': Variant('s', password),
            'domain-match': Variant('s', enterprise.server),
            'ca-cert': Variant('ay', ca_bundle.as_uri().encode() + b'\0'),
        }
    options = {'persist': Variant('s', 'disk' if remember else 'volatile')}
    return uuid, settings, options
