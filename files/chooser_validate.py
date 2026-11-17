"""Read-only validation for an explicit file chooser acceptance, outside Qt UI."""
import ctypes
import json
import os
from pathlib import Path
import resource
import stat
import sys
from chooser_batch import validate as validate_batch


def identity(info):
    return dict(dev=info.st_dev,ino=info.st_ino,mode=info.st_mode,size=info.st_size,mtime=info.st_mtime_ns,ctime=info.st_ctime_ns)


def validate(request):
    mode=request['mode'];items=request['items']
    if mode=='save-files':
        if not isinstance(items,list)or len(items)!=1:raise ValueError('Choose one folder for these files.')
        return validate_batch(items[0],request.get('files'),request.get('confirmation'))
    if mode not in ('open','save','directory')or not isinstance(items,list)or not 1<=len(items)<=64:
        raise ValueError('Choose between one and 64 items.')
    if mode=='save'and len(items)!=1:raise ValueError('Choose one save location.')
    uris=[]
    for item in items:
        path=item['path']
        if not isinstance(path,str)or not os.path.isabs(path)or '\0'in path:raise ValueError('Choose an absolute local path.')
        parent=identity(os.stat(os.path.dirname(path)))
        try:own=identity(os.lstat(path))
        except FileNotFoundError:own=None
        if 'identity'in item and own!=item['identity']:raise ValueError('The selected item changed. Refresh and choose it again.')
        if mode=='save':
            if not os.path.basename(path)or os.path.basename(path)in ('.','..'):raise ValueError('Enter a file name.')
            if not os.access(os.path.dirname(path),os.W_OK|os.X_OK,effective_ids=True):raise ValueError('The selected folder is not writable.')
            if own is None and request.get('confirmation')is not None:raise ValueError('The save location changed after the overwrite prompt. Choose it again.')
            if own is not None:
                target=os.stat(path)
                if not stat.S_ISREG(target.st_mode):raise ValueError('Choose a regular file or a new file name.')
                if not os.access(path,os.W_OK,effective_ids=True):raise ValueError('The selected file is not writable.')
                confirmation=dict(path=path,identity=own,parent=parent,target=identity(target))
                if request.get('confirmation')!=confirmation:
                    if request.get('confirmation')is not None:raise ValueError('The save location changed after the overwrite prompt. Choose it again.')
                    return dict(status='confirm',confirmation=confirmation)
        else:
            target=os.stat(path)
            if not(stat.S_ISDIR(target.st_mode)if mode=='directory'else stat.S_ISREG(target.st_mode)):
                raise ValueError('Choose a folder.'if mode=='directory'else'Choose a regular file.')
            if not os.access(path,os.R_OK|(os.X_OK if mode=='directory'else 0),effective_ids=True):raise ValueError('The selected item is not readable.')
            if identity(os.stat(path))!=identity(target):raise ValueError('The selected target changed during validation. Try again.')
        if identity(os.stat(os.path.dirname(path)))!=parent:raise ValueError('The selected folder changed during validation. Try again.')
        if own is not None and identity(os.lstat(path))!=own:raise ValueError('The selected item changed during validation. Try again.')
        uris.append(Path(path).as_uri())
    return dict(status='accepted',uris=list(dict.fromkeys(uris)))


def main():
    resource.setrlimit(resource.RLIMIT_CPU,(5,5));resource.setrlimit(resource.RLIMIT_AS,(512*1024*1024,512*1024*1024))
    parent=os.getppid()
    if ctypes.CDLL(None).prctl(1,9,0,0,0)or os.getppid()!=parent:return 1
    try:
        # A reviewed batch contains both the original names and its proposal.
        # Keep this private IPC bounded independently of the portal request.
        line=sys.stdin.buffer.readline(262145)
        if len(line)>262144:raise ValueError('The selection exceeds 256 KiB.')
        request=json.loads(line)
        if request.get('parent_pid')!=parent:return 1
        result=validate(request)
    except Exception as error:result=dict(status='error',message=str(error))
    print(json.dumps(result,ensure_ascii=True),flush=True)
    return 0


if __name__=='__main__':raise SystemExit(main())
