"""Ephemeral, incremental filename index for the session launcher's XDG roots."""
import collections
import ctypes
import json
import os
from pathlib import Path
import resource
import select
import stat
import sys
import time

from application_catalog_watch import ENTRY_EVENTS, EVENT, IN_IGNORED, IN_ONLYDIR, IN_Q_OVERFLOW, SELF_EVENTS
from application_content import FIELDS, current_identity

ROOT = Path(__file__).resolve().parents[1]
sys.path.extend((str(ROOT/'files'), str(ROOT/'shell')))
from catalog_search import search_text
from scan import display

DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
LIMIT_DIRS = 256
LIMIT_ROWS = 20000
LIMIT_DIRECTORY_ENTRIES = 8192
LIMIT_RESULTS = 64


class Index:
    def __init__(self, home, roots):
        self.home = home
        candidates = {path.relative_to(home) for path in roots if path != home and path.is_relative_to(home)
                      and all(not part.startswith('.') for part in path.relative_to(home).parts)}
        self.roots = tuple(sorted(path for path in candidates if candidates.isdisjoint(path.parents)))
        self.libc = ctypes.CDLL(None)
        self.libc.inotify_add_watch.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
        self.fd = self.libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        self.directories = {}  # relative path -> (watch, files, children)
        self.watches = {}     # watch -> relative path currently carrying that inode
        self.pending = collections.deque(self.roots)
        self.queued = set(self.roots)
        self.limit = False
        self.rows = 0

    def queue(self, path):
        if path not in self.queued:
            self.queued.add(path)
            self.pending.append(path)

    def directory_fd(self, path):
        fd = os.open(self.home, DIRECTORY)
        try:
            for part in path.parts:
                child = os.open(part, DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = child
            return fd
        except OSError:
            os.close(fd)
            raise

    def forget(self, path):
        for previous in list(self.directories):
            if previous == path or previous.is_relative_to(path):
                watch, files, _ = self.directories.pop(previous)
                self.rows -= len(files)
                self.unwatch(watch, previous)

    def unwatch(self, watch, path):
        if watch >= 0 and self.watches.get(watch) == path:
            del self.watches[watch]
            self.libc.inotify_rm_watch(self.fd, watch)

    def step(self):
        path = self.pending.popleft()
        self.queued.remove(path)
        if path not in self.roots:
            parent = self.directories.get(path.parent)
            if parent is None or path not in parent[2]:
                return
        if path not in self.directories and len(self.directories) >= LIMIT_DIRS:
            self.limit = True
            return
        try:
            fd = self.directory_fd(path)
        except OSError:
            self.forget(path)
            return

        old_watch, old_files, old_children = self.directories.get(path, (-1, {}, set()))
        watch = -1 if self.fd < 0 else self.libc.inotify_add_watch(
            self.fd, os.fsencode(f'/proc/self/fd/{fd}'), ENTRY_EVENTS | SELF_EVENTS | IN_ONLYDIR)
        if watch >= 0:
            self.watches[watch] = path
        if old_watch != watch:
            self.unwatch(old_watch, path)
        files, children = {}, set()
        allowance = LIMIT_ROWS - (self.rows - len(old_files))
        try:
            with os.scandir(fd) as entries:
                for index, entry in enumerate(entries):
                    if index >= LIMIT_DIRECTORY_ENTRIES or len(files) >= allowance:
                        self.limit = True
                        break
                    if entry.name.startswith('.'):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                        folder = stat.S_ISDIR(info.st_mode)
                        if not folder and not stat.S_ISREG(info.st_mode):
                            continue
                        mode = os.R_OK | (os.X_OK if folder else 0)
                        if not os.access(entry.name, mode, dir_fd=fd, effective_ids=True, follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    current = path/entry.name
                    files[entry.name] = (search_text(display(entry.name)), current_identity(info), folder)
                    if folder:
                        children.add(current)
        except OSError:
            self.unwatch(watch, path)
            self.forget(path)
            return
        finally:
            os.close(fd)
        self.directories[path] = (watch, files, children)
        self.rows += len(files) - len(old_files)
        replaced = {child for child in old_children & children
                    if old_files[child.name][1][:2] != files[child.name][1][:2]}
        for removed in (old_children - children) | replaced:
            if removed not in self.roots:
                self.forget(removed)
        for added in sorted(children - self.directories.keys()):
            self.queue(added)

    def events(self):
        try:
            raw = os.read(self.fd, 65536)
        except BlockingIOError:
            return
        offset = 0
        while offset < len(raw):
            watch, mask, _, length = EVENT.unpack_from(raw, offset)
            offset += EVENT.size + length
            if mask & IN_Q_OVERFLOW:
                self.reconcile()
            elif (path := self.watches.get(watch)) is not None:
                if mask & (SELF_EVENTS | IN_IGNORED):
                    self.queue(path.parent if path.parent in self.directories else path)
                self.queue(path)

    def reconcile(self):
        for path in dict.fromkeys((*self.roots, *self.directories)):
            self.queue(path)

    def retry(self):
        # A configured root may appear or change through an unwatched ancestor.
        # On filesystems without watches, periodically refresh affected branches.
        for path in self.roots:
            self.queue(path)
        for path, (watch, _, _) in self.directories.items():
            if watch < 0:
                self.queue(path)

    def find(self, query):
        terms = search_text(query).split()
        if not terms:
            return []
        exact = ' '.join(terms)
        candidates = []
        for directory, (_, files, _) in self.directories.items():
            parent = search_text(display(str(directory)))
            for name, (normalized, identity, folder) in files.items():
                if all(term in normalized or term in parent for term in terms):
                    rank = (normalized != exact, not all(term in normalized for term in terms),
                            not normalized.startswith(terms[0]), normalized, str(directory), name)
                    candidates.append((rank, directory, name, identity, folder))
        results = []
        for _, directory, name, identity, folder in sorted(candidates):
            try:
                fd = self.directory_fd(directory)
                try:
                    metadata = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    mode = os.R_OK | (os.X_OK if folder else 0)
                    if (current_identity(metadata) != identity
                            or not os.access(name, mode, dir_fd=fd, effective_ids=True, follow_symlinks=False)):
                        continue
                finally:
                    os.close(fd)
            except OSError:
                continue
            source = dict(zip(FIELDS, identity))
            results.append(dict(name=display(name), detail=display(str(directory)), folder=folder,
                                uri=(self.home/directory/name).as_uri(), identity=source, target_identity=source))
            if len(results) == LIMIT_RESULTS:
                break
        return results


def main():
    parent, home, *roots = sys.argv[1:]
    resource.setrlimit(resource.RLIMIT_AS, (192 * 1024 * 1024,) * 2)
    if ctypes.CDLL(None).prctl(1, 9, 0, 0, 0) or os.getppid() != int(parent):
        return 1
    index = Index(Path(home), [Path(path) for path in roots])
    os.set_blocking(0, False)
    reads = [0] if index.fd < 0 else [0, index.fd]
    incoming = b''
    request, query, sent = 0, '', None
    next_scan = time.monotonic() + 5
    while True:
        now = time.monotonic()
        ready, _, _ = select.select(reads, [], [], 0 if index.pending else max(0, next_scan-now))
        now = time.monotonic()
        if 0 in ready:
            block = os.read(0, 8192)
            if not block:
                return 0
            incoming += block
            if len(incoming) > 65536:
                return 1
            while b'\n' in incoming:
                line, _, incoming = incoming.partition(b'\n')
                entry = json.loads(line)
                request, query = entry['id'], entry['query'][:512]
        if index.fd in ready:
            index.events()
        if now >= next_scan:
            index.retry()
            next_scan = now + 5
        for _ in range(min(8, len(index.pending))):
            index.step()
        if request and (not index.pending or sent is None or request != sent['id']):
            result = dict(id=request, rows=index.find(query), busy=bool(index.pending), limited=index.limit,
                          directories=len(index.directories))
            if result != sent:
                print(json.dumps(result, ensure_ascii=True), flush=True)
                sent = result


if __name__ == '__main__':
    raise SystemExit(main())
