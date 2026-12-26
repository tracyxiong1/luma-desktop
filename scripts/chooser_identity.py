"""Bind the private FileChooser handoff to the objects checked by its worker."""
import hashlib
import json
import os
import stat

from application_content import current_identity, file_identity
from desktop_catalog import normalize_uri


def selection_entry(parent, own=None, target=None):
    # Children can change while the selected directory stays the same.
    def key(item):
        return item[:2] if item is not None and stat.S_ISDIR(item[2]) else item
    return parent[:2], key(own), key(target)


def selection_fingerprint(entries):
    # One fixed-size field even for 64 long names. Preserve the returned order
    # and the exact escaped URI, including names that are not valid UTF-8.
    return hashlib.sha256(json.dumps(list(entries.items())).encode('ascii')).hexdigest()


def decision_fingerprint(result):
    """Reduce the worker's snapshots to a fixed-size field without any UI-thread I/O."""
    entries = {}
    for uri, snapshots in zip(result['uris'], result['identities'], strict=True):
        entries[uri] = selection_entry(*(file_identity(v) if v is not None else None for v in snapshots))
    return selection_fingerprint(entries)


def still_selected(uris, fingerprint):
    if not isinstance(uris, list) or not 1 <= len(uris) <= 64 or not isinstance(fingerprint, str):
        return False
    entries = {}
    try:
        for uri in uris:
            canonical, path = normalize_uri(uri)
            if not path or canonical != uri or uri in entries:
                return False
            parent = current_identity(os.stat(os.path.dirname(path)))
            try:
                own = current_identity(os.lstat(path))
            except FileNotFoundError:
                # A new SaveFile/SaveFiles target was approved only as absent.
                entries[uri] = selection_entry(parent)
            else:
                target = current_identity(os.stat(path)) if stat.S_ISLNK(own[2]) else own
                entries[uri] = selection_entry(parent, own, target)
    except (OSError, ValueError):
        return False
    return selection_fingerprint(entries) == fingerprint
