"""Resolve a fixed selection and common supported handlers; never launch or write."""
import json
import os
import ctypes
import resource
import sys
from desktop_catalog import EntryError, read_entry, resolve_entry_path
from content_handlers import resolve
from application_content import ContentIntent
from mime_preferences import snapshot

parent=os.getppid()
if ctypes.CDLL(None).prctl(1,9,0,0,0)or os.getppid()!=parent:raise SystemExit(1)


def main():
    resource.setrlimit(resource.RLIMIT_CPU,(5,5))
    resource.setrlimit(resource.RLIMIT_AS,(512*1024*1024,512*1024*1024))
    try:
        line=sys.stdin.buffer.readline(16385)
        if len(line)>16384:raise EntryError('The selection request is too large')
        request=json.loads(line)
        if not isinstance(request,dict)or set(request)!={'sources'}:raise EntryError('Invalid selection request')
        sources=request['sources']
        if not isinstance(sources,list)or not 1<=len(sources)<=64:raise EntryError('Choose one to 64 files')
        results=[];frozen=[]
        for source in sources:
            if not isinstance(source,dict)or set(source)!={'uri','identity'}:raise EntryError('Invalid selected source')
            result=resolve(source,os.environ);results.append(result)
            frozen.append(dict(uri=result['uri'],identity=result['source_identity'],target_identity=result['target_identity']))
        content=ContentIntent.parse(dict(version=1,sources=frozen))
        common=set(row['desktop_id']for row in results[0]['handlers'])
        for result in results[1:]:common.intersection_update(row['desktop_id']for row in result['handlers'])
        default=results[0]['default']
        if any(result['default']!=default for result in results):default=None
        handlers=[]
        for row in results[0]['handlers']:
            if row['desktop_id']not in common:continue
            entry=read_entry(row['desktop_id'],resolve_entry_path(row['desktop_id'],os.environ),os.environ,for_handlers=True)
            try:entry.argv(os.environ,content.uris)
            except EntryError:continue
            handlers.append(dict(desktop_id=entry.desktop_id,name=entry.name,default=entry.desktop_id==default))
        handlers.sort(key=lambda row:(not row['default'],row['name'].casefold(),row['desktop_id']))
        reply=dict(status='ready',content=content.public(),handlers=handlers,
            mime_types=list(dict.fromkeys(result['mime_type']for result in results)))
        try:reply['preference_snapshot']=snapshot(os.environ)
        except Exception as error:reply['preference_error']=str(error)[:256]
    except Exception as error:reply=dict(status='error',message=str(error)[:256])
    print(json.dumps(reply,ensure_ascii=True),flush=True)


if __name__=='__main__':main()
