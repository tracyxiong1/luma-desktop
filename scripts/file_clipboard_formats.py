"""Local file clipboard payloads shared by Shell and Files."""
import json
from pathlib import Path

from application_content import file_identity
from desktop_catalog import parse_local_uri_list


URI_LIST = 'text/uri-list'
GNOME_FILES = 'x-special/gnome-copied-files'
KDE_CUT_SELECTION = 'application/x-kde-cutselection'
DESKTOP_COPY = 'application/x-luma-desktop-file-copy+json'
DESKTOP_CUT = 'application/x-luma-desktop-file-cut+json'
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
    offer.setData(KDE_CUT_SELECTION, b'1' if operation == 'move' else b'0')


def desktop_copy_binding(path, identity, target_identity=None):
    file_identity(identity)
    binding = dict(version=1, uri=Path(path).as_uri(), identity=identity)
    if target_identity is not None:
        file_identity(target_identity)
        binding['target_identity'] = target_identity
    return json.dumps(binding, ensure_ascii=True, separators=(',', ':')).encode('ascii')


def set_desktop_item(offer, path, identity, *, cut=False):
    set_file_formats(offer, uri_payload([dict(source=path)]), 'move' if cut else 'copy')
    offer.setData(DESKTOP_CUT if cut else DESKTOP_COPY, desktop_copy_binding(path, identity))


def bind_desktop_item(payload, operation, items, *, source='clipboard', cut=False):
    error = ('The desktop drag item is invalid. Drag it again.' if source == 'drop'
             else 'The desktop clipboard item is invalid. Select it again.')
    if len(payload) > MAX_BYTES or operation != ('move' if cut else 'copy') or len(items) != 1:
        raise ValueError(error)
    try:
        binding = json.loads(payload)
        required = {'version', 'uri', 'identity'}
        if (not isinstance(binding, dict) or set(binding) not in (required, required | {'target_identity'})
                or type(binding['version']) is not int or binding['version'] != 1
                or not isinstance(binding['uri'], str)):
            raise ValueError(error)
        file_identity(binding['identity'])
        if 'target_identity' in binding:
            file_identity(binding['target_identity'])
        paths = parse_local_uri_list(binding['uri'].encode('ascii'), source, max_bytes=MAX_BYTES, max_items=1)
        if list(paths) != [items[0]['source']]:
            raise ValueError(error)
    except (ValueError, RecursionError) as cause:
        raise ValueError(error) from cause
    item = dict(items[0], source_identity=binding['identity'])
    if 'target_identity' in binding:
        item['target_identity'] = binding['target_identity']
    return [item]
