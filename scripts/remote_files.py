"""Read and publish only the two directories owned by this remote session."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
from tempfile import TemporaryFile
import threading
import time
import unicodedata
from zipfile import ZipFile, ZipInfo

MAX_FILE_BYTES = 128 * 1024 * 1024
MAX_MEMBER_BYTES = 32 * 1024 * 1024
MAX_INBOX_BYTES = 256 * 1024 * 1024
MAX_ITEMS = 128
MAX_LIST_SCAN = 1024
MAX_OUTBOX_QUERY = 128
# A maximum-length name can double in JSON due to quoting. One additional
# entry may be needed to validate an interrupted single-file download.
MAX_OUTBOX_LIST_REQUEST = 66 * 1024
BLOCK_BYTES = 64 * 1024
MAX_NAME_BYTES = 240
MAX_BATCH_FILES = 16
MAX_BATCH_BYTES = 128 * 1024 * 1024
MAX_ARCHIVE_BYTES = MAX_BATCH_BYTES + 1024 * 1024
MAX_DIRECTORY_ENTRIES = 256
MAX_DIRECTORY_DEPTH = 8
MAX_ARCHIVE_PATH_BYTES = 1024
MAX_DIRECTORY_MANIFEST_BYTES = 384 * 1024
UPLOAD_RESUME_SECONDS = 600
# Allow large transfers time to move their bytes on a narrow link. Socket
# inactivity and the lease and file checks are enforced separately.
TRANSFER_BUDGET_BYTES_PER_SECOND = 64 * 1024
CAPABILITY = dict(max_bytes=MAX_FILE_BYTES, member_bytes=MAX_MEMBER_BYTES,
                  inbox_bytes=MAX_INBOX_BYTES, max_items=MAX_ITEMS,
                  batch_files=MAX_BATCH_FILES, batch_bytes=MAX_BATCH_BYTES, archive_bytes=MAX_ARCHIVE_BYTES,
                  directory_entries=MAX_DIRECTORY_ENTRIES, directory_depth=MAX_DIRECTORY_DEPTH,
                  directory_path_bytes=MAX_ARCHIVE_PATH_BYTES, directory_manifest_bytes=MAX_DIRECTORY_MANIFEST_BYTES,
                  transfer_budget_bytes_per_second=TRANSFER_BUDGET_BYTES_PER_SECOND)
DIRECTORIES = ('Inbox', 'Outbox', '.staging')
PART_NAME = re.compile(r'upload-[a-f0-9]{32}\Z')
DIRECTORY_PART_NAME = re.compile(r'directory-[a-f0-9]{32}\Z')
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
RENAME_NOREPLACE = 1


class FileError(Exception):
    def __init__(self, reason, status=409):
        super().__init__(reason)
        self.reason = reason
        self.status = status


@dataclass(frozen=True)
class UploadOffer:
    ticket: str
    name: str
    size: int
    manifest_bytes: int = 0
    manifest_revision: str | None = None

    @property
    def payload_bytes(self):
        return self.size - self.manifest_bytes


@dataclass
class UploadProgress:
    offer: UploadOffer
    lock_generation: int
    temporary: str | None
    expires: float
    offset: int = 0
    published_revision: str | None = None

    def reply(self):
        return dict(offset=self.offset, complete=self.temporary is None)


def check_name(name):
    if (not isinstance(name, str) or not name or name.startswith('.') or name != name.strip()
            or any(c in '/\\' or unicodedata.category(c) in ('Cc', 'Cf', 'Cs') for c in name)
            or len(name.encode('utf-8')) > MAX_NAME_BYTES):
        raise FileError('file_name', 400)
    return name


def readable_file(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= MAX_FILE_BYTES


def revision(info):
    fields = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return hashlib.sha256(':'.join(map(str, fields)).encode('ascii')).hexdigest()


def outbox_entry(name, info):
    if stat.S_ISDIR(info.st_mode):
        return dict(name=name, revision=revision(info))
    if readable_file(info):
        return dict(name=name, revision=revision(info), bytes=info.st_size)


def fold_outbox_name(value):
    return unicodedata.normalize('NFC', value.casefold())


def archive_key(name):
    if name.endswith('.') or any(char in '<>:"|?*' for char in name):
        raise FileError('archive_names', 400)
    return unicodedata.normalize('NFC', name).casefold()


def mount_id(fd):
    with open(f'/proc/self/fdinfo/{fd}') as info:
        for line in info:
            if line.startswith('mnt_id:'):
                return int(line.split()[1])
    raise FileError('file_unavailable', 503)


def zip_info(name, info):
    # ZIP timestamps cover 1980 through 2107.
    stamp = time.gmtime(min(max(info.st_mtime, 315532800), 4354819198))[:6]
    return ZipInfo(name, stamp)


def write_zip_file(archive, name, source, size, authorize):
    entry = zip_info(name, os.fstat(source.fileno()))
    # ZipFile's default records permissions without a file type. Info-ZIP
    # then reports '?' and readers such as Xarchiver cannot list the file.
    entry.external_attr = (stat.S_IFREG | 0o600) << 16
    entry.file_size = size
    with archive.open(entry, mode='w') as target:
        for block in blocks(source, size, authorize):
            target.write(block)


def completed_archive(bundle, authorize):
    authorize(force=True)
    size = bundle.tell()
    if size > MAX_ARCHIVE_BYTES:
        raise FileError('archive_limits', 413)
    bundle.seek(0)
    return bundle, size


def check_offer(data):
    if not isinstance(data, dict):
        raise FileError('file_request', 400)
    name = check_name(data.get('name'))
    expected = data.get('revision')
    if not isinstance(expected, str) or not re.fullmatch(r'[a-f0-9]{64}', expected):
        raise FileError('file_changed')
    return name, expected


def check_upload_offer(ticket, name, size, manifest_bytes=0, manifest_revision=None):
    if not isinstance(ticket, str) or not re.fullmatch(r'[a-f0-9]{32}', ticket):
        raise FileError('file_upload_identity', 400)
    if type(size) is not int or size < 0:
        raise FileError('file_request', 400)
    if (type(manifest_bytes) is not int or not 0 <= manifest_bytes <= min(size, MAX_DIRECTORY_MANIFEST_BYTES)
            or (not manifest_bytes and manifest_revision is not None)):
        raise FileError('file_request', 400)
    if manifest_bytes and (not isinstance(manifest_revision, str) or
                           not re.fullmatch(r'[a-f0-9]{64}', manifest_revision)):
        raise FileError('file_upload_identity', 400)
    if size - manifest_bytes > (MAX_BATCH_BYTES if manifest_bytes else MAX_FILE_BYTES):
        raise FileError('file_size', 413)
    return UploadOffer(ticket, check_name(name), size, manifest_bytes, manifest_revision)


def blocks(source, size, authorize):
    remaining = size
    while remaining:
        authorize()
        block = source.read(min(remaining, BLOCK_BYTES))
        if not block:
            raise FileError('file_changed')
        remaining -= len(block)
        yield block


def read_upload(read, remaining, authorize):
    while remaining:
        authorize()
        part = read(min(remaining, BLOCK_BYTES))
        if not part:
            raise FileError('file_incomplete', 400)
        remaining -= len(part)
        yield part


def read_directory_manifest(read, size, authorize, expected=None):
    raw = b''.join(read_upload(read, size, authorize))
    if expected is not None and hashlib.sha256(raw).hexdigest() != expected:
        raise FileError('file_upload_identity', 400)
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        raise FileError('file_request', 400) from None


def directory_upload_manifest(manifest):
    if not isinstance(manifest, dict) or not isinstance(manifest.get('entries'), list):
        raise FileError('file_request', 400)
    name = check_name(manifest.get('name'))
    archive_key(name)
    rows = manifest['entries']
    if len(rows) >= MAX_DIRECTORY_ENTRIES:
        raise FileError('archive_limits', 413)
    directories = {()}
    files = []
    keys = set()
    total = 0
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('path'), list) or not row['path']:
            raise FileError('directory_structure', 400)
        path = tuple(check_name(part) for part in row['path'])
        size = row.get('size')
        depth = len(path) + (size is None)
        if depth > MAX_DIRECTORY_DEPTH or len('/'.join((name,*path)).encode('utf-8')) > MAX_ARCHIVE_PATH_BYTES:
            raise FileError('archive_limits', 413)
        key = tuple(archive_key(part) for part in path)
        if key in keys:
            raise FileError('archive_names', 400)
        keys.add(key)
        if size is None:
            directories.add(path)
        else:
            if type(size) is not int or size < 0:
                raise FileError('file_request', 400)
            total += size
            if size > MAX_MEMBER_BYTES or total > MAX_BATCH_BYTES:
                raise FileError('archive_limits', 413)
            files.append((path,size))
    if any(path[:-1] not in directories for path in directories if path) or any(
            path[:-1] not in directories for path, _ in files):
        raise FileError('directory_structure', 400)
    return name, sorted(directories), files, total


class FileTransfer:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.pending_upload = None
        self.active_upload = None

    def prepare(self):
        self.path.mkdir(mode=0o700)
        for name in DIRECTORIES:
            (self.path / name).mkdir(mode=0o700)

    @contextmanager
    def directories(self, *names):
        with ExitStack() as close:
            root = os.open(self.path, DIRECTORY_FLAGS)
            close.callback(os.close, root)
            result = []
            for name in names:
                fd = os.open(name, DIRECTORY_FLAGS, dir_fd=root)
                close.callback(os.close, fd)
                result.append(fd)
            yield result

    def cleanup_staging(self):
        with self.directories('.staging') as (directory,), os.scandir(directory) as rows:
            for row in rows:
                if PART_NAME.fullmatch(row.name) and row.is_file(follow_symlinks=False):
                    os.unlink(row.name, dir_fd=directory)
                if DIRECTORY_PART_NAME.fullmatch(row.name) and row.is_dir(follow_symlinks=False):
                    shutil.rmtree(row.name, dir_fd=directory)

    def inbox_entry(self, name):
        with self.directories('Inbox') as (inbox,):
            item = os.stat(check_name(name), dir_fd=inbox, follow_symlinks=False)
            if not (readable_file(item) or stat.S_ISDIR(item.st_mode)):
                raise FileError('file_changed')
            return os.fstat(inbox), item

    def list_outbox(self, query='', tracked=None):
        if not isinstance(query, str) or len(query) > MAX_OUTBOX_QUERY:
            raise FileError('file_request', 400)
        if tracked is not None and (not isinstance(tracked, list) or len(tracked) > MAX_ITEMS + 1):
            raise FileError('file_request', 400)
        tracked = dict.fromkeys(check_name(name) for name in tracked or ())
        needle = fold_outbox_name(query.strip())
        available = []
        folders = []
        retained = {}
        truncated = False
        with self.directories('Outbox') as (directory,), os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= MAX_LIST_SCAN:
                    truncated = True
                    break
                try:
                    name = check_name(entry.name)
                    if needle and needle not in fold_outbox_name(name):
                        continue
                    info = entry.stat(follow_symlinks=False)
                except (FileError, OSError):
                    continue
                if row := outbox_entry(name, info):
                    if len(available) + len(folders) >= MAX_ITEMS:
                        truncated = True
                        break
                    (available if 'bytes' in row else folders).append(row)
                    if name in tracked:
                        retained[name] = row
            # Validate selections outside the current results too. A visible
            # selection uses the very same file identity as its result row.
            for name in tracked.keys() - retained.keys():
                try:
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                except OSError:
                    continue
                if row := outbox_entry(name, info):
                    retained[name] = row
        available.sort(key=lambda row: row['name'].casefold())
        folders.sort(key=lambda row: row['name'].casefold())
        result = dict(files=available, directories=folders, truncated=truncated)
        if tracked:
            result['tracked'] = [retained[name] for name in tracked if name in retained]
        return result

    @staticmethod
    def check_inbox(directory, name, size):
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileError('file_exists')
        used = size
        scanned = 0

        def count(folder, depth):
            nonlocal used, scanned
            if depth > MAX_DIRECTORY_DEPTH:
                raise FileError('inbox_full')
            with os.scandir(folder) as entries:
                for index, entry in enumerate(entries, 1):
                    scanned += 1
                    if (depth == 0 and index >= MAX_ITEMS) or scanned > MAX_ITEMS*MAX_DIRECTORY_ENTRIES:
                        raise FileError('inbox_full')
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISREG(info.st_mode):
                            used += info.st_size
                            if used > MAX_INBOX_BYTES:
                                raise FileError('inbox_full')
                        elif stat.S_ISDIR(info.st_mode):
                            fd = os.open(entry.name, DIRECTORY_FLAGS, dir_fd=folder)
                            try:
                                count(fd, depth+1)
                            finally:
                                os.close(fd)
                    except FileNotFoundError:
                        continue
        count(directory, 0)

    def publish_upload(self, inbox, staging, temporary, name, size, authorize):
        self.check_inbox(inbox, name, size)
        authorize(force=True)
        try:
            os.link(temporary, name, src_dir_fd=staging, dst_dir_fd=inbox, follow_symlinks=False)
        except FileExistsError:
            raise FileError('file_exists') from None

    def upload(self, name, size, read, authorize):
        with self.directories('Inbox', '.staging') as (inbox, staging):
            self.check_inbox(inbox, name, size)
            temporary = 'upload-' + secrets.token_hex(16)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600,
                         dir_fd=staging)
            try:
                with os.fdopen(fd, 'wb') as output:
                    for part in read_upload(read, size, authorize):
                        output.write(part)
                    output.flush()
                    os.fsync(output.fileno())
                self.publish_upload(inbox, staging, temporary, name, size, authorize)
            finally:
                os.unlink(temporary, dir_fd=staging)

    def upload_directory(self, manifest, length, read, authorize, *, expected_name=None, pending=None):
        name, directories, files, total = directory_upload_manifest(manifest)
        if expected_name is not None and name != expected_name:
            raise FileError('file_upload_identity', 400)
        if length != total:
            raise FileError('file_request', 400)
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        with self.directories('Inbox', '.staging') as (inbox, staging):
            self.check_inbox(inbox, name, total)
            temporary = 'directory-' + secrets.token_hex(16)
            staged_root = Path(f'/proc/self/fd/{staging}')/temporary
            staged_root.mkdir(mode=0o700)
            published = False
            try:
                for path in directories:
                    if path:
                        authorize()
                        staged_root.joinpath(*path).mkdir(mode=0o700)
                for path, size in files:
                    authorize()
                    temporary_file = staged_root.joinpath(*path)
                    fd = os.open(temporary_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                    with os.fdopen(fd, 'wb') as output:
                        for part in read_upload(read, size, authorize):
                            output.write(part)
                        output.flush()
                        os.fsync(output.fileno())
                self.check_inbox(inbox, name, total)
                authorize(force=True)
                directory = os.open(temporary, DIRECTORY_FLAGS, dir_fd=staging)
                try:
                    if rename(staging, os.fsencode(temporary), inbox, os.fsencode(name), RENAME_NOREPLACE):
                        error = ctypes.get_errno()
                        if error == errno.EEXIST:
                            raise FileError('file_exists')
                        raise OSError(error, os.strerror(error), name)
                    published = True
                    if pending:
                        pending.published_revision = revision(os.fstat(directory))
                finally:
                    os.close(directory)
            finally:
                if not published:
                    shutil.rmtree(temporary, dir_fd=staging)
        return name

    def discard_pending_upload(self):
        pending = self.pending_upload
        if pending and pending.temporary:
            with self.directories('.staging') as (staging,):
                try:
                    os.unlink(pending.temporary, dir_fd=staging)
                except FileNotFoundError:
                    pass
        self.pending_upload = None

    def expire_pending_upload(self, lock_generation):
        pending = self.pending_upload
        if pending and (pending.lock_generation != lock_generation or time.monotonic() >= pending.expires):
            self.discard_pending_upload()

    def find_upload(self, offer):
        pending = self.pending_upload
        if pending is None or pending.offer.ticket != offer.ticket:
            return None
        if pending.offer != offer:
            raise FileError('file_upload_identity')
        return pending

    def upload_progress(self, offer):
        pending = self.find_upload(offer)
        return pending.reply() if pending else dict(offset=0, complete=False)

    def active_upload_offset(self, lease, lock_generation, offer, *, pause=False):
        # The upload holds the store lock. Control requests target this exact stream.
        active = self.active_upload
        if active and active[0] == lease:
            _, pending, stop = active
            if pending.lock_generation == lock_generation and pending.offer == offer:
                if pause:
                    stop()
                return pending.offset
        return None

    @contextmanager
    def track_upload(self, lease, pending, stop):
        self.active_upload = (lease, pending, stop)
        try:
            yield
        finally:
            self.active_upload = None

    def resume_upload(self, offer, offset, length, lock_generation, read, authorize, *, lease, stop):
        if not 0 <= offset <= offer.size or length > offer.size - offset or (not length and offset < offer.size):
            raise FileError('file_upload_offset', 400)
        pending = self.find_upload(offer)
        if pending and pending.temporary is None:
            authorize(force=True)
            return pending.reply()
        if offset != (pending.offset if pending else 0):
            raise FileError('file_upload_offset')
        with self.directories('Inbox', '.staging') as (inbox, staging), ExitStack() as active:
            self.check_inbox(inbox, offer.name, offer.payload_bytes)
            if pending is None:
                self.discard_pending_upload()
                temporary = 'upload-' + secrets.token_hex(16)
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                             0o600, dir_fd=staging)
                os.close(fd)
                pending = self.pending_upload = UploadProgress(
                    offer, lock_generation, temporary, time.monotonic() + UPLOAD_RESUME_SECONDS)
            fd = os.open(pending.temporary, os.O_RDWR | os.O_APPEND | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                         dir_fd=staging)
            active.enter_context(self.track_upload(lease, pending, stop))
            with os.fdopen(fd, 'r+b', buffering=0) as output:
                info = os.fstat(output.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != pending.offset:
                    raise FileError('file_upload_identity')
                remaining = length
                while remaining:
                    authorize()
                    part = read(min(remaining, BLOCK_BYTES))
                    if not part:
                        raise FileError('file_incomplete', 400)
                    authorize()
                    written = output.write(part)
                    pending.offset += written
                    pending.expires = time.monotonic() + UPLOAD_RESUME_SECONDS
                    if written != len(part):
                        raise OSError('could not write the complete upload block')
                    remaining -= written
                os.fsync(output.fileno())
                if pending.offset == offer.size and offer.manifest_bytes:
                    output.seek(0)
                    try:
                        manifest = read_directory_manifest(output.read, offer.manifest_bytes, authorize,
                                                           offer.manifest_revision)
                        self.upload_directory(manifest, offer.payload_bytes, output.read, authorize,
                                              expected_name=offer.name, pending=pending)
                    except FileError as error:
                        if error.status in (400, 413) or error.reason == 'file_exists':
                            self.discard_pending_upload()
                        raise
                if pending.offset == offer.size:
                    if not offer.manifest_bytes:
                        self.publish_upload(inbox, staging, pending.temporary, offer.name, offer.size, authorize)
                    temporary = pending.temporary
                    pending.temporary = None
                    os.unlink(temporary, dir_fd=staging)
                    # Bind the receipt to the published descriptor, even if the
                    # viewer loses the reply and a same-name replacement arrives.
                    if not offer.manifest_bytes:
                        pending.published_revision = revision(os.fstat(output.fileno()))
                else:
                    authorize(force=True)
        return pending.reply()

    @contextmanager
    def download(self, name, expected):
        with self.directories('Outbox') as (outbox,):
            try:
                original = os.stat(name, dir_fd=outbox, follow_symlinks=False)
                if not readable_file(original) or revision(original) != expected:
                    raise FileError('file_changed')
                fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                             dir_fd=outbox)
            except FileNotFoundError:
                raise FileError('file_changed') from None
            with os.fdopen(fd, 'rb') as source:
                self.check_download(source, expected)
                yield source, original.st_size

    @contextmanager
    def archive(self, selection, authorize):
        if not isinstance(selection, list) or not 2 <= len(selection) <= MAX_BATCH_FILES:
            raise FileError('archive_limits', 400)
        offers = [check_offer(item) for item in selection]
        if len({archive_key(name) for name, _ in offers}) != len(offers):
            raise FileError('archive_names', 400)

        with ExitStack() as close:
            files = []
            total = 0
            for name, expected in offers:
                authorize()
                source, size = close.enter_context(self.download(name, expected))
                total += size
                if size > MAX_MEMBER_BYTES or total > MAX_BATCH_BYTES:
                    raise FileError('archive_limits', 413)
                files.append((name, expected, source, size))
            staging, = close.enter_context(self.directories('.staging'))
            bundle = close.enter_context(TemporaryFile(dir=f'/proc/self/fd/{staging}'))
            with ZipFile(bundle, mode='w') as zip_file:
                for name, expected, source, size in files:
                    write_zip_file(zip_file, name, source, size, authorize)
                    self.check_download(source, expected)
            for _, expected, source, _ in files:
                self.check_download(source, expected)
            yield completed_archive(bundle, authorize)

    @contextmanager
    def directory_archive(self, name, expected, authorize):
        archive_key(check_name(name))
        with ExitStack() as close:
            outbox, staging = close.enter_context(self.directories('Outbox', '.staging'))
            filesystem = mount_id(outbox)
            tracked = []
            scan_count = 0
            entry_count = 0
            total = 0

            def pin(parent, leaf, info):
                is_directory = stat.S_ISDIR(info.st_mode)
                flags = DIRECTORY_FLAGS if is_directory else os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
                try:
                    fd = os.open(leaf, flags, dir_fd=parent)
                except (FileNotFoundError, NotADirectoryError):
                    raise FileError('file_changed') from None
                close.callback(os.close, fd)
                current = os.fstat(fd)
                if revision(current) != revision(info) or (not is_directory and not readable_file(current)):
                    raise FileError('file_changed')
                if mount_id(fd) != filesystem:
                    raise FileError('archive_mount')
                tracked.append((fd, revision(current)))
                return fd

            def write_folder(archive, folder, name, info, depth):
                nonlocal scan_count, entry_count, total
                entry_count += 1
                if entry_count > MAX_DIRECTORY_ENTRIES or depth > MAX_DIRECTORY_DEPTH:
                    raise FileError('archive_limits', 413)
                entry = zip_info(name+'/', info)
                entry.external_attr = ((stat.S_IFDIR | 0o755) << 16) | 0x10
                archive.writestr(entry, b'')
                entries = {}
                with os.scandir(folder) as children:
                    for child in children:
                        authorize()
                        scan_count += 1
                        if scan_count > MAX_LIST_SCAN:
                            raise FileError('archive_limits', 413)
                        if child.name.startswith('.'):
                            continue
                        state = child.stat(follow_symlinks=False)
                        if not (stat.S_ISDIR(state.st_mode) or (stat.S_ISREG(state.st_mode) and state.st_nlink == 1)):
                            continue
                        leaf = check_name(child.name)
                        key = archive_key(leaf)
                        if key in entries:
                            raise FileError('archive_names', 400)
                        entries[key] = leaf, state
                for leaf, state in sorted(entries.values(), key=lambda item: item[0]):
                    authorize()
                    relative = name+'/'+leaf
                    if len(relative.encode('utf-8')) > MAX_ARCHIVE_PATH_BYTES:
                        raise FileError('archive_limits', 413)
                    if stat.S_ISDIR(state.st_mode):
                        write_folder(archive, pin(folder, leaf, state), relative, state, depth+1)
                    else:
                        entry_count += 1
                        total += state.st_size
                        if (entry_count > MAX_DIRECTORY_ENTRIES or total > MAX_BATCH_BYTES
                                or state.st_size > MAX_MEMBER_BYTES):
                            raise FileError('archive_limits', 413)
                        fd = pin(folder, leaf, state)
                        with os.fdopen(fd, 'rb', closefd=False) as source:
                            write_zip_file(archive, relative, source, state.st_size, authorize)
                            self.check_download(source, revision(state))

            try:
                info = os.stat(name, dir_fd=outbox, follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode) or revision(info) != expected:
                    raise FileError('file_changed')
                folder = pin(outbox, name, info)
                bundle = close.enter_context(TemporaryFile(dir=f'/proc/self/fd/{staging}'))
                with ZipFile(bundle, mode='w') as archive:
                    write_folder(archive, folder, name, info, 1)
                for fd, recorded in tracked:
                    authorize()
                    if revision(os.fstat(fd)) != recorded:
                        raise FileError('file_changed')
            except FileNotFoundError:
                raise FileError('file_changed') from None
            yield completed_archive(bundle, authorize)

    @staticmethod
    def check_download(source, expected):
        info = os.fstat(source.fileno())
        if not readable_file(info) or revision(info) != expected:
            raise FileError('file_changed')
