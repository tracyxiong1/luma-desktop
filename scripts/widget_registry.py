"""Persist reviewed source bytes and grants in the session profile."""
from base64 import b64decode, b64encode
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from widget_host import (MAX_EXTENSION_SOURCE, WidgetHost, load_widgets, read_regular, unique_fields,
                         valid_identifier, valid_label, valid_permissions)


MAX_REGISTRY = 192 * 1024
MAX_ENTRIES = 4
FIELDS = {'id', 'label', 'requested', 'permissions', 'enabled', 'source', 'digest', 'program'}


def source_hash(source):
    return sha256(source).hexdigest()


def review_manifest(path):
    widgets = load_widgets(path, allow_extensions=True)
    if len(widgets) != 1 or widgets[0]['type'] != 'extension':
        raise ValueError('Choose a manifest that describes one extension.')
    widget = widgets[0]
    source = widget['source']
    return dict(id=widget['id'], label=widget['label'], requested=widget['permissions'],
                permissions=[], enabled=True, digest=source_hash(source), program=widget['program'],
                source=b64encode(source).decode('ascii'))


def validate_entry(entry):
    if not isinstance(entry, dict) or entry.keys() != FIELDS:
        raise ValueError('Invalid widget registry entry')
    if (not valid_identifier(entry['id']) or not valid_label(entry['label'])
            or type(entry['enabled']) is not bool
            or not valid_permissions(entry['requested']) or not valid_permissions(entry['permissions'])
            or set(entry['permissions']) - set(entry['requested'])):
        raise ValueError('Invalid widget registry metadata')
    program = entry['program']
    if not isinstance(program, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,48}\.py', program):
        raise ValueError('Invalid widget registry program name')
    if not isinstance(entry['source'], str):
        raise ValueError('Invalid widget source')
    source = b64decode(entry['source'], validate=True)
    if len(source) > MAX_EXTENSION_SOURCE or source_hash(source) != entry['digest']:
        raise ValueError('Widget source differs from the approved bytes')
    source.decode('utf-8')
    return source


class WidgetRegistry:
    def __init__(self, directory):
        self.path = directory/'widget-extensions.json'
        self.lock = directory/'widget-extensions.lock'

    def read(self):
        try:
            data = read_regular(self.path, MAX_REGISTRY, 'Widget registry', nofollow=True)
        except FileNotFoundError:
            return []
        root = json.loads(data.decode('utf-8'), object_pairs_hook=unique_fields)
        if (not isinstance(root, dict) or root.keys() != {'version', 'entries'}
                or type(root['version']) is not int or root['version'] != 1):
            raise ValueError('Unsupported widget registry version')
        rows = root['entries']
        if not isinstance(rows, list) or len(rows) > MAX_ENTRIES:
            raise ValueError('Invalid widget registry size')
        ids = set()
        for row in rows:
            validate_entry(row)
            if row['id'] in ids:
                raise ValueError('Duplicate widget registry entry')
            ids.add(row['id'])
        return rows

    @contextmanager
    def edit(self):
        fd = os.open(self.lock, os.O_RDWR | os.O_CREAT | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError('Invalid widget registry lock')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            entries = self.read()
            yield entries
            self.write(entries)
        finally:
            os.close(fd)

    def write(self, entries):
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix='.widget-extensions-')
        temporary = Path(name)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as target:
                json.dump(dict(version=1, entries=entries), target, ensure_ascii=False)
                target.flush()
                os.fsync(target.fileno())
            temporary.replace(self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)

    def install(self, entry):
        validate_entry(entry)
        with self.edit() as entries:
            if any(existing['id'] == entry['id'] for existing in entries):
                raise ValueError('This extension ID is already installed.')
            if len(entries) >= MAX_ENTRIES:
                raise ValueError('Only four desktop extensions can be installed.')
            entries.append(entry)

    def update(self, original, *, changes=None):
        with self.edit() as entries:
            for index, entry in enumerate(entries):
                if entry != original:
                    continue
                if changes is None:
                    del entries[index]
                else:
                    updated = dict(entry, **changes)
                    validate_entry(updated)
                    entries[index] = updated
                return
            raise ValueError('This extension changed. Open it again before saving.')


class ManagedWidgetHost(WidgetHost):
    def __init__(self, runtime, directory, sandbox):
        super().__init__(runtime, [], sandbox=sandbox)
        self.registry = WidgetRegistry(directory)
        self.next_check_ns = 0
        self.revision = None
        self.registry_status = 'ready'

    def state(self):
        return dict(super().state(), registry=self.registry_status)

    def refresh(self):
        try:
            info = self.registry.path.lstat()
            revision = (info.st_ino, info.st_ctime_ns, info.st_size)
        except FileNotFoundError:
            revision = ()
        if revision == self.revision and self.registry_status == 'ready':
            return
        self.revision = revision
        entries = self.registry.read()
        rows = [dict(id=entry['id'], label=entry['label'], type='extension',
                     permissions=entry['permissions'], source=b64decode(entry['source']))
                for entry in entries if entry['enabled']]
        self.ids = [row['id'] for row in rows]
        self.set_extensions(rows)
        self.registry_status = 'ready'

    def poll(self, now_ns):
        if now_ns >= self.next_check_ns:
            self.next_check_ns = now_ns + 500_000_000
            try:
                self.refresh()
            except (OSError, ValueError, RecursionError):
                self.registry_status = 'invalid'
                self.set_extensions([])
        super().poll(now_ns)
