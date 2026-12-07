"""Read and validate existing freedesktop Trash entries."""

from contextlib import ExitStack
from datetime import datetime
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
from unicodedata import normalize
from urllib.parse import unquote_to_bytes

from scan import display, read_mounts, stat_identity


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
    return private_trash_directories(root)


def private_trash_directories(root):
    locations = {'root': root, 'files': root/'files', 'info': root/'info'}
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
            value['info_identity'] = stat_identity(info.lstat())
            value.update(read_info(info, base, home))
    except (OSError, ValueError, KeyError):
        pass
    return value


def entries(channel, *, bind_directories=False):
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
            directories = None
            if bind_directories:
                try:
                    directories = private_trash_directories(root)
                except ValueError:
                    pass
            with os.scandir(root/'files') as children:
                for item in children:
                    channel.poll()
                    try:
                        row = entry(root, base, home, item.name, stat_identity(item.stat(follow_symlinks=False)))
                    except FileNotFoundError:
                        continue
                    row.pop('info_text', None)
                    if directories is not None:
                        row['trash_directories'] = directories
                    yield row
        except OSError:
            continue


def display_name(item):
    return display(Path(item.get('original') or item['path']).name)


def snapshot(channel, page, query=''):
    rows = entries(channel)
    if query:
        needle = normalize('NFC', query.casefold())
        rows = (row for row in rows if needle in normalize('NFC', display_name(row).casefold()))
    rows = sorted(rows, key=lambda row: (row.get('deletion', ''), row.get('original', ''), row['path']), reverse=True)
    pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages - 1)
    return dict(page=page, pages=pages, total=len(rows), items=rows[page*PAGE_SIZE:(page+1)*PAGE_SIZE])


def current_entry(selected):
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
    if any(current.get(key) != selected.get(key) for key in ('identity', 'original', 'info_digest')):
        raise ValueError('The Trash item has changed. Refresh Trash and try again.')
    return current, base, home


def restore_entry(selected, folder=None, folder_identity=None):
    current, base, home = current_entry(selected)
    current['trash_directories'] = directory_bindings(current)
    if (expected := selected.get('trash_directories')) is not None and current['trash_directories'] != expected:
        raise ValueError('The Trash location changed. Refresh Trash and try again.')
    if folder is not None:
        if not os.path.isabs(folder) or '\0' in folder:
            raise ValueError('Enter an absolute destination folder path.')
        try:
            parent = Path(folder).resolve(strict=True)
            parent_identity = stat_identity(parent.lstat())
        except (OSError, RuntimeError) as error:
            raise ValueError('The selected destination folder is no longer available.') from error
        if not stat.S_ISDIR(parent_identity['mode']):
            raise ValueError('Choose a folder for the restored item.')
        if folder_identity and any(parent_identity[key] != folder_identity[key] for key in ('dev', 'ino')):
            raise ValueError('The selected destination folder changed. Open Restore To again.')
        for root, _, _ in trash_roots():
            if open_trash(root) and parent.is_relative_to(root.resolve()):
                raise ValueError('Choose a destination outside Trash.')
        if current.get('info_text'):
            name = Path(current['original']).name
        elif 'info_identity' not in current and 'info_identity' not in selected:
            name = Path(current['path']).name
            current['metadata_missing'] = True
        else:
            raise ValueError('The Trash information could not be verified. The item has been kept.')
        return current, parent/name, parent_identity
    if not current.get('info_text'):
        raise ValueError('The original location is unavailable.')
    original = Path(current['original'])
    try:
        parent = original.parent.resolve(strict=True)
        parent_identity = stat_identity(parent.lstat())
    except OSError as error:
        raise ValueError('The original folder is no longer available.') from error
    if not stat.S_ISDIR(parent_identity['mode']) or (not home and not parent.is_relative_to(base)):
        raise ValueError('The original folder is no longer available.')
    return current, parent/original.name, parent_identity


def deletion_entry(selected):
    current, _, _ = current_entry(selected)
    metadata = current.get('info_identity')
    if metadata != selected.get('info_identity'):
        raise ValueError('The Trash information changed. Refresh Trash and try again.')
    if metadata is not None:
        info = Path(current['info']).lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat_identity(info) != metadata):
            raise ValueError('The Trash information is not a regular file you own.')
    current['trash_directories'] = directory_bindings(current)
    expected = selected.get('trash_directories')
    if expected is not None and current['trash_directories'] != expected:
        raise ValueError('The Trash location changed. Refresh Trash and try again.')
    return current


def mount_id(fd):
    with open(f'/proc/self/fdinfo/{fd}', encoding='ascii') as info:
        for key, _, value in (line.partition(':') for line in info):
            if key == 'mnt_id':
                return int(value)
    raise ValueError('Could not verify the Trash mount.')


def after_known_trash_change(expected, changes):
    history = changes.get((expected['dev'], expected['ino']))
    if history is not None:
        before, after = history
        if tuple(sorted(expected.items())) in before:
            return after
    return expected


def remember_trash_change(changes, before, after, removed_links):
    expected, updated = stat_identity(before), stat_identity(after)
    if after.st_nlink != before.st_nlink - removed_links or any(
        updated[key] != value for key, value in expected.items() if key != 'ctime'
    ):
        return
    key = before.st_dev, before.st_ino
    known, last = changes.get(key, (set(), None))
    if last != expected:
        known = set()
    known.add(tuple(sorted(expected.items())))
    changes[key] = known, updated


def remove_tree(parent, name, expected, mount, poll, unlinked):
    def checked_entry(directory, filename, identity):
        actual = os.stat(filename, dir_fd=directory, follow_symlinks=False)
        if stat_identity(actual) != identity:
            raise ValueError('A Trash item changed during deletion. The replacement has been kept.')
        return actual

    poll()
    expected = after_known_trash_change(expected, unlinked)
    actual = checked_entry(parent, name, expected)
    if not stat.S_ISDIR(expected['mode']):
        if actual.st_nlink == 1:
            os.unlink(name, dir_fd=parent)
            return
        fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
        try:
            before = os.fstat(fd)
            if stat_identity(before) != expected:
                raise ValueError('A linked Trash item changed during deletion.')
            os.unlink(name, dir_fd=parent)
            remember_trash_change(unlinked, before, os.fstat(fd), 1)
        finally:
            os.close(fd)
        return

    fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if stat_identity(os.fstat(fd)) != expected:
            raise ValueError('A Trash folder changed during deletion.')
        if mount_id(fd) != mount:
            raise ValueError('A mounted filesystem overlaps the Trash item. Its files have been kept.')
        with os.scandir(fd) as entries:
            children = [(item.name, stat_identity(item.stat(follow_symlinks=False))) for item in entries]
        for child, identity in children:
            remove_tree(fd, child, identity, mount, poll, unlinked)
        current = stat_identity(os.fstat(fd))
        checked_entry(parent, name, current)
        os.fsync(fd)
        os.rmdir(name, dir_fd=parent)
    finally:
        os.close(fd)


def delete_entry(selected, poll, before_delete, *, unlinked=None):
    from task_worker import reject_mounts

    unlinked = {} if unlinked is None else unlinked
    selected = dict(selected, identity=after_known_trash_change(selected['identity'], unlinked))
    item = deletion_entry(selected)
    source, info = Path(item['path']), Path(item['info'])
    directories = item['trash_directories']
    reject_mounts(source)
    with ExitStack() as opened:
        def open_directory(path, binding):
            fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
            opened.callback(os.close, fd)
            value = os.fstat(fd)
            if (value.st_dev, value.st_ino) != (binding['dev'], binding['ino']):
                raise ValueError('The Trash location changed. Refresh Trash and try again.')
            return fd

        files = open_directory(source.parent, directories['files'])
        infos = open_directory(info.parent, directories['info'])

        def metadata_identity():
            try:
                return stat_identity(os.stat(info.name, dir_fd=infos, follow_symlinks=False))
            except FileNotFoundError:
                return None

        expected_metadata = item.get('info_identity')
        if metadata_identity() != expected_metadata:
            raise ValueError('The Trash information changed. Refresh Trash and try again.')
        if expected_metadata is not None:
            reject_mounts(info)
        poll()
        before_delete()
        remove_tree(files, source.name, item['identity'], mount_id(files), poll, unlinked)
        os.fsync(files)
        if expected_metadata is not None:
            if metadata_identity() != expected_metadata:
                raise ValueError('The payload was deleted. Changed Trash information has been kept.')
            os.unlink(info.name, dir_fd=infos)
            os.fsync(infos)
