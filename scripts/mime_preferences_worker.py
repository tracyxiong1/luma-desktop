"""Save an explicitly selected default in the caller's private XDG environment."""
import ctypes
import json
import os
import resource
import sys

parent=os.getppid()
if ctypes.CDLL(None).prctl(1,9,0,0,0)or os.getppid()!=parent:raise SystemExit(1)
from application_content import ContentIntent,entry_plan
from content_handlers import Gio
from desktop_catalog import EntryError,scan_catalog
from mime_preferences import save


def main():
    resource.setrlimit(resource.RLIMIT_CPU,(5,5));resource.setrlimit(resource.RLIMIT_AS,(512*1024*1024,512*1024*1024))
    try:
        raw=sys.stdin.buffer.readline(16385)
        if len(raw)>16384:raise EntryError('The default application request is too large')
        request=json.loads(raw)
        if not isinstance(request,dict)or set(request)!={'content','desktop_id','entry_fingerprint','mime_types','snapshot'}:raise EntryError('Invalid default application request')
        content=ContentIntent.parse(request['content']);content.validate_files()
        entries,_=scan_catalog(os.environ,for_handlers=True);entry=entries.get(request['desktop_id'])
        if entry is None or entry_plan(entry,os.environ,content,check_interpreter=True)[0]!=request['entry_fingerprint']:
            raise EntryError('The selected application changed. Choose it again.')
        result=save(os.environ,request['snapshot'],request['mime_types'],entry.desktop_id,entries,Gio().is_a)
    except Exception as error:result=dict(status='error',message=str(error)[:256])
    print(json.dumps(result,ensure_ascii=True),flush=True)


if __name__=='__main__':main()
