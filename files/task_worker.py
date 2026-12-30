"""Journaled file operations in an isolated worker. Never overwrite implicitly."""
import ctypes
import datetime
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import select
import shutil
import signal
import stat
import sys
import time
import urllib.parse
import uuid

from file_names import copy_path, with_name_suffix


class Cancelled(Exception): pass


class DestinationOccupied(FileExistsError):
    """A no-replace rename rejected before moving the recorded source."""


class SourceChanged(ValueError):
    """The verified source changed before any rename was attempted."""


FOLDER_CHANGED = 'The parent folder changed; reopen it and try again.'
FOLDER_EXISTS = 'A file or folder with that name already exists.'
DESTINATION_FOLDER_CHANGED = 'The destination folder changed; no file was published.'
SOURCE_CHANGED = 'The verified item changed before it could be moved. It has been kept.'
TRASH_ITEM_CHANGED = 'The item in Trash changed; it has been kept'
TRASH_ENTRY_CHANGED = 'A required item in Trash changed or is missing; nothing was overwritten'
MOVED_ITEM_CHANGED = 'The destination changed during the move. Review the recorded locations.'
PUBLISHED_COPY_CHANGED = 'The published copy changed before the source was moved. The source has been kept.'
CONTENT_FINGERPRINT = 'sha256-file-blocks-v1'
TRANSFER_FINGERPRINT = 'sha256-transfer-blocks-v1'
FINGERPRINT_BLOCK_SIZE = 1024 * 1024
REQUEST_SIZE_LIMIT = 8 * 1024 * 1024


def task_error_message(error):
    if isinstance(error, Cancelled):
        return 'Cancelled'
    for cause in (error, error.__cause__):
        if isinstance(cause, OSError) and cause.errno in (errno.ENOSPC, errno.EDQUOT):
            return 'The file operation ran out of space. Free some space before trying again.'
    return str(error)


def stat_identity(s):
    return dict(dev=s.st_dev,ino=s.st_ino,mode=s.st_mode,size=s.st_size,
                mtime=s.st_mtime_ns,ctime=s.st_ctime_ns)


def sync_directory(path):
    fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)


def absolute_item(path):
    # Resolve parent aliases without following a selected symlink itself.
    path=Path(os.path.abspath(path))
    if not path.name:raise ValueError("The filesystem root cannot be a task item")
    return str(path.parent.resolve(strict=True)/path.name)


def identity(path):
    return stat_identity(os.lstat(path))


def valid_entry_name(name):
    return isinstance(name, str) and name not in ('', '.', '..') and '/' not in name and '\0' not in name


def folder_creation_destination(request):
    name = request['name']
    folder = request['folder']
    if not valid_entry_name(name):
        raise ValueError('Enter a folder name without a slash.')
    if not os.path.isabs(folder) or '\0' in folder:
        raise ValueError('Choose a valid parent folder.')
    try:
        parent = Path(folder).resolve(strict=True)
        current = identity(parent)
        expected = request['folder_identity']
        if not stat.S_ISDIR(current['mode']) or any(current[key] != expected[key] for key in ('dev', 'ino')):
            raise ValueError(FOLDER_CHANGED)
    except (OSError, RuntimeError):
        raise ValueError(FOLDER_CHANGED) from None
    return parent/name


def resolve_drop_link(link, expected_directory=None):
    path = Path(link['path'])
    message = ('The paste destination link changed; select the folder and paste again'
               if link.get('paste') else 'The drop destination link changed; try dragging again')
    try:
        before = identity(path)
        if not stat.S_ISLNK(before['mode']) or before != link['identity']:
            raise ValueError(message)
        directory = path.resolve(strict=True)
        if identity(path) != before or (expected_directory is not None and directory != expected_directory):
            raise ValueError(message)
    except (OSError, RuntimeError):
        raise ValueError(message) from None
    return directory


def resolve_drop_tab(tab, expected_directory=None):
    message = ('The drop destination folder changed; refresh Files and try again' if tab.get('location')
               else 'The drop destination folder changed; reopen the tab and try again')
    try:
        directory = Path(tab['path']).resolve(strict=True)
        current = identity(directory)
        if (not stat.S_ISDIR(current['mode'])
                or any(current[key] != tab['identity'][key] for key in ('dev', 'ino'))
                or (expected_directory is not None and directory != expected_directory)):
            raise ValueError(message)
    except (OSError, RuntimeError):
        raise ValueError(message) from None
    return directory


def exists(path): return os.path.lexists(path)


def rename_new(source, target, *, directory_fd=-100, target_directory_fd=None):
    libc=ctypes.CDLL(None,use_errno=True)
    libc.renameat2.argtypes=[ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]
    libc.renameat2.restype=ctypes.c_int
    target_fd = directory_fd if target_directory_fd is None else target_directory_fd
    if libc.renameat2(directory_fd,os.fsencode(source),target_fd,os.fsencode(target),1):
        error=ctypes.get_errno()
        raise OSError(error,os.strerror(error),str(target))


def secure_dir(path):
    path=Path(path)
    path.mkdir(mode=0o700,parents=True,exist_ok=True)
    value=os.lstat(path)
    if not stat.S_ISDIR(value.st_mode)or value.st_uid!=os.getuid()or value.st_mode&0o077:
        raise OSError('The task or Trash folder must be private and owned by you.')
    return path


def save(path, value):
    temporary=path.with_name('.'+path.name+'.tmp-'+uuid.uuid4().hex)
    try:
        fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w')as output:
            json.dump(value,output,ensure_ascii=True);output.write('\n');output.flush();os.fsync(output.fileno())
        os.replace(temporary,path)
        fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


class Channel:
    def __init__(self):
        self.buffer = bytearray()
        self.cancelled = False
        self.cancel_check = None
        self.task_progress = None
        self.choices = []
        self.pending = []
    def emit(self, **values):
        try:print(json.dumps(values,ensure_ascii=True),flush=True)
        except BrokenPipeError:self.cancelled=True
    def emit_task(self, task):
        if self.task_progress is None:
            self.emit(event='task', task=task)
        else:
            self.task_progress(task)
    def read(self, block=False):
        while select.select([0],[],[],.1 if block else 0)[0]:
            data=os.read(0,65536)
            if not data:self.cancelled=True;break
            self.buffer.extend(data)
            if len(self.buffer)>REQUEST_SIZE_LIMIT:raise ValueError('File task request is too large')
            if not block:break
            if b'\n'in self.buffer:break
        messages=[]
        while b'\n'in self.buffer:
            line,_,rest=self.buffer.partition(b'\n');self.buffer[:]=rest;messages.append(json.loads(line))
        return messages
    def poll(self):
        messages=self.pending+self.read();self.pending=[]
        for message in messages:
            if message.get('command')=='cancel':self.cancelled=True
            elif message.get('command')=='choice':self.choices.append(message)
        if not self.cancelled and self.cancel_check is not None and self.cancel_check():
            self.cancelled = True
        if self.cancelled:raise Cancelled()
    def choice(self, item_id):
        while True:
            self.poll()
            while self.choices:
                message = self.choices.pop(0)
                if 'item_id' not in message or message['item_id'] == item_id:
                    return message
            time.sleep(.02)


def trash_location(source):
    source=Path(source)
    home=Path(os.environ.get('XDG_DATA_HOME',str(Path.home()/'.local/share')))
    home.mkdir(parents=True,exist_ok=True)
    if os.stat(home).st_dev==os.lstat(source).st_dev:
        return secure_dir(home/'Trash'),None
    # Find this actual device's top directory, resolving parent aliases.
    top=source.parent.resolve()
    device=os.stat(top).st_dev
    while top.parent!=top and os.stat(top.parent).st_dev==device:top=top.parent
    shared=top/'.Trash'
    if exists(shared):
        s=os.lstat(shared)
        if stat.S_ISDIR(s.st_mode)and s.st_mode&stat.S_ISVTX:
            try:return secure_dir(shared/str(os.getuid())),top
            except OSError:pass
    return secure_dir(top/('.Trash-'+str(os.getuid()))),top


def to_trash(source, mutate=rename_new, prepared=None):
    root,top=trash_location(source)
    files=secure_dir(root/'files');infos=secure_dir(root/'info')
    original=os.path.abspath(source)
    original_info=original if top is None else os.path.relpath(original,top)
    if top is not None and (original_info=='..'or original_info.startswith('../')):
        raise ValueError('The original location is outside this volume')
    name=Path(source).name
    while True:
        key=name+'.'+uuid.uuid4().hex
        # Leave room for .trashinfo on filesystems with 255-byte names.
        if len(os.fsencode(key))>240:key=uuid.uuid4().hex
        info=infos/(key+'.trashinfo');target=files/key
        try:fd=os.open(info,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600);break
        except FileExistsError:continue
    text='[Trash Info]\nPath='+urllib.parse.quote_from_bytes(os.fsencode(original_info),safe='/')+'\nDeletionDate='+datetime.datetime.now().strftime('%Y-%m-%dT%H:%M:%S')+'\n'
    try:
        with os.fdopen(fd,'w')as out:out.write(text);out.flush();os.fsync(out.fileno())
        item=dict(path=str(target),info=str(info),original=original,info_text=text)
        sync_directory(infos)
        if prepared:prepared(item)
        moved = mutate(source,target)
    except (DestinationOccupied, SourceChanged):
        if trash_info_matches(item):
            info.unlink(missing_ok=True)
            sync_directory(infos)
        raise
    except BaseException:
        if not exists(target):info.unlink(missing_ok=True)
        raise
    item['identity'] = moved if moved is not None else identity(target)
    return item


def trash_info_matches(item, *, allow_missing=False):
    if item.get('metadata_missing'):
        try:
            os.lstat(item['info'])
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return False
    try:
        fd = os.open(item['info'], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return False
            if 'info_text' not in item:
                return True  # Older receipts only recorded the metadata path.
            expected = item['info_text'].encode('utf-8')
            return stream.read(len(expected) + 1) == expected
    except FileNotFoundError:
        return allow_missing
    except OSError:
        return False


def restore_trash(item, destination, mutate=rename_new, *, allow_missing_info=False):
    if item.get('identity') and identity(item['path'])!=item['identity']:
        raise ValueError(TRASH_ITEM_CHANGED)
    if not trash_info_matches(item, allow_missing=allow_missing_info):
        raise ValueError(TRASH_ENTRY_CHANGED)
    mutate(item['path'],destination)
    if not trash_info_matches(item, allow_missing=allow_missing_info):
        raise ValueError('Trash information changed during restoration; it has been kept')
    if not item.get('metadata_missing'):
        Path(item['info']).unlink(missing_ok=True)
        sync_directory(Path(item['info']).parent)


def file_attributes(path):
    try:
        names = os.listxattr(path, follow_symlinks=False)
    except OSError as error:
        if error.errno in (errno.ENOTSUP, errno.ENOSYS):
            return {}
        raise
    return {
        name: os.getxattr(path, name, follow_symlinks=False)
        for name in names
        if name.startswith('user.') or name in ('system.posix_acl_access', 'system.posix_acl_default')
    }


def copy_metadata(source, target):
    expected = file_attributes(source)
    message = 'The destination could not preserve the source permissions or extended attributes'
    try:
        shutil.copystat(source, target, follow_symlinks=False)
        actual = file_attributes(target)
        if actual == expected:
            return
        # A private staging directory can still inherit its parent's default ACL.
        for name in actual.keys() - expected.keys():
            os.removexattr(target, name, follow_symlinks=False)
        for name, value in expected.items():
            if actual.get(name) != value:
                os.setxattr(target, name, value, follow_symlinks=False)
        if file_attributes(target) == expected:
            return
    except OSError as error:
        raise ValueError(message) from error
    raise ValueError(message)


def tree_fingerprints(path, channel=None, *, algorithm=CONTENT_FINGERPRINT):
    if algorithm not in (None, CONTENT_FINGERPRINT, TRANSFER_FINGERPRINT):
        raise ValueError('This task has an unsupported content fingerprint')
    digest=hashlib.sha256()
    link_digest=hashlib.sha256()
    metadata_digest=hashlib.sha256()
    first_links={}
    def visit(current, relative):
        if channel:channel.poll()
        s=os.lstat(current)
        # A directory's filesystem allocation size is not part of its contents.
        size = 0 if algorithm == TRANSFER_FINGERPRINT and stat.S_ISDIR(s.st_mode) else s.st_size
        digest.update(json.dumps([relative,stat.S_IFMT(s.st_mode),stat.S_IMODE(s.st_mode),size,s.st_mtime_ns],ensure_ascii=True).encode()+b'\n')
        if stat.S_ISDIR(s.st_mode) or stat.S_ISREG(s.st_mode):
            for name, value in sorted(file_attributes(current).items()):
                metadata_digest.update(json.dumps([relative,name,value.hex()],ensure_ascii=True).encode()+b'\n')
        if stat.S_ISLNK(s.st_mode):digest.update(os.fsencode(os.readlink(current)))
        elif stat.S_ISDIR(s.st_mode):
            with os.scandir(current)as entries:
                names=sorted(e.name for e in entries)
            for name in names:visit(os.path.join(current,name),relative+'/'+name)
        elif stat.S_ISREG(s.st_mode):
            if s.st_nlink>1:
                first=first_links.setdefault((s.st_dev,s.st_ino),relative)
                if first!=relative:
                    link_digest.update(json.dumps([first,relative],ensure_ascii=True).encode()+b'\n')
            fd=os.open(current,os.O_RDONLY|os.O_NOFOLLOW)
            with os.fdopen(fd,'rb')as source:
                if stat_identity(os.fstat(source.fileno()))!=stat_identity(s):
                    raise ValueError('The item changed while checking its contents')
                if algorithm is not None and s.st_size >= FINGERPRINT_BLOCK_SIZE:
                    digest.update(block_fingerprint(source.fileno(), s.st_size, channel))
                else:
                    while data:=source.read(1024*1024):
                        if channel:channel.poll()
                        digest.update(data)
                if stat_identity(os.fstat(source.fileno()))!=stat_identity(s):
                    raise ValueError('The item changed while checking its contents')
        else:raise ValueError('This file type cannot be copied or undone yet')
        if identity(current)!=stat_identity(s):
            raise ValueError('The item changed while checking its contents')
    visit(str(path),'')
    return dict(fingerprint=digest.hexdigest(),hardlink_fingerprint=link_digest.hexdigest(),
                metadata_fingerprint=metadata_digest.hexdigest())


def same_tree(current, expected):
    return (current['fingerprint']==expected['fingerprint']
            and all(current[key]==expected[key] for key in ('hardlink_fingerprint','metadata_fingerprint')
                    if key in expected))


def file_data_ranges(fd, size):
    """Position fd at each data range and use a None end to read until EOF."""
    # Virtual files may report a zero stat size while still producing bytes.
    if size == 0:
        yield 0, None
        return
    unsupported = (errno.EINVAL, errno.ENOTSUP, errno.ENOSYS, errno.ESPIPE)
    position = 0
    while position < size:
        try:
            start = os.lseek(fd, position, os.SEEK_DATA)
        except OSError as error:
            if error.errno == errno.ENXIO:
                return
            if error.errno not in unsupported:
                raise
            yield position, None
            return
        if start >= size:
            return
        try:
            end = min(size, os.lseek(fd, start, os.SEEK_HOLE))
        except OSError as error:
            if error.errno not in unsupported:
                raise
            yield start, None
            return
        if start < position or end <= start:
            raise OSError('The source reported an invalid data range')
        os.lseek(fd, start, os.SEEK_SET)
        yield start, end
        position = end


def block_fingerprint(fd, size, channel):
    """Hash numbered logical blocks, treating allocated zeros and holes alike."""
    digest = hashlib.sha256()
    next_block = 0
    for start, end in file_data_ranges(fd, size):
        offset = max(next_block, start // FINGERPRINT_BLOCK_SIZE * FINGERPRINT_BLOCK_SIZE)
        while end is None or offset < end:
            if channel:
                channel.poll()
            data = os.pread(fd, FINGERPRINT_BLOCK_SIZE, offset)
            # A regular file read can be short even before EOF.
            while data and len(data) < FINGERPRINT_BLOCK_SIZE:
                extra = os.pread(fd, FINGERPRINT_BLOCK_SIZE - len(data), offset + len(data))
                if not extra:
                    break
                data += extra
            if not data:
                break
            nonzero = data.rstrip(b'\0')
            if nonzero:
                digest.update(offset.to_bytes(8, 'big'))
                digest.update(len(nonzero).to_bytes(4, 'big'))
                digest.update(nonzero)
            offset += FINGERPRINT_BLOCK_SIZE
        # A block can span several extents. It has already been fully read.
        next_block = offset
    return digest.digest()


def copy_inventory(path, channel=None, *, merging=False):
    digest = hashlib.sha256()

    def visit(current, relative):
        if channel:
            channel.poll()
        entry = os.lstat(current)
        if merging:
            if stat.S_ISLNK(entry.st_mode):
                raise ValueError('Merge is unavailable because a folder contains a symbolic link.')
            if stat.S_ISREG(entry.st_mode) and entry.st_nlink > 1:
                raise ValueError('Merge is unavailable because a folder contains a hard-linked file.')
            if not (stat.S_ISDIR(entry.st_mode) or stat.S_ISREG(entry.st_mode)):
                raise ValueError('Merge supports only regular files and folders.')
            if entry.st_uid != os.geteuid():
                raise ValueError('Merge requires you to own both folders and their contents.')
        digest.update(json.dumps([relative, stat_identity(entry)], ensure_ascii=True).encode() + b'\n')
        if stat.S_ISREG(entry.st_mode):
            return entry.st_size
        if stat.S_ISLNK(entry.st_mode):
            return 0
        if stat.S_ISDIR(entry.st_mode):
            with os.scandir(current) as entries:
                names = sorted(entry.name for entry in entries)
            return sum(visit(os.path.join(current, name), relative + '/' + name) for name in names)
        raise ValueError('This file type cannot be copied yet')

    size = visit(str(path), '')
    return size, digest.hexdigest()


def check_copy_inventory(path, expected, message, channel=None):
    try:
        current = copy_inventory(path, channel)
    except (OSError, ValueError) as error:
        raise ValueError(message) from error
    if current != expected:
        raise ValueError(message)


class Task:
    @classmethod
    def resume_receipt(cls, value, channel, directory, path):
        task = object.__new__(cls)
        task.channel, task.directory, task.path, task.value = channel, directory, path, value
        task.stage, task.destination_parent_fd, task.last_progress = None, None, 0
        return task

    def __init__(self, request, channel, directory, *, conflict_rules=None, has_remaining=False,
                 batch_uses_source=None, batch_outputs=(), unlinked=None):
        self.channel,self.directory=channel,directory
        self.conflict_rules = {} if conflict_rules is None else conflict_rules
        self.has_remaining = has_remaining
        self.batch_uses_source = batch_uses_source
        self.batch_outputs = batch_outputs
        self.unlinked = unlinked
        self.value=dict(version=2,content_fingerprint=CONTENT_FINGERPRINT,id=request['id'],operation=request['operation'],state='preparing',
            source=request.get('source'),destination=request.get('destination'),bytes_done=0,bytes_total=0,created_ns=time.time_ns(),undo_available=False,mutations=[])
        self.path=directory/(self.value['id']+'.json')
        if self.path.exists():raise ValueError('This task ID already exists; it will not be executed twice')
        self.stage=None;self.stage_identity=None;self.last_progress=0
        self.destination_parent_fd = None
        self.update('preparing')
    def update(self, state=None, **values):
        if state:self.value['state']=state
        self.value.update(values)
        save(self.path,self.value)
        self.channel.emit_task(self.value)

    def execute(self, request):
        state = None
        final = {}
        try:
            self.run(request)
        except BaseException as error:
            cancelled = isinstance(error, Cancelled)
            if cancelled:
                self.channel.cancelled = True
            state = 'cancelled' if cancelled else 'failed'
            if self.value['mutations'] or self.value.get('permanent_delete_started'):
                state = 'needs_attention'
            final.update(message=task_error_message(error), undo_available=False)

        # Release unpublished staging space before saving the terminal receipt.
        try:
            if self.remove_stage():
                final['stage_removed'] = True
        except BaseException as error:
            state = 'needs_attention'
            final.update(message='Staging cleanup: '+task_error_message(error), undo_available=False)
        finally:
            if self.destination_parent_fd is not None:
                os.close(self.destination_parent_fd)
                self.destination_parent_fd = None
        if state is not None or final:
            self.update(state, **final)
        self.settle_retirement()

    def fingerprints(self, path, channel=None):
        return tree_fingerprints(path, channel, algorithm=self.value.get('content_fingerprint'))

    def open_destination_parent(self, parent, expected, message):
        try:
            self.destination_parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except (FileNotFoundError, NotADirectoryError) as error:
            raise ValueError(message) from error
        opened = os.fstat(self.destination_parent_fd)
        if (opened.st_dev, opened.st_ino) != (expected['dev'], expected['ino']):
            raise ValueError(message)
        return opened

    def destination_parent_matches(self, parent):
        try:
            named = os.lstat(parent)
        except OSError:
            return False
        opened = os.fstat(self.destination_parent_fd)
        return (named.st_dev, named.st_ino) == (opened.st_dev, opened.st_ino)

    def record_relocated_destination(self, original):
        fd = self.destination_parent_fd
        try:
            current = Path(os.readlink(f'/proc/self/fd/{fd}'))
        except OSError:
            return
        if current.is_absolute() and current != original and self.destination_parent_matches(current):
            info = os.fstat(fd)
            self.value['relocated_destination'] = dict(original=str(original), current=str(current),
                                                       dev=info.st_dev, ino=info.st_ino)

    def mutate(self, source, target, trash_info=None, copy_snapshot=None, *,
               expected_source=None, expected_contents=None, published_copy=None,
               publish_to_destination=False, before_rename=None):
        target = Path(target)
        source_path = Path(source)
        creating_folder = publish_to_destination and self.value['operation'] == 'mkdir'
        bound_source = publish_to_destination and source_path.is_relative_to(target.parent)
        if bound_source:
            relative_source = source_path.relative_to(target.parent)
            source_path = Path(f'/proc/self/fd/{self.destination_parent_fd}') / relative_source
        # Persist intent before the syscall, including both recoverable locations.
        original = identity(source_path)
        if expected_source is not None and original != expected_source:
            raise SourceChanged(SOURCE_CHANGED)
        step=dict(source=str(source),destination=str(target),identity=original,
                  state='prepared',**self.fingerprints(source_path))
        if expected_contents is not None and not same_tree(step, expected_contents):
            raise SourceChanged(SOURCE_CHANGED)
        if copy_snapshot is not None:
            check_copy_inventory(source, copy_snapshot, 'The copy finished, but the original changed and was kept')
        if identity(source_path)!=step['identity']:
            raise SourceChanged(SOURCE_CHANGED)
        if trash_info:step['trash_info']=trash_info
        if getattr(self,'recovery_action',None):
            step['action_id']=self.recovery_action
            steps = self.value.setdefault('recovery_mutations', [])
        else:
            steps = self.value['mutations']
        steps.append(step)
        self.update()
        if before_rename is not None:
            try:
                before_rename()
            except (DestinationOccupied, SourceChanged, Cancelled):
                steps.pop()
                raise
        if publish_to_destination and not self.destination_parent_matches(target.parent):
            steps.pop()
            raise ValueError(FOLDER_CHANGED if creating_folder else DESTINATION_FOLDER_CHANGED)
        if published_copy is not None:
            destination, expected = published_copy
            try:
                current = identity(destination)
            except OSError:
                current = None
            if current != expected:
                steps.pop()
                raise ValueError(PUBLISHED_COPY_CHANGED)
        try:
            current = identity(source_path)
        except OSError:
            current = None
        if current != original:
            steps.pop()
            raise SourceChanged(SOURCE_CHANGED)
        try:
            if publish_to_destination:
                # A rename of the parent after the check must not redirect publication.
                if bound_source:
                    rename_new(relative_source, target.name, directory_fd=self.destination_parent_fd)
                else:
                    rename_new(source, target.name, target_directory_fd=self.destination_parent_fd)
            else:
                rename_new(source, target)
        except FileExistsError as error:
            if identity(source_path) != step['identity']:
                raise
            steps.pop()
            if creating_folder:
                raise ValueError(FOLDER_EXISTS) from error
            raise DestinationOccupied('The destination became occupied; nothing was overwritten') from error
        sync_directory(source_path.parent)
        if publish_to_destination:
            os.fsync(self.destination_parent_fd)
            result = stat_identity(os.stat(target.name, dir_fd=self.destination_parent_fd, follow_symlinks=False))
        else:
            sync_directory(target.parent)
            result = identity(target)
        if any(result[key] != step['identity'][key] for key in ('dev', 'ino')):
            raise ValueError(FOLDER_CHANGED if creating_folder else MOVED_ITEM_CHANGED)
        if publish_to_destination and not self.destination_parent_matches(target.parent):
            self.record_relocated_destination(target.parent)
            raise ValueError('The destination folder moved during publication. Review the recorded locations.')
        step.update(state='applied',result_identity=result)
        self.update()
        return result

    def trash(self, source, field, copy_snapshot=None, *,
              expected_source=None, expected_contents=None, published_copy=None, before_rename=None):
        def commit(src, dst):
            return self.mutate(src, dst, dict(action='trash', item=self.value[field]), copy_snapshot,
                               expected_source=expected_source, expected_contents=expected_contents,
                               published_copy=published_copy, before_rename=before_rename)

        return to_trash(source, commit, lambda item: self.update(**{field: item}))

    def restore(self, item, destination, *, expected_source=None, expected_contents=None,
                allow_missing_info=False, publish_to_destination=False):
        from trash_entries import check_directory_bindings
        check_directory_bindings(item)

        def commit(source, target):
            self.mutate(source, target, dict(action='restore', item=item),
                        expected_source=expected_source or item.get('identity'), expected_contents=expected_contents,
                        publish_to_destination=publish_to_destination)

        restore_trash(item, destination, commit, allow_missing_info=allow_missing_info)

    def retrash(self, source, item, *, expected_source, expected_contents, allow_existing_info=False):
        from trash_entries import check_directory_bindings

        info = Path(item['info'])
        target = Path(item['path'])
        bindings = item.get('trash_directories')
        changed = 'The original Trash location changed. The item has been kept.'
        check_directory_bindings(item)
        if bindings is None:
            secure_dir(info.parent)
            secure_dir(target.parent)
        if exists(target) or (exists(info) and (item.get('metadata_missing') or not allow_existing_info)):
            raise DestinationOccupied('The original Trash slot is occupied; nothing was overwritten.')

        created = False

        def publish_info():
            nonlocal created
            try:
                check_directory_bindings(item)
            except ValueError as error:
                raise DestinationOccupied(changed) from error
            if item.get('metadata_missing'):
                if not trash_info_matches(item):
                    raise DestinationOccupied('Trash metadata is occupied; nothing was overwritten.')
                return
            temporary = info.with_name('.luma-trashinfo-' + uuid.uuid4().hex)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as output:
                    output.write(item['info_text'])
                    output.flush()
                    os.fsync(output.fileno())
                try:
                    rename_new(temporary, info)
                except FileExistsError as error:
                    if not allow_existing_info or not trash_info_matches(item):
                        raise DestinationOccupied('Trash metadata is occupied; nothing was overwritten.') from error
                else:
                    created = True
                    sync_directory(info.parent)
            finally:
                temporary.unlink(missing_ok=True)

        opens_parent = bindings is not None and getattr(self, 'destination_parent_fd', None) is None
        try:
            if opens_parent:
                self.open_destination_parent(target.parent, bindings['files'], changed)
            self.mutate(source, target, dict(action='trash', item=item), expected_source=expected_source,
                        expected_contents=expected_contents, publish_to_destination=bindings is not None,
                        before_rename=publish_info)
        except (DestinationOccupied, SourceChanged):
            if created and trash_info_matches(item):
                info.unlink(missing_ok=True)
                sync_directory(info.parent)
            raise
        finally:
            if opens_parent and getattr(self, 'destination_parent_fd', None) is not None:
                os.close(self.destination_parent_fd)
                self.destination_parent_fd = None

    def progress(self, amount=0):
        self.channel.poll();self.value['bytes_done']+=amount
        if time.monotonic()-self.last_progress>.1:
            self.channel.emit_task(self.value);self.last_progress=time.monotonic()
    def copy_contents(self, reader, writer, size):
        position = 0
        for start, end in file_data_ranges(reader.fileno(), size):
            if start > position:
                writer.seek(start)
                self.progress(start - position)
                position = start
            while end is None or position < end:
                chunk = 1024 * 1024 if end is None else min(end - position, 1024 * 1024)
                data = reader.read(chunk)
                if not data:
                    if end is None:
                        return
                    raise ValueError('The source changed during the copy')
                writer.write(data)
                position += len(data)
                self.progress(len(data))
        if position < size:
            writer.truncate(size)
            self.progress(size - position)

    def copy(self, source, target, hardlinks):
        self.progress()
        source_stat=os.lstat(source)
        before=stat_identity(source_stat)
        mode=before['mode']
        if stat.S_ISLNK(mode):
            os.symlink(os.readlink(source),target)
            if self.value.get('content_fingerprint') == TRANSFER_FINGERPRINT:
                copy_metadata(source, target)
        elif stat.S_ISDIR(mode):
            os.mkdir(target,0o700)
            with os.scandir(source)as entries:
                for entry in entries:self.copy(entry.path,os.path.join(target,entry.name),hardlinks)
            copy_metadata(source,target)
            sync_directory(target)
        elif stat.S_ISREG(mode):
            key=(source_stat.st_dev,source_stat.st_ino)
            if key in hardlinks:
                first,expected=hardlinks[key]
                if before!=expected:
                    raise ValueError('A source hard link changed during the copy')
                os.link(first,target,follow_symlinks=False)
                self.progress(before['size'])
            else:
                fd=os.open(source,os.O_RDONLY|os.O_NOFOLLOW)
                with os.fdopen(fd,'rb',buffering=0)as reader,open(target,'xb')as writer:
                    if identity(source)!=before or stat_identity(os.fstat(reader.fileno()))!=before:
                        raise ValueError('The source changed while preparing the copy')
                    self.copy_contents(reader,writer,before['size'])
                    if stat_identity(os.fstat(reader.fileno()))!=before:
                        raise ValueError('The source changed during the copy')
                    writer.flush()
                    copy_metadata(source,target)
                    os.fsync(writer.fileno())
                if source_stat.st_nlink>1:hardlinks[key]=(target,before)
        else:raise ValueError('This file type cannot be copied yet')
        if identity(source)!=before:raise ValueError('The source changed during the copy; no destination was published')
    def replacement_error(self, source, target, expected):
        if str(target) in self.batch_outputs:
            return 'An earlier item in this batch already uses this name.'
        if stat.S_ISDIR(expected['mode']) and Path(source).is_relative_to(target):
            return 'The destination contains the source item and cannot be replaced.'
        if self.batch_uses_source is not None and self.batch_uses_source(target):
            return 'The destination is or contains another source item in this batch and cannot be replaced.'
        return ''

    def merge_offer(self, source, target, conflict):
        # Check identities (including ctime) before prompting, without reading file contents.
        # Keep this snapshot private to the worker and scoped to this pair of directories.
        try:
            for path in (source, target):
                reject_mounts(path)
            if not os.access(target, os.W_OK | os.X_OK):
                return None, 'Merge needs a writable destination folder.'
            names, existing = set(os.listdir(source)), os.listdir(target)
            conflict.update(incoming_count=len(names), existing_count=len(existing))
            if not names:
                return None, 'The incoming folder has no items to merge.'
            if not names.isdisjoint(existing):
                return None, 'Merge is unavailable because both folders contain an item with the same name.'
            inventories = tuple(copy_inventory(path, self.channel, merging=True) for path in (source, target))
            conflict.update(incoming_bytes=inventories[0][0], existing_bytes=inventories[1][0])
            return inventories, ''
        except ValueError as error:
            return None, str(error)
        except PermissionError:
            return None, 'Merge needs permission to read both folders.'
        except RecursionError:
            return None, 'The folders are nested too deeply to merge.'

    def resolve(self, source, target, *, replace_error=None):
        try:
            expected = identity(target)
        except FileNotFoundError:
            return target, None
        original = os.lstat(source)
        if (original.st_dev, original.st_ino) == (expected['dev'], expected['ino']):
            raise ValueError('The source and destination are the same item')
        types = (stat.S_IFMT(original.st_mode), stat.S_IFMT(expected['mode']))
        replace_error = replace_error or self.replacement_error(source, target, expected)
        choice = self.conflict_rules.get(types)
        if choice is None or (choice == 'replace' and replace_error):
            item_id = self.value['id']
            conflict = dict(path=target, name=Path(target).name, incoming=stat_identity(original), existing=expected,
                            can_apply_remaining=self.has_remaining, can_replace=not replace_error,
                            replace_error=replace_error)
            merge, merge_error = None, ''
            if not replace_error and types == (stat.S_IFDIR, stat.S_IFDIR) and self.value['operation'] == 'copy':
                merge, merge_error = self.merge_offer(source, target, conflict)
            conflict.update(can_merge=merge is not None, merge_error=merge_error)
            self.update('waiting_conflict', conflict=conflict)
            answer = self.channel.choice(item_id)
            choice = answer.get('choice')
            if choice == 'replace' and replace_error:
                raise ValueError(replace_error)
            if choice == 'merge':
                if merge is None:
                    raise ValueError(merge_error or replace_error or 'These items cannot be merged.')
                self.merge_inventories = {source: merge[0], target: merge[1]}
                self.value.update(merged=True, content_fingerprint=TRANSFER_FINGERPRINT)
                return target, expected
            if (self.has_remaining and answer.get('item_id') == item_id
                    and answer.get('apply_remaining') is True and choice in ('keep_both', 'replace', 'skip')):
                self.conflict_rules[types] = choice
        if choice=='cancel':raise Cancelled()
        if choice=='skip':return None,None
        if choice == 'keep_both':
            path = Path(target)
            limit = os.pathconf(path.parent, 'PC_NAME_MAX')
            index = 2
            while True:
                candidate = with_name_suffix(path, f' ({index})', limit)
                if not exists(candidate):
                    return str(candidate), None
                self.channel.poll()
                index += 1
        if choice=='replace':return target,expected
        raise ValueError('Unknown conflict choice')

    def make_stage(self, parent):
        stage = parent/('.luma-task-'+self.value['id'])
        location = self.stage_location(stage)
        location.mkdir(mode=0o700)
        self.stage = stage
        self.stage_identity = identity(location)
        self.update('running', stage=str(stage), stage_identity=self.stage_identity)
        mode = stat.S_IMODE(self.stage_identity['mode'])
        if mode & 0o700 != 0o700:
            location.chmod(mode | 0o700)
        return stage

    def stage_location(self, stage):
        # The receipt keeps the original path, but cleanup follows the opened parent.
        if self.destination_parent_fd is None:
            return stage
        return Path(f'/proc/self/fd/{self.destination_parent_fd}') / stage.name

    def copy_stage(self, parent):
        stage = self.make_stage(parent)
        location = self.stage_location(stage)
        # A destination default ACL must not redefine permissions in the payload.
        for name in file_attributes(location):
            os.removexattr(location, name, follow_symlinks=False)
        return stage, location/'payload'

    def stage_copy(self, source, parent):
        inventory = copy_inventory(source, self.channel)
        self.value['bytes_total'] = inventory[0]
        stage, payload = self.copy_stage(parent)
        self.copy(source, payload, {})
        fingerprints = self.fingerprints(payload, self.channel)
        check_copy_inventory(source, inventory, 'The source changed during the copy; no destination was published',
                             self.channel)
        return stage, inventory, fingerprints

    def check_merge_inputs(self):
        try:
            for path, inventory in self.merge_inventories.items():
                reject_mounts(path)
                if copy_inventory(path, self.channel, merging=True) != inventory:
                    raise SourceChanged()
        except (OSError, ValueError, RecursionError) as error:
            raise SourceChanged('A folder changed before the merge. Both folders have been kept.') from error

    def stage_merge(self, source, destination, parent):
        self.check_merge_inputs()
        backup = self.fingerprints(destination, self.channel)
        self.value['bytes_total'] = sum(size for size, _ in self.merge_inventories.values())
        stage, payload = self.copy_stage(parent)
        payload.mkdir(mode=0o700)
        # Build the union privately. Never recurse into a same-named directory on the other side.
        originals = {}
        for folder in (destination, source):
            for name in os.listdir(folder):
                if name in originals:
                    raise ValueError('Both folders contain an item with the same name. Nothing was merged.')
                originals[name] = Path(folder) / name
                self.copy(originals[name], payload / name, {})
        copy_metadata(destination, payload)
        sync_directory(payload)
        # Recheck the private stage too, before the first rename can displace the original.
        self.merge_inventories[payload.parent] = copy_inventory(payload.parent, self.channel, merging=True)
        fingerprints = self.fingerprints(payload, self.channel)
        # The transfer fingerprint ignores filesystem-specific directory allocation sizes.
        if (set(os.listdir(payload)) != originals.keys()
                or any(not same_tree(self.fingerprints(payload / name, self.channel),
                                     self.fingerprints(original, self.channel))
                       for name, original in originals.items())):
            raise ValueError('The merged contents could not be verified. Both folders have been kept.')
        return stage, fingerprints, backup

    def retire_transfer_source(self, source, parent, expected, destination, output, fingerprints, *, item=None,
                               result_info=None):
        # Keep the source intact on its own filesystem until the copied result is durable.
        reject_mounts(source)
        retirement = parent/('.luma-retired-'+self.value['id'])
        retirement.mkdir(mode=0o700)
        self.update(retired=dict(path=str(retirement), identity=identity(retirement), destination=str(destination),
                                 output_identity=output, fingerprints=fingerprints, trash_info=result_info),
                    retired_removed=False)
        target = retirement/'payload'

        def commit(original, temporary):
            info = dict(action='restore', item=item) if item is not None else None
            self.mutate(original, temporary, info, expected_source=expected, expected_contents=fingerprints,
                        published_copy=(destination, output))

        if item is not None:
            from trash_entries import check_directory_bindings
            check_directory_bindings(item)
            restore_trash(item, target, commit)
        else:
            commit(source, target)
        self.value['retired']['payload_identity'] = self.value['mutations'][-1]['result_identity']

    def finish_retirement(self):
        if not retirement_pending(self.value):
            return
        retirement = checked_retirement(self.value)
        if exists(retirement):
            self.value['retired']['discarding'] = True
            self.update()
            remove_private_staging(retirement)
            sync_directory(retirement.parent)
        self.update(retired_removed=True)

    def settle_retirement(self):
        try:
            self.finish_retirement()
        except (OSError, ValueError) as error:
            self.update(message='File transfer finished; Review recovery to clean the temporary copy. '+str(error))

    def restore_across_filesystems(self, item, destination):
        source = Path(item['path'])
        reject_mounts(source)
        self.value['content_fingerprint'] = TRANSFER_FINGERPRINT
        stage, _, fingerprints = self.stage_copy(source, destination.parent)
        if identity(source) != item['identity']:
            raise ValueError(TRASH_ITEM_CHANGED)
        from trash_entries import check_directory_bindings
        check_directory_bindings(item)
        if not trash_info_matches(item):
            raise ValueError(TRASH_ENTRY_CHANGED)
        self.channel.poll()
        self.update('committing')
        output = self.mutate(stage/'payload', destination, expected_contents=fingerprints, publish_to_destination=True)
        self.update(published=True, output_identity=output, **fingerprints)
        self.retire_transfer_source(source, source.parent.parent, item['identity'], destination, output, fingerprints,
                                    item=item)
        if self.remove_stage():
            self.value['stage_removed'] = True
            self.stage = None
        self.update('completed', undo_available=True, restored_trash=item, cross_filesystem_restore=True,
                    message='Restored from Trash.')

    def undo_cross_filesystem_restore(self, source, item, expected):
        from trash_entries import check_directory_bindings
        check_directory_bindings(item)
        target = Path(item['path'])
        reject_mounts(source)
        if exists(target) or exists(item['info']):
            raise DestinationOccupied('The original Trash slot is occupied; nothing was overwritten.')
        self.open_destination_parent(target.parent, item['trash_directories']['files'], TRASH_ENTRY_CHANGED)
        self.update(stage_removed=False)
        stage, _, fingerprints = self.stage_copy(source, target.parent)
        if identity(source) != expected or not same_tree(fingerprints, self.value):
            raise SourceChanged('The result changed since the task completed; it has been kept')
        self.channel.poll()
        self.retrash(stage/'payload', item, expected_source=identity(self.stage_location(stage)/'payload'),
                     expected_contents=fingerprints)
        output = self.value['mutations'][-1]['result_identity']
        self.retire_transfer_source(source, Path(source).parent, expected, target, output, fingerprints,
                                    result_info=item)

    def create_folder(self, request):
        destination = folder_creation_destination(request)
        if destination != Path(request['destination']):
            raise ValueError(FOLDER_CHANGED)
        if exists(destination):
            raise ValueError(FOLDER_EXISTS)
        self.channel.poll()
        self.open_destination_parent(destination.parent, request['folder_identity'], FOLDER_CHANGED)
        # The private stage inherits the parent's default ACL and setgid. Create
        # the new directory inside it so the inode can be journaled before publication.
        stage = self.make_stage(destination.parent)
        payload = self.stage_location(stage)/'payload'
        payload.mkdir()
        sync_directory(payload)
        fingerprints = self.fingerprints(payload, self.channel)
        self.channel.poll()
        self.update('committing')
        output = self.mutate(stage/'payload', destination, expected_contents=fingerprints,
                             publish_to_destination=True)
        self.update('completed', published=True, output_identity=output,
                    undo_available=True, message='Folder created.', **fingerprints)

    def restore_from_trash(self, request):
        from trash_entries import after_known_trash_change, remember_trash_change, restore_entry

        selected = request['trash_entry']
        if self.unlinked is not None:
            selected = dict(selected, identity=after_known_trash_change(selected['identity'], self.unlinked))
        folder = request.get('restore_folder')
        item, destination, _ = restore_entry(selected, folder)
        changed = ('The selected destination folder changed. Open Restore To again.' if folder is not None
                   else 'The original folder changed. Refresh Trash and try again.')
        if str(destination) != request['destination']:
            raise ValueError(changed)
        opened = self.open_destination_parent(destination.parent, request['target_parent_identity'], changed)
        cross_volume = opened.st_dev != item['identity']['dev']
        if exists(destination):
            if folder is not None or cross_volume or not request.get('offer_keep_both'):
                location = 'The selected destination' if folder is not None else 'The original location'
                raise ValueError(location+' is occupied. The item remains in Trash.')
            chosen, _ = self.resolve(item['path'], str(destination),
                                     replace_error='Keep both to restore under a new name without replacing the existing item.')
            if chosen is None:
                self.update('skipped')
                return
            if not self.destination_parent_matches(destination.parent):
                raise ValueError(changed)
            destination = Path(chosen)
            self.value['destination'] = chosen

        fd = None
        try:
            # Retain the inode across a move or retirement to account for the
            # ctime change we caused on any other selected names for it.
            if self.unlinked is not None and not stat.S_ISDIR(item['identity']['mode']):
                if os.lstat(item['path']).st_nlink > 1:
                    fd = os.open(item['path'], os.O_PATH | os.O_NOFOLLOW)
                    before = os.fstat(fd)
                    if stat_identity(before) != item['identity']:
                        raise ValueError(TRASH_ITEM_CHANGED)
            if cross_volume:
                self.restore_across_filesystems(item, destination)
                if fd is not None:
                    self.settle_retirement()
            else:
                if folder is not None:
                    reject_mounts(item['path'])
                self.channel.poll()
                self.update('committing')
                self.restore(item, destination, publish_to_destination=True)
                step = self.value['mutations'][-1]
                fingerprints = {key: step[key] for key in ('fingerprint', 'hardlink_fingerprint', 'metadata_fingerprint')}
                self.update('completed', output_identity=step['result_identity'], undo_available=True,
                            restored_trash=item, message='Restored from Trash.', **fingerprints)
            if fd is not None:
                after = os.fstat(fd)
                verified = (self.value.get('retired_removed') if cross_volume
                            else stat_identity(after) == self.value['output_identity'])
                if verified:
                    remember_trash_change(self.unlinked, before, after, int(cross_volume))
        finally:
            if fd is not None:
                os.close(fd)

    def run(self, request):
        if request.get('preflight_error'):raise ValueError(request['preflight_error'])
        if request['operation'] == 'purge_trash':
            from trash_entries import delete_entry
            delete_entry(request['trash_entry'], self.channel.poll,
                         lambda: self.update('committing', permanent_delete_started=True), unlinked=self.unlinked)
            self.update('completed', message='Deleted permanently.')
            return
        if request['operation'] == 'mkdir':
            self.create_folder(request)
            return
        if request['operation'] == 'restore_trash':
            self.restore_from_trash(request)
            return
        operation=request['operation'];source=absolute_item(request['source'])
        self.value['source']=source
        expected=request.get('source_identity') or identity(source)
        if expected is not None and identity(source)!=expected:raise ValueError('The selected item changed; select it again')
        if operation=='trash':
            self.channel.poll();self.update('committing')
            item = self.trash(source, 'trash', expected_source=expected)
            self.update(trash=item, destination=item['path'])
            step = self.value['mutations'][-1]
            fingerprints = {key: step[key] for key in ('fingerprint', 'hardlink_fingerprint', 'metadata_fingerprint')}
            self.update('completed', output_identity=item['identity'], undo_available=True, **fingerprints)
            return
        destination=absolute_item(request['destination'])
        if request.get('target_parent_exact') and destination != request['destination']:
            raise ValueError('The queued destination folder changed; no file was published')
        drop_link = request.get('drop_link')
        if drop_link is not None:
            resolve_drop_link(drop_link, Path(destination).parent)
        drop_tab = request.get('drop_tab')
        if drop_tab is not None:
            resolve_drop_tab(drop_tab, Path(destination).parent)
        if source==destination:raise ValueError('Choose a different destination')
        if stat.S_ISDIR(os.lstat(source).st_mode)and Path(os.path.realpath(destination)).is_relative_to(Path(os.path.realpath(source))):
            raise ValueError('A folder cannot be copied or moved inside itself')
        if not Path(destination).name:raise ValueError('Choose a valid destination name')
        if request.get('duplicate'):
            parent = Path(destination).parent
            if Path(source).parent != parent:
                raise ValueError('The selected item is no longer in the original folder')

            def occupied(candidate):
                self.channel.poll()
                return exists(candidate)

            destination = str(copy_path(Path(source), os.pathconf(parent, 'PC_NAME_MAX'), occupied=occupied))
            replacement = None
        elif request.get('batch_rename'):
            if exists(destination):
                raise ValueError('The new name is already in use')
            replacement = None
        else:
            destination, replacement = self.resolve(source, destination)
        if destination is None:self.update('skipped');return
        self.value['destination']=destination
        parent=Path(destination).parent;parent_identity=identity(parent)
        expected_parent=request.get('target_parent_identity')
        if expected_parent and any(parent_identity[k]!=expected_parent[k] for k in ('dev','ino')):
            raise ValueError('The queued destination folder changed; no file was published')
        self.channel.poll()
        opened = self.open_destination_parent(parent, parent_identity, DESTINATION_FOLDER_CHANGED)
        same_device=os.lstat(source).st_dev==opened.st_dev
        copy_snapshot=None
        staged = operation == 'copy' or not same_device
        merge_backup = None
        if self.value.get('merged'):
            stage, fingerprints, merge_backup = self.stage_merge(source, destination, parent)
        elif staged:
            if operation=='rename'and not same_device:raise ValueError('Rename requires a destination on the same filesystem')
            stage, copy_snapshot, fingerprints = self.stage_copy(source, parent)
        else:fingerprints=self.fingerprints(source,self.channel)
        self.channel.poll()
        if not self.destination_parent_matches(parent):
            raise ValueError(DESTINATION_FOLDER_CHANGED)
        if drop_link is not None:
            resolve_drop_link(drop_link, parent)
        if drop_tab is not None:
            resolve_drop_tab(drop_tab, parent)
        if expected is not None and identity(source)!=expected:raise ValueError('The selected item changed before completion')
        self.update('committing')
        if not self.destination_parent_matches(parent):
            raise ValueError(DESTINATION_FOLDER_CHANGED)
        if replacement:
            if identity(destination)!=replacement:raise ValueError('The destination changed while you were choosing')
            if replace_error := self.replacement_error(source, destination, replacement):
                raise ValueError(replace_error)
            # The destination root's timestamps do not reflect edits deep inside either tree.
            recheck = self.check_merge_inputs if merge_backup else None
            backup = self.trash(destination, 'replaced', expected_source=replacement,
                                expected_contents=merge_backup, before_rename=recheck)
            self.update(replaced=backup)
        try:
            output = self.mutate(stage/'payload' if staged else source, destination,
                                 expected_source=None if staged else expected, expected_contents=fingerprints,
                                 publish_to_destination=True)
            self.update(published=True, output_identity=output, **fingerprints)
            if operation=='move'and not same_device:
                check_copy_inventory(source,copy_snapshot,'The copy finished, but the original changed and was kept')
                self.update(source_trash=self.trash(source, 'source_trash', copy_snapshot,
                                                    expected_source=expected, published_copy=(destination, output)))
        except BaseException:
            # Keep both locations and the journal for explicit recovery after partial commit.
            raise
        self.update('completed',undo_available=True)
    def remove_stage(self):
        stage = self.stage_location(self.stage) if self.stage else None
        if stage and exists(stage):
            current=identity(stage)
            if (current['dev'],current['ino'])!=(self.stage_identity['dev'],self.stage_identity['ino']):
                raise ValueError('The staging folder changed; it has been kept')
            remove_private_staging(stage)
            return True
        return False


def remove_private_staging(stage):
    def writable(function, path, error):
        if os.path.isdir(path) and not os.path.islink(path):
            os.chmod(path, 0o700)
            function(path)
        else:
            raise error[1]

    for root, _, _ in os.walk(stage, followlinks=False):
        os.chmod(root, 0o700)
    shutil.rmtree(stage, onerror=writable)


def retirement_pending(value):
    return (value.get('state') in ('completed', 'undone') and bool(value.get('retired'))
            and not value.get('retired_removed'))


def reject_mounts(path):
    from scan import read_mounts
    exact = Path(absolute_item(path))
    with open('/proc/self/mountinfo', 'rb') as table:
        if any(Path(mount).is_relative_to(exact) for mount, _, _ in read_mounts(table).values()):
            raise ValueError('A mounted filesystem overlaps this item; the files have been kept.')


def recorded_retirement(value):
    record = value['retired']
    path = Path(record['path'])
    parents = (Path(value['source']).parent.parent, Path(value['destination']).parent)
    if not path.is_absolute() or path.name != '.luma-retired-'+value['id'] or path.parent not in parents:
        raise ValueError('The recorded temporary folder is invalid.')
    if exists(path):
        stat_value = os.lstat(path)
        expected = record['identity']
        if (not stat.S_ISDIR(stat_value.st_mode) or stat_value.st_uid != os.getuid()
                or (stat_value.st_dev, stat_value.st_ino) != (expected['dev'], expected['ino'])):
            raise ValueError('The temporary folder changed; it has been kept.')
    return path


def checked_retirement(value):
    path = recorded_retirement(value)
    if not exists(path):
        return path
    reject_mounts(path)
    record = value['retired']
    result = record['destination']
    actual = identity(result)
    expected = record['output_identity']
    if (any(actual[key] != expected[key] for key in expected if key != 'ctime')
            or not same_tree(tree_fingerprints(result, algorithm=value.get('content_fingerprint')),
                             record['fingerprints']) or identity(result) != actual):
        raise ValueError('The copied result changed; the temporary copy has been kept.')
    if item := record.get('trash_info'):
        from trash_entries import check_directory_bindings
        check_directory_bindings(item)
        if not trash_info_matches(item):
            raise ValueError(TRASH_ENTRY_CHANGED)
    names = {entry.name for entry in path.iterdir()}
    if names - {'payload'}:
        raise ValueError('The temporary folder contains unexpected items; it has been kept.')
    if 'payload' in names:
        payload = path/'payload'
        actual = identity(payload)
        expected = record['payload_identity']
        if ((actual['dev'], actual['ino']) != (expected['dev'], expected['ino'])
                or (not record.get('discarding') and not same_tree(
                    tree_fingerprints(payload, algorithm=value['content_fingerprint']), record['fingerprints']))):
            raise ValueError('The temporary copy changed; it has been kept.')
    return path


def present_receipt(value):
    if retirement_pending(value):
        return dict(value, state='needs_attention', undo_available=False,
                    message='File transfer finished. Use Review recovery to clean the temporary copy.')
    return value


HISTORY_PAGE_SIZE = 100


def history_page(directory, page=0):
    if type(page) is not int or page < 0:
        raise ValueError('Invalid file task history page.')
    receipts = []
    for path in directory.glob('*.json'):
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size <= 1024 * 1024:
            receipts.append((info.st_mtime_ns, path.name))
    receipts.sort(reverse=True)
    pages = max(1, (len(receipts) + HISTORY_PAGE_SIZE - 1) // HISTORY_PAGE_SIZE)
    page = min(page, pages - 1)
    start = page * HISTORY_PAGE_SIZE
    rows = []
    for _, name in receipts[start:start + HISTORY_PAGE_SIZE]:
        path = directory/name
        try:
            if path.stat().st_size>1024*1024:continue
            value=json.loads(path.read_text())
            if not isinstance(value,dict) or not {'id','operation','state'}<=value.keys():continue
            if value.get('state') in ('preparing','running','waiting_conflict','committing','undoing','recovering'):
                value.update(state='needs_attention',interrupted=True,undo_available=False,
                    message='The worker stopped before completion. Inspect the recorded locations before recovery.')
            rows.append(present_receipt(value))
        except (OSError,ValueError):continue
    return dict(page=page, pages=pages, tasks=rows)


def history(directory):
    return history_page(directory)['tasks']


def latest_undo(tasks):
    return next((task['id'] for task in tasks
                 if task['state'] == 'completed' and task.get('undo_available')), None)


def latest_redo(tasks):
    # Only the newest receipt carries the current branch. A new file operation
    # starts with no redo stack, even if older undone receipts are still listed.
    if tasks and tasks[0]['state'] in ('undone', 'completed') and (stack := tasks[0].get('redo_stack')):
        return next((t for t in tasks if t['id'] == stack[-1] and t['state'] == 'undone'
                     and t.get('redo_token')), None)


def replacement_identity(receipt, expected, actual, directory, links):
    if (actual == expected or not actual or not receipt.get('batch_id') or not stat.S_ISREG(expected['mode'])
            or dict(expected, ctime=actual['ctime']) != actual):
        return expected
    if links is None:
        # A partial batch may have just one completed item left to undo.
        import file_queue
        links = file_queue.ReplacementLinks(directory, receipt['batch_id'])
    return links.current(expected) if links.batch_id == receipt['batch_id'] else expected


def undo(request, channel, directory, *, redo_stack=None, group=None, check_only=False, links=None):
    task_id=request['target_id']
    if str(uuid.UUID(task_id))!=task_id:raise ValueError('Invalid task ID')
    path=directory/(task_id+'.json');value=json.loads(path.read_text())
    if value['state']!='completed'or not value.get('undo_available'):raise ValueError('This task cannot be undone')
    if retirement_pending(value):
        raise ValueError('Review the temporary copy before undoing this transfer.')
    output=value['destination']
    try:
        current=identity(output)
    except FileNotFoundError as error:
        raise ValueError('The task result is no longer available.') from error
    # A later task's rename and undo legitimately update ctime. The same inode,
    # remaining metadata and full content digest still identify this result.
    if (any(current[k]!=v for k,v in value['output_identity'].items() if k!='ctime')
            or not same_tree(tree_fingerprints(output,channel,algorithm=value.get('content_fingerprint')),value)):
        raise ValueError('The result changed since the task completed; it has been kept')
    operation=value['operation'];source=value['source']
    if operation not in ('copy','mkdir') and exists(source):raise FileExistsError('The original location is occupied; nothing was overwritten')
    trash_receipts = {
        step['destination']: step for step in value.get('mutations', [])
        if 'fingerprint' in step and step.get('trash_info', {}).get('action') == 'trash'
    }
    backup_identities = {}
    for key in ('replaced','source_trash','trash'):
        item = value.get(key)
        if not item:
            continue
        backup = item['path']
        if not exists(backup) or not trash_info_matches(item):
            raise ValueError(TRASH_ENTRY_CHANGED)
        backup_identities[key] = identity(backup)
        if backup != output and (expected := item.get('identity')):
            if key == 'replaced':
                expected = replacement_identity(value, expected, backup_identities[key], directory, links)
            if backup_identities[key] != expected:
                raise ValueError(TRASH_ENTRY_CHANGED)
        # The output of a Trash task has already been checked above.
        if backup != output and (receipt := trash_receipts.get(backup)) is not None:
            fingerprints = tree_fingerprints(backup, channel, algorithm=value.get('content_fingerprint'))
            if not same_tree(fingerprints, receipt):
                raise ValueError(TRASH_ENTRY_CHANGED)
    channel.poll()
    if check_only:
        return
    redo = {}
    if (redo_stack is not None and operation in ('copy', 'mkdir', 'rename', 'move', 'trash')
            and not value.get('source_trash')):
        parent = identity(Path(output).parent)
        redo = dict(redo_parent={k: parent[k] for k in ('dev', 'ino')},
                    redo_token=uuid.uuid4().hex, redo_stack=[*redo_stack, task_id][-HISTORY_PAGE_SIZE:])
        if group:
            redo.update(group)
        if operation == 'trash':
            from trash_entries import directory_bindings
            redo['redo_trash_dirs'] = directory_bindings(value['trash'])
    task = Task.resume_receipt(value, channel, directory, path)
    previous = value.copy()
    value.pop('redo_stack', None)
    undo_start = len(value['mutations'])
    task.update('undoing', undo_available=False, undo_start=undo_start)
    try:
        if operation in ('copy', 'mkdir'):
            value['undo_trash'] = task.trash(output, 'undo_trash', expected_source=current, expected_contents=value)
        elif operation == 'trash':
            # The completed Trash output was already checked against its inode,
            # metadata and content digest. Returning it to Trash updates ctime.
            item = dict(value['trash'], identity=current)
            task.restore(item, source, expected_contents=value)
        elif operation == 'restore_trash':
            if value.get('cross_filesystem_restore'):
                task.undo_cross_filesystem_restore(output, value['restored_trash'], current)
            else:
                task.retrash(output, value['restored_trash'], expected_source=current, expected_contents=value)
        elif value.get('source_trash'):
            original = value['source_trash']
            task.restore(original, source, expected_source=backup_identities['source_trash'],
                         expected_contents=trash_receipts.get(original['path']))
            value['undo_trash'] = task.trash(output, 'undo_trash', expected_source=current, expected_contents=value)
        else:
            task.mutate(output, source, expected_source=current, expected_contents=value)
        if replaced := value.get('replaced'):
            task.restore(dict(replaced, identity=backup_identities['replaced']), output,
                         expected_contents=trash_receipts.get(replaced['path']))
        if task.remove_stage():
            value['stage_removed'] = True
        task.update('undone', **redo)
        if links is not None:
            links.record(value)
        task.settle_retirement()
    except BaseException as error:
        try:
            if not value.get('stage_removed') and task.remove_stage():
                value['stage_removed'] = True
        except (OSError, ValueError) as cleanup_error:
            task.update('needs_attention', message='Staging cleanup: '+str(cleanup_error))
        else:
            if len(value['mutations']) == undo_start:
                task.value = previous
                task.update()
            else:
                task.update('needs_attention', message=str(error))
        raise
    finally:
        if task.destination_parent_fd is not None:
            os.close(task.destination_parent_fd)


def redo_latest(request, channel, directory):
    tasks = history(directory)
    previous = latest_redo(tasks)
    if (not previous or previous['id'] != request['target_id']
            or previous['redo_token'] != request.get('redo_token')):
        raise ValueError('Task history changed. Review the latest result before redoing.')
    stack = tasks[0]['redo_stack'][:-1]
    if previous.get('redo_group'):
        import file_queue
        file_queue.redo_batch(previous, stack, channel, directory)
    else:
        redo_item(previous, stack, channel, directory)


def check_redo(previous, channel, directory, *, preflight=False, links=None):
    """Validate both sides before vacating any existing destination."""
    task_id = previous['id']
    if str(uuid.UUID(task_id)) != task_id:
        raise ValueError('Invalid task ID')
    operation = previous['operation']
    output = Path(previous['destination'])
    backup = previous.get('undo_trash')
    if operation in ('copy', 'mkdir'):
        # Restore the exact item that Undo put in Trash, never re-copy a
        # possibly changed original or recreate a directory from its name.
        source = backup['path']
    elif operation in ('rename', 'move', 'trash'):
        source = previous['source']
    else:
        raise ValueError('This operation cannot be redone.')
    steps = previous['mutations'][previous['undo_start']:]
    replaced = bool(previous.get('replaced'))
    if (previous.get('source_trash') or len(steps) != 1 + int(replaced)
            or steps[0]['destination'] != source):
        raise ValueError('This operation cannot be redone.')
    try:
        current = identity(source)
    except FileNotFoundError as error:
        raise ValueError('The item to redo is no longer available.') from error
    # Another Undo/Redo of the same inode may legitimately have updated ctime.
    # Task.mutate also checks the full saved tree and metadata before publishing.
    if any(current[k] != v for k, v in steps[0]['result_identity'].items() if k != 'ctime'):
        raise ValueError('The item changed since Undo. It has been kept.')
    if backup and (current != backup['identity'] or not trash_info_matches(backup)):
        raise ValueError(TRASH_ENTRY_CHANGED)
    if preflight or replaced:
        algorithm = previous.get('content_fingerprint')
        if not same_tree(tree_fingerprints(source, channel, algorithm=algorithm), previous):
            raise ValueError('The item changed since Undo. It has been kept.')
        parent = identity(output.parent)
        if any(parent[k] != previous['redo_parent'][k] for k in ('dev', 'ino')):
            raise ValueError(DESTINATION_FOLDER_CHANGED)
    restored = None
    if operation == 'trash':
        from trash_entries import check_directory_bindings
        item = dict(previous['trash'], trash_directories=previous['redo_trash_dirs'])
        check_directory_bindings(item)
        if exists(item['info']):
            raise DestinationOccupied('The original Trash slot is occupied; nothing was overwritten.')
    if replaced:
        # Only the precise original restored by this Undo may be displaced.
        # Never offer to replace a new namesake, even with identical bytes.
        original = steps[1]
        restored = identity(output) if exists(output) else None
        expected = replacement_identity(previous, original['result_identity'], restored, directory, links)
        # A preceding Redo can have restored this inode with a new ctime.
        # Only accept that change when the preceding receipt accounts for it.
        if (original['destination'] != str(output) or not restored
                or any(restored[k] != v for k, v in expected.items() if k != 'ctime')
                or (restored != expected and not any(
                    row['state'] == 'completed' and row.get('destination') == str(output)
                    and row.get('output_identity') == restored and 'redo_stack' in row
                    for row in history(directory)))
                or not same_tree(tree_fingerprints(output, channel, algorithm=algorithm), original)):
            raise ValueError('The original changed since Undo. Nothing was replaced.')
    elif exists(output):
        raise ValueError('The destination is occupied. Nothing was replaced.')
    channel.poll()
    return source, current, restored


def redo_item(previous, stack, channel, directory, *, links=None):
    if links is None and previous.get('batch_id') and previous.get('replaced'):
        import file_queue
        links = file_queue.ReplacementLinks(directory, previous['batch_id'])
    source, current, restored = check_redo(previous, channel, directory, links=links)
    task_id = previous['id']
    operation = previous['operation']
    output = Path(previous['destination'])
    # Keep the queue item ID. Start a fresh mutation log so recovery can invert
    # only this attempt, and repeated undo/redo doesn't grow the receipt forever.
    value = {k: previous[k] for k in ('id', 'version', 'operation', 'created_ns', 'source', 'destination',
                                    'content_fingerprint', 'fingerprint', 'hardlink_fingerprint',
                                    'metadata_fingerprint', 'merged', 'batch_id') if k in previous}
    value.update(mutations=[], undo_available=False, bytes_done=0, bytes_total=0)
    if links is not None and restored and stat.S_ISREG(restored['mode']) and os.lstat(output).st_nlink > 1:
        if stamps := links.carry(previous, restored):
            value['replacement_ctimes'] = stamps
    task = Task.resume_receipt(value, channel, directory, directory / (task_id + '.json'))
    try:
        task.open_destination_parent(output.parent, previous['redo_parent'], DESTINATION_FOLDER_CHANGED)
        task.update('committing')
        if previous.get('replaced'):
            original = previous['mutations'][-1]
            if not task.destination_parent_matches(output.parent):
                raise ValueError(DESTINATION_FOLDER_CHANGED)
            archived = task.trash(output, 'replaced', expected_source=restored,
                                  expected_contents=original)
            task.update(replaced=archived)
        if backup := previous.get('undo_trash'):
            task.restore(backup, output, expected_contents=previous, publish_to_destination=True)
        elif operation == 'trash':
            # The old slot must still be free. Reuse its original Trash metadata.
            item = dict(previous['trash'], trash_directories=previous['redo_trash_dirs'])
            task.retrash(source, item, expected_source=current, expected_contents=previous)
            value['trash'] = dict(item, identity=value['mutations'][-1]['result_identity'])
        else:
            task.mutate(source, output, expected_source=current, expected_contents=previous,
                        publish_to_destination=True)
        task.update('completed', published=operation != 'trash', output_identity=value['mutations'][-1]['result_identity'],
                    undo_available=True, redo_stack=stack)
        if links is not None:
            links.record(value)
    except BaseException as error:
        if value['mutations']:
            task.update('needs_attention', message=task_error_message(error), undo_available=False)
        elif 'state' in value:
            task.value = previous
            task.update()
        raise
    finally:
        if task.destination_parent_fd is not None:
            os.close(task.destination_parent_fd)


def queue_snapshot(directory, page=None):
    import file_queue

    with (directory/'.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return file_queue.history_view(directory, page=page)
        return file_queue.history_view(directory, idle=True, page=page)


def prepare_dock_trash(request, channel, directory):
    import file_queue
    from trash_entries import trash_roots

    items = request['items']
    if not isinstance(items, list) or not 1 <= len(items) <= 64:
        raise ValueError('Select between 1 and 64 items to move to Trash.')
    protected = [directory.resolve(), *(root.resolve() for root, _, _ in trash_roots())]
    selected = {}
    for item in items:
        channel.poll()
        path = Path(absolute_item(item['source']))
        if path in selected or any(path.is_relative_to(root) or root.is_relative_to(path) for root in protected):
            raise ValueError('This drop contains a duplicate item or a protected folder.')
        current = identity(path)
        if item.get('source_identity', current) != current:
            raise ValueError('A dropped item changed. Select it again.')
        selected[path] = dict(source=str(path), source_identity=current)
    if any(parent in selected for path in selected for parent in path.parents):
        raise ValueError('Drop either a folder or its contents at one time.')
    # The process that reserves dispatch also runs the batch. An interrupted
    # worker leaves a recoverable queue entry without holding the next slot.
    owner = os.getpid()
    batch_id = request['id']
    file_queue.enqueue(dict(id=batch_id, parent_pid=owner, schedule=True, file_operation='trash',
                            items=list(selected.values())), channel, directory)
    return dict(operation='run_batch', target_id=batch_id, parent_pid=owner, sample_progress=True)


def main():
    channel=Channel();request=None
    while request is None:
        messages=channel.read(block=True)
        if messages:request=messages[0];channel.pending=messages[1:]
        elif channel.cancelled:return 1
    directory=secure_dir(Path(os.environ.get('XDG_STATE_HOME',str(Path.home()/'.local/state')))/'luma/file-tasks')
    signal.signal(signal.SIGTERM,lambda *_:setattr(channel,'cancelled',True))
    libc=ctypes.CDLL(None,use_errno=True)
    if libc.prctl(1,signal.SIGTERM,0,0,0):raise OSError('Could not supervise the file worker parent')
    if os.getppid()!=request['parent_pid']:raise Cancelled()
    if request['operation'] == 'queue_history':
        channel.emit(event='batches', batches=queue_snapshot(directory)['batches'])
        return 0
    if request['operation'] == 'queue_history_page':
        page = request['page']
        if page is None:
            raise ValueError('Invalid batch history page.')
        channel.emit(event='queue_page', **queue_snapshot(directory, page))
        return 0
    if request['operation'] == 'trash_page':
        from trash_entries import snapshot
        page = request['page']
        query = request.get('query', '')
        if type(page) is not int or page < 0 or not isinstance(query, str) or len(query) > 256:
            raise ValueError('Invalid Trash page or name filter.')
        channel.emit(event='trash_page', request_id=request['id'], **snapshot(channel, page, query))
        return 0
    if request['operation'] in ('prepare_empty_trash', 'discard_empty_trash'):
        import file_queue
        try:
            if request['operation'] == 'prepare_empty_trash':
                file_queue.prepare_empty_trash(request, channel, directory)
            else:
                file_queue.discard_empty_trash(request, directory)
        except Exception as error:
            channel.emit(event='error', message=task_error_message(error))
        return 0
    if request['operation'] in ('enqueue_batch','retry_batch_item','cancel_batch','batch_details','abandon_dispatch'):
        import file_queue
        try:
            if request['operation']=='enqueue_batch':file_queue.enqueue(request,channel,directory)
            elif request['operation']=='retry_batch_item':file_queue.retry_item(request,channel,directory)
            elif request['operation']=='cancel_batch':file_queue.cancel(request,channel,directory)
            elif request['operation']=='batch_details':file_queue.details(request,channel,directory)
            elif request['operation']=='abandon_dispatch':file_queue.abandon_dispatch(request,directory)
        except Exception as error:channel.emit(event='error',message=str(error))
        channel.emit(event='batches',batches=file_queue.history(directory))
        return 0
    lock=(directory/'.lock').open('a');locked=False
    try:
        if request['operation'] == 'dock_trash':
            request = prepare_dock_trash(request, channel, directory)
        if request['operation'] == 'run_batch':
            import file_queue
            locked = file_queue.wait_for_dispatch(request, channel, directory, lock)
            if not locked:
                channel.emit(event='batches', batches=file_queue.history(directory))
                return 0
        else:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('Another file task is running. Wait for it to finish, then refresh History.') from None
            locked = True
        if request['operation']=='history':return 0
        if request['operation'] == 'history_page':
            channel.emit(event='history_page', request_id=request['id'],
                         **history_page(directory, request['page']))
            return 0
        if request['operation'] in ('inspect_recovery','recover'):
            from recovery import inspect, apply
            if request['operation']=='inspect_recovery':channel.emit(event='recovery_plan',plan=inspect(request,channel,directory))
            else:apply(request,channel,directory)
        elif request['operation'] == 'redo_latest':
            redo_latest(request, channel, directory)
        elif request['operation'] == 'undo_latest':
            tasks = history(directory)
            if latest_undo(tasks) != request['target_id']:
                raise ValueError('Task history changed. Review the latest result before undoing.')
            undo(request, channel, directory, redo_stack=tasks[0]['redo_stack'] if latest_redo(tasks) else [])
        elif request['operation'] == 'undo':
            undo(request, channel, directory)
        elif request['operation'] in ('run_batch','resume_batch','undo_batch'):
            import file_queue
            if request['operation']=='run_batch':file_queue.run(request,channel,directory)
            elif request['operation']=='undo_batch':file_queue.undo_batch(request,channel,directory)
            else:file_queue.resume(request,channel,directory)
        else:
            if request['operation']not in('copy','move','rename','trash'):raise ValueError('Unknown file operation')
            if str(uuid.UUID(request['id']))!=request['id']:raise ValueError('Invalid task ID')
            Task(request,channel,directory).execute(request)
    except BaseException as error:
        channel.emit(event='error',message=task_error_message(error))
    finally:
        if locked and request['operation'] != 'history_page':
            import file_queue
            # Assign the same ordering point to both views while the mutation lock is held.
            journal_ns = time.monotonic_ns()
            channel.emit(event='history', **history_page(directory), journal_ns=journal_ns)
            channel.emit(event='batches', **file_queue.history_view(directory, idle=True, page=0),
                         journal_ns=journal_ns)
        lock.close()
    return 0


if __name__=='__main__':
    sys.modules['task_worker']=sys.modules[__name__]
    try:raise SystemExit(main())
    except Exception as error:
        Channel().emit(event='error',message=str(error))
        raise SystemExit(1)
