"""Read-only shared MIME and MIME Apps lookup, isolated from GUI and launch authority.

This module resolves desktop entries and argv. It never launches applications
or changes mimeapps.list. Call it in a fresh process for each XDG environment.
"""
import ctypes as C
from ctypes.util import find_library
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import stat
import sys
from urllib.parse import urlsplit

from application_content import launch_argv
from desktop_catalog import EntryError, normalize_uri, scan_catalog
from mime_associations import Associations


class Gio:
    def __init__(self):
        self.gio=C.CDLL(find_library('gio-2.0'))
        self.glib=C.CDLL(find_library('glib-2.0'))
        self.guess=self.bind(self.gio,'g_content_type_guess',C.c_void_p,[C.c_char_p,C.c_void_p,C.c_size_t,C.POINTER(C.c_int)])
        self.mime=self.bind(self.gio,'g_content_type_get_mime_type',C.c_void_p,[C.c_char_p])
        self._describe=self.bind(self.gio,'g_content_type_get_description',C.c_void_p,[C.c_char_p])
        self._is_a=self.bind(self.gio,'g_content_type_is_a',C.c_int,[C.c_char_p,C.c_char_p])
        self.free=self.bind(self.glib,'g_free',None,[C.c_void_p])

    @staticmethod
    def bind(library,name,result,args):
        function=getattr(library,name);function.restype=result;function.argtypes=args;return function

    def allocated(self,pointer):
        if not pointer:raise EntryError('The MIME database returned no content type')
        try:return C.string_at(pointer).decode('utf-8')
        finally:self.free(pointer)

    def content_type(self, path, data):
        uncertain = C.c_int()
        length = len(data) if data is not None else 0
        content = self.allocated(self.guess(os.fsencode(path), data, length, C.byref(uncertain)))
        return self.allocated(self.mime(content.encode())), bool(uncertain.value)

    def description(self, content_type):
        return self.allocated(self._describe(content_type.encode()))

    def is_a(self,child,parent):return bool(self._is_a(child.encode(),parent.encode()))

    def runtime(self):
        paths={line.split()[-1]for line in Path('/proc/self/maps').read_text().splitlines()
            if any('/'+name in line for name in ('libgio-2.0.so','libglib-2.0.so','libgobject-2.0.so'))}
        return dict(version='.'.join(str(C.c_uint.in_dll(self.glib,'glib_'+part+'_version').value)for part in ('major','minor','micro')),
            libraries={path:hashlib.sha256(Path(path).read_bytes()).hexdigest()for path in sorted(paths)})


def identity(info):
    return dict(dev=info.st_dev,ino=info.st_ino,mode=info.st_mode,size=info.st_size,mtime=info.st_mtime_ns,ctime=info.st_ctime_ns)


def inspect_uri(uri, gio, expected=None):
    uri, path = normalize_uri(uri)
    if path is None:
        return uri, 'x-scheme-handler/'+urlsplit(uri).scheme.lower(), {}
    before = identity(os.lstat(path))
    if expected is not None and expected != before:
        raise EntryError('The selected file identity changed before type detection')
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        opened = identity(os.fstat(fd))
        if stat.S_ISDIR(opened['mode']):
            mime, data, uncertain = 'inode/directory', b'', False
        elif stat.S_ISREG(opened['mode']):
            data = os.read(fd, 65536)
            mime, uncertain = gio.content_type(path, data)
        else:
            raise EntryError('Content handlers are available for regular files and directories')
        if identity(os.fstat(fd)) != opened or identity(os.lstat(path)) != before:
            raise EntryError('The selected file changed during type detection')
        return uri, mime, dict(source_identity=before, target_identity=opened,
                               bytes_read=len(data), uncertain=uncertain)
    finally:
        os.close(fd)


def resolve(request,environment):
    gio=Gio();uri=request.get('uri');mime=request.get('mime_type');metadata={};targets=[]
    if uri is not None:
        if 'identity' in request and not isinstance(request['identity'], dict):
            raise EntryError('Invalid selected file identity')
        uri,mime,metadata=inspect_uri(uri,gio,request.get('identity'));targets=[uri]
    if not isinstance(mime,str)or not re.fullmatch(r'[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+',mime):
        raise EntryError('A concrete MIME type or absolute URI is required')
    entries,errors=scan_catalog(environment,for_handlers=True)
    associations=Associations(entries,environment,gio.is_a)
    associated,default=associations.resolve(mime);handlers=[];rejected=[]
    for identifier in dict.fromkeys(([default]if default else[])+associated):
        entry=entries.get(identifier)
        if entry is None:continue
        try:argv=launch_argv(entry,environment,targets,check_interpreter=True)
        except EntryError as error:
            rejected.append(dict(desktop_id=identifier,error=str(error)));continue
        handlers.append(dict(entry.public(),mime_types=list(entry.mime_types),argv=argv))
    available={entry['desktop_id']for entry in handlers}
    # Do not silently replace an unusable explicit default with another app.
    # The future chooser can present supported alternatives for user selection.
    return dict(status='ready',mime_type=mime,uri=uri,default=default if default in available else None,
        unavailable_default=default if default and default not in available else None,
        handlers=handlers,rejected=rejected,catalog_errors=errors,association_errors=associations.errors,runtime=gio.runtime(),**metadata)


def main():
    resource.setrlimit(resource.RLIMIT_CPU,(5,5));resource.setrlimit(resource.RLIMIT_AS,(512*1024*1024,512*1024*1024))
    try:
        line=sys.stdin.buffer.readline(65537)
        if len(line)>65536:raise EntryError('The handler lookup request exceeds 64 KiB')
        request=json.loads(line)
        if not isinstance(request,dict):raise EntryError('A handler request object is required')
        result=resolve(request,os.environ)
    except Exception as error:result=dict(status='error',message=str(error))
    print(json.dumps(result,ensure_ascii=True),flush=True)


if __name__=='__main__':main()
