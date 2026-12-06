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


def desktop_binding(items):
    if not 1 <= len(items) <= MAX_FILES:
        raise ValueError(f'Select between 1 and {MAX_FILES} items to transfer.')
    entries = []
    for item in items:
        identity = item['source_identity']
        file_identity(identity)
        entry = dict(uri=Path(item['source']).as_uri(), identity=identity)
        if 'target_identity' in item:
            file_identity(item['target_identity'])
            entry['target_identity'] = item['target_identity']
        entries.append(entry)
    binding = dict(version=1, **entries[0]) if len(entries) == 1 else dict(version=2, entries=entries)
    data = json.dumps(binding, ensure_ascii=True, separators=(',', ':')).encode('ascii')
    if len(data) > MAX_BYTES:
        raise ValueError('The list of copied file identities is too large.')
    return data


def set_desktop_items(offer, items, *, cut=False):
    set_file_formats(offer, uri_payload(items), 'move' if cut else 'copy')
    offer.setData(DESKTOP_CUT if cut else DESKTOP_COPY, desktop_binding(items))


def bind_desktop_item(payload, operation, items, *, source='clipboard', cut=False):
    error = ('The desktop drag item is invalid. Drag it again.' if source == 'drop'
             else 'The desktop clipboard item is invalid. Select it again.')
    if len(payload) > MAX_BYTES or operation != ('move' if cut else 'copy') or not 1 <= len(items) <= MAX_FILES:
        raise ValueError(error)
    try:
        binding = json.loads(payload)
        if not isinstance(binding, dict) or type(binding.get('version')) is not int:
            raise ValueError(error)
        if binding['version'] == 1:
            entries = [{key: value for key, value in binding.items() if key != 'version'}]
        elif binding['version'] == 2 and set(binding) == {'version', 'entries'}:
            entries = binding['entries']
            if not isinstance(entries, list) or len(entries) < 2:
                raise ValueError(error)
        else:
            raise ValueError(error)
        if len(entries) != len(items):
            raise ValueError(error)
        bound = []
        required = {'uri', 'identity'}
        for entry, item in zip(entries, items, strict=True):
            if (not isinstance(entry, dict) or set(entry) not in (required, required | {'target_identity'})
                    or not isinstance(entry['uri'], str)):
                raise ValueError(error)
            file_identity(entry['identity'])
            paths = parse_local_uri_list(entry['uri'].encode('ascii'), source, max_bytes=MAX_BYTES, max_items=1)
            if list(paths) != [item['source']]:
                raise ValueError(error)
            fixed = dict(item, source_identity=entry['identity'])
            if 'target_identity' in entry:
                file_identity(entry['target_identity'])
                fixed['target_identity'] = entry['target_identity']
            bound.append(fixed)
    except (ValueError, RecursionError) as cause:
        raise ValueError(error) from cause
    return bound
