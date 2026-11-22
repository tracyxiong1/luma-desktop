#!/usr/bin/env python3
"""Actual durable batch/queue workers against isolated temporary files."""
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
import uuid

ROOT=Path(__file__).resolve().parents[1];WORKER=ROOT/'files/task_worker.py'
sys.path.insert(0,str(WORKER.parent))
from task_worker import identity


def main():
    run=ROOT/'.local/verification'/f'file-queue-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}';run.mkdir(parents=True)
    sources=[WORKER,ROOT/'files/file_queue.py',ROOT/'files/recovery.py',Path(__file__)]
    result=dict(scope=__doc__,checks=[],sources={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest()for p in sources},sqlite=sqlite3.sqlite_version)
    children=[]
    with tempfile.TemporaryDirectory(dir=run,prefix='fixture-')as temporary:
        base=Path(temporary);data=base/'data';data.mkdir();state=base/'state';state.mkdir();dest=base/'destination';dest.mkdir()
        env=dict(os.environ,XDG_DATA_HOME=str(data),XDG_STATE_HOME=str(state))
        dbpath=state/'luma/file-queue/queue.sqlite3'
        def start(request,code=None):
            request=dict(dict(id=str(uuid.uuid4()),parent_pid=os.getpid()),**request)
            p=subprocess.Popen([sys.executable,str(WORKER)]if code is None else[sys.executable,'-c',code],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env);children.append(p)
            p.stdin.write(json.dumps(request).encode()+b'\n');p.stdin.flush();return p,request,bytearray()
        def message(job):
            p,_,buffer=job;deadline=time.monotonic()+20
            while b'\n'not in buffer:
                assert time.monotonic()<deadline,'queue reply timeout'
                if select.select([p.stdout],[],[],.05)[0]:
                    data=os.read(p.stdout.fileno(),65536)
                    if not data:return None
                    buffer.extend(data)
            line,_,rest=buffer.partition(b'\n');buffer[:]=rest;return json.loads(line)
        def finish(job,choice='skip'):
            events=[]
            while(event:=message(job))is not None:
                events.append(event)
                if event.get('task',{}).get('state')=='waiting_conflict':
                    job[0].stdin.write(json.dumps(dict(command='choice',choice=choice)).encode()+b'\n');job[0].stdin.flush()
            assert job[0].wait(timeout=5)==0,job[0].stderr.read().decode()
            assert not job[0].stderr.read()
            result.setdefault('runs',[]).append(dict(request=job[1],events=events));return events
        def command(operation,**values):return finish(start(dict(operation=operation,**values)))
        def enqueue(items,operation='copy',batch_id=None):
            request=dict(operation='enqueue_batch',file_operation=operation,items=items)
            if batch_id:request['id']=batch_id
            job=start(request);events=finish(job)
            assert any(e.get('event')=='batch_accepted'for e in events),events
            return job[1]['id']
        def item(source,target=None):
            value=dict(source=str(source),source_identity=identity(source))
            if target is not None:value['destination']=str(target)
            return value
        def rows(batch):
            with sqlite3.connect(dbpath)as db:
                return db.execute('SELECT id,position,request,state FROM items WHERE batch=? ORDER BY position',(batch,)).fetchall()
        def batch(events,batch_id):return next(b for e in reversed(events)if e.get('event')=='batches'for b in e['batches']if b['id']==batch_id)
        def check(name):result['checks'].append(dict(name=name,passed=True));print(name,flush=True)
        try:
            originals=[]
            for i in range(3):
                p=base/f'source-{i}.txt';p.write_text('original '+str(i));originals.append(p)
            batch_id=enqueue([item(p,dest/p.name)for p in originals])
            assert all(r[3]=='queued'for r in rows(batch_id))and not list(dest.iterdir())
            events=command('run_batch',target_id=batch_id)
            assert batch(events,batch_id)['counts']=={'completed':3}and all((dest/p.name).read_bytes()==p.read_bytes()for p in originals)
            first=rows(batch_id)[0][0];events=command('undo',target_id=first)
            assert not(dest/originals[0].name).exists()and originals[0].exists()
            check('three original items are durably admitted, executed in order and retain independent undo receipts')
            events=command('run_batch',target_id=batch_id)
            assert any(e.get('event')=='error'for e in events)and not(dest/originals[0].name).exists()
            check('an already started batch never replays completed child IDs')
            events=finish(start(dict(operation='enqueue_batch',file_operation='copy',id=batch_id,items=[item(originals[0],dest/'duplicate')])) )
            assert any(e.get('event')=='error'for e in events)and not(dest/'duplicate').exists()
            check('duplicate batch UUID is rejected without admitting another copy')
            stale=base/'stale.txt';stale.write_text('selected');good=base/'good.txt';good.write_text('unchanged')
            batch_id=enqueue([item(stale,dest/'stale.txt'),item(good,dest/'good.txt')]);stale.write_text('changed after admission')
            events=command('run_batch',target_id=batch_id)
            assert batch(events,batch_id)['counts']=={'completed':1,'failed':1} and not(dest/'stale.txt').exists() and (dest/'good.txt').read_text()=='unchanged'
            check('queued source replacement is refused per item while later valid items still complete')
            folder=base/'target-folder';folder.mkdir();batch_id=enqueue([item(good,folder/'output')]);folder.rename(base/'old-target-folder');folder.mkdir()
            events=command('run_batch',target_id=batch_id)
            assert batch(events,batch_id)['counts']=={'failed':1}and not(folder/'output').exists()
            check('replaced destination parent is refused using its admitted identity')
            paste_folder = base/'paste-target'
            paste_folder.mkdir()
            scanned = identity(paste_folder)
            paste = dict(operation='enqueue_batch', file_operation='copy', items=[dict(source=str(good))],
                         clipboard_destination=dict(path=str(paste_folder), identity=scanned))
            paste_folder.rename(base/'previous-paste-target')
            paste_folder.mkdir()
            pending = start(paste)
            events = finish(pending)
            assert any('paste destination folder changed' in e.get('message', '') for e in events), events
            assert not rows(pending[1]['id']) and not list(paste_folder.iterdir())
            check('file paste refuses a replaced scanned destination before admitting any items')
            missing = base/'missing-clipboard-source.txt'
            paste['clipboard_destination']['identity'] = identity(paste_folder)
            paste['items'].insert(0, dict(source=str(missing)))
            pending = start(paste)
            assert any(e.get('event') == 'batch_accepted' for e in finish(pending))
            paste_id = pending[1]['id']
            events = command('run_batch', target_id=paste_id)
            assert batch(events, paste_id)['counts'] == {'completed': 1, 'failed': 1}
            assert (paste_folder/good.name).read_bytes() == good.read_bytes()
            assert not (paste_folder/missing.name).exists()
            check('file paste records a missing external source and still copies valid items')

            link = base/'folder-link'
            original_target = base/'link-target'
            other_target = base/'other-link-target'
            original_target.mkdir()
            other_target.mkdir()
            link.symlink_to(original_target, target_is_directory=True)

            def link_request():
                target = dict(path=str(link), folder_row=True, identity=identity(original_target),
                              link_identity=identity(link))
                return dict(operation='enqueue_batch', file_operation='copy', items=[dict(source=str(good))],
                            clipboard_destination=target)

            def replace_link(target):
                replacement = link.with_name('replacement-link')
                replacement.symlink_to(target, target_is_directory=True)
                replacement.replace(link)

            pending = start(link_request())
            assert any(e.get('event') == 'batch_accepted' for e in finish(pending))
            link_batch = pending[1]['id']
            assert batch(command('run_batch', target_id=link_batch), link_batch)['counts'] == {'completed': 1}
            assert (original_target/good.name).read_bytes() == good.read_bytes()
            check('a scanned folder link resolves to its original directory and copies the file')

            stale_link = link_request()
            replace_link(original_target)
            pending = start(stale_link)
            assert any('drop destination link changed' in e.get('message', '') for e in finish(pending))
            assert not rows(pending[1]['id'])
            check('admission refuses a replaced link even when it points to the same directory')

            occupied = original_target/good.name
            occupied.write_text('existing destination')
            pending = start(link_request())
            assert any(e.get('event') == 'batch_accepted' for e in finish(pending))
            link_batch = pending[1]['id']
            active = start(dict(operation='run_batch', target_id=link_batch))
            while True:
                event = message(active)
                assert event is not None, 'the worker exited before reporting the conflict'
                if event.get('task', {}).get('state') == 'waiting_conflict':
                    break
            replace_link(other_target)
            active[0].stdin.write(b'{"command":"choice","choice":"replace"}\n')
            active[0].stdin.flush()
            events = finish(active)
            assert batch(events, link_batch)['counts'] == {'failed': 1}
            assert any('drop destination link changed' in e.get('task', {}).get('message', '') for e in events)
            assert occupied.read_text() == 'existing destination' and not list(other_target.iterdir())
            assert list(original_target.iterdir()) == [occupied] and good.read_text() == 'unchanged'
            check('retargeting a link during a real conflict prevents replacement and clears staging')

            replace_link(original_target)
            tab_input = dict(path=str(link), tab_drop=True, identity=identity(original_target))
            pending = start(dict(operation='enqueue_batch', file_operation='move', items=[item(good)],
                                 clipboard_destination=tab_input))
            assert any(e.get('event') == 'batch_accepted' for e in finish(pending))
            tab_batch = pending[1]['id']
            active = start(dict(operation='run_batch', target_id=tab_batch))
            while True:
                event = message(active)
                assert event is not None, 'the tab move exited before reporting the conflict'
                if event.get('task', {}).get('state') == 'waiting_conflict':
                    break
            replace_link(other_target)
            active[0].stdin.write(b'{"command":"choice","choice":"replace"}\n')
            active[0].stdin.flush()
            events = finish(active)
            assert batch(events, tab_batch)['counts'] == {'failed': 1}
            assert any('drop destination folder changed' in e.get('task', {}).get('message', '') for e in events)
            assert good.read_text() == 'unchanged' and occupied.read_text() == 'existing destination'
            assert list(original_target.iterdir()) == [occupied] and not list(other_target.iterdir())
            check('retargeting a tab path during a real move conflict preserves the source and original destination')

            conflict=dest/'conflict';conflict.write_text('old destination')
            batch_id=enqueue([item(originals[0],dest/'before-cancel'),item(originals[1],conflict),item(originals[2],dest/'after-cancel')])
            active=start(dict(operation='run_batch',target_id=batch_id));seen=[]
            while True:
                event=message(active);seen.append(event)
                if event.get('task',{}).get('state')=='waiting_conflict':break
            assert active[0].poll()is None and(dest/'before-cancel').exists()
            queued=enqueue([item(good,dest/'queued-only')])
            assert active[0].poll()is None and rows(queued)[0][3]=='queued'
            check('another real admission worker persists queued items while original mutator waits on a conflict')
            waiter=start(dict(operation='run_batch',target_id=queued))
            time.sleep(.15);assert waiter[0].poll()is None and not(dest/'queued-only').exists()
            waiter[0].stdin.write(b'{"command":"cancel"}\n');waiter[0].stdin.flush();finish(waiter)
            assert rows(queued)[0][3]=='cancelled'and not(dest/'queued-only').exists()
            check('a real runner waiting for the global mutation lock cancels without starting its queued child')
            active[0].stdin.write(b'{"command":"choice","choice":"cancel"}\n');active[0].stdin.flush();events=finish(active)
            assert batch(events,batch_id)['counts']=={'completed':1,'cancelled':2}and conflict.read_text()=='old destination'and not(dest/'after-cancel').exists()
            check('cancel at a later conflict preserves completed output and cancels current plus unstarted items')
            many=[]
            for i in range(512):
                p=base/f'queued-{i:04d}';p.write_text(str(i));many.append(item(p,dest/p.name))
            batch_id=enqueue(many);assert len(rows(batch_id))==512
            events=command('batch_details',target_id=batch_id)
            detail=next(e['batch']for e in events if e.get('event')=='batch_details')
            assert len(detail['items'])==512 and [i['position']for i in detail['items']]==list(range(512))
            assert all(i['state']=='queued'for i in detail['items'])
            command('cancel_batch',target_id=batch_id)
            assert all(r[3]=='cancelled'for r in rows(batch_id)) and not any((dest/f'queued-{i:04d}').exists()for i in range(512))
            check('a real request larger than 64 KiB persists all 512 selected items and cancels without truncation')
            batch_id=enqueue([item(originals[0],dest/'interrupted-first'),item(originals[1],dest/'unstarted-second')])
            ready=base/'after-native-rename'
            code=f'''import sys,os,signal
sys.path.insert(0,{str(WORKER.parent)!r})
import task_worker as w
original=w.rename_new
held=False
def rename(source,target):
    global held
    original(source,target)
    if not held:
        held=True
        open({str(ready)!r},'w').write('renamed')
        os.kill(os.getpid(),signal.SIGSTOP)
w.rename_new=rename
raise SystemExit(w.main())
'''
            job=start(dict(operation='run_batch',target_id=batch_id),code);deadline=time.monotonic()+15
            while not ready.exists():
                assert time.monotonic()<deadline and job[0].poll()is None
                if select.select([job[0].stdout],[],[],.05)[0]:message(job)
            job[0].kill();assert job[0].wait(timeout=5)==-signal.SIGKILL
            result['interruption']=dict(request=job[1],wrapper=code,wrapper_sha256=hashlib.sha256(code.encode()).hexdigest())
            before=rows(batch_id);assert before[0][3]=='running'and before[1][3]=='queued'
            events=command('history');assert batch(events,batch_id)['state']=='needs_attention'
            assert(dest/'interrupted-first').exists()and not(dest/'unstarted-second').exists()
            check('actual native rename then worker SIGKILL leaves durable current and unstarted identities without replay')
            command('resume_batch',target_id=batch_id);events=command('run_batch',target_id=batch_id)
            assert rows(batch_id)[0][0]==before[0][0] and rows(batch_id)[0][3]=='needs_attention'and rows(batch_id)[1][3]=='completed'
            assert(dest/'unstarted-second').read_text()=='original 1'
            check('explicit resume executes only never-started children and leaves original interrupted item for recovery')
            events=command('inspect_recovery',target_id=before[0][0]);plan=next(e['plan']for e in events if e.get('event')=='recovery_plan');assert plan['can_apply'],plan
            command('recover',target_id=before[0][0],receipt=plan['receipt'])
            assert not(dest/'interrupted-first').exists()and(dest/'unstarted-second').exists()
            assert rows(batch_id)[0][3]=='recovered'
            check('individual recovery reconciles durable batch counts and preserves another completed item')
            result['passed']=True
        except BaseException:
            result['passed']=False;result['error']=traceback.format_exc();print(result['error'],flush=True)
        finally:
            for p in children:
                if p.poll()is None:p.kill()
                p.wait(timeout=5)
            result['all_children_reaped']=all(p.poll()is not None for p in children)
            result['sources_unchanged']=all(hashlib.sha256(p.read_bytes()).hexdigest()==result['sources'][str(p.relative_to(ROOT))]for p in sources)
            result['passed']=result.get('passed',False)and result['all_children_reaped']and result['sources_unchanged']
            if dbpath.exists():
                with sqlite3.connect(dbpath)as db:result['ledger']=dict(batches=db.execute('SELECT * FROM batches').fetchall(),items=db.execute('SELECT * FROM items').fetchall())
            (run/'result.json').write_text(json.dumps(result,ensure_ascii=True,indent=2))
    print(run,flush=True);return 0 if result.get('passed')else 1


if __name__=='__main__':raise SystemExit(main())
