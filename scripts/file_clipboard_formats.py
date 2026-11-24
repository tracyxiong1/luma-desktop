"""Local file clipboard payloads shared by Shell and Files."""
import json
from pathlib import Path

from application_content import file_identity
from desktop_catalog import parse_local_uri_list


URI_LIST = 'text/uri-list'
GNOME_FILES = 'x-special/gnome-copied-files'
DESKTOP_COPY = 'application/x-luma-desktop-file-copy+json'
MAX_FILES = 4096
MAX_BYTES = 4 * 1024 * 1024


def uri_payload(items):
    payload = ''.join(Path(item['source']).as_uri() + '\r\n' for item in items).encode('ascii')
    if len(payload) > MAX_BYTES:
        raise ValueError('The list of copied file paths is too large.')
    return payload


def set_file_formats(offer, payload, operation):
    action = b'cut' if operation == 'move' else b'copy'
    gnome_payload = b'\n'.join([action, *payload.splitlines()])
    if len(gnome_payload) > MAX_BYTES:
        raise ValueError('The list of file paths is too large.')
    offer.setData(URI_LIST, payload)
    offer.setData(GNOME_FILES, gnome_payload)


def set_desktop_copy(offer, path, identity):
    file_identity(identity)
    payload = uri_payload([dict(source=path)])
    binding = dict(version=1, uri=Path(path).as_uri(), identity=identity)
    set_file_formats(offer, payload, 'copy')
    offer.setData(DESKTOP_COPY, json.dumps(binding, ensure_ascii=True, separators=(',', ':')).encode('ascii'))


def bind_desktop_copy(payload, operation, items):
    error = 'The desktop clipboard item is invalid. Copy it again.'
    if len(payload) > MAX_BYTES or operation != 'copy' or len(items) != 1:
        raise ValueError(error)
    try:
        binding = json.loads(payload)
        if (not isinstance(binding, dict) or set(binding) != {'version', 'uri', 'identity'}
                or type(binding['version']) is not int or binding['version'] != 1
                or not isinstance(binding['uri'], str)):
            raise ValueError(error)
        file_identity(binding['identity'])
        paths = parse_local_uri_list(binding['uri'].encode('ascii'), 'clipboard', max_bytes=MAX_BYTES, max_items=1)
        if list(paths) != [items[0]['source']]:
            raise ValueError(error)
    except (ValueError, RecursionError) as cause:
        raise ValueError(error) from cause
    return [dict(items[0], source_identity=binding['identity'])]
