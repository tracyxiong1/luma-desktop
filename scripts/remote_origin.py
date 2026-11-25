"""Parse the exact browser origin allowed to use an HTTPS reverse proxy."""
from argparse import ArgumentTypeError
from ipaddress import IPv4Address, IPv6Address
import re


def https_origin(value):
    error = 'expected an HTTPS origin such as https://localhost:8443'
    match = re.fullmatch(r'https://([a-z0-9.-]+|\[[0-9a-f:.]+\])(?::([0-9]{1,5}))?/?',
                         value, re.IGNORECASE | re.ASCII)
    if not match:
        raise ArgumentTypeError(error)
    host, port = match.groups()
    host = host.lower()
    try:
        if host.startswith('['):
            host = f'[{IPv6Address(host[1:-1])}]'
        else:
            labels = host.removesuffix('.').split('.')
            if not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in labels):
                raise ValueError()
            if labels[-1].isdigit():
                host = str(IPv4Address(host))
        if port is not None:
            port = int(port)
            if not 0 < port <= 65535:
                raise ValueError()
    except ValueError:
        raise ArgumentTypeError(error) from None
    return f'https://{host}' + (f':{port}' if port not in (None, 443) else '')
