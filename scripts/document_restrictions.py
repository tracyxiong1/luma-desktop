"""Persist only reductions of known document permissions in the leased profile."""
import hashlib
import json
import os

from profile_record import read_private_json, write_private_json


def export_identity(data):
    # The store value includes the original path and parent directory identity.
    # Keep the path out of the recovery file.
    def encode(value):
        if isinstance(value, bytes):
            return value.hex()
        return [value.signature, value.value]

    return hashlib.sha256(json.dumps(data, default=encode, sort_keys=True).encode()).hexdigest()


def grant_identity(identity, grants, app):
    selected = {name: sorted(bits) for name, bits in grants.items() if app is None or name == app}
    return hashlib.sha256(json.dumps([identity, selected], sort_keys=True).encode()).hexdigest()


class Restrictions:
    LIMIT = 4 * 1024 * 1024

    def __init__(self, path):
        self.path = path
        self.known = {}
        self.pending = {}
        try:
            record = read_private_json(path, self.LIMIT)
        except FileNotFoundError:
            return
        if record['version'] != 1:
            raise ValueError('Unsupported document restriction record')
        for document, app, expected, target in record['entries']:
            if (not isinstance(document, str) or not document or not isinstance(expected, str)
                    or (app is not None and (not isinstance(app, str) or not app))
                    or not isinstance(target, list) or not all(isinstance(bit, str) for bit in target)
                    or (app is None and target) or (document, app) in self.pending):
                raise ValueError('Invalid document restriction')
            self.pending[document, app] = expected, target

    def save(self):
        if not self.pending:
            self.path.unlink(missing_ok=True)
            directory = os.open(self.path.parent, os.O_DIRECTORY | os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            return
        record = dict(version=1, entries=[[doc, app, expected, target]
                                         for (doc, app), (expected, target) in self.pending.items()])
        if len(json.dumps(record)) + 1 > self.LIMIT:
            raise ValueError('Document restriction record too large')
        write_private_json(self.path, record)

    def observe(self, document, grants, data):
        self.known[document] = export_identity(data), grants

    def restrict(self, document, app, target):
        if document not in self.known:
            return
        identity, grants = self.known[document]
        if app is not None and not set(target) < set(grants.get(app, ())):
            return
        if app is None:
            # Deletion supersedes individual reductions for this export.
            self.pending = {key: value for key, value in self.pending.items() if key[0] != document}
        self.pending[document, app] = grant_identity(identity, grants, app), sorted(target)
        self.save()

    def committed(self, document, app):
        removed = [key for key in self.pending if key[0] == document and (app is None or key[1] in (None, app))]
        if removed:
            for key in removed:
                del self.pending[key]
            self.save()
