#!/usr/bin/env python3
"""Actual file worker operations against disposable files; no desktop or GPU claim."""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.parse
import uuid

ROOT=Path(__file__).resolve().parents[1]
WORKER=ROOT/'files/task_worker.py'


def main():
    run=ROOT/'.local/verification'/f'file-tasks-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True)
    result=dict(scope=__doc__,checks=[],source_sha256=hashlib.sha256(WORKER.read_bytes()).hexdigest())
    children=[]
    libc=ctypes.CDLL(None,use_errno=True)
    assert libc.prctl(36,1,0,0,0)==0, 'Linux child subreaper unavailable'
    with tempfile.TemporaryDirectory(dir=run,prefix='fixture-') as temporary:
        base=Path(temporary);data=base/'data';data.mkdir();state=base/'state';state.mkdir()
        env=dict(os.environ,XDG_DATA_HOME=str(data),XDG_STATE_HOME=str(state))
        def start(request,code=None):
            command=[sys.executable,str(WORKER)] if code is None else [sys.executable,'-c',code]
            p=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env)
            children.append(p)
            request=dict(dict(parent_pid=os.getpid(),id=str(uuid.uuid4())),**request)
            p.stdin.write(json.dumps(request).encode()+b'\n');p.stdin.flush()
            return p,request,bytearray()
        def message(job,timeout=15):
            p,_,buffer=job;deadline=time.monotonic()+timeout
            while b'\n' not in buffer:
                assert time.monotonic()<deadline,'worker event timeout'
                if select.select([p.stdout],[],[],.1)[0]:
                    chunk=os.read(p.stdout.fileno(),65536)
                    if not chunk:return None
                    buffer.extend(chunk)
            line,_,rest=buffer.partition(b'\n');buffer[:]=rest
            return json.loads(line)
        def finish(job,choice=None,cancel=False):
            events=[]
            while (event:=message(job)) is not None:
                events.append(event)
                task=event.get('task',{})
                command=None
                if task.get('state')=='waiting_conflict':command=dict(command='choice',choice=choice or 'cancel')
                elif cancel and task.get('bytes_done',0)>0:command=dict(command='cancel');cancel=False
                if command:job[0].stdin.write(json.dumps(command).encode()+b'\n');job[0].stdin.flush()
            assert job[0].wait(timeout=5)==0,job[0].stderr.read().decode()
            assert not job[0].stderr.read(), 'unexpected worker stderr'
            result.setdefault('runs',[]).append(dict(request=job[1],events=events))
            return events
        def operate(op,source=None,destination=None,choice=None,**extra):
            req=dict(operation=op,**extra)
            if source is not None:req['source']=str(source)
            if destination is not None:req['destination']=str(destination)
            job=start(req);events=finish(job,choice)
            tasks=[e['task']for e in events if e.get('event')=='task']
            return (tasks[-1] if tasks else None),job[1],events
        def check(name):result['checks'].append(dict(name=name,passed=True));print(name,flush=True)
        def undo(task):return operate('undo',target_id=task['id'])[0]
        try:
            source=base/'源 file.txt';source.write_text('original\n')
            target=base/'copy.txt'
            task,req,_=operate('copy',source,target)
            assert task['state']=='completed' and source.read_bytes()==target.read_bytes()
            assert undo(task)['state']=='undone' and not target.exists() and source.exists()
            check('copy and undo preserve original and retain output in private Trash')
            task,_,_=operate('copy',source,target)
            rename_task,_,_=operate('rename',target,base/'renamed-copy.txt')
            assert undo(rename_task)['state']=='undone' and target.exists()
            assert undo(task)['state']=='undone' and not target.exists() and source.exists()
            check('copy then rename supports successive undo despite legitimate ctime changes')
            target.write_text('old destination')
            task,_,_=operate('copy',source,target,choice='replace')
            assert target.read_text()=='original\n' and Path(task['replaced']['path']).read_text()=='old destination'
            assert undo(task)['state']=='undone' and target.read_text()=='old destination'
            check('replace retains old destination and undo restores it')
            task,_,_=operate('copy',source,target,choice='keep_both')
            assert Path(task['destination']).name=='copy (2).txt' and target.read_text()=='old destination'
            check('keep both publishes a distinct name without overwriting conflict')
            task,_,_=operate('copy',source,target,choice='skip')
            assert task['state']=='skipped' and target.read_text()=='old destination'
            check('skip leaves both conflict items unchanged')
            tree=base/'tree';tree.mkdir();(tree/'child').write_text('nested');(tree/'link').symlink_to('../absent')
            treecopy=base/'treecopy'
            task,_,_=operate('copy',tree,treecopy)
            assert task['state']=='completed' and (treecopy/'child').read_text()=='nested' and os.readlink(treecopy/'link')=='../absent'
            assert undo(task)['state']=='undone' and not treecopy.exists()
            check('recursive directory and broken symlink copy plus undo')
            moved=base/'moved.txt'
            task,_,_=operate('move',source,moved)
            assert task['state']=='completed' and not source.exists() and moved.exists()
            assert undo(task)['state']=='undone' and source.exists() and not moved.exists()
            task,_,_=operate('rename',source,moved)
            assert task['state']=='completed' and undo(task)['state']=='undone'
            check('same filesystem move and rename plus undo')
            task,_,_=operate('trash',source)
            info=Path(task['trash']['info']).read_text()
            assert not source.exists() and '[Trash Info]\n' in info
            assert 'Path='+urllib.parse.quote_from_bytes(os.fsencode(str(source)),safe='/') in info
            assert undo(task)['state']=='undone' and source.read_text()=='original\n'
            check('Trash metadata preserves URL escaped original bytes and restores source')
            changed=base/'changed.txt';task,_,_=operate('copy',source,changed);changed.write_text('later edit')
            _,_,events=operate('undo',target_id=task['id'])
            assert any(e.get('event')=='error' for e in events) and changed.read_text()=='later edit'
            check('undo refuses a modified output without losing later edits')
            occupied=base/'occupied.txt';task,_,_=operate('move',source,occupied);source.write_text('new original')
            _,_,events=operate('undo',target_id=task['id'])
            assert any(e.get('event')=='error' for e in events) and source.read_text()=='new original' and occupied.exists()
            check('undo refuses an occupied original location')
            _,_,events=operate('copy',source,base/'duplicate.txt',id=req['id'])
            assert any(e.get('event')=='error'for e in events) and not (base/'duplicate.txt').exists()
            check('duplicate UUID never reruns an existing task')
            large=base/'large.bin'
            with large.open('wb')as out:
                for _ in range(96):out.write(b'z'*1024*1024)
            cancel_ready=base/'cancel-ready'
            cancel_code=f'''import sys,os,signal
sys.path.insert(0,{str(WORKER.parent)!r})
import task_worker as w
original=w.Task.progress
held=False
def progress(self,amount=0):
    global held
    if amount and not held:
        held=True
        open({str(cancel_ready)!r},'w').write(str(amount))
        os.kill(os.getpid(),signal.SIGSTOP)
    return original(self,amount)
w.Task.progress=progress
raise SystemExit(w.main())
'''
            job=start(dict(operation='copy',source=str(large),destination=str(base/'cancelled.bin')),cancel_code)
            deadline=time.monotonic()+10
            while not cancel_ready.exists():
                assert time.monotonic()<deadline and job[0].poll() is None
                if select.select([job[0].stdout],[],[],.05)[0]:message(job,2)
            assert int(cancel_ready.read_text())==1024*1024
            job[0].stdin.write(b'{"command":"cancel"}\n');job[0].stdin.flush()
            os.kill(job[0].pid,signal.SIGCONT)
            events=finish(job)
            assert [e['task'] for e in events if e.get('event')=='task'][-1]['state']=='cancelled'
            assert large.stat().st_size==96*1024*1024 and not (base/'cancelled.bin').exists() and not list(base.glob('.luma-task-*'))
            check('cancel after a held actual first MiB write removes unpublished staging and keeps source')
            # An independent private wrapper stops immediately after the real
            # rename syscall, before the worker can persist its applied reply.
            ready=base/'after-rename'
            code=f'''import sys,os,signal
sys.path.insert(0,{str(WORKER.parent)!r})
import task_worker as w
original=w.rename_new
def pause(source,target):
    original(source,target)
    open({str(ready)!r},'w').write('renamed')
    signal.pause()
w.rename_new=pause
raise SystemExit(w.main())
'''
            destination=base/'interrupted.txt'
            job=start(dict(operation='rename',source=str(source),destination=str(destination)),code)
            deadline=time.monotonic()+10
            while not ready.exists():
                assert time.monotonic()<deadline and job[0].poll() is None
                if select.select([job[0].stdout],[],[],.05)[0]:message(job,2)
            job[0].kill();job[0].wait(timeout=5)
            journal=json.loads((state/'luma/file-tasks'/(job[1]['id']+'.json')).read_text())
            assert journal['mutations'][-1]['state']=='prepared' and destination.read_text()=='new original' and not source.exists()
            _,_,events=operate('history')
            interrupted=next(t for e in events if e.get('event')=='history'for t in e['tasks']if t['id']==job[1]['id'])
            assert interrupted['state']=='needs_attention' and interrupted['interrupted'] and destination.exists() and not source.exists()
            check('SIGKILL after actual rename retains durable intent and history never replays it')
            if os.stat('/dev/shm').st_dev!=os.stat(base).st_dev:
                with tempfile.TemporaryDirectory(dir='/dev/shm',prefix='luma-file-task-')as other:
                    other=Path(other);cross=other/'cross.txt';origin=base/'cross-original.txt';origin.write_text('cross filesystem')
                    task,_,_=operate('move',origin,cross)
                    assert task['state']=='completed' and not origin.exists() and cross.read_text()=='cross filesystem'
                    original_data=env['XDG_DATA_HOME'];env['XDG_DATA_HOME']=str(other/'private-data')
                    try:assert undo(task)['state']=='undone'
                    finally:env['XDG_DATA_HOME']=original_data
                    assert origin.read_text()=='cross filesystem' and not cross.exists()
                    check('actual cross filesystem move retains original in Trash and undo restores both locations')
            else:result['cross_filesystem']='not available'
            conflict_source=base/'conflict-source.txt';conflict_source.write_text('source')
            conflict_target=base/'conflict-target.txt';conflict_target.write_text('destination')
            task,_,_=operate('copy',conflict_source,conflict_target,choice='cancel')
            assert task['state']=='cancelled' and conflict_source.read_text()=='source' and conflict_target.read_text()=='destination'
            check('Cancel at conflict leaves source and destination unchanged')
            job=start(dict(operation='copy',source=str(conflict_source),destination=str(conflict_target)))
            while True:
                event=message(job)
                if event.get('task',{}).get('state')=='waiting_conflict':break
            _,_,events=operate('rename',conflict_source,base/'locked.txt')
            assert any(e.get('event')=='error'for e in events) and not (base/'locked.txt').exists()
            job[0].stdin.write(b'{"command":"cancel"}\n');job[0].stdin.flush();finish(job)
            check('another worker cannot mutate while the original task owns the journal lock')
            # Actual owning process dies while its file worker awaits a conflict.
            ready=base/'parent-ready.json';wrapper=base/'task-parent.py'
            wrapper.write_text("""import json,os,signal,subprocess,sys,time
from pathlib import Path
p=subprocess.Popen([sys.executable,WORKER],stdin=subprocess.PIPE,stdout=open(OUTPUT,'wb'),stderr=subprocess.STDOUT)
request=REQUEST
request['parent_pid']=os.getpid()
p.stdin.write(json.dumps(request).encode()+b'\\n');p.stdin.flush()
while True:
    try:
        if json.loads(Path(JOURNAL).read_text()).get('state')=='waiting_conflict':break
    except (OSError,ValueError):pass
    if p.poll() is not None:raise RuntimeError('worker ended before conflict')
    time.sleep(.02)
Path(READY).write_text(json.dumps(dict(pid=p.pid,start_ticks=Path('/proc',str(p.pid),'stat').read_text().rsplit(') ',1)[1].split()[19])))
signal.pause()
""".replace('WORKER',repr(str(WORKER))).replace('OUTPUT',repr(str(base/'parent-worker.jsonl'))).replace('REQUEST',repr(dict(operation='copy',id=str(uuid.uuid4()),source=str(conflict_source),destination=str(conflict_target)))).replace('READY',repr(str(ready))))
            # Extract the exact UUID serialized into this private wrapper.
            import ast
            assignment=next(n for n in ast.parse(wrapper.read_text()).body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='request' for t in n.targets))
            wrapped_request=ast.literal_eval(assignment.value)
            wrapper.write_text(wrapper.read_text().replace('JOURNAL',repr(str(state/'luma/file-tasks'/(wrapped_request['id']+'.json')))))
            parent=subprocess.Popen([sys.executable,str(wrapper)],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE);children.append(parent)
            deadline=time.monotonic()+10
            while not ready.exists():
                assert parent.poll() is None,parent.communicate()
                assert time.monotonic()<deadline
                time.sleep(.02)
            child=json.loads(ready.read_text());parent.kill();parent.wait(timeout=5)
            deadline=time.monotonic()+10
            while True:
                observed,status=os.waitpid(child['pid'],os.WNOHANG)
                if observed:break
                assert time.monotonic()<deadline
                time.sleep(.02)
            journal=json.loads((state/'luma/file-tasks'/(wrapped_request['id']+'.json')).read_text())
            assert journal['state']=='cancelled' and conflict_source.read_text()=='source' and conflict_target.read_text()=='destination'
            result['parent_death']=dict(worker=child,wait_status=status)
            check('actual owning parent SIGKILL cancels and reaps its waiting task worker without publishing')
            result['passed']=True
        except BaseException:
            result['passed']=False;result['error']=traceback.format_exc();print(result['error'],flush=True)
        finally:
            for p in children:
                if p.poll() is None:p.kill()
                p.wait(timeout=5)
            result['all_children_reaped']=all(p.poll() is not None for p in children)
            result['run']=str(run)
            (run/'result.json').write_text(json.dumps(result,ensure_ascii=True,indent=2))
    print(run,flush=True)
    return 0 if result.get('passed') else 1


if __name__=='__main__':raise SystemExit(main())
