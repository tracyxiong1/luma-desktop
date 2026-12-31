"""Immutable document intent for a prepared application launch.

Parsing is pure. Filesystem validation runs in the exec gate or off the
application worker's event loop before D-Bus delivery.
"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from desktop_catalog import EntryError,normalize_uri

FIELDS=('dev','ino','mode','size','mtime','ctime')
FOLDER_HANDLER = 'org.luma.Files.desktop'
TERMINAL_HANDLER = 'org.luma.Terminal.desktop'
MAX_FILES_TABS = 16


class ContentValidationError(EntryError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def file_identity(value):
    if not isinstance(value,dict)or set(value)!=set(FIELDS):raise EntryError('Invalid content source identity')
    if any(type(value[k])is not int or not(-(2**63)if k in ('mtime','ctime')else 0)<=value[k]<2**64 for k in FIELDS):raise EntryError('Invalid content source identity value')
    return tuple(value[k]for k in FIELDS)


def current_identity(info):return (info.st_dev,info.st_ino,info.st_mode,info.st_size,info.st_mtime_ns,info.st_ctime_ns)


@dataclass(frozen=True)
class ContentSource:
    uri: str
    own: tuple|None
    target: tuple|None

    @classmethod
    def parse(cls, item, *, directory=False, local=False):
        if not isinstance(item, dict):
            raise EntryError('Invalid application content item')
        uri, path = normalize_uri(item.get('uri'))
        if path is None:
            if directory:
                raise EntryError('Files requires a local folder')
            if local or set(item) != {'uri'}:
                raise EntryError('External URI items cannot claim local file identities')
            return cls(uri, None, None)
        if set(item) != {'uri', 'identity', 'target_identity'}:
            raise EntryError('Local content items require both source identities')
        own, target = file_identity(item['identity']), file_identity(item['target_identity'])
        def supported(mode):
            return ((directory is not True and stat.S_ISREG(mode))
                    or (directory is not False and stat.S_ISDIR(mode)))
        if not (supported(own[2]) or stat.S_ISLNK(own[2])) or not supported(target[2]):
            raise EntryError('Files requires a folder' if directory else 'Application content must refer to regular files')
        if not stat.S_ISLNK(own[2]) and own != target:
            raise EntryError('Content source identities do not match')
        return cls(uri, own, target)

    def public(self):
        if self.own is None:
            return dict(uri=self.uri)
        return dict(uri=self.uri, identity=dict(zip(FIELDS, self.own)),
                    target_identity=dict(zip(FIELDS, self.target)))


@dataclass(frozen=True)
class ContentIntent:
    sources: tuple
    reveal: ContentSource | None = None
    grant: ContentSource | None = None
    desktop_reveal: bool = False
    terminal_folder: bool = False
    dock_drop_capability: str | None = None

    @classmethod
    def parse(cls,value):
        if not isinstance(value,dict) or type(value.get('version')) is not int or value['version'] not in (1,2,3,4,5):
            raise EntryError('Unsupported application content intent')
        version = value['version']
        has_reveal = version in (3, 4)
        required = {'version', 'sources', 'reveal'} if has_reveal else {'version', 'sources'}
        capability = value.get('dock_drop_capability')
        if 'dock_drop_capability' in value:
            if version not in (1, 2) or not isinstance(capability, str) or not re.fullmatch(r'[0-9a-f]{64}', capability):
                raise EntryError('Invalid Dock file-drop capability')
            required.add('dock_drop_capability')
        if set(value) != required and (version != 3 or set(value) != required | {'grant'}):
            raise EntryError('Invalid application content intent fields')
        folder = version != 1
        sources=value['sources']
        if not isinstance(sources,list)or not 1<=len(sources)<=64:raise EntryError('Choose between one and 64 content items')
        if folder and len(sources) != 1 and not (version == 2 and capability):
            raise EntryError('Choose one folder to open')
        if folder and len(sources) > MAX_FILES_TABS:
            raise EntryError(f'Drop at most {MAX_FILES_TABS} folders at once')
        frozen = tuple(ContentSource.parse(item, directory=folder) for item in sources)
        reveal = grant = None
        if has_reveal:
            reveal = ContentSource.parse(value['reveal'], local=True, directory=None if version == 4 else False)
            directory = normalize_uri(frozen[0].uri)[1]
            path = normalize_uri(reveal.uri)[1]
            if str(Path(path).parent) != directory:
                raise EntryError('The file to reveal must be a direct child of the target folder')
            if 'grant' in value:
                grant = ContentSource.parse(value['grant'], local=True)
        intent=cls(frozen, reveal, grant, desktop_reveal=version == 4, terminal_folder=version == 5,
                   dock_drop_capability=capability)
        if len(intent.encoded())>65536:raise EntryError('Application content intent exceeds 64 KiB')
        return intent

    @property
    def uris(self):return tuple(source.uri for source in self.sources)

    @property
    def folder(self):
        return bool(self.sources) and all(source.target is not None and stat.S_ISDIR(source.target[2])
                                          for source in self.sources)

    def public(self):
        value = dict(version=2 if self.folder else 1, sources=[source.public() for source in self.sources])
        if self.terminal_folder:
            value['version'] = 5
        if self.reveal is not None:
            value.update(version=4 if self.desktop_reveal else 3, reveal=self.reveal.public())
            if self.grant is not None:
                value['grant'] = self.grant.public()
        if self.dock_drop_capability is not None:
            value['dock_drop_capability'] = self.dock_drop_capability
        return value

    def encoded(self):return json.dumps(self.public(),sort_keys=True,ensure_ascii=True,separators=(',',':')).encode()

    @property
    def digest(self):return hashlib.sha256(self.encoded()).hexdigest()

    def validate_files(self):
        """Check before handing the URIs to an application."""
        guarded = self.sources + tuple(source for source in (self.reveal, self.grant) if source is not None)
        for source in guarded:
            _,path=normalize_uri(source.uri)
            if path is None:continue
            if current_identity(os.lstat(path))!=source.own or current_identity(os.stat(path))!=source.target:
                raise ContentValidationError('document_changed', 'The selected application content changed before execution')
            # Desktop reveal opens the parent and selects this directory entry.
            # The entry itself is only inspected for identity.
            if self.desktop_reveal and source is self.reveal:
                continue
            required = os.R_OK | (os.X_OK if stat.S_ISDIR(source.target[2]) else 0)
            if not os.access(path, required, effective_ids=True):
                raise ContentValidationError('document_unreadable', 'The selected application content is no longer readable')

    def open_terminal_directory(self):
        """Hold the selected directory through exec, including a concurrent rename."""
        source = self.sources[0]
        _, path = normalize_uri(source.uri)
        descriptor = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            # Creating an ordinary child can change directory timestamps.
            if (current_identity(os.lstat(path))[:2] != source.own[:2] or
                    current_identity(os.fstat(descriptor))[:2] != source.target[:2]):
                raise ContentValidationError('document_changed', 'The selected folder changed before Terminal opened')
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise


def argv_digest(command):
    return hashlib.sha256(json.dumps(list(command),ensure_ascii=True,separators=(',',':')).encode()).hexdigest()


def launch_argv(entry, environment, uris=(), action=None, *, check_interpreter=False):
    if entry.dbus_name and not entry.unsupported:
        from application_dbus import bus_command
        bus_command(environment)
        return []
    return entry.argv(environment, uris, action, check_interpreter=check_interpreter)


def _plan_home(display_homes):
    # Display rows in one pass commonly share the same process HOME. If
    # unset, leave account lookup live. Launch plans never supply this cache.
    if display_homes is None or (home := os.environ.get('HOME')) is None:
        return str(Path.home())
    if home not in display_homes:
        display_homes[home] = str(Path.home())
    return display_homes[home]


def entry_plan(entry, environment, content=None, *, desktop_action='', check_interpreter=False, display_homes=None,
               display_plans=None):
    """The same command binding for execution and explicit preference changes."""
    if (content is not None and content.dock_drop_capability is not None
            and content.dock_drop_capability != entry.file_drop_capability):
        raise EntryError('This Dock application changed. Drop the files again.')
    action = entry.action(desktop_action) if desktop_action else None
    terminal_folder = content is not None and content.terminal_folder
    argv=tuple(launch_argv(entry, environment, content.uris if content is not None and not terminal_folder else (),
                           action, check_interpreter=check_interpreter))
    if terminal_folder:
        if (entry.desktop_id != TERMINAL_HANDLER or entry.dbus_name or desktop_action
                or not argv or not argv[-1].startswith('--working-directory=')):
            raise EntryError('The installed Terminal cannot open this folder')
        # The terminal inherits the directory held by the execution gate.
        argv = argv[:-1]
    if content is not None and content.reveal is not None:
        if entry.desktop_id != FOLDER_HANDLER or entry.dbus_name:
            raise EntryError('Only Files can reveal a local document')
        reveal = content.reveal
        name = Path(normalize_uri(reveal.uri)[1]).name
        selection = dict(name=name, identity=dict(zip(FIELDS, reveal.own)))
        argv += ('--reveal-selection='+json.dumps(selection, ensure_ascii=True, separators=(',', ':')),)
    cwd=entry.directory or _plan_home(display_homes)
    # Only the worker's presentation rows opt in. Re-resolve all arguments,
    # executable permissions, the working directory and HOME before reuse.
    display = display_plans is not None and content is None
    if display:
        key = entry.desktop_id, desktop_action
        if prior := display_plans.get(key):
            source, fingerprint, arguments, directory = prior
            if source is entry and arguments == argv and directory == cwd:
                return fingerprint, argv, cwd
    value=dict(desktop_id=entry.desktop_id,path=str(entry.path),name=entry.name,
        command=entry.command,icon=entry.icon,app_ids=entry.app_ids,argv=argv,cwd=cwd)
    if entry.dbus_name:value['dbus_name']=entry.dbus_name
    if entry.startup_notify:value['startup_notify']=True
    if content is not None:value.update(schema='luma.application-content-plan.v1',content=content.public())
    if action is not None:value['desktop_action'] = dict(id=action.id, name=action.name, command=action.command)
    encoded=json.dumps(value,sort_keys=True,ensure_ascii=content is not None).encode()
    fingerprint = hashlib.sha256(encoded).hexdigest()
    if display and len(display_plans) < 128 and len(argv) <= 64 and sum(map(len, argv)) <= 4096:
        display_plans[key] = entry, fingerprint, argv, cwd
    return fingerprint, argv, cwd


def create_sealed_content(intent,command):
    """An inherited sealed memfd keeps intent data outside command text/env."""
    import fcntl
    fd=os.memfd_create('luma-application-content',os.MFD_CLOEXEC|os.MFD_ALLOW_SEALING)
    try:
        data=json.dumps(dict(schema='luma.application-content-gate.v1',content=intent.public(),argv_sha256=argv_digest(command)),ensure_ascii=True,separators=(',',':')).encode()
        if len(data)>65536:raise EntryError('Application content descriptor exceeds 64 KiB')
        cursor=0
        while cursor<len(data):cursor+=os.write(fd,data[cursor:])
        os.lseek(fd,0,os.SEEK_SET)
        fcntl.fcntl(fd,fcntl.F_ADD_SEALS,fcntl.F_SEAL_WRITE|fcntl.F_SEAL_GROW|fcntl.F_SEAL_SHRINK|fcntl.F_SEAL_SEAL)
        return fd
    except BaseException:os.close(fd);raise


def read_sealed_content(fd,command):
    import fcntl
    expected=fcntl.F_SEAL_WRITE|fcntl.F_SEAL_GROW|fcntl.F_SEAL_SHRINK|fcntl.F_SEAL_SEAL
    if fcntl.fcntl(fd,fcntl.F_GET_SEALS)&expected!=expected:raise EntryError('Application content descriptor is not sealed')
    data=os.pread(fd,65537,0)
    if len(data)>65536:raise EntryError('Application content descriptor exceeds its limit')
    value=json.loads(data)
    if (not isinstance(value,dict)or set(value)!={'schema','content','argv_sha256'}
            or value['schema']!='luma.application-content-gate.v1'or value['argv_sha256']!=argv_digest(command)):
        raise EntryError('Application content descriptor does not match its execution command')
    return ContentIntent.parse(value['content'])


@dataclass(frozen=True)
class ContentInput:
    window: str
    instance_generation: str
    pid: int
    press: str
    release: str

    @classmethod
    def parse(cls,value):
        keys=('window','instance_generation','pid','press','release')
        if not isinstance(value,dict)or set(value)!=set(keys):raise EntryError('Invalid content input source')
        def decimal(v):return isinstance(v,str)and v.isascii()and v.isdecimal()and v==str(int(v))and 0<int(v)<2**64
        if type(value['pid'])is not int or not 0<value['pid']<2**31 or any(not decimal(value[key])for key in keys if key!='pid')or value['press']==value['release']:
            raise EntryError('Invalid content input identity')
        return cls(**value)

    def public(self):return dict(window=self.window,instance_generation=self.instance_generation,pid=self.pid,press=self.press,release=self.release)
