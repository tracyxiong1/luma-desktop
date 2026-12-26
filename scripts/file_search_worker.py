"""Ephemeral filename and document indexes for the session launcher's XDG roots."""
import argparse
from codecs import BOM_UTF16_BE, BOM_UTF16_LE
import collections
import ctypes
import heapq
import json
import os
from pathlib import Path
import re
import resource
import select
import stat
import subprocess
import sys
import time

from application_catalog_watch import ENTRY_EVENTS, EVENT, IN_IGNORED, IN_ONLYDIR, IN_Q_OVERFLOW, SELF_EVENTS
from application_content import FIELDS, current_identity
from desktop_package import activate
from document_search_extract import (DOCUMENT_MEMORY, FORMATS, LIMITED, MAX_DOCUMENT_BYTES, MAX_DOCUMENT_TEXT,
                                     NEEDS_OCR, OCR_MEMORY, PARTIAL, UNSUPPORTED)
from ocr_runtime import verify as verify_ocr
from search_index_cache import MAX_BODY_MEMORY, SearchIndexCache
from search_preferences import SearchPreferences

activate()
from luma.files.directory import display
from luma.shell.search import search_text

DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
LIMIT_DIRS = 256
LIMIT_ROWS = 50000
LIMIT_DIRECTORY_ENTRIES = 65536
LIMIT_NAME_BYTES = 48 * 1024 * 1024
LIMIT_RESULTS = 64
SCAN_BATCH = 512
ROOT_RECONCILE_SECONDS = 60
BODY_PROGRESS_INTERVAL = 0.25
TEXT_EXTENSIONS = ('.txt', '.md', '.markdown', '.rst', '.org', '.csv', '.tsv', '.log')
TEXT_MAX_BYTES = 64 * 1024
TEXT_TOTAL_BYTES = 24 * 1024 * 1024
TEXT_MAX_FILES = 4096
DOCUMENT_MAX_FILES = 48
DOCUMENT_TOTAL_BYTES = 32 * 1024 * 1024
DOCUMENT_TIMEOUT = 0.8
OCR_TIMEOUT = 3.5
OCR_MAX_FILES = 8
OCR_TOTAL_SECONDS = 18
BINARY_CONTROLS = re.compile(r'[\x00-\x08\x0b\x0e-\x1f\x7f]')


def read_document(fd, name, identity, limit):
    """Pin a verified regular file before opening it for I/O."""
    try:
        pinned = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        try:
            if current_identity(os.fstat(pinned)) != identity:
                return b''
            with open(f'/proc/self/fd/{pinned}', 'rb') as document:
                data = document.read(limit + 1)
                if len(data) != identity[3] or current_identity(os.fstat(document.fileno())) != identity:
                    return b''
        finally:
            os.close(pinned)
        return data
    except OSError:
        return b''


def read_text(data):
    encoding = 'utf-16' if data.startswith((BOM_UTF16_LE, BOM_UTF16_BE)) else 'utf-8-sig'
    try:
        value = data.decode(encoding)
    except UnicodeError:
        return ''
    return '' if BINARY_CONTROLS.search(value) else search_text(value)


def text_memory(body):
    return sys.getsizeof(body) if body else 0


def extract_document(data, mode, timeout, environment):
    try:
        fd = os.memfd_create('luma-document-text', os.MFD_CLOEXEC)
        with os.fdopen(fd, 'rb+') as result:
            child = subprocess.run(
                [sys.executable, '-Es', str(Path(__file__).with_name('document_search_extract.py')),
                 str(os.getpid()), mode],
                input=data, stdout=result, stderr=subprocess.DEVNULL, timeout=timeout, env=environment)
            if child.returncode not in (0, NEEDS_OCR, PARTIAL):
                return '', child.returncode
            result.seek(0)
            text = result.read(MAX_DOCUMENT_TEXT+1)
            if len(text) > MAX_DOCUMENT_TEXT:
                return '', LIMITED
            return search_text(text.decode('utf-8')), child.returncode
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return '', LIMITED


class OcrBudget:
    def __init__(self):
        self.remaining = OCR_MAX_FILES
        self.seconds = OCR_TOTAL_SECONDS

    @property
    def available(self):
        return self.remaining > 0 and self.seconds > 0

    def extract(self, data):
        if not self.available:
            return '', LIMITED
        self.remaining -= 1
        started = time.monotonic()
        try:
            return extract_document(data, 'pdf-ocr', min(OCR_TIMEOUT, self.seconds),
                                    {'LANG': 'C.UTF-8', 'OMP_THREAD_LIMIT': '1'})
        finally:
            self.seconds -= time.monotonic() - started


def extract_selectable(data, mode, detect_scans):
    if not data:
        return '', UNSUPPORTED
    if mode == 'pdf' and detect_scans:
        mode = 'pdf-detect-scan'
    return extract_document(data, mode, DOCUMENT_TIMEOUT, {'LANG': 'C.UTF-8'})


def read_structured_document(data, mode, ocr=None):
    body, status = extract_selectable(data, mode, ocr is not None)
    if status == NEEDS_OCR:
        recognized, status = ocr.extract(data)
        return (recognized if status in (0, PARTIAL) else body), status != 0
    return body, status not in (0, UNSUPPORTED)


class Contents:
    def __init__(self, cache=None, ocr=None):
        self.refresh = True
        self.pending = collections.deque()
        self.pending_ocr = collections.deque()
        self.cache = cache
        self.ocr = ocr
        self.entries = cache.load() if cache is not None else {}
        self.loaded = set(self.entries)
        self.cache_hits = 0
        self.dirty = cache is not None and cache.invalid
        self.limited = False
        self.document_limits = set()
        self.memory_skips = set()
        self.body_bytes = sum(text_memory(body) for _, body in self.entries.values())

    def reconcile(self, directories):
        allowed, total = {}, 0
        document_count = document_bytes = 0
        self.limited = False
        for directory in sorted(directories):
            _, files, _, _, _ = directories[directory]
            for name in sorted(files):
                _, identity, folder = files[name]
                if folder or not identity[3]:
                    continue
                size = identity[3]
                lower = name.casefold()
                if lower.rpartition('.')[2] in FORMATS:
                    if (size > MAX_DOCUMENT_BYTES or document_count >= DOCUMENT_MAX_FILES
                            or document_bytes + size > DOCUMENT_TOTAL_BYTES):
                        self.limited = True
                        continue
                    document_count += 1
                    document_bytes += size
                elif lower.endswith(TEXT_EXTENSIONS):
                    if (size > TEXT_MAX_BYTES or len(allowed) - document_count >= TEXT_MAX_FILES
                            or total + size > TEXT_TOTAL_BYTES):
                        self.limited = True
                        continue
                    total += size
                else:
                    continue
                allowed[directory, name] = identity
        retained = {key: entry for key, entry in self.entries.items() if allowed.get(key) == entry[0]}
        body_bytes = sum(text_memory(body) for _, body in retained.values())
        if body_bytes < self.body_bytes:
            for key in self.memory_skips:
                entry = retained.pop(key, None)
                if entry is not None:
                    body_bytes -= text_memory(entry[1])
        self.body_bytes = body_bytes
        self.dirty |= len(retained) != len(self.entries)
        self.entries = retained
        self.document_limits.intersection_update(retained)
        self.memory_skips.intersection_update(retained)
        self.cache_hits += len(self.loaded & self.entries.keys())
        self.loaded.clear()
        self.pending = collections.deque((key, identity) for key, identity in allowed.items() if key not in self.entries)
        self.pending_ocr = collections.deque((key, identity) for key, identity in self.pending_ocr
                                             if key in retained and retained[key][0] == identity)
        self.refresh = False

    @staticmethod
    def read(directory_fd, key, identity, limit):
        directory, name = key
        try:
            fd = directory_fd(directory)
            try:
                return read_document(fd, name, identity, limit)
            finally:
                os.close(fd)
        except OSError:
            return b''

    def step(self, directory_fd):
        key, identity = self.pending.popleft()
        mode = key[1].casefold().rpartition('.')[2]
        structured = mode in FORMATS
        data = self.read(directory_fd, key, identity, MAX_DOCUMENT_BYTES if structured else TEXT_MAX_BYTES)
        if structured:
            body, status = extract_selectable(data, mode, self.ocr is not None)
        else:
            body, status = read_text(data), 0
        needs_ocr = status == NEEDS_OCR
        self.store(key, identity, body, limited=status not in (0, UNSUPPORTED, NEEDS_OCR),
                   cacheable=not needs_ocr)
        if needs_ocr and key not in self.memory_skips:
            self.pending_ocr.append((key, identity))
        return structured

    def ocr_step(self, directory_fd):
        if not self.ocr.available:
            self.document_limits.update(key for key, _ in self.pending_ocr)
            self.pending_ocr.clear()
            return
        key, identity = self.pending_ocr.popleft()
        data = self.read(directory_fd, key, identity, MAX_DOCUMENT_BYTES)
        body, status = self.ocr.extract(data) if data else ('', LIMITED)
        if status in (0, PARTIAL):
            self.store(key, identity, body, limited=status == PARTIAL)
        else:
            self.document_limits.add(key)

    def store(self, key, identity, body, *, limited=False, cacheable=True):
        _, previous = self.entries.get(key, (identity, ''))
        old_size, size = text_memory(previous), text_memory(body)
        if self.body_bytes + size - old_size > MAX_BODY_MEMORY:
            self.memory_skips.add(key)
            self.document_limits.add(key)
            self.entries.setdefault(key, (identity, ''))
            return
        self.body_bytes += size - old_size
        if limited:
            self.document_limits.add(key)
        self.entries[key] = identity, body
        self.dirty |= bool(body) and not limited and cacheable

    def flush(self):
        if self.cache is not None and self.dirty and not (self.pending or self.pending_ocr):
            # Keep incomplete bodies in memory so a fresh worker can retry their OCR.
            self.cache.save({key: entry for key, entry in self.entries.items() if key not in self.document_limits})
            self.dirty = False

    def matches(self, terms, exact):
        for (directory, name), (identity, body) in self.entries.items():
            offset = body.find(exact)
            if offset != -1:
                yield (False, offset), directory, name, identity
            elif all(term in body for term in terms):
                yield (True, body.find(terms[0])), directory, name, identity


class Index:
    def __init__(self, home, roots, contents=False, exclude=(), preference=None):
        self.home = home
        self.exclusions = {path.relative_to(home) for path in exclude
                           if path != home and path.is_relative_to(home)}
        candidates = {path.relative_to(home) for path in roots if path != home and path.is_relative_to(home)
                      and all(not part.startswith('.') for part in path.relative_to(home).parts)
                      and path.relative_to(home) not in self.exclusions}
        self.roots = tuple(sorted(candidates))
        self.libc = ctypes.CDLL(None)
        self.libc.inotify_add_watch.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
        self.fd = self.libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        self.directories = {}  # relative path -> (watch, files, children, metadata, name bytes)
        self.watches = {}     # watch -> relative path currently carrying that inode
        self.pending = collections.deque(self.roots)
        self.queued = set(self.roots)
        self.scan = None
        self.capped = set()
        self.rows = 0
        self.name_bytes = 0
        ocr, ocr_signature = None, ''
        if contents:
            try:
                _, ocr_signature = verify_ocr()
                ocr = OcrBudget()
            except (OSError, ValueError, RuntimeError):
                pass  # The optional OCR runtime does not gate other document searches.
        cache = (SearchIndexCache(preference, home, self.roots, self.exclusions, TEXT_MAX_FILES + DOCUMENT_MAX_FILES,
                                  ocr_signature)
                 if contents and preference is not None and preference.cache_token else None)
        self.contents = Contents(cache, ocr) if contents else None

    @property
    def busy(self):
        return bool(self.scan is not None or self.pending
                    or (self.contents and (self.contents.refresh or self.contents.pending or self.contents.pending_ocr)))

    @property
    def limited(self):
        return bool(self.capped or (self.contents and (self.contents.limited or self.contents.document_limits)))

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
        remaining = len(self.directories)
        for previous in list(self.directories):
            if previous == path or previous.is_relative_to(path):
                watch, files, _, _, name_bytes = self.directories.pop(previous)
                self.rows -= len(files)
                self.name_bytes -= name_bytes
                self.unwatch(watch, previous)
                if self.contents:
                    self.contents.refresh = True
        self.capped.difference_update({capped for capped in self.capped if capped.is_relative_to(path)})
        if len(self.directories) != remaining:
            self.retry_capped()

    def retry_capped(self, exclude=None):
        for path in sorted(self.capped):
            if path != exclude:
                self.queue(path)

    def unwatch(self, watch, path):
        if watch >= 0 and self.watches.get(watch) == path:
            del self.watches[watch]
            self.libc.inotify_rm_watch(self.fd, watch)

    def directory_stamp(self, path):
        try:
            fd = self.directory_fd(path)
            try:
                return current_identity(os.fstat(fd))
            finally:
                os.close(fd)
        except OSError:
            return None

    def scan_directory(self, path):
        if path not in self.roots:
            parent = self.directories.get(path.parent)
            if parent is None or path not in parent[2]:
                self.capped.discard(path)
                return
        if path not in self.directories and len(self.directories) >= LIMIT_DIRS:
            self.capped.add(path)
            return
        try:
            fd = self.directory_fd(path)
        except OSError:
            self.forget(path)
            return

        old_watch, old_files, old_children, _, old_name_bytes = self.directories.get(path, (-1, {}, set(), None, 0))
        watch = -1
        try:
            stamp = current_identity(os.fstat(fd))
            if self.fd >= 0:
                watch = self.libc.inotify_add_watch(
                    self.fd, os.fsencode(f'/proc/self/fd/{fd}'), ENTRY_EVENTS | SELF_EVENTS | IN_ONLYDIR)
            if watch >= 0:
                self.watches[watch] = path
            if old_watch != watch:
                self.unwatch(old_watch, path)
            files, children = {}, set()
            allowance = LIMIT_ROWS - (self.rows - len(old_files))
            name_allowance = LIMIT_NAME_BYTES - (self.name_bytes - old_name_bytes)
            name_bytes = 0
            capped = False
            with os.scandir(fd) as entries:
                for index, entry in enumerate(entries):
                    if index >= LIMIT_DIRECTORY_ENTRIES:
                        capped = True
                        break
                    if index and index % SCAN_BATCH == 0:
                        yield
                    if entry.name.startswith('.'):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                        folder = stat.S_ISDIR(info.st_mode)
                        current = path/entry.name
                        if current in self.exclusions:
                            continue
                        if not folder and not stat.S_ISREG(info.st_mode):
                            continue
                        mode = os.R_OK | (os.X_OK if folder else 0)
                        if not os.access(entry.name, mode, dir_fd=fd, effective_ids=True, follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    name = entry.name
                    normalized = search_text(display(name))
                    cost = sys.getsizeof(name) + sys.getsizeof(normalized)
                    if len(files) >= allowance or name_bytes + cost > name_allowance:
                        capped = True
                        break
                    name_bytes += cost
                    files[name] = (normalized, current_identity(info), folder)
                    if folder:
                        children.add(current)
        except OSError:
            self.unwatch(watch, path)
            self.forget(path)
            return
        finally:
            os.close(fd)
        current = self.directory_stamp(path)
        if current is None or current[:2] != stamp[:2]:
            self.unwatch(watch, path)
            self.forget(path)
            if current is not None:
                self.queue(path)
            return
        if capped:
            self.capped.add(path)
        else:
            self.capped.discard(path)
        self.directories[path] = (watch, files, children, current, name_bytes)
        self.rows += len(files) - len(old_files)
        self.name_bytes += name_bytes - old_name_bytes
        if len(files) < len(old_files) or name_bytes < old_name_bytes:
            self.retry_capped(exclude=path)
        if self.contents and files != old_files:
            self.contents.refresh = True
        replaced = {child for child in old_children & children
                    if old_files[child.name][1][:2] != files[child.name][1][:2]}
        for removed in (old_children - children) | replaced:
            if removed not in self.roots:
                self.forget(removed)
        for added in sorted(children - self.directories.keys()):
            self.queue(added)
        if current != stamp:
            self.queue(path)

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

    def retry(self, *, refresh_roots=False):
        # Retry once per polling interval. Queued unwatched directories will
        # install watches as part of their regular identity-checked rescan.
        if self.fd < 0:
            self.fd = self.libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        # A configured root may appear or change through an unwatched ancestor.
        # On filesystems without watches, periodically refresh affected branches.
        for path in self.roots:
            previous = self.directories.get(path)
            if refresh_roots or previous is None or self.directory_stamp(path) != previous[3]:
                self.queue(path)
        for path, (watch, *_) in self.directories.items():
            if watch < 0:
                self.queue(path)

    def advance(self):
        for _ in range(8):
            if self.scan is None:
                if not self.pending:
                    break
                path = self.pending.popleft()
                self.queued.remove(path)
                self.scan = self.scan_directory(path)
            try:
                next(self.scan)
                return
            except StopIteration:
                self.scan = None
        if self.pending or self.contents is None:
            return
        if self.contents.refresh:
            self.contents.reconcile(self.directories)
        if self.contents.pending:
            for _ in range(min(8, len(self.contents.pending))):
                if self.contents.step(self.directory_fd):
                    break
        elif self.contents.pending_ocr:
            self.contents.ocr_step(self.directory_fd)
        self.contents.flush()

    def content_candidates(self, terms, exact):
        for rank, directory, name, identity in self.contents.matches(terms, exact):
            snapshot = self.directories.get(directory)
            entry = snapshot[1].get(name) if snapshot is not None else None
            if entry is not None and entry[1] == identity:
                normalized, _, folder = entry
                yield (rank + (normalized, str(directory), name), directory, name, identity, folder)

    def name_candidates(self, terms, exact):
        for directory, (_, files, *_) in self.directories.items():
            relative = str(directory)
            parent = search_text(display(relative))
            for name, (normalized, identity, folder) in files.items():
                if all(term in normalized or term in parent for term in terms):
                    rank = (normalized != exact, not all(term in normalized for term in terms),
                            not normalized.startswith(terms[0]), normalized, relative, name)
                    yield rank, directory, name, identity, folder

    def find(self, query):
        terms = search_text(query).split()
        if not terms:
            return [], False
        exact = ' '.join(terms)
        candidates = list(self.content_candidates(terms, exact) if self.contents
                          else self.name_candidates(terms, exact))
        results = []
        heapq.heapify(candidates)
        while candidates:
            _, directory, name, identity, folder = heapq.heappop(candidates)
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
            if len(results) == LIMIT_RESULTS:
                return results, True
            source = dict(zip(FIELDS, identity))
            results.append(dict(name=display(name), detail=display(str(directory)), folder=folder,
                                uri=(self.home/directory/name).as_uri(), identity=source, target_identity=source))
        return results, False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('parent', type=int)
    parser.add_argument('home', type=Path)
    parser.add_argument('mode', choices=('names', 'contents'))
    parser.add_argument('roots', type=Path, nargs='*')
    parser.add_argument('--exclude', type=Path, nargs='*', default=[])
    parser.add_argument('--cache-policy', type=lambda value: SearchPreferences.parse(json.loads(value)))
    args = parser.parse_args()
    resource.setrlimit(resource.RLIMIT_AS, (DOCUMENT_MEMORY, OCR_MEMORY))
    if ctypes.CDLL(None).prctl(1, 9, 0, 0, 0) or os.getppid() != args.parent:
        return 1
    index = Index(args.home, args.roots, contents=args.mode == 'contents', exclude=args.exclude,
                  preference=args.cache_policy)
    os.set_blocking(0, False)
    incoming = b''
    request, query, sent = 0, '', None
    next_progress = 0
    next_scan = time.monotonic() + 5
    next_root_reconcile = time.monotonic() + ROOT_RECONCILE_SECONDS
    while True:
        now = time.monotonic()
        reads = [0] if index.fd < 0 else [0, index.fd]
        ready, _, _ = select.select(reads, [], [], 0 if index.busy else max(0, next_scan-now))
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
            refresh_roots = now >= next_root_reconcile
            index.retry(refresh_roots=refresh_roots)
            next_scan = now + 5
            if refresh_roots:
                next_root_reconcile = now + ROOT_RECONCILE_SECONDS
        index.advance()
        now = time.monotonic()
        busy = index.busy
        remaining_ocr = (len(index.contents.pending_ocr)
                         if index.contents is not None and not index.contents.pending else 0)
        if request and (not busy or sent is None or request != sent['id'] or not sent['busy']
                        or index.contents is not None and now >= next_progress
                        or remaining_ocr and not sent.get('remaining_ocr', 0)):
            rows, truncated = index.find(query)
            result = dict(id=request, rows=rows, busy=busy, limited=index.limited or truncated,
                          directories=len(index.directories))
            if index.contents is not None:
                result['indexed_files'] = len(index.contents.entries)
                result['remaining_ocr'] = remaining_ocr
                if index.contents.cache:
                    result.update(cache_hits=index.contents.cache_hits, cache_saved=index.contents.cache.saved)
                next_progress = now + BODY_PROGRESS_INTERVAL
            if result != sent:
                print(json.dumps(result, ensure_ascii=True), flush=True)
                sent = result


if __name__ == '__main__':
    raise SystemExit(main())
