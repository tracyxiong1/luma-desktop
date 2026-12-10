#!/usr/bin/env python3
"""Real disposable chooser validation workers, save identity and parent death."""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import traceback

ROOT=Path(__file__).resolve().parents[1]
WORKER=ROOT/'files/chooser_validate.py'


def main():
    run=ROOT/'.local/verification'/f'chooser-validation-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True);paths=[Path(__file__),WORKER,ROOT/'files/chooser_batch.py'];sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
    result=dict(scope='actual readonly chooser validation, save confirmation identity and owning parent death',checks=[],requests=[],sources={str(p.relative_to(ROOT)):sha(p)for p in paths})
    children=[];assert ctypes.CDLL(None).prctl(36,1,0,0,0)==0
    def check(name):result['checks'].append(dict(name=name,passed=True));print(name,flush=True)
    def identity(path):
        s=os.lstat(path);return dict(dev=s.st_dev,ino=s.st_ino,mode=s.st_mode,size=s.st_size,mtime=s.st_mtime_ns,ctime=s.st_ctime_ns)
    try:
        with tempfile.TemporaryDirectory(prefix='fixture-',dir=run)as temporary:
            folder=Path(temporary);source=folder/'literal <b>中文.txt';source.write_text('original');link=folder/'link.txt';link.symlink_to(source.name)
            raw=os.fsencode(folder)+b'/raw-\xff.txt';fd=os.open(raw,os.O_CREAT|os.O_WRONLY,0o600);os.write(fd,b'raw');os.close(fd);raw=Path(os.fsdecode(raw))
            def request(mode='open',items=None,**values):
                request=dict(mode=mode,items=items or[dict(path=str(source),identity=identity(source))],parent_pid=os.getpid(),**values)
                p=subprocess.Popen([sys.executable,str(WORKER)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE);children.append(p)
                out,err=p.communicate(json.dumps(request,ensure_ascii=True).encode()+b'\n',timeout=10)
                assert p.returncode==0,err
                value=json.loads(out);result['requests'].append(dict(request=request,result=value,stderr=err.decode()));return value
            assert request()['uris']==[source.as_uri()]
            value=request(items=[dict(path=str(p),identity=identity(p))for p in [source,link,raw]])
            assert value['uris']==[p.as_uri()for p in [source,link,raw]]and source.read_text()=='original'and raw.read_bytes()==b'raw'
            check('real open validation preserves Unicode, literal markup, symlink locations and original Linux filename bytes without changing contents')
            assert request('directory',[dict(path=str(folder))])['uris']==[folder.as_uri()]
            fifo=folder/'fifo';os.mkfifo(fifo)
            for mode,path in [('open',folder),('directory',source),('open',fifo)]:assert request(mode,[dict(path=str(path))])['status']=='error'
            check('real directory selection is accepted while wrong object kinds and an actual FIFO fail without waiting for data')
            stale=identity(source);source.write_text('external later bytes');assert request(items=[dict(path=str(source),identity=stale)])['status']=='error'
            source.write_text('original')
            new=folder/'new.txt';value=request('save',[dict(path=str(new))]);assert value['uris']==[new.as_uri()]and not new.exists()
            check('stale source identity is refused and a new save result does not create a file')
            destination = folder/'Target'
            destination.mkdir()
            alias = folder/'Alias'
            alias.symlink_to(destination.name, target_is_directory=True)
            observed = identity(destination)
            draft = dict(path=str(alias/'draft.txt'), directory_identity=observed)
            selected = dict(path=str(alias), identity=identity(alias), directory_identity=observed)
            (destination/'new-child.txt').touch()
            assert request('save', [draft])['status'] == 'accepted'
            assert request('directory', [selected])['status'] == 'accepted'
            assert request('save-files', [selected], files=['draft.txt'])['status'] == 'confirm'
            destination.rename(folder/'OriginalTarget')
            destination.mkdir()
            for mode, item, options in (('save', draft, {}), ('directory', selected, {}),
                                        ('save-files', selected, {'files': ['draft.txt']})):
                rejected = request(mode, [item], **options)
                assert rejected['status'] == 'error' and 'folder changed' in rejected['message'], rejected
            check('normal directory edits keep the same identity, while replacing a symlink target refuses all three requests')
            value=request('save');assert value['status']=='confirm';confirmation=value['confirmation']
            assert request('save',confirmation=confirmation)['uris']==[source.as_uri()]and source.read_text()=='original'
            source.write_text('changed during confirmation');assert request('save',confirmation=confirmation)['status']=='error'
            check('unchanged original overwrite confirmation succeeds read-only and a real subsequent content change is refused')
            confirmation=request('save')['confirmation'];source.unlink();assert request('save',[dict(path=str(source))],confirmation=confirmation)['status']=='error';source.write_text('original')
            confirmation=request('save')['confirmation'];replacement=folder/'replacement';replacement.write_text('original');os.replace(replacement,source)
            assert request('save',confirmation=confirmation)['status']=='error'
            check('deleting or replacing the reviewed save object with identical bytes cannot reuse its old confirmation')
            if os.geteuid()!=0:
                source.chmod(0);assert request()['status']=='error';source.chmod(0o600)
                folder.chmod(0o500)
                try:assert request('save',[dict(path=str(new))])['status']=='error'
                finally:folder.chmod(0o700)
                check('actual permission denial rejects unreadable input and an unwritable save parent')
            batch_folder=folder/'Batch';batch_folder.mkdir();(batch_folder/'report.txt').write_text('keep')
            (batch_folder/'report (1).txt').mkdir();(batch_folder/'missing.txt').symlink_to('not-present')
            requested=['report.txt','report.txt','new <b>中文.txt',os.fsdecode(b'raw-\xff.txt'),'missing.txt']
            expected=['report (2).txt','report (3).txt',requested[2],requested[3],'missing (1).txt']
            def batch(files=requested,confirmation=None,path=batch_folder):
                values=dict(files=files)
                if confirmation is not None:values['confirmation']=confirmation
                return request('save-files',[dict(path=str(path))],**values)
            proposal=batch();assert proposal['status']=='confirm'and proposal['confirmation']['names']==expected
            accepted=batch(confirmation=proposal['confirmation']);assert accepted['uris']==[(batch_folder/n).as_uri()for n in expected]
            assert sorted(os.listdir(batch_folder))==['missing.txt','report (1).txt','report.txt']and(batch_folder/'report.txt').read_text()=='keep'
            check('SaveFiles reviews ordered unique names across repeated inputs, existing files, directories and dangling links while preserving raw bytes and writing nothing')
            (batch_folder/expected[0]).write_text('external collision')
            assert batch(confirmation=proposal['confirmation'])['status']=='error'
            assert (batch_folder/expected[0]).read_text()=='external collision'
            (batch_folder/expected[0]).unlink()
            check('a real destination created after review refuses the original batch instead of silently substituting another name')
            proposal=batch();old=batch_folder.with_name('OldBatch');batch_folder.rename(old);batch_folder.mkdir()
            assert batch(confirmation=proposal['confirmation'])['status']=='error'
            batch_folder.rmdir();old.rename(batch_folder)
            check('replacing the reviewed batch directory cannot reuse its original locations even with the same pathname')
            link_folder=folder/'BatchLink';link_folder.symlink_to(batch_folder.name,target_is_directory=True)
            proposal=batch(path=link_folder);accepted=batch(path=link_folder,confirmation=proposal['confirmation'])
            assert accepted['uris']==[(batch_folder/n).as_uri()for n in expected]
            check('a reviewed symlink folder returns canonical local file URIs with the same original ordering')
            maximum='中'*83+'.x';(batch_folder/maximum).write_text('keep long')
            proposal=batch([maximum]*64);chosen=proposal['confirmation']['names']
            assert len(chosen)==64 and len(set(chosen))==64 and all(len(os.fsencode(n))<=255 and all(not 0xD800<=ord(c)<=0xDFFF for c in n) for n in chosen)
            assert batch([maximum]*64,proposal['confirmation'])['uris']==[(batch_folder/n).as_uri()for n in chosen]
            check('64 conflicting maximum-byte Unicode names receive distinct bounded complete-character locations in request order')
            for invalid in [[],['../escape'],['/absolute'],['.'],['..'],[''],['a\0b'],[True],['x'*256],['x']*65]:
                assert batch(invalid)['status']=='error'
            assert batch(path=source)['status']=='error'
            check('empty, oversized, path traversal, NUL, nonstring and nonfolder batch requests are refused')
            if os.geteuid()!=0:
                batch_folder.chmod(0o500)
                try:assert batch()['status']=='error'
                finally:batch_folder.chmod(0o700)
                check('SaveFiles refuses an actual unwritable destination without creating any requested file')
            ready=folder/'held';parent_ready=folder/'parent.json'
            wrapper=f'''import os,signal,sys
from pathlib import Path
sys.path.insert(0,{str(ROOT/'files')!r})
import chooser_validate
original=os.stat
def held(path,*args,**kwargs):
    value=original(path,*args,**kwargs)
    if str(path)=={str(source)!r}:
        Path({str(ready)!r}).write_text('actual stat completed')
        os.kill(os.getpid(),signal.SIGSTOP)
    return value
os.stat=held
raise SystemExit(chooser_validate.main())
'''
            parent_code=f'''import os,json,subprocess,signal,time
from pathlib import Path
p=subprocess.Popen([{sys.executable!r},'-c',{wrapper!r}],stdin=subprocess.PIPE,stdout=open({str(folder/'orphan-output')!r},'wb'),stderr=subprocess.STDOUT)
p.stdin.write(json.dumps(dict(mode='open',items=[dict(path={str(source)!r})],parent_pid=os.getpid())).encode()+b'\\n');p.stdin.flush()
while not Path({str(ready)!r}).exists():
    if p.poll() is not None:raise RuntimeError('validator ended before actual stat gate')
    time.sleep(.02)
ticks=Path('/proc',str(p.pid),'stat').read_text().rsplit(') ',1)[1].split()[19]
Path({str(parent_ready)!r}).write_text(json.dumps(dict(pid=p.pid,parent=os.getpid(),start_ticks=ticks)))
signal.pause()
'''
            parent=subprocess.Popen([sys.executable,'-c',parent_code]);children.append(parent);deadline=time.monotonic()+10
            while not parent_ready.exists():
                assert parent.poll()is None and time.monotonic()<deadline;time.sleep(.02)
            proof=json.loads(parent_ready.read_text());parent.kill();parent.wait(timeout=5);deadline=time.monotonic()+10
            while True:
                pid,status=os.waitpid(proof['pid'],os.WNOHANG)
                if pid:break
                assert time.monotonic()<deadline;time.sleep(.02)
            assert os.WIFSIGNALED(status)and os.WTERMSIG(status)==signal.SIGKILL
            result['parent_death']=dict(proof=proof,wait_status=status,wrapper=wrapper,parent_wrapper=parent_code)
            check('actual owning parent SIGKILL terminates and reaps the stopped original validation worker after its real stat call')
        result['passed']=True
    except BaseException:result.update(passed=False,error=traceback.format_exc());print(result['error'],flush=True)
    finally:
        for p in children:
            if p.poll()is None:p.kill()
            p.wait(timeout=5)
        result['all_children_reaped']=all(p.poll()is not None for p in children)
        result['sources_unchanged']=all(sha(p)==result['sources'][str(p.relative_to(ROOT))]for p in paths)
        result['passed']=result.get('passed',False)and result['all_children_reaped']and result['sources_unchanged']
        (run/'result.json').write_text(json.dumps(result,ensure_ascii=True,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
