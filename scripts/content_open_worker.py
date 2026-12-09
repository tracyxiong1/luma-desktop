"""Resolve a fixed selection and common supported handlers; never launch or write."""
import json
import os
import ctypes
from pathlib import Path
import resource
import stat
import sys
from desktop_catalog import EntryError, normalize_uri, read_entry, resolve_entry_path
from content_handlers import Gio, inspect_uri, resolve
from application_content import ContentIntent, ContentSource, FOLDER_HANDLER, TERMINAL_HANDLER, current_identity, entry_plan, launch_argv
from mime_preferences import snapshot

parent=os.getppid()
if ctypes.CDLL(None).prctl(1,9,0,0,0)or os.getppid()!=parent:raise SystemExit(1)


def handler(entry, *, default=False):
    return dict(desktop_id=entry.desktop_id, name=entry.name, default=default,
                icon=entry.public().get('icon', ''))


def resolve_dock_drop(request):
    desktop_id = request['desktop_id']
    path = resolve_entry_path(desktop_id, os.environ)
    if path is None:
        raise EntryError('This Dock application is unavailable')
    entry = read_entry(desktop_id, path, os.environ, for_handlers=True)
    if entry_plan(entry, os.environ)[0] != request['entry_fingerprint']:
        raise EntryError('This Dock application changed. Drop the files again.')
    capability = request['file_drop_capability']
    if not capability or capability != entry.file_drop_capability:
        raise EntryError('This Dock application changed. Drop the files again.')

    gio = Gio()
    sources = []
    uris = request['uris']
    if not isinstance(uris, list) or not 1 <= len(uris) <= 64:
        raise EntryError('Drop between one and 64 files')
    desktop_sources = request.get('desktop_sources')
    if desktop_sources is None:
        desktop_sources = [None] * len(uris)
    elif not isinstance(desktop_sources, list) or len(desktop_sources) != len(uris):
        raise EntryError('The desktop drag source changed.')
    for uri, desktop_source in zip(uris, desktop_sources, strict=True):
        if desktop_source is not None and normalize_uri(uri)[1] != desktop_source['source']:
            raise EntryError('The desktop drag source changed.')
        expected = desktop_source['source_identity'] if desktop_source is not None else None
        uri, mime, meta = inspect_uri(uri, gio, expected)
        if not meta:
            raise EntryError('The drop must contain local files.')
        if desktop_source is not None and meta['target_identity'] != desktop_source['target_identity']:
            raise EntryError('The desktop drag target changed. Drag the item again.')
        if not any(gio.is_a(mime, candidate) for candidate in entry.mime_types):
            raise EntryError(f'This application does not open {mime} files.')
        sources.append(dict(uri=uri, identity=meta['source_identity'],
                            target_identity=meta['target_identity']))
    version = 2 if desktop_id == FOLDER_HANDLER else 1
    content = ContentIntent.parse(dict(version=version, sources=sources, dock_drop_capability=capability))
    launch_argv(entry, os.environ, content.uris)
    return dict(status='ready', content=content.public(), handlers=[handler(entry)])


def files_handler(content):
    path = resolve_entry_path(FOLDER_HANDLER, os.environ)
    if path is None:
        raise EntryError('Files is unavailable')
    entry = read_entry(FOLDER_HANDLER, path, os.environ, for_handlers=True)
    entry.argv(os.environ, content.uris)
    return dict(status='ready', content=content.public(), handlers=[handler(entry, default=True)])


def resolve_desktop_reveal(source):
    item = ContentSource.parse(source, local=True, directory=None)
    path = Path(normalize_uri(item.uri)[1])
    parent = path.parent
    directory = ContentSource(parent.as_uri(), current_identity(parent.lstat()), current_identity(parent.stat()))
    content = ContentIntent.parse(ContentIntent((directory,), item, desktop_reveal=True).public())
    content.validate_files()
    return files_handler(content)


def resolve_terminal_folder(source):
    if not isinstance(source, dict) or set(source) != {'uri', 'entry', 'directory'}:
        raise EntryError('Invalid Terminal folder selection')
    uri, path = normalize_uri(source['uri'])
    if path is None:
        raise EntryError('Terminal requires a local folder')
    own, target = current_identity(os.lstat(path)), current_identity(os.stat(path))
    if (source['entry'] != dict(zip(('dev', 'ino'), own[:2])) or
            source['directory'] != dict(zip(('dev', 'ino'), target[:2]))):
        raise EntryError('The selected folder changed. Open it again in Files.')
    content = ContentIntent.parse(ContentIntent(
        (ContentSource(uri, own, target),), terminal_folder=True).public())
    if not os.access(path, os.R_OK | os.X_OK, effective_ids=True):
        raise EntryError('The selected folder cannot be read')
    desktop_entry = resolve_entry_path(TERMINAL_HANDLER, os.environ)
    if desktop_entry is None:
        raise EntryError('Luma Terminal is unavailable')
    entry = read_entry(TERMINAL_HANDLER, desktop_entry, os.environ, for_handlers=True)
    entry_plan(entry, os.environ, content)
    return dict(status='ready', content=content.public(), handlers=[handler(entry, default=True)])


def main():
    resource.setrlimit(resource.RLIMIT_CPU,(5,5))
    resource.setrlimit(resource.RLIMIT_AS,(512*1024*1024,512*1024*1024))
    try:
        line=sys.stdin.buffer.readline(16385)
        if len(line)>16384:raise EntryError('The selection request is too large')
        request=json.loads(line)
        if sys.argv[1:] == ['--validate-folder']:
            content = ContentIntent.parse(request)
            if not content.folder or content.terminal_folder:
                raise EntryError('Files can open local folders')
            content.validate_files()
            paths = [normalize_uri(uri)[1] for uri in content.uris]
            print(json.dumps(dict(path=paths[0], paths=paths), ensure_ascii=True), flush=True)
            return
        if isinstance(request,dict) and set(request)=={'dock_drop'}:
            print(json.dumps(resolve_dock_drop(request['dock_drop']), ensure_ascii=True), flush=True)
            return
        if isinstance(request, dict) and set(request) == {'desktop_reveal'}:
            print(json.dumps(resolve_desktop_reveal(request['desktop_reveal']), ensure_ascii=True), flush=True)
            return
        if isinstance(request, dict) and set(request) == {'terminal_folder'}:
            print(json.dumps(resolve_terminal_folder(request['terminal_folder']), ensure_ascii=True), flush=True)
            return
        if not isinstance(request,dict)or set(request) not in ({'sources'},{'sources','desktop_item'}):raise EntryError('Invalid selection request')
        sources=request['sources']
        if not isinstance(sources,list)or not 1<=len(sources)<=64:raise EntryError('Choose one to 64 files')
        desktop_item = request.get('desktop_item') is True
        if 'desktop_item' in request and (not desktop_item or len(sources) != 1):
            raise EntryError('Choose one desktop item')
        results=[];frozen=[]
        for source in sources:
            keys = {'uri', 'identity'}
            with_target = keys | {'target_identity'}
            valid_keys = (with_target,) if desktop_item else (keys, with_target)
            if not isinstance(source, dict) or set(source) not in valid_keys:
                raise EntryError('Invalid selected source')
            result=resolve(source,os.environ);results.append(result)
            if 'target_identity' in source and result['target_identity'] != source['target_identity']:
                if desktop_item:
                    raise EntryError('The desktop item changed. Select it again.')
                raise EntryError('The previewed file changed. Reopen its preview and try again.')
            frozen.append(dict(uri=result['uri'],identity=result['source_identity'],target_identity=result['target_identity']))
        if desktop_item and stat.S_ISDIR(frozen[0]['target_identity']['mode']):
            content=ContentIntent.parse(dict(version=2,sources=frozen))
            print(json.dumps(files_handler(content), ensure_ascii=True), flush=True)
            return
        content=ContentIntent.parse(dict(version=1,sources=frozen))
        common=set(row['desktop_id']for row in results[0]['handlers'])
        for result in results[1:]:common.intersection_update(row['desktop_id']for row in result['handlers'])
        default=results[0]['default']
        if any(result['default']!=default for result in results):default=None
        handlers=[]
        for row in results[0]['handlers']:
            if row['desktop_id']not in common:continue
            entry=read_entry(row['desktop_id'],resolve_entry_path(row['desktop_id'],os.environ),os.environ,for_handlers=True)
            try:launch_argv(entry,os.environ,content.uris)
            except EntryError:continue
            handlers.append(handler(entry, default=entry.desktop_id==default))
        handlers.sort(key=lambda row:(not row['default'],row['name'].casefold(),row['desktop_id']))
        reply=dict(status='ready',content=content.public(),handlers=handlers,
            mime_types=list(dict.fromkeys(result['mime_type']for result in results)))
        try:reply['preference_snapshot']=snapshot(os.environ)
        except Exception as error:reply['preference_error']=str(error)[:256]
    except Exception as error:reply=dict(status='error',message=str(error)[:256])
    print(json.dumps(reply,ensure_ascii=True),flush=True)


if __name__=='__main__':main()
