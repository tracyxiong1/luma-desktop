"""Immutable document intent for a prepared application launch.

Parsing is pure. Filesystem validation runs in the exec gate or off the
application worker's event loop before D-Bus delivery.
"""
from dataclasses import dataclass
import hashlib
import json
import os
import stat

from desktop_catalog import EntryError,normalize_uri

FIELDS=('dev','ino','mode','size','mtime','ctime')
FOLDER_HANDLER = 'org.luma.Files.desktop'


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


@dataclass(frozen=True)
class ContentIntent:
    sources: tuple

    @classmethod
    def parse(cls,value):
        if not isinstance(value,dict)or set(value)!={'version','sources'}or type(value['version'])is not int or value['version'] not in (1,2):
            raise EntryError('Unsupported application content intent')
        folder = value['version'] == 2
        sources=value['sources']
        if not isinstance(sources,list)or not 1<=len(sources)<=64:raise EntryError('Choose between one and 64 content items')
        if folder and len(sources)!=1:raise EntryError('Choose one folder to open in Files')
        frozen=[]
        for item in sources:
            if not isinstance(item,dict):raise EntryError('Invalid application content item')
            uri,path=normalize_uri(item.get('uri'))
            if path is None:
                if folder:raise EntryError('Files requires a local folder')
                if set(item)!={'uri'}:raise EntryError('External URI items cannot claim local file identities')
                frozen.append(ContentSource(uri,None,None))
            else:
                if set(item)!={'uri','identity','target_identity'}:raise EntryError('Local content items require both source identities')
                own,target=file_identity(item['identity']),file_identity(item['target_identity'])
                supported = stat.S_ISDIR if folder else stat.S_ISREG
                if not(supported(own[2])or stat.S_ISLNK(own[2]))or not supported(target[2]):
                    raise EntryError('Files requires a folder' if folder else 'Application content must refer to regular files')
                if not stat.S_ISLNK(own[2])and own!=target:raise EntryError('Content source identities do not match')
                frozen.append(ContentSource(uri,own,target))
        intent=cls(tuple(frozen))
        if len(intent.encoded())>65536:raise EntryError('Application content intent exceeds 64 KiB')
        return intent

    @property
    def uris(self):return tuple(source.uri for source in self.sources)

    @property
    def folder(self):
        return len(self.sources) == 1 and self.sources[0].target is not None and stat.S_ISDIR(self.sources[0].target[2])

    def public(self):
        return dict(version=2 if self.folder else 1,sources=[dict(uri=s.uri,**({}if s.own is None else dict(identity=dict(zip(FIELDS,s.own)),target_identity=dict(zip(FIELDS,s.target)))))for s in self.sources])

    def encoded(self):return json.dumps(self.public(),sort_keys=True,ensure_ascii=True,separators=(',',':')).encode()

    @property
    def digest(self):return hashlib.sha256(self.encoded()).hexdigest()

    def validate_files(self):
        """Check before handing the URIs to an application."""
        for source in self.sources:
            _,path=normalize_uri(source.uri)
            if path is None:continue
            if current_identity(os.lstat(path))!=source.own or current_identity(os.stat(path))!=source.target:
                raise ContentValidationError('document_changed', 'The selected application content changed before execution')
            if not os.access(path,os.R_OK | (os.X_OK if self.folder else 0),effective_ids=True):
                raise ContentValidationError('document_unreadable', 'The selected application content is no longer readable')


def argv_digest(command):
    return hashlib.sha256(json.dumps(list(command),ensure_ascii=True,separators=(',',':')).encode()).hexdigest()


def launch_argv(entry, environment, uris=(), action=None):
    if entry.dbus_name and not entry.unsupported:
        from application_dbus import bus_command
        bus_command(environment)
        return []
    return entry.argv(environment, uris, action)


def entry_plan(entry,environment,content=None,*,desktop_action=''):
    """The same command binding for execution and explicit preference changes."""
    from pathlib import Path
    action = entry.action(desktop_action) if desktop_action else None
    argv=tuple(launch_argv(entry,environment,content.uris if content is not None else (),action))
    cwd=entry.directory or str(Path.home())
    value=dict(desktop_id=entry.desktop_id,path=str(entry.path),name=entry.name,
        command=entry.command,icon=entry.icon,app_ids=entry.app_ids,argv=argv,cwd=cwd)
    if entry.dbus_name:value['dbus_name']=entry.dbus_name
    if entry.startup_notify:value['startup_notify']=True
    if content is not None:value.update(schema='luma.application-content-plan.v1',content=content.public())
    if action is not None:value['desktop_action'] = dict(id=action.id, name=action.name, command=action.command)
    encoded=json.dumps(value,sort_keys=True,ensure_ascii=content is not None).encode()
    return hashlib.sha256(encoded).hexdigest(),argv,cwd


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
