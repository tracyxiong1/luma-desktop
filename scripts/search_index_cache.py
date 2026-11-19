"""Store one bounded snapshot of normalized document text in private state."""
import json
import os
from pathlib import Path
import stat
import sys
import unicodedata

from preview_runtime import load_lock
from search_preferences import (CACHE, STAGING, cache_directory, preference_lock, preferences_path,
                                read_preferences, unlink_cache)


MAX_BYTES = 32 * 1024 * 1024
MAX_LINE = 1024 * 1024
MAX_BODY_MEMORY = 24 * 1024 * 1024


def identity(metadata):
    return metadata.st_dev, metadata.st_ino


def encode(value):
    return (json.dumps(value, ensure_ascii=True, separators=(',', ':'))+'\n').encode('ascii')


class SearchIndexCache:
    def __init__(self, preference, home, roots, exclusions, max_files, ocr_runtime=''):
        self.preference = preference
        self.path = preferences_path()
        try:
            pdf_runtime = load_lock()['sha256']
        except (OSError, ValueError, KeyError):
            pdf_runtime = ''
        self.header = dict(version=8, unicode=unicodedata.unidata_version, pdf_runtime=pdf_runtime,
                           ocr_runtime=ocr_runtime,
                           preference=preference.document(),
                           home=str(home), roots=sorted(map(str, roots)), excluded=sorted(map(str, exclusions)))
        self.max_files = max_files
        self.invalid = self.saved = False

    def current(self):
        return self.preference == read_preferences(self.path)

    def load(self):
        if not self.preference.cache_token:
            return {}
        try:
            with cache_directory() as directory:
                with preference_lock(self.path):
                    if not self.current():
                        return {}
                    fd = os.open(CACHE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
                with os.fdopen(fd, 'rb') as source:
                    info = os.fstat(source.fileno())
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > MAX_BYTES):
                        raise ValueError('Invalid search cache file')
                    return self.read(source)
        except FileNotFoundError:
            return {}
        except (OSError, RuntimeError, ValueError):
            self.invalid = True
            return {}

    def read(self, source):
        header = source.readline(MAX_LINE+1)
        if len(header) > MAX_LINE or json.loads(header) != self.header:
            raise ValueError('Stale search cache')
        entries = {}
        size = len(header)
        text_bytes = 0
        for _ in range(self.max_files+1):
            line = source.readline(MAX_LINE+1)
            if not line:
                return entries
            size += len(line)
            if len(line) > MAX_LINE or size > MAX_BYTES or len(entries) == self.max_files:
                raise ValueError('Search cache exceeds its limit')
            record = json.loads(line)
            if not isinstance(record, list) or len(record) != 4:
                raise ValueError('Invalid cached document')
            directory, name, metadata, body = record
            if (not isinstance(directory, str) or not isinstance(name, str)
                    or not isinstance(metadata, list) or len(metadata) != 6
                    or any(type(field) is not int for field in metadata)
                    or not isinstance(body, str) or not body):
                raise ValueError('Invalid cached document')
            key = Path(directory), name
            if key in entries:
                raise ValueError('Duplicate cached document')
            text_bytes += sys.getsizeof(body)
            if text_bytes > MAX_BODY_MEMORY:
                raise ValueError('Cached document text exceeds its memory budget')
            entries[key] = tuple(metadata), body
        return entries

    def save(self, entries):
        self.saved = False
        try:
            with cache_directory() as directory:
                self.replace(directory, entries)
        except (OSError, RuntimeError, ValueError):
            pass  # Cache storage failure leaves the verified in-memory search available.

    def replace(self, directory, entries):
        with preference_lock(self.path):
            if not self.current():
                return
            unlink_cache(STAGING, directory)
            fd = os.open(STAGING, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
        with os.fdopen(fd, 'wb') as stream:
            original = identity(os.fstat(stream.fileno()))
            try:
                self.write(stream, entries)
                with preference_lock(self.path):
                    if self.current() and self.owns_stage(directory, original):
                        os.replace(STAGING, CACHE, src_dir_fd=directory, dst_dir_fd=directory)
                        self.saved = True
            finally:
                if not self.saved:
                    with preference_lock(self.path):
                        if self.owns_stage(directory, original):
                            unlink_cache(STAGING, directory)

    def owns_stage(self, directory, original):
        try:
            return identity(os.stat(STAGING, dir_fd=directory, follow_symlinks=False)) == original
        except FileNotFoundError:
            return False

    def write(self, stream, entries):
        stream.write(encode(self.header))
        for (directory, name), (metadata, body) in entries.items():
            if not body:
                continue
            line = encode([str(directory), name, metadata, body])
            if len(line) <= MAX_LINE and stream.tell() + len(line) <= MAX_BYTES:
                stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())
