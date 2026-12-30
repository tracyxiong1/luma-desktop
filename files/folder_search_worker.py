"""Bounded, metadata-only search for an explicitly selected Files folder."""
from contextlib import closing
import os
from pathlib import Path
import stat
import time
from urllib.parse import unquote_to_bytes, urlsplit

from file_search_worker import DIRECTORY, Index
from filename_jump import fold_name
from scan import display, read_mounts, stat_identity
from session_profile import PROFILE_LOCK
from trash_entries import mount_id


def private_directory(fd):
    def present(name):
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
            return True
        except FileNotFoundError:
            return False

    return (present(PROFILE_LOCK) or present('remote-url') or
            (present('session.json') and (present('shell-state.json') or present('application-service-state.json'))))


class FolderIndex(Index):
    """Use the Launcher index limits, ranking heap and checked file identities.

    An explicit Files search has a single user-selected scope. It may include
    Home itself, never requests document bodies and does not keep an index.
    """

    def __init__(self, home, root, identity, excluded, query):
        relative = root.relative_to(home)
        if (home == Path('/') or not home.is_absolute() or any(part.startswith('.') for part in relative.parts)
                or any(root.is_relative_to(path) for path in excluded)):
            raise ValueError('Unavailable search scope')
        self.root = relative
        self.identity = identity
        self.needle = fold_name(query)
        self.mount = None
        super().__init__(home, (), exclude=excluded)
        # This is a one-shot snapshot, not a resident index.
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
        self.roots = (relative,)
        self.queue(relative)

    def close(self):
        if self.scan is not None:
            self.scan.close()

    def directory_fd(self, path):
        # Check every component again on both traversal and reveal. A parent
        # could have become a link, a mount or a private session since the search.
        if not path.is_relative_to(self.root) or any(part.startswith('.') for part in path.parts):
            raise PermissionError()
        current = Path()
        fd = os.open(self.home, DIRECTORY)
        try:
            for part in (None, *path.parts):
                if part is not None:
                    current /= part
                    if current in self.exclusions:
                        raise PermissionError()
                    child = os.open(part, DIRECTORY, dir_fd=fd)
                    os.close(fd)
                    fd = child
                mount = mount_id(fd)
                if self.mount is None:
                    self.mount = mount
                if mount != self.mount or private_directory(fd):
                    raise PermissionError()
                if current == self.root:
                    info = os.fstat(fd)
                    if self.identity != dict(dev=info.st_dev, ino=info.st_ino):
                        raise PermissionError()
            return fd
        except (OSError, ValueError):
            os.close(fd)
            raise

    def name_candidates(self, _terms, _exact):
        # Keep the visible folder filter's literal Unicode matching. A parent
        # name must not make every file beneath it a match.
        for directory, (_, files, *_) in self.directories.items():
            for name, (_, identity, folder) in files.items():
                if folder and directory/name not in self.directories:
                    continue
                folded = fold_name(display(name))
                if self.needle in folded:
                    rank = (folded != self.needle, not folded.startswith(self.needle), folded, str(directory), name)
                    yield rank, directory, name, identity, folder

    def matches(self, path, identity):
        relative = path.relative_to(self.home)
        if any(part.startswith('.') for part in relative.parts) or relative in self.exclusions:
            return False
        fd = self.directory_fd(relative.parent)
        try:
            info = os.stat(relative.name, dir_fd=fd, follow_symlinks=False)
            if stat_identity(info) != identity:
                return False
            if stat.S_ISDIR(info.st_mode):
                os.close(self.directory_fd(relative))
            elif not stat.S_ISREG(info.st_mode):
                return False
            return os.access(relative.name, os.R_OK, dir_fd=fd, effective_ids=True, follow_symlinks=False)
        finally:
            os.close(fd)


def search_folder(request):
    home, root = Path.home(), Path(request['path'])
    if not request['query'].strip():
        return dict(rows=[], limited=False)
    excluded = {Path(path) for path in request['exclude']}
    for key in ('XDG_RUNTIME_DIR', 'XDG_CONFIG_HOME', 'XDG_STATE_HOME', 'XDG_CACHE_HOME',
                'XDG_DATA_HOME', 'LUMA_REMOTE_FILE_ROOT', 'LUMA_APPLICATION_STATE_DIR'):
        if path := os.environ.get(key):
            excluded.add(Path(path))
    try:
        with open('/proc/self/mountinfo', 'rb') as table:
            excluded.update(Path(path) for path, _, _ in read_mounts(table).values()
                            if Path(path) != home and Path(path).is_relative_to(home))
        with closing(FolderIndex(home, root, request['directory_identity'], excluded, request['query'])) as index:
            if target := request.get('target'):
                try:
                    return dict(matches=index.matches(Path(target['path']), target['identity']))
                except (OSError, ValueError):
                    return dict(matches=False)
            deadline = time.monotonic() + 4
            while index.busy and time.monotonic() < deadline:
                index.advance()
            if index.root not in index.directories:
                return dict(unavailable=True)
            rows, truncated = index.find(request['query'])
            results = []
            for row in rows:
                path = Path(os.fsdecode(unquote_to_bytes(urlsplit(row['uri']).path)))
                relative = path.parent.relative_to(root)
                results.append(dict(name=row['name'], folder=row['folder'],
                                    detail=display(relative) if relative.parts else '',
                                    path=str(path), identity=row['identity']))
            return dict(rows=results, limited=index.limited or truncated or index.busy)
    except (OSError, ValueError):
        return dict(unavailable=True)
