#!/usr/bin/env python3
"""Actual sealed content descriptors and exec gates; not Core acceptance."""
import errno
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import traceback

from application_content import ContentInput,ContentIntent,current_identity,FIELDS,create_sealed_content
from desktop_catalog import EntryError,expand_exec

ROOT=Path(__file__).resolve().parents[1]


def main():
    run=ROOT/'.local/verification'/f'application-content-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True);sources=[Path(__file__),*[ROOT/'scripts'/n for n in ('application_content.py','application_exec_gate.py','desktop_catalog.py')]]
    sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest();result=dict(scope='actual anonymous GO/status pipes, sealed memfds, raw argv and source identity validation; no compositor authorization claim',checks=[],gates=[],sources={str(p.relative_to(ROOT)):sha(p)for p in sources});children=[]
    def check(name):result['checks'].append(dict(name=name,passed=True));print(name,flush=True)
    def source(path):return dict(uri=path.as_uri(),identity=dict(zip(FIELDS,current_identity(path.lstat()))),target_identity=dict(zip(FIELDS,current_identity(path.stat()))))
    try:
        original=dict(window='1',instance_generation='2',pid=123,press='3',release='4')
        frozen=ContentInput.parse(original);original['pid']=456
        assert frozen.public()==dict(window='1',instance_generation='2',pid=123,press='3',release='4')
        for key,value in [('window',1),('window','01'),('window','１'),('instance_generation','0'),('pid',True),('pid',2**31),('pid',-1),('release','3'),('press',str(2**64)),('other','x')]:
            invalid=dict(frozen.public());invalid[key]=value
            try:ContentInput.parse(invalid)
            except EntryError:pass
            else:raise AssertionError((key,value))
        check('content input source parsing freezes the exact window, instance, process and distinct canonical receipt pair without coercion or extra fields; no receipt authority is fabricated')
        with tempfile.TemporaryDirectory(prefix='fixture-',dir=run)as temporary:
            folder=Path(temporary);path=folder/'literal $HOME %F 中文.txt';path.write_text('original')
            raw=os.fsencode(folder)+b'/raw-\xff.txt';fd=os.open(raw,os.O_CREAT|os.O_WRONLY,0o600);os.write(fd,b'raw original');os.close(fd);raw=Path(os.fsdecode(raw))
            data=dict(version=1,sources=[source(path),source(raw)]);intent=ContentIntent.parse(data);before=intent.encoded();data['sources'][0]['identity']['ino']+=1;data['sources'][0]['uri']='https://example.invalid/changed'
            assert intent.encoded()==before and intent.uris==(path.as_uri(),raw.as_uri())
            check('parsed source identities and URI order are immutable after caller objects change, including original Linux filename bytes')
            marker=folder/'executed';probe=folder/'probe.py'
            probe.write_text('''import json,os,sys
from pathlib import Path
fds=[]
for name in os.listdir('/proc/self/fd'):
    try:target=os.readlink('/proc/self/fd/'+name)
    except OSError:continue
    if 'luma-application-content' in target:fds.append(name)
Path(sys.argv[1]).write_text('actual exec')
print(json.dumps(dict(pid=os.getpid(),argv=sys.argv[2:],content_fds=fds),ensure_ascii=True))
''')
            def command(value):return [sys.executable,str(probe),str(marker),*expand_exec('/bin/echo %F','N','','/tmp/probe.desktop',value.uris)[1:]]
            original_command=command(intent);sealed=create_sealed_content(intent,original_command)
            try:
                for action in [lambda:os.pwrite(sealed,b'changed',0),lambda:os.ftruncate(sealed,0)]:
                    try:action()
                    except OSError as error:assert error.errno==errno.EPERM
                    else:raise AssertionError('sealed content was modified')
            finally:os.close(sealed)
            check('actual memfd seals reject writes and truncation of prepared content data')
            def gate(value,actual_command=None,go=True,mutate=None,unsealed=False):
                marker.unlink(missing_ok=True);expected=command(value);actual=actual_command or expected
                content_fd=create_sealed_content(value,expected)if not unsealed else os.memfd_create('unsealed',os.MFD_CLOEXEC)
                if unsealed:os.write(content_fd,value.encoded())
                go_read,go_write=os.pipe2(os.O_CLOEXEC);status_read,status_write=os.pipe2(os.O_CLOEXEC)
                try:
                    process=subprocess.Popen([sys.executable,str(ROOT/'scripts/application_exec_gate.py'),'--go-fd',str(go_read),'--status-fd',str(status_write),'--content-fd',str(content_fd),'--',*actual],pass_fds=(go_read,status_write,content_fd),stdout=subprocess.PIPE,stderr=subprocess.PIPE);children.append(process)
                    os.close(go_read);go_read=None;os.close(status_write);status_write=None
                    if mutate:mutate()
                    if go:os.write(go_write,b'GO\n')
                    os.close(go_write);go_write=None
                    out,err=process.communicate(timeout=10);status=os.read(status_read,4096)
                    result['gates'].append(dict(pid=process.pid,code=process.returncode,go=go,content=value.public(),stdout=out.decode(),stderr=err.decode(),status=status.decode()))
                    return process.returncode,json.loads(out)if out else None,json.loads(status)if status else None
                finally:
                    for fd in (go_read,go_write,status_read,status_write,content_fd):
                        if fd is not None:os.close(fd)
            code,value,status=gate(intent);assert code==0 and status is None and value['pid']==result['gates'][-1]['pid']and value['argv']==[str(path),str(raw)]and value['content_fds']==[]and marker.exists()
            check('real GO execs the original gate PID with literal Unicode/raw-byte argv and closes the sealed descriptor before the application starts')
            code,_,status=gate(intent,go=False);assert code==125 and status['status']=='exec_failed'and not marker.exists()
            code,_,status=gate(intent,actual_command=[*original_command,'changed command']);assert code==125 and'match its execution command'in status['detail']and not marker.exists()
            code,_,status=gate(intent,unsealed=True);assert code==125 and'not sealed'in status['detail']and not marker.exists()
            check('EOF without GO, a mismatched actual command and an unsealed content descriptor all fail before real application execution')
            code,_,status=gate(intent,mutate=lambda:path.write_text('changed after prepare'));assert code==125 and'changed before execution'in status['detail']and not marker.exists();path.write_text('original')
            link=folder/'link.txt';link.symlink_to(path.name);linked=ContentIntent.parse(dict(version=1,sources=[source(link)]))
            code,_,status=gate(linked,mutate=lambda:path.write_text('symlink target changed'));assert code==125 and not marker.exists();path.write_text('original')
            check('actual file modification and symlink target modification after preparation refuse execution without replacing the selected data')
            payload=dict(version=1,sources=[source(path)]);replacement=folder/'replacement';replacement.write_text('original')
            code,_,status=gate(ContentIntent.parse(payload),mutate=lambda:os.replace(replacement,path));assert code==125 and not marker.exists()
            check('same-content replacement with a new inode cannot reuse the old prepared file identity')
            external=ContentIntent.parse(dict(version=1,sources=[dict(uri='https://example.invalid/a%20b?q=%25F')]))
            for bad in [dict(version=True,sources=[source(path)]),dict(version=1,sources=[]),dict(version=1,sources=[dict(uri=path.as_uri())]),dict(version=1,sources=[dict(uri=external.uris[0],identity={},target_identity={})])]:
                try:ContentIntent.parse(bad)
                except EntryError:pass
                else:raise AssertionError('invalid content accepted')
            assert external.uris==('https://example.invalid/a%20b?q=%25F',)
            check('external URI text stays literal and malformed versions, missing local identities and fabricated remote file identities are refused')
        result['passed']=True
    except BaseException:result.update(passed=False,error=traceback.format_exc());print(result['error'],flush=True)
    finally:
        for p in children:
            if p.poll()is None:p.kill()
            p.wait(timeout=5)
        result['all_children_reaped']=all(p.poll()is not None for p in children);result['sources_unchanged']=all(sha(p)==result['sources'][str(p.relative_to(ROOT))]for p in sources)
        result['passed']=result.get('passed',False)and result['all_children_reaped']and result['sources_unchanged'];(run/'result.json').write_text(json.dumps(result,ensure_ascii=True,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
