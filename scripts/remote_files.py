"""Read and publish only the two directories owned by this remote session."""
from contextlib import ExitStack, contextmanager
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import unicodedata

MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_INBOX_BYTES = 256 * 1024 * 1024
MAX_ITEMS = 128
MAX_LIST_SCAN = 1024
BLOCK_BYTES = 64 * 1024
MAX_NAME_BYTES = 240
CAPABILITY = dict(max_bytes=MAX_FILE_BYTES, inbox_bytes=MAX_INBOX_BYTES, max_items=MAX_ITEMS)
DIRECTORIES = ('Inbox', 'Outbox', '.staging')
PART_NAME = re.compile(r'upload-[a-f0-9]{32}\Z')
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class FileError(Exception):
    def __init__(self, reason, status=409):
        super().__init__(reason)
        self.reason = reason
        self.status = status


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


class FileTransfer:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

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

    def list_outbox(self):
        available = []
        truncated = False
        with self.directories('Outbox') as (directory,), os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= MAX_LIST_SCAN:
                    truncated = True
                    break
                try:
                    name = check_name(entry.name)
                    info = entry.stat(follow_symlinks=False)
                except (FileError, OSError):
                    continue
                if readable_file(info):
                    if len(available) >= MAX_ITEMS:
                        truncated = True
                        break
                    available.append(dict(name=name, bytes=info.st_size, revision=revision(info)))
        available.sort(key=lambda row: row['name'].casefold())
        return dict(files=available, truncated=truncated)

    @staticmethod
    def check_inbox(directory, name, size):
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileError('file_exists')
        used = size
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries, 1):
                if index >= MAX_ITEMS:
                    raise FileError('inbox_full')
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    used += info.st_size
                    if used > MAX_INBOX_BYTES:
                        raise FileError('inbox_full')

    def upload(self, name, size, read, authorize):
        with self.directories('Inbox', '.staging') as (inbox, staging):
            self.check_inbox(inbox, name, size)
            temporary = 'upload-' + secrets.token_hex(16)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600,
                         dir_fd=staging)
            try:
                with os.fdopen(fd, 'wb') as output:
                    remaining = size
                    while remaining:
                        authorize()
                        part = read(min(remaining, BLOCK_BYTES))
                        if not part:
                            raise FileError('file_incomplete', 400)
                        output.write(part)
                        remaining -= len(part)
                    output.flush()
                    os.fsync(output.fileno())
                self.check_inbox(inbox, name, size)
                authorize(force=True)
                try:
                    os.link(temporary, name, src_dir_fd=staging, dst_dir_fd=inbox, follow_symlinks=False)
                except FileExistsError:
                    raise FileError('file_exists') from None
            finally:
                os.unlink(temporary, dir_fd=staging)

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

    @staticmethod
    def check_download(source, expected):
        info = os.fstat(source.fileno())
        if not readable_file(info) or revision(info) != expected:
            raise FileError('file_changed')
