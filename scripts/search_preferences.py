"""Shared configuration and private storage for the Launcher index."""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import stat

from session_profile import DIRECTORY_FLAGS, check_directory


LOCATIONS = ('desktop', 'documents', 'downloads')
CACHE = 'file-search-index.jsonl'
STAGING = '.file-search-index.next'


@dataclass(frozen=True)
class SearchPreferences:
    enabled: tuple = LOCATIONS
    cache_token: str = ''

    def document(self):
        value = dict(version=1, locations=list(self.enabled))
        if self.cache_token:
            value['cache_token'] = self.cache_token
        return value

    @classmethod
    def parse(cls, value):
        if (not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] != 1
                or not isinstance(keys := value.get('locations'), list) or len(keys) > len(LOCATIONS)
                or any(key not in LOCATIONS for key in keys) or len(set(keys)) != len(keys)
                or not isinstance(token := value.get('cache_token', ''), str)
                or (token and not re.fullmatch('[0-9a-f]{32}', token))):
            raise ValueError('Invalid search settings')
        return cls(tuple(key for key in LOCATIONS if key in keys), token)


def preferences_path():
    return Path(os.environ['XDG_CONFIG_HOME'])/'file-search.json'


def read_preferences(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return SearchPreferences()
    with os.fdopen(fd, 'rb') as settings:
        metadata = os.fstat(settings.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 1024:
            raise ValueError('Invalid search settings file')
        data = settings.read(1025)
        if len(data) > 1024:
            raise ValueError('Invalid search settings file')
        return SearchPreferences.parse(json.loads(data))


@contextmanager
def preference_lock(path):
    fd = os.open(path.with_suffix('.lock'), os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'rb+') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@contextmanager
def cache_directory():
    fd = os.open(os.environ['XDG_STATE_HOME'], DIRECTORY_FLAGS)
    try:
        check_directory(fd)
        yield fd
    finally:
        os.close(fd)


def unlink_cache(name, directory):
    try:
        os.unlink(name, dir_fd=directory)
    except FileNotFoundError:
        pass


def discard_cache():
    with cache_directory() as directory:
        unlink_cache(STAGING, directory)
        unlink_cache(CACHE, directory)
