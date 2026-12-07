"""Read existing freedesktop Trash entries without creating or opening their payloads."""

from datetime import datetime
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
from urllib.parse import unquote_to_bytes

from scan import read_mounts, stat_identity


PAGE_SIZE = 64
MAX_INFO_BYTES = 16 * 1024
MISSING_INFO = 'Original location unavailable'


def private_directory(path):
    try:
        entry = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(entry.st_mode) and entry.st_uid == os.getuid() and not entry.st_mode & 0o077


def trash_roots():
    configured = os.environ.get('XDG_DATA_HOME', '')
    data = Path(configured) if os.path.isabs(configured) else Path.home()/'.local/share'
    yield data/'Trash', data, True
    uid = str(os.getuid())
    with open('/proc/self/mountinfo', 'rb') as table:
        mounts = read_mounts(table)
    pseudo = {'proc', 'sysfs', 'devtmpfs', 'devpts', 'cgroup', 'cgroup2', 'mqueue', 'securityfs',
              'debugfs', 'tracefs', 'pstore', 'configfs', 'fusectl', 'bpf', 'autofs'}
    for directory in sorted({Path(path) for path, kind, _ in mounts.values() if kind not in pseudo}):
        shared = directory/'.Trash'
        try:
            mode = shared.lstat().st_mode
        except OSError:
            mode = 0
        if stat.S_ISDIR(mode) and mode & stat.S_ISVTX:
            yield shared/uid, directory, False
        yield directory/('.Trash-'+uid), directory, False


def open_trash(root):
    return private_directory(root) and private_directory(root/'files')


def directory_bindings(item):
    items = Path(item['path']).parent
    root = items.parent
    locations = {'root': root, 'files': items, 'info': Path(item['info']).parent}
    if items != root/'files' or locations['info'] != root/'info':
        raise ValueError('The original Trash location changed. The item has been kept.')
    bindings = {}
    for name, path in locations.items():
        try:
            info = path.lstat()
        except OSError as error:
            raise ValueError('The original Trash location changed. The item has been kept.') from error
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('The original Trash location changed. The item has been kept.')
        bindings[name] = dict(dev=info.st_dev, ino=info.st_ino)
    return bindings


def check_directory_bindings(item):
    expected = item.get('trash_directories')
    if expected is None:
        return
    root = Path(item['path']).parent.parent
    if directory_bindings(item) != expected or not any(candidate == root for candidate, _, _ in trash_roots()):
        raise ValueError('The original Trash location changed. The item has been kept.')


def read_info(path, base, home):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid():
            raise ValueError(MISSING_INFO)
        raw = stream.read(MAX_INFO_BYTES + 1)
        if len(raw) > MAX_INFO_BYTES or stat_identity(before) != stat_identity(os.fstat(stream.fileno())):
            raise ValueError(MISSING_INFO)
    text = raw.decode('utf-8')
    header, *lines = text.splitlines()
    if header != '[Trash Info]':
        raise ValueError(MISSING_INFO)
    fields = {}
    for line in lines:
        key, separator, value = line.partition('=')
        if separator and key in ('Path', 'DeletionDate'):
            fields.setdefault(key, value)
    encoded, date = fields['Path'], fields['DeletionDate']
    datetime.strptime(date, '%Y-%m-%dT%H:%M:%S')
    if not encoded or re.search(r'%(?![a-fA-F0-9]{2})', encoded):
        raise ValueError(MISSING_INFO)
    decoded = os.fsdecode(unquote_to_bytes(encoded))
    original = Path(decoded)
    if ('\0' in decoded or not original.name or '..' in original.parts
            or len(os.fsencode(decoded)) >= 4096 or (not home and original.is_absolute())):
        raise ValueError(MISSING_INFO)
    return {
        'original': str(base/original), 'deletion': date,
        'info_digest': sha256(raw).hexdigest(), 'info_text': text,
    }


def entry(root, base, home, name, identity):
    path = root/'files'/name
    info = root/'info'/(name+'.trashinfo')
    value = dict(path=str(path), identity=identity, info=str(info))
    try:
        if private_directory(info.parent):
            value.update(read_info(info, base, home))
    except (OSError, ValueError, KeyError):
        pass
    return value


def snapshot(channel, page):
    rows = []
    seen = set()
    for root, base, home in trash_roots():
        channel.poll()
        if not open_trash(root):
            continue
        try:
            identity = root.lstat()
            key = identity.st_dev, identity.st_ino
            if key in seen:
                continue
            seen.add(key)
            with os.scandir(root/'files') as entries:
                for item in entries:
                    channel.poll()
                    try:
                        row = entry(root, base, home, item.name, stat_identity(item.stat(follow_symlinks=False)))
                    except FileNotFoundError:
                        continue
                    row.pop('info_text', None)
                    rows.append(row)
        except OSError:
            continue
    rows.sort(key=lambda row: (row.get('deletion', ''), row.get('original', ''), row['path']), reverse=True)
    pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages - 1)
    return dict(page=page, pages=pages, total=len(rows), items=rows[page*PAGE_SIZE:(page+1)*PAGE_SIZE])


def restore_entry(selected):
    path = Path(selected['path'])
    root = path.parent.parent
    if not path.name or path.parent != root/'files' or not open_trash(root):
        raise ValueError('The Trash location has changed. Refresh Trash and try again.')
    for known, base, home in trash_roots():
        if known == root:
            break
    else:
        raise ValueError('The Trash location is no longer available.')
    try:
        current = entry(root, base, home, path.name, stat_identity(path.lstat()))
    except OSError as error:
        raise ValueError('The Trash item has changed. Refresh Trash and try again.') from error
    if (not current.get('info_text') or any(current.get(key) != selected.get(key)
                                           for key in ('identity', 'original', 'info_digest'))):
        raise ValueError('The Trash item has changed. Refresh Trash and try again.')
    original = Path(current['original'])
    try:
        parent = original.parent.resolve(strict=True)
        parent_identity = stat_identity(parent.lstat())
    except OSError as error:
        raise ValueError('The original folder is no longer available.') from error
    if not stat.S_ISDIR(parent_identity['mode']) or (not home and not parent.is_relative_to(base)):
        raise ValueError('The original folder is no longer available.')
    if parent_identity['dev'] != current['identity']['dev']:
        raise ValueError('The original folder is now on a different filesystem.')
    current['trash_directories'] = directory_bindings(current)
    return current, parent/original.name, parent_identity
