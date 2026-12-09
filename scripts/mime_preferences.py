"""Optimistic user MIME preference edits in a disposable worker.

One generic user file is replaced atomically; unrelated lines stay intact.
The lock coordinates Luma writers. Other applications need not honor it, so
this is not an atomic compare-and-swap against arbitrary external writers.
"""
from configparser import ConfigParser
from contextlib import ExitStack, contextmanager, suppress
import fcntl
import hashlib
import os
from pathlib import Path
import re
import stat

from desktop_catalog import EntryError
from application_content import current_identity,FIELDS
from mime_associations import Associations

LIMIT=262144
STAGING_DIRECTORY = '.luma-mimeapps-stage'
PENDING_FILE = 'mimeapps.pending'
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW


def config_path(environment):
    directory=Path(environment.get('XDG_CONFIG_HOME')or str(Path(environment.get('HOME')or Path.home())/'.config'))
    if not directory.is_absolute():raise EntryError('The user configuration directory must be absolute')
    return directory/'mimeapps.list'


@contextmanager
def preference_storage(parent):
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as descriptors:
        directory = os.open(parent, DIRECTORY_FLAGS)
        descriptors.callback(os.close, directory)
        with suppress(FileExistsError):
            os.mkdir(STAGING_DIRECTORY, mode=0o700, dir_fd=directory)
        staging = os.open(STAGING_DIRECTORY, DIRECTORY_FLAGS, dir_fd=directory)
        descriptors.callback(os.close, staging)
        info = os.fstat(staging)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise EntryError('The default application staging directory must be private')
        lock = os.open('.luma-mimeapps.lock', os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW,
                       0o600, dir_fd=directory)
        descriptors.callback(os.close, lock)
        if not stat.S_ISREG(os.fstat(lock).st_mode):
            raise EntryError('The default application lock is unavailable')
        yield directory, staging, lock


def prepare(environment):
    """Establish the reserved files before the session's MIME readers start."""
    with preference_storage(config_path(environment).parent):
        pass


def read_document(path):
    try:fd=os.open(path,os.O_RDONLY|os.O_CLOEXEC|os.O_NOFOLLOW|os.O_NONBLOCK)
    except FileNotFoundError:return b'',dict(path=str(path),exists=False)
    try:
        before=os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):raise EntryError('The default application configuration is not a regular file')
        data=bytearray()
        while len(data)<=LIMIT:
            part=os.read(fd,min(65536,LIMIT+1-len(data)))
            if not part:break
            data.extend(part)
        if len(data)>LIMIT:raise EntryError('The default application configuration exceeds 256 KiB')
        if current_identity(before)!=current_identity(os.fstat(fd))or current_identity(before)!=current_identity(os.lstat(path)):
            raise EntryError('The default application configuration changed while reading')
        data=bytes(data)
        snapshot=dict(path=str(path),exists=True,identity=dict(zip(FIELDS,current_identity(before))),sha256=hashlib.sha256(data).hexdigest())
        return data,snapshot
    finally:os.close(fd)


def parse(data):
    parser=ConfigParser(interpolation=None,delimiters=('=',),strict=True);parser.optionxform=str
    parser.read_string(data.decode('utf-8'))
    if parser.defaults():raise EntryError('The configuration defaults group is unsupported')
    return parser


def read_preferences(environment):
    data, value = read_document(config_path(environment))
    return parse(data), value


def snapshot(environment):
    return read_preferences(environment)[1]


def patch_key(text,section,key,value):
    """Locate options using ConfigParser continuation rules, keeping comments."""
    lines=text.splitlines(keepends=True);current=None;option=None;options={};sections={}
    for index,line in enumerate(lines):
        stripped=line.strip()
        if not stripped or stripped.startswith(('#',';')):continue
        indent=len(line)-len(line.lstrip())
        if option is not None and indent>option[2]:
            options[option[:2]].append(index);continue
        match=ConfigParser.SECTCRE.match(stripped)
        if match:
            current=match.group('header');sections[current]=index;option=None;continue
        if '='in stripped:
            name=stripped.split('=',1)[0].strip();option=(current,name,indent);options[option[:2]]=[index]
    indices=options.get((section,key),[])
    newline='\r\n'if any(line.endswith('\r\n')for line in lines)else'\n'
    if indices:
        first=indices[0]
        if value is not None:lines[first]=lines[first].split('=',1)[0]+'='+value+newline
        remove=set(indices[1:]if value is not None else indices)
        return ''.join(line for index,line in enumerate(lines)if index not in remove)
    if value is None:return text
    if section in sections:
        start=sections[section]+1
        lines.insert(start,key+'='+value+newline)
        return ''.join(lines)
    if text and not text.endswith(('\n','\r')):text+=newline
    return text+'['+section+']'+newline+key+'='+value+newline


def render(data,mime_types,desktop_id):
    parser=parse(data);text=data.decode('utf-8')
    for mime in mime_types:
        if desktop_id is None:
            text=patch_key(text,'Default Applications',mime,None)
            continue
        for section in ('Default Applications','Added Associations'):
            previous=Associations.ids(parser,section,mime)
            identifiers=[desktop_id,*[value for value in previous if value!=desktop_id]]
            text=patch_key(text,section,mime,';'.join(identifiers)+';')
        removed=Associations.ids(parser,'Removed Associations',mime)
        remaining=[value for value in removed if value!=desktop_id]
        if remaining!=removed:text=patch_key(text,'Removed Associations',mime,';'.join(remaining)+';'if remaining else None)
    encoded=text.encode();parse(encoded)
    if len(encoded)>LIMIT:raise EntryError('The updated default application configuration exceeds 256 KiB')
    return encoded


def save(environment,expected,mime_types,desktop_id,entries,is_a):
    if (not isinstance(desktop_id,str)or not re.fullmatch(r'[A-Za-z0-9._-]+\.desktop',desktop_id)
            or desktop_id not in entries):raise EntryError('The selected application is unavailable')
    return publish(environment,expected,mime_types,desktop_id,entries,is_a)


def clear_default(environment,expected,mime_types):
    return publish(environment,expected,mime_types,None)


def publish(environment,expected,mime_types,desktop_id,entries=None,is_a=None):
    if (not isinstance(mime_types,list)or not 1<=len(mime_types)<=64
            or any(not isinstance(m,str)or len(m)>256 or not re.fullmatch(r'[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+',m)for m in mime_types)):
        raise EntryError('Invalid default application file types')
    mime_types = list(dict.fromkeys(mime_types))
    path = config_path(environment)
    if not isinstance(expected, dict) or expected.get('path') != str(path):
        raise EntryError('The default application configuration target changed')
    published = False
    try:
        with preference_storage(path.parent) as (directory, staging, lock):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise EntryError('Another default application change is in progress') from None
            data, before = read_document(path)
            if before != expected:
                raise EntryError('Default applications changed since this window opened. Close it and choose again.')
            updated = render(data, mime_types, desktop_id)
            if desktop_id is None:
                if updated == data:
                    raise EntryError('There is no custom default for this type.')
            else:
                proposed = Associations(entries, environment, is_a, overrides={path: updated})
                if any(proposed.resolve(mime)[1] != desktop_id for mime in mime_types):
                    raise EntryError('A desktop-specific default overrides this selection. Its existing configuration was kept.')
            # GIO watches the configuration directory. Stage below it so the
            # first notification for this write is the final atomic rename.
            with suppress(FileNotFoundError):
                os.unlink(PENDING_FILE, dir_fd=staging)
            try:
                fd = os.open(PENDING_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
                             0o600, dir_fd=staging)
                try:
                    if before['exists']:
                        os.fchmod(fd, before['identity']['mode'] & 0o777)
                    view = memoryview(updated)
                    while view:
                        count = os.write(fd, view)
                        if count <= 0:
                            raise OSError('The default application configuration could not be written')
                        view = view[count:]
                    os.fsync(fd)
                finally:
                    os.close(fd)
                if read_document(path)[1] != before:
                    raise EntryError('Default applications changed during saving. Its new configuration was kept.')
                if current_identity(os.stat(path.parent))[:2] != current_identity(os.fstat(directory))[:2]:
                    raise EntryError('The user configuration directory changed during saving')
                os.replace(PENDING_FILE, path.name, src_dir_fd=staging, dst_dir_fd=directory)
                published = True
            finally:
                if not published:
                    with suppress(FileNotFoundError):
                        os.unlink(PENDING_FILE, dir_fd=staging)
            os.fsync(directory)
            os.fsync(staging)
            actual, after = read_document(path)
            if actual != updated:
                raise EntryError('Default applications changed immediately after saving. Reload the selection.')
            return dict(status='cleared' if desktop_id is None else 'saved', snapshot=after,
                        mime_types=mime_types, desktop_id=desktop_id)
    except (OSError, EntryError) as error:
        if published:
            raise EntryError('Default applications may have changed, but saving could not be confirmed. Reopen to check the actual default.') from error
        raise
