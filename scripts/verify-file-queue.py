#!/usr/bin/env python3
"""Actual durable batch/queue workers against isolated temporary files."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import sqlite3
import struct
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prior-worker', type=Path, help='prepare the initial failure using an earlier installed worker')
    parser.add_argument('--space-volume', type=Path, help='test ENOSPC on a private 12 MiB tmpfs mount')
    parser.add_argument('--new-folder', action='store_true', help='exercise durable directory creation and interruption')
    args = parser.parse_args()
    if args.new_folder and args.prior_worker:
        parser.error('--new-folder requires the current worker')
    worker = args.prior_worker.resolve(strict=True) if args.prior_worker else WORKER
    run=ROOT/'.local/verification'/f'file-queue-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}';run.mkdir(parents=True)
    sources=[WORKER,ROOT/'files/file_queue.py',ROOT/'files/recovery.py',Path(__file__)]
    result=dict(scope=__doc__,checks=[],sources={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest()for p in sources},sqlite=sqlite3.sqlite_version)
    if args.prior_worker:
        result['prior_worker'] = str(worker)
        result['prior_worker_sources'] = {name: hashlib.sha256((worker.parent/name).read_bytes()).hexdigest()
                                          for name in ('task_worker.py', 'file_queue.py')}
    children=[]
    with tempfile.TemporaryDirectory(dir=run,prefix='fixture-')as temporary:
        base=Path(temporary);data=base/'data';data.mkdir();state=base/'state';state.mkdir();dest=base/'destination';dest.mkdir()
        env=dict(os.environ,XDG_DATA_HOME=str(data),XDG_STATE_HOME=str(state))
        dbpath=state/'luma/file-queue/queue.sqlite3'
        def start(request,code=None):
            request=dict(dict(id=str(uuid.uuid4()),parent_pid=os.getpid()),**request)
            p=subprocess.Popen([sys.executable,str(worker)]if code is None else[sys.executable,'-c',code],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env);children.append(p)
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
        def enqueue(items,operation='copy',batch_id=None,*,schedule=False):
            request=dict(operation='enqueue_batch',file_operation=operation,items=items)
            if batch_id:request['id']=batch_id
            if schedule:request['schedule']=True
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
        def check_full_volume(volume, share_state, prior=None):
            nonlocal worker
            block=1024*1024
            with tempfile.TemporaryDirectory(dir=volume,prefix='file-space-') as mounted:
                root=Path(mounted);target=root/'replacement';target.write_bytes(b'original destination')
                source=base/'space-source.bin';source.write_bytes(b'x'*(6*block))
                ballast=root/'occupied-space'
                with ballast.open('wb') as stream:
                    os.posix_fallocate(stream.fileno(),0,8*block)
                original_env=env.copy()
                original_worker=worker
                env['XDG_DATA_HOME']=str(root/'data')
                if share_state:
                    env['XDG_STATE_HOME']=str(root/'state')
                try:
                    if prior:
                        worker=prior
                    batch_id=enqueue([item(source,target)])
                    events=finish(start(dict(operation='run_batch',target_id=batch_id)),choice='replace')
                    failure=batch(events,batch_id)
                    assert failure['counts']=={'failed':1},failure
                    if prior:
                        ledger=root/'state/luma/file-queue/queue.sqlite3'
                        with sqlite3.connect(ledger) as db:
                            assert db.execute('SELECT state FROM batches WHERE id=?',(batch_id,)).fetchone()==('running',)
                        ballast.unlink()
                        worker=original_worker
                        failure=batch(command('history'),batch_id)
                        with sqlite3.connect(ledger) as db:
                            assert db.execute('SELECT state FROM batches WHERE id=?',(batch_id,)).fetchone()==('failed',)
                    else:
                        assert all(e.get('event')!='error' for e in events)
                    assert failure['state']=='failed'
                    detail=next(e['batch'] for e in command('batch_details',target_id=batch_id) if e.get('event')=='batch_details')
                    child=detail['items'][0]
                    receipt_dir=Path(env['XDG_STATE_HOME'])/'luma/file-tasks'
                    receipt_path=receipt_dir/(child['id']+'.json')
                    before=receipt_path.read_bytes()
                    receipt=json.loads(before)
                    assert child['state']=='failed' and child['can_retry'] and receipt['stage_removed']
                    assert ('No space left' if prior else 'ran out of space') in child['message']
                    assert 0<receipt['bytes_done']<receipt['bytes_total']==6*block
                    assert receipt['mutations']==[] and not list(root.glob('.luma-task-*'))
                    assert source.read_bytes()==b'x'*(6*block) and target.read_bytes()==b'original destination'
                    assert not (root/'data/Trash').exists()
                    if share_state and not prior:
                        events=finish(start(dict(operation='move',source=str(source),destination=str(target))),choice='replace')
                        move=next(e['task'] for e in reversed(events) if e.get('event')=='task')
                        assert move['state']=='failed' and move['stage_removed'] and not move['mutations']
                        assert 'ran out of space' in move['message'] and not move.get('source_trash')
                        assert source.read_bytes()==b'x'*(6*block) and target.read_bytes()==b'original destination'
                        assert not list(root.glob('.luma-task-*')) and all(e.get('event')!='error' for e in events)
                    ballast.unlink(missing_ok=True)
                    admission=command('retry_batch_item',target_id=child['id'])
                    retry_id=next(e['batch']['id'] for e in admission if e.get('event')=='batch_accepted')
                    events=finish(start(dict(operation='run_batch',target_id=retry_id)),choice='replace')
                    assert batch(events,retry_id)['counts']=={'completed':1} and target.read_bytes()==source.read_bytes()
                    detail=next(e['batch'] for e in command('batch_details',target_id=retry_id) if e.get('event')=='batch_details')
                    command('undo',target_id=detail['items'][0]['id'])
                    assert target.read_bytes()==b'original destination' and receipt_path.read_bytes()==before
                finally:
                    worker=original_worker
                    env.update(original_env)
            label='destination and task state' if share_state else 'destination only'
            if prior:
                check('old batch left running after real ENOSPC becomes retryable from its durable failed receipt')
            else:
                check('real ENOSPC on '+label+' preserves files and permits Retry and Undo after space is freed')

        def check_full_receipt_after_rename(volume):
            with tempfile.TemporaryDirectory(dir=volume,prefix='receipt-space-') as mounted:
                full=Path(mounted)
                source=base/'state-full-source';source.write_bytes(b'published contents')
                target=base/'state-full-target'
                ballast=full/'after-rename'
                original_state=env['XDG_STATE_HOME']
                env['XDG_STATE_HOME']=str(full/'state')
                try:
                    command('queue_history')
                    code=f'''import os, sys
sys.path.insert(0,{str(WORKER.parent)!r})
import task_worker as w
real_rename=w.rename_new
def rename(source,target,**options):
    real_rename(source,target,**options)
    from pathlib import Path
    path = Path(target)
    if not path.is_absolute():
        fd = options.get('target_directory_fd', options.get('directory_fd', -100))
        path = Path(os.readlink('/proc/self/fd/' + str(fd))) / path
    if path == Path({str(target)!r}):
        with open({str(ballast)!r},'xb') as output:
            free=os.fstatvfs(output.fileno())
            os.posix_fallocate(output.fileno(),0,free.f_bavail*free.f_frsize)
w.rename_new=rename
raise SystemExit(w.main())
'''
                    job=start(dict(operation='copy',source=str(source),destination=str(target)),code)
                    events=finish(job)
                    assert os.statvfs(full).f_bavail==0
                    assert any(e.get('event')=='error' and 'ran out of space' in e['message'] for e in events)
                    receipt=full/'state/luma/file-tasks'/(job[1]['id']+'.json')
                    saved=json.loads(receipt.read_text())
                    assert saved['state']=='committing' and saved['mutations'][-1]['state']=='prepared'
                    assert target.read_bytes()==source.read_bytes() and not Path(saved['stage']).exists()
                    ballast.unlink()
                    events=command('inspect_recovery',target_id=job[1]['id'])
                    plan=next(e['plan'] for e in events if e.get('event')=='recovery_plan')
                    assert plan['can_apply'],plan
                    command('recover',target_id=job[1]['id'],receipt=plan['receipt'])
                    recovered=json.loads(receipt.read_text())
                    assert recovered['state']=='recovered' and not target.exists()
                    assert source.read_bytes()==Path(recovered['recovery_saved_0']['path']).read_bytes()==b'published contents'
                finally:
                    env['XDG_STATE_HOME']=original_state
            check('real ENOSPC after publication retains its prepared receipt and allows explicit recovery after freeing space')

        try:
            if args.space_volume:
                volume=args.space_volume.resolve(strict=True)
                statfs=os.statvfs(volume)
                assert volume.is_mount() and statfs.f_blocks*statfs.f_frsize==12*1024*1024
                assert volume.stat().st_dev!=base.stat().st_dev
                result['bounded_volume_bytes']=statfs.f_blocks*statfs.f_frsize
                check_full_volume(volume,share_state=False)
                check_full_volume(volume,share_state=True)
                check_full_receipt_after_rename(volume)
                prior_root=base/'before-space-fix';prior_root.mkdir()
                for name in ('task_worker.py','file_queue.py','recovery.py'):
                    (prior_root/name).write_bytes(subprocess.check_output(['git','show',f'd6ef313:files/{name}'],cwd=ROOT))
                check_full_volume(volume,share_state=True,prior=prior_root/'task_worker.py')
            originals=[]
            for i in range(3):
                p=base/f'source-{i}.txt';p.write_text('original '+str(i));originals.append(p)
            batch_id=enqueue([item(p,dest/p.name)for p in originals])
            assert all(r[3]=='queued'for r in rows(batch_id))and not list(dest.iterdir())
            events=command('run_batch',target_id=batch_id)
            assert batch(events,batch_id)['counts']=={'completed':3}and all((dest/p.name).read_bytes()==p.read_bytes()for p in originals)
            first=rows(batch_id)[0][0]
            if worker == WORKER:
                stamp=next(event['journal_ns'] for event in events if event['event']=='history')
                stale_undo=command('undo_latest',target_id=first)
                assert any('Task history changed' in event.get('message','') for event in stale_undo)
                snapshots=[event['journal_ns'] for event in stale_undo if event['event'] in ('history','batches')]
                assert len(snapshots)==2 and snapshots[0]==snapshots[1]>stamp
                snapshot=next(event for event in stale_undo if event['event']=='history')
                assert snapshot['tasks'][0]['id']!=first
                assert all((dest/p.name).read_bytes()==p.read_bytes() for p in originals)
                check('a separate worker rejects stale toolbar Undo and returns a newer paired history and queue')
            events=command('undo',target_id=first)
            assert not(dest/originals[0].name).exists()and originals[0].exists()
            check('three original items are durably admitted, executed in order and retain independent undo receipts')
            events=command('run_batch',target_id=batch_id)
            assert any(e.get('event')=='error'for e in events)and not(dest/originals[0].name).exists()
            check('an already started batch never replays completed child IDs')
            events=finish(start(dict(operation='enqueue_batch',file_operation='copy',id=batch_id,items=[item(originals[0],dest/'duplicate')])) )
            assert any(e.get('event')=='error'for e in events)and not(dest/'duplicate').exists()
            check('duplicate batch UUID is rejected without admitting another copy')
            if worker == WORKER:
                def conflict_prompt(job):
                    while (event := message(job)) is not None:
                        if event.get('task', {}).get('state') == 'waiting_conflict':
                            return event['task']
                    raise AssertionError('the queue worker exited before offering the conflict')

                def choose_conflict(job, task, choice, *, apply_remaining=False):
                    answer = dict(command='choice', choice=choice, item_id=task['id'],
                                  apply_remaining=apply_remaining)
                    job[0].stdin.write(json.dumps(answer).encode()+b'\n')
                    job[0].stdin.flush()

                targets = [dest/f'policy-{index}.txt' for index in range(3)]
                for target in targets:
                    target.write_text('occupied')
                scope_id = enqueue([item(source, target) for source, target in zip(originals, targets[:2])])
                job = start(dict(operation='run_batch', target_id=scope_id))
                earlier = conflict_prompt(job)
                assert earlier['conflict']['incoming'] == identity(originals[0])
                assert earlier['conflict']['existing'] == identity(targets[0])
                choose_conflict(job, earlier, 'skip')
                later = conflict_prompt(job)
                assert later['id'] != earlier['id'] and not later['conflict']['can_apply_remaining']
                assert later['conflict']['incoming'] == identity(originals[1])
                assert later['conflict']['existing'] == identity(targets[1])
                check('consecutive prompts carry the two file identities for their own conflict')
                choose_conflict(job, earlier, 'replace', apply_remaining=True)
                choose_conflict(job, later, 'cancel')
                assert batch(finish(job), scope_id)['counts'] == {'skipped': 1, 'cancelled': 1}
                assert all(target.read_text() == 'occupied' for target in targets)
                check('an answer tied to an earlier conflict cannot replace the next destination')

                targets[1].unlink()
                targets[1].mkdir()
                scope_id = enqueue([item(source, target) for source, target in zip(originals, targets)])
                job = start(dict(operation='run_batch', target_id=scope_id))
                first_prompt = conflict_prompt(job)
                assert first_prompt['conflict']['can_apply_remaining']
                choose_conflict(job, first_prompt, 'skip', apply_remaining=True)
                assert conflict_prompt(job)['conflict']['path'] == str(targets[1])
                job[0].kill()
                assert job[0].wait(timeout=5) == -signal.SIGKILL
                command('resume_batch', target_id=scope_id)
                resumed = start(dict(operation='run_batch', target_id=scope_id))
                last = conflict_prompt(resumed)
                assert last['conflict']['path'] == str(targets[2]) and not last['conflict']['can_apply_remaining']
                choose_conflict(resumed, last, 'skip')
                assert batch(finish(resumed), scope_id)['counts'] == {'needs_attention': 1, 'skipped': 2}
                assert targets[2].read_text() == 'occupied'
                check('restarting an interrupted batch asks for a fresh decision on its unstarted conflicts')

                replaceable = dest/'replaceable-folder'
                protected = dest/'source-ancestor'
                replaceable.mkdir()
                protected.mkdir()
                nested = protected/'nested.txt'
                nested.write_text('keep this source')
                scope_id = enqueue([item(originals[0], replaceable), item(nested, protected)])
                job = start(dict(operation='run_batch', target_id=scope_id))
                prompt = conflict_prompt(job)
                assert prompt['conflict']['can_apply_remaining'] and prompt['conflict']['can_replace']
                choose_conflict(job, prompt, 'replace', apply_remaining=True)
                prompt = conflict_prompt(job)
                assert prompt['conflict']['path'] == str(protected) and not prompt['conflict']['can_replace']
                choose_conflict(job, prompt, 'skip')
                assert batch(finish(job), scope_id)['counts'] == {'completed': 1, 'skipped': 1}
                assert replaceable.read_bytes() == originals[0].read_bytes() and nested.read_text() == 'keep this source'
                check('a remembered Replace stops and offers a fresh choice when a later destination contains its source')

                repeated = dest/'repeated.txt'
                repeated.write_text('previous')
                scope_id = enqueue([item(source, repeated) for source in originals[:2]])
                job = start(dict(operation='run_batch', target_id=scope_id))
                choose_conflict(job, conflict_prompt(job), 'replace', apply_remaining=True)
                prompt = conflict_prompt(job)
                assert not prompt['conflict']['can_replace'] and not prompt['conflict']['can_merge']
                choose_conflict(job, prompt, 'keep_both')
                assert batch(finish(job), scope_id)['counts'] == {'completed': 2}
                duplicate = dest/'repeated (2).txt'
                assert repeated.read_bytes() == originals[0].read_bytes() and duplicate.read_bytes() == originals[1].read_bytes()
                assert batch(command('undo_batch', target_id=scope_id), scope_id)['counts'] == {'undone': 2}
                assert repeated.read_text() == 'previous' and not duplicate.exists()
                check('a remembered Replace cannot displace the earlier output of the same group')

                shared = dest/'another-source-folder'
                shared.mkdir()
                nested = shared/'nested.txt'
                nested.write_text('original nested source')
                alias = base/'source-alias'
                alias.symlink_to(shared, target_is_directory=True)
                copied = dest/'nested-copy.txt'
                original_identity = identity(nested)
                scope_id = enqueue([item(originals[0], shared), item(alias/nested.name, copied)])
                job = start(dict(operation='run_batch', target_id=scope_id))
                prompt = conflict_prompt(job)
                choose_conflict(job, prompt, 'replace')
                counts = batch(finish(job), scope_id)['counts']
                result['overlapping_sources'] = dict(counts=counts, source_retained=nested.exists(),
                                                     replace_enabled=prompt['conflict']['can_replace'])
                assert not prompt['conflict']['can_replace'] and counts == {'failed': 1, 'completed': 1}, result['overlapping_sources']
                assert identity(nested) == original_identity and copied.read_bytes() == nested.read_bytes()
                check('direct Replace cannot remove a folder containing another queued source reached through an alias')

                copied = dest/'already-copied.txt'
                scope_id = enqueue([item(originals[1], copied), item(originals[0], originals[1])])
                job = start(dict(operation='run_batch', target_id=scope_id))
                prompt = conflict_prompt(job)
                assert not prompt['conflict']['can_replace']
                choose_conflict(job, prompt, 'keep_both')
                assert batch(finish(job), scope_id)['counts'] == {'completed': 2}
                duplicate = originals[1].with_name(originals[1].stem+' (2)'+originals[1].suffix)
                assert copied.read_bytes() == originals[1].read_bytes() == b'original 1'
                assert duplicate.read_bytes() == originals[0].read_bytes()
                check('a selected source remains protected after its own copy completes and Keep both uses a separate name')

                folder = dest/'after-move'
                folder.mkdir()
                original = folder/'moving.txt'
                original.write_text('move before replacing its old folder')
                incoming = base/'replace-after-move.txt'
                incoming.write_text('replacement')
                moved = dest/'moved.txt'
                scope_id = enqueue([item(original, moved), item(incoming, folder)], operation='move')
                job = start(dict(operation='run_batch', target_id=scope_id))
                prompt = conflict_prompt(job)
                assert prompt['conflict']['can_replace'] and prompt['conflict']['path'] == str(folder)
                choose_conflict(job, prompt, 'replace')
                assert batch(finish(job), scope_id)['counts'] == {'completed': 2}
                assert moved.read_text() == 'move before replacing its old folder'
                assert folder.read_text() == 'replacement'
                check('Replace remains available after a moved source leaves its original folder')

                retry_destination = base/'retry-overlap'
                retry_destination.mkdir()
                selected = retry_destination/'original.txt'
                selected.write_text('keep the selected item')
                selected_identity = identity(selected)
                sibling_copy = dest/'retry-overlap-copy.txt'
                overlap_batch = enqueue([item(selected, sibling_copy), item(originals[0], selected)])

                def admit_retry(batch_id):
                    failed_id = rows(batch_id)[-1][0]
                    events = command('retry_batch_item', target_id=failed_id)
                    retry_id = next(event['batch']['id'] for event in events if event['event'] == 'batch_accepted')
                    assert batch(events, retry_id)['retry_of'] == failed_id
                    return retry_id

                retry_destination.chmod(0o555)
                try:
                    job = start(dict(operation='run_batch', target_id=overlap_batch))
                    prompt = conflict_prompt(job)
                    assert not prompt['conflict']['can_replace']
                    choose_conflict(job, prompt, 'keep_both')
                    assert batch(finish(job), overlap_batch)['counts'] == {'completed': 1, 'failed': 1}
                    first_retry = admit_retry(overlap_batch)
                    job = start(dict(operation='run_batch', target_id=first_retry))
                    prompt = conflict_prompt(job)
                    result['retry_source_protection'] = dict(first=not prompt['conflict']['can_replace'])
                    choose_conflict(job, prompt, 'keep_both')
                    assert batch(finish(job), first_retry)['counts'] == {'failed': 1}
                finally:
                    retry_destination.chmod(0o700)

                second_retry = admit_retry(first_retry)
                job = start(dict(operation='run_batch', target_id=second_retry))
                prompt = conflict_prompt(job)
                result['retry_source_protection']['second'] = not prompt['conflict']['can_replace']
                choose_conflict(job, prompt, 'keep_both')
                assert batch(finish(job), second_retry)['counts'] == {'completed': 1}
                assert result['retry_source_protection'] == {'first': True, 'second': True}, result['retry_source_protection']
                duplicate = selected.with_name('original (2).txt')
                assert duplicate.read_bytes() == originals[0].read_bytes()
                assert identity(selected) == selected_identity and selected.read_bytes() == sibling_copy.read_bytes()
                check('first and repeated retries still protect a sibling source from the original batch')

                owner_program = r'''
import json
import os
import subprocess
import sys

def exchange(request):
    request.update(parent_pid=os.getpid())
    worker = subprocess.Popen([sys.executable, sys.argv[1]], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    worker.stdin.write(json.dumps(request).encode() + b'\n')
    worker.stdin.flush()
    events = [json.loads(line) for line in worker.stdout]
    assert worker.wait() == 0
    return events

request = json.loads(sys.argv[2])
events = exchange(request)
print(json.dumps(next(event['batch'] for event in events if event['event'] == 'batch_accepted')), flush=True)
if sys.argv[3] == 'hold' and sys.stdin.readline() == 'run\n':
    print(json.dumps(exchange(dict(operation='run_batch', target_id=request['id']))), flush=True)
'''
                def owner_args(batch_id, entry, mode):
                    return [sys.executable, '-c', owner_program, str(worker),
                            json.dumps(dict(operation='enqueue_batch', file_operation='copy', id=batch_id,
                                            items=[entry], schedule=True)), mode]

                def owner_reply(owner):
                    assert select.select([owner.stdout], [], [], 10)[0], 'the independent owner did not reply'
                    return json.loads(owner.stdout.readline())

                ordered_target = dest/'dispatch-order.txt'
                first_id = str(uuid.uuid4())
                owner = subprocess.Popen(owner_args(first_id, item(originals[0], ordered_target), 'hold'),
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
                children.append(owner)
                assert owner_reply(owner)['id']==first_id
                second_id = enqueue([item(originals[1], ordered_target)], schedule=True)
                view = command('queue_history')
                assert batch(view, first_id)['dispatch_order'] < batch(view, second_id)['dispatch_order']
                later = start(dict(operation='run_batch', target_id=second_id))
                time.sleep(.17)
                assert later[0].poll() is None and rows(second_id)[0][3]=='queued' and not ordered_target.exists()
                owner.stdin.write(b'run\n')
                owner.stdin.flush()
                assert batch(owner_reply(owner), first_id)['state']=='completed' and owner.wait(timeout=5)==0
                assert batch(finish(later), second_id)['state']=='skipped'
                assert ordered_target.read_text() == 'original 0'
                check('a later worker started first waits for the earlier admission before touching the shared destination')

                cancelled_first = enqueue([item(originals[0], dest/'cancelled-head')], schedule=True)
                released_path = dest/'after-cancelled-head'
                released_id = enqueue([item(originals[1], released_path)], schedule=True)
                later = start(dict(operation='run_batch', target_id=released_id))
                assert batch(command('cancel_batch', target_id=cancelled_first), cancelled_first)['state']=='cancelled'
                assert batch(finish(later), released_id)['state']=='completed'
                assert released_path.read_text()=='original 1' and not (dest/'cancelled-head').exists()
                check('cancelling the earlier scheduled batch releases its successor without starting the old work')

                launch_failed_path = dest/'runner-never-started'
                launch_failed_id = enqueue([item(originals[0], launch_failed_path)], schedule=True)
                recovered_view = batch(command('abandon_dispatch', target_id=launch_failed_id), launch_failed_id)
                assert recovered_view['state']=='queued' and recovered_view['dispatch_order'] is None
                assert recovered_view['counts']=={'queued':1} and not launch_failed_path.exists()
                retry = enqueue([item(originals[1], dest/'after-failed-launch')], schedule=True)
                assert batch(command('run_batch', target_id=retry), retry)['state']=='completed'
                assert not launch_failed_path.exists() and rows(launch_failed_id)[0][3]=='queued'
                check('withdrawing a failed runner reservation leaves the original item available for explicit Resume')

                orphan_path = dest/'queued-by-retired-app'
                orphan_id = str(uuid.uuid4())
                retired = subprocess.run(owner_args(orphan_id, item(originals[2], orphan_path), 'exit'),
                            check=True, capture_output=True, env=env, timeout=10)
                assert json.loads(retired.stdout)['dispatch_order'] is not None
                newer = enqueue([item(originals[1], dest/'after-retired-owner')], schedule=True)
                events = command('run_batch', target_id=newer)
                assert batch(events, newer)['state']=='completed'
                orphan = batch(events, orphan_id)
                assert orphan['state']=='queued' and orphan['dispatch_order'] is None and not orphan_path.exists()
                command('resume_batch',target_id=orphan_id,schedule=True)
                assert batch(command('run_batch',target_id=orphan_id), orphan_id)['state']=='completed'
                assert orphan_path.read_text()=='original 2'
                check('a retired process leaves its queued data in place and only an explicit Resume starts it')

            stale=base/'stale.txt';stale.write_text('selected');good=base/'good.txt';good.write_text('unchanged')
            batch_id=enqueue([item(stale,dest/'stale.txt'),item(good,dest/'good.txt')]);stale.write_text('changed after admission')
            events=command('run_batch',target_id=batch_id)
            assert batch(events,batch_id)['counts']=={'completed':1,'failed':1} and not(dest/'stale.txt').exists() and (dest/'good.txt').read_text()=='unchanged'
            check('queued source replacement is refused per item while later valid items still complete')
            retry_folder = base/'retry-target'
            retry_folder.mkdir()
            retry_source = base/'retry.txt'
            retry_source.write_text('original retry data')
            retry_target = retry_folder/retry_source.name
            sibling_target = dest/'retry-sibling.txt'
            failed_batch = enqueue([item(good, sibling_target), item(retry_source, retry_target)])
            retry_folder.chmod(0o555)
            try:
                failure = command('run_batch', target_id=failed_batch)
            finally:
                retry_folder.chmod(0o700)
            assert batch(failure, failed_batch)['counts'] == {'completed': 1, 'failed': 1}
            failed_item = rows(failed_batch)[1][0]
            sibling = sibling_target.stat()
            receipts = state/'luma/file-tasks'
            failed_receipt = (receipts/(failed_item+'.json')).read_bytes()
            if args.prior_worker:
                with sqlite3.connect(dbpath) as db:
                    assert db.execute('SELECT 1 FROM sqlite_master WHERE name="retries"').fetchone() is None
                worker = WORKER
            attempts = [start(dict(operation='retry_batch_item', target_id=failed_item)) for _ in range(2)]
            admissions = [(job, finish(job)) for job in attempts]
            winners = [(job, events) for job, events in admissions
                       if any(e.get('event') == 'batch_accepted' for e in events)]
            assert len(winners) == 1, [[e.get('event') for e in events] for _, events in admissions]
            attempt, admitted = winners[0]
            retry_batch = attempt[1]['id']
            loser = next((job, events) for job, events in admissions if job is not attempt)
            assert not rows(loser[0][1]['id']) and any('already has a retry' in e.get('message', '') for e in loser[1])
            assert batch(admitted, retry_batch)['retry_of'] == failed_item
            assert rows(retry_batch)[0][0] != failed_item and len(rows(retry_batch)) == 1
            again = command('retry_batch_item', target_id=failed_item)
            assert any(e.get('event') == 'error' for e in again) and not retry_target.exists()
            assert batch(command('run_batch', target_id=retry_batch), retry_batch)['counts'] == {'completed': 1}
            assert retry_target.read_bytes() == retry_source.read_bytes() and sibling_target.stat() == sibling
            assert (receipts/(failed_item+'.json')).read_bytes() == failed_receipt
            assert rows(failed_batch)[1][3] == 'failed'
            command('undo', target_id=rows(retry_batch)[0][0])
            assert not retry_target.exists() and sibling_target.exists() and retry_source.exists()
            check('two concurrent retries admit one independent batch and Undo preserves its completed sibling')
            if args.prior_worker:
                check('the original queue database and failed receipt from the previous installed worker support retry')

            failed_item_batch = enqueue([item(retry_source, retry_target)])
            retry_folder.chmod(0o555)
            try:
                command('run_batch', target_id=failed_item_batch)
            finally:
                retry_folder.chmod(0o700)
            retry_id = rows(failed_item_batch)[0][0]
            retry_request = start(dict(operation='retry_batch_item', target_id=retry_id))
            assert any(e.get('event') == 'batch_accepted' for e in finish(retry_request))
            retry_source.rename(base/'original-retry.txt')
            retry_source.write_text('a different item at the original path')
            replacement_events = command('run_batch', target_id=retry_request[1]['id'])
            assert any('selected item changed' in e.get('task', {}).get('message', '') for e in replacement_events)
            assert batch(replacement_events, retry_request[1]['id'])['counts'] == {'failed': 1}
            assert not retry_target.exists() and (base/'original-retry.txt').read_text() == 'original retry data'
            check('a retry preserves the original source identity and refuses a same-name replacement after admission')

            original_batch = enqueue([item(retry_source, retry_target)])
            retry_folder.chmod(0o555)
            try:
                command('run_batch', target_id=original_batch)
            finally:
                retry_folder.chmod(0o700)
            destination_retry = start(dict(operation='retry_batch_item', target_id=rows(original_batch)[0][0]))
            assert any(e.get('event') == 'batch_accepted' for e in finish(destination_retry))
            original_folder = retry_folder.with_name('original-retry-target')
            retry_folder.rename(original_folder)
            retry_folder.mkdir()
            pid = destination_retry[1]['id']
            events = command('run_batch', target_id=pid)
            assert batch(events, pid)['counts'] == {'failed': 1}
            assert any('destination folder changed' in e.get('task', {}).get('message', '') for e in events)
            assert not list(original_folder.iterdir()) and not list(retry_folder.iterdir()) and retry_source.exists()
            check('a retry preserves the original destination identity and refuses a replaced parent directory')

            undo_folder = base/'batch-undo-target'
            undo_folder.mkdir()
            targets = [undo_folder/p.name for p in originals]
            targets[1].write_text('previous destination content')
            undo_id = enqueue([item(p, target) for p, target in zip(originals, targets)])
            finish(start(dict(operation='run_batch', target_id=undo_id)), choice='replace')
            undo_children = [row[0] for row in rows(undo_id)]
            events = command('undo_batch', target_id=undo_id)
            order = [e['task']['id'] for e in events if e.get('task', {}).get('state') == 'undone']
            assert order == list(reversed(undo_children)), [e.get('message') for e in events if e.get('event')=='error']
            assert batch(events, undo_id)['counts'] == {'undone': 3}
            assert not targets[0].exists() and not targets[2].exists()
            assert targets[1].read_text() == 'previous destination content' and all(p.exists() for p in originals)
            check('batch Undo walks the original reverse order and restores the replaced destination')
            if worker == WORKER:
                head = next(e['tasks'][0] for e in events if e['event'] == 'history')
                assert head['redo_count'] == len(targets) and head['id'] == undo_children[0]
                request = dict(target_id=head['id'], redo_token=head['redo_token'])
                targets[-1].write_text('new file')
                blocked = command('redo_latest', **request)
                assert any('occupied' in e.get('message', '') for e in blocked)
                assert targets[1].read_text() == 'previous destination content'
                assert not targets[0].exists() and targets[-1].read_text() == 'new file'
                targets[-1].unlink()
                redone = command('redo_latest', **request)
                assert batch(redone, undo_id)['counts'] == {'completed': 3}
                assert all(a.read_bytes() == b.read_bytes() for a, b in zip(originals, targets))
                assert [e['task']['id'] for e in redone
                        if e.get('task', {}).get('state') == 'completed'] == undo_children
                assert any(e['event'] == 'error' for e in command('redo_latest', **request))
                stale = command('undo_batch', target_id=undo_id, latest_id=first, count=3)
                assert any('Task history changed' in e.get('message', '') for e in stale)
                targets[0].write_text('modified')
                guarded = command('undo_batch', target_id=undo_id, latest_id=undo_children[-1], count=3)
                assert any('result changed' in e.get('message', '') for e in guarded)
                assert all(p.exists() for p in targets)
                check('batch redo preflights every item, restores replacements, and stale or changed groups are protected')

                discarded = [base/'discard-1', base/'discard-2']
                for path in discarded:
                    path.write_text(path.name)
                trash_id = enqueue([item(path) for path in discarded], operation='trash')
                command('run_batch', target_id=trash_id)
                events = command('undo_batch', target_id=trash_id)
                members = [e['task'] for e in events if e.get('task', {}).get('state') == 'undone']
                last, head = members
                info = Path(last['trash']['info'])
                info.write_text('occupied')
                request = dict(target_id=head['id'], redo_token=head['redo_token'])
                blocked = command('redo_latest', **request)
                assert any('occupied' in e.get('message', '') for e in blocked)
                assert info.read_text() == 'occupied' and all(p.read_text() == p.name for p in discarded)
                info.unlink()
                assert batch(command('redo_latest', **request), trash_id)['counts'] == {'completed': 2}
                assert all(not p.exists() for p in discarded)
                check('an occupied later Trash metadata slot blocks the whole redo before the first move')

            partial_targets = [undo_folder/('edited-'+p.name) for p in originals]
            partial_id = enqueue([item(p, target) for p, target in zip(originals, partial_targets)])
            command('run_batch', target_id=partial_id)
            edited = partial_targets[1]
            original_stat = edited.stat()
            original_bytes = edited.read_bytes()
            edited.write_text('a later edit')
            result_before = command('undo_batch', target_id=partial_id)
            state = batch(result_before, partial_id)
            assert state['counts'] == {'completed': 2, 'undone': 1}
            assert 'Undo stopped at item 2' in state['message'] and 'result changed' in state['message']
            assert partial_targets[0].exists() and not partial_targets[2].exists() and edited.read_text() == 'a later edit'
            edited.write_bytes(original_bytes)
            os.utime(edited, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
            retried = command('undo_batch', target_id=partial_id)
            assert batch(retried, partial_id)['counts'] == {'undone': 3}
            assert all(not path.exists() for path in partial_targets)
            assert len([e for e in retried if e.get('task', {}).get('state') == 'undone']) == 2
            check('batch Undo preserves later edits and stops before older items; a fresh Undo can finish the remainder')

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
            if worker == WORKER:
                active[0].send_signal(signal.SIGSTOP)
                requested = batch(command('cancel_batch', target_id=batch_id), batch_id)
                assert requested['state'] == 'running' and requested['cancel_requested']
                visible = batch(command('queue_history'), batch_id)
                assert visible['cancel_requested'] and visible['counts'] == {'completed': 1, 'running': 1, 'queued': 1}
                assert (dest/'before-cancel').read_text() == 'original 0' and not (dest/'after-cancel').exists()
                active[0].send_signal(signal.SIGCONT)
            else:
                active[0].stdin.write(b'{"command":"choice","choice":"cancel"}\n')
                active[0].stdin.flush()
            events=finish(active)
            assert batch(events,batch_id)['counts']=={'completed':1,'cancelled':2}and conflict.read_text()=='old destination'and not(dest/'after-cancel').exists()
            if worker == WORKER:
                assert not batch(events,batch_id)['cancel_requested']
                check('independent Queue and Cancel workers see a held conflict and only unfinished work is cancelled')

                crash_id = enqueue([item(originals[0], conflict), item(originals[2], dest/'after-stopped-cancel')])
                interrupted = start(dict(operation='run_batch', target_id=crash_id))
                while True:
                    event = message(interrupted)
                    assert event is not None, 'expected the conflict before requesting interruption'
                    if event.get('task', {}).get('state') == 'waiting_conflict':
                        break
                interrupted[0].send_signal(signal.SIGSTOP)
                assert batch(command('cancel_batch', target_id=crash_id), crash_id)['cancel_requested']
                interrupted[0].kill()
                assert interrupted[0].wait(timeout=5) == -signal.SIGKILL
                restarted = batch(command('queue_history'), crash_id)
                assert restarted['state'] == 'needs_attention' and not restarted['cancel_requested']
                assert restarted['counts'] == {'needs_attention': 1, 'cancelled': 1}
                refused = command('resume_batch', target_id=crash_id)
                assert any('no unstarted items' in event.get('message', '') for event in refused)
                assert conflict.read_text() == 'old destination' and not (dest/'after-stopped-cancel').exists()
                check('a cancellation survives the runner exit and Queue recovers the interrupted item without replaying the rest')
            else:
                check('cancel at a later conflict preserves completed output and cancels current plus unstarted items')
            many=[]
            for i in range(512):
                p=base/f'queued-{i:04d}';p.write_text(str(i));many.append(item(p,dest/p.name))
            batch_id=enqueue(many);assert len(rows(batch_id))==512
            events=command('batch_details',target_id=batch_id)
            detail=next(e['batch']for e in events if e.get('event')=='batch_details')
            assert len(detail['items'])==512 and [i['position']for i in detail['items']]==list(range(512))
            assert all(i['state']=='queued'for i in detail['items'])
            if worker == WORKER:
                events = command('batch_details', target_id=batch_id, page=7)
                page = next(e['batch'] for e in events if e['event']=='batch_details')
                assert page['page']==7 and page['pages']==8
                assert page['items']==detail['items'][448:]
                refused = command('batch_details', target_id=batch_id, page=8)
                assert any('details page does not exist' in e.get('message','') for e in refused)
                assert not any(e['event']=='batch_details' for e in refused)
                check('bounded Details returns the original last page and refuses a page beyond the batch')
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
def rename(source,target,**kwargs):
    global held
    original(source,target,**kwargs)
    if not held:
        held=True
        open({str(ready)!r},'w').write('renamed')
        os.kill(os.getpid(),signal.SIGSTOP)
w.rename_new=rename
raise SystemExit(w.main())
'''
            def stop_after_rename(operation, batch_id):
                ready.unlink(missing_ok=True)
                job = start(dict(operation=operation, target_id=batch_id), code)
                deadline = time.monotonic() + 15
                while not ready.exists():
                    assert time.monotonic() < deadline and job[0].poll() is None
                    if select.select([job[0].stdout], [], [], .05)[0]:
                        message(job)
                while True:
                    assert time.monotonic() < deadline, 'worker did not reach SIGSTOP'
                    pid, status = os.waitpid(job[0].pid, os.WUNTRACED | os.WNOHANG)
                    if pid:
                        assert os.WIFSTOPPED(status)
                        break
                    time.sleep(.01)
                return job

            if worker == WORKER:
                finished_path = dest/'commit-before-cancel'
                pending_path = dest/'cancel-before-next-claim'
                committing_id = enqueue([item(originals[0], finished_path), item(originals[1], pending_path)])
                stopped = stop_after_rename('run_batch', committing_id)
                inode = finished_path.stat().st_ino
                assert batch(command('cancel_batch', target_id=committing_id), committing_id)['cancel_requested']
                stopped[0].send_signal(signal.SIGCONT)
                cancelled = batch(finish(stopped), committing_id)
                assert cancelled['counts'] == {'completed': 1, 'cancelled': 1}
                assert finished_path.stat().st_ino == inode and finished_path.read_bytes() == originals[0].read_bytes()
                assert not pending_path.exists()
                check('cancellation after publication preserves the committed inode and retires the next queued item')

            job=stop_after_rename('run_batch',batch_id)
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
            for original in (before[0][0], before[1][0]):
                events = command('retry_batch_item', target_id=original)
                assert any(e.get('event') == 'error' for e in events) and not any(e.get('event') == 'batch_accepted' for e in events)
            check('the retry worker rejects interrupted and completed items')
            events=command('inspect_recovery',target_id=before[0][0]);plan=next(e['plan']for e in events if e.get('event')=='recovery_plan');assert plan['can_apply'],plan
            command('recover',target_id=before[0][0],receipt=plan['receipt'])
            assert not(dest/'interrupted-first').exists()and(dest/'unstarted-second').exists()
            assert rows(batch_id)[0][3]=='recovered'
            check('individual recovery reconciles durable batch counts and preserves another completed item')

            undo_source = originals[:2]
            cancel_paths = [dest/('cancel-undo-'+path.name) for path in undo_source]
            cancel_id = enqueue([item(p, target) for p, target in zip(undo_source, cancel_paths)])
            command('run_batch', target_id=cancel_id)
            stopped = stop_after_rename('undo_batch', cancel_id)
            stopped[0].stdin.write(b'{"command":"cancel"}\n')
            stopped[0].stdin.flush()
            stopped[0].send_signal(signal.SIGCONT)
            cancelled = batch(finish(stopped), cancel_id)
            assert cancelled['counts'] == {'completed': 1, 'undone': 1} and 'Undo cancelled' in cancelled['message']
            assert cancel_paths[0].exists() and not cancel_paths[1].exists()
            check('batch Undo cancellation finishes the active mutation and preserves the next original output')

            crash_paths = [dest/('crash-undo-'+path.name) for path in undo_source]
            crash_id = enqueue([item(p, target) for p, target in zip(undo_source, crash_paths)])
            command('run_batch', target_id=crash_id)
            crash_item = rows(crash_id)[1][0]
            stopped = stop_after_rename('undo_batch', crash_id)
            stopped[0].kill()
            assert stopped[0].wait(timeout=5) == -signal.SIGKILL
            result['batch_undo_interruption'] = dict(request=stopped[1], item=crash_item)
            assert crash_paths[0].exists() and not crash_paths[1].exists()
            interrupted = batch(command('history'), crash_id)
            assert interrupted['state'] == 'needs_attention' and interrupted['counts'] == {'completed': 1, 'needs_attention': 1}
            assert not interrupted['can_undo_completed']
            refused = command('undo_batch', target_id=crash_id)
            assert any('Finish or recover' in e.get('message', '') for e in refused) and crash_paths[0].exists()
            recovery = command('inspect_recovery', target_id=crash_item)
            plan = next(e['plan'] for e in recovery if e.get('event') == 'recovery_plan')
            assert plan['can_apply'], plan
            command('recover', target_id=crash_item, receipt=plan['receipt'])
            assert all(path.exists() for path in crash_paths)
            complete = batch(command('undo_batch', target_id=crash_id), crash_id)
            assert complete['counts'] == {'undone': 2} and not any(path.exists() for path in crash_paths)
            check('a real interruption during batch Undo blocks further mutations until the affected item is recovered')

            if args.new_folder:
                folder_parent = base/'new-folders'
                folder_parent.mkdir()

                def creation(name):
                    return enqueue([dict(name=name, folder=str(folder_parent), folder_identity=identity(folder_parent))],
                                   'mkdir')

                folder_parent.chmod(0o2775)
                acl_entries = [(1, 7, 0xffffffff), (2, 5, 65534), (4, 5, 0xffffffff),
                               (16, 5, 0xffffffff), (32, 0, 0xffffffff)]
                default_acl = struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *entry) for entry in acl_entries)
                os.setxattr(folder_parent, 'system.posix_acl_default', default_acl)
                direct = folder_parent/'direct'
                direct.mkdir()
                created = folder_parent/'queued'
                create_id = creation(created.name)
                assert not created.exists() and rows(create_id)[0][3] == 'queued'
                assert batch(command('run_batch', target_id=create_id), create_id)['counts'] == {'completed': 1}
                assert (created.stat().st_mode, created.stat().st_gid) == (direct.stat().st_mode, direct.stat().st_gid)
                for attribute in ('system.posix_acl_default', 'system.posix_acl_access'):
                    assert os.getxattr(created, attribute) == os.getxattr(direct, attribute)
                undone = batch(command('undo_batch', target_id=create_id), create_id)
                assert undone['counts'] == {'undone': 1} and not created.exists() and direct.is_dir()
                check('queued folder creation inherits mode, group and POSIX ACL like mkdir and supports batch Undo')

                late = folder_parent/'late conflict'
                late_id = creation(late.name)
                collision = f"""import os
import sys
sys.path.insert(0, {str(WORKER.parent)!r})
import task_worker as w
original = w.rename_new
def collide(source, target, *, directory_fd):
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory_fd)
    with os.fdopen(fd, 'wb') as other:
        other.write(b'arrived before rename')
    original(source, target, directory_fd=directory_fd)
w.rename_new = collide
raise SystemExit(w.main())
"""
                events = finish(start(dict(operation='run_batch', target_id=late_id), collision))
                assert batch(events, late_id)['counts'] == {'failed': 1}
                receipt = next(event['task'] for event in reversed(events) if event.get('event') == 'task')
                assert receipt['stage_removed'] and not receipt['mutations'] and 'already exists' in receipt['message']
                assert late.read_bytes() == b'arrived before rename' and not list(folder_parent.glob('.luma-task-*'))
                check('an item created at the final mkdir rename is preserved and the private stage is removed')

                stale_id = creation('stale')
                old_parent = folder_parent.with_name('displaced parent')
                folder_parent.rename(old_parent)
                folder_parent.mkdir()
                assert batch(command('run_batch', target_id=stale_id), stale_id)['counts'] == {'failed': 1}
                assert not (folder_parent/'stale').exists() and not (old_parent/'stale').exists()
                check('queued creation rejects a replaced parent at execution')

                interrupted_path = folder_parent/'interrupted creation'
                interrupted_id = creation(interrupted_path.name)
                stopped = stop_after_rename('run_batch', interrupted_id)
                inode = interrupted_path.stat().st_ino
                stopped[0].kill()
                assert stopped[0].wait(timeout=5) == -signal.SIGKILL
                child_id = rows(interrupted_id)[0][0]
                interrupted = command('history')
                assert batch(interrupted, interrupted_id)['state'] == 'needs_attention'
                assert any(task['id'] == child_id and task['state'] == 'needs_attention'
                           for event in interrupted if event.get('event') == 'history' for task in event['tasks'])
                recovery = command('inspect_recovery', target_id=child_id)
                plan = next(event['plan'] for event in recovery if event.get('event') == 'recovery_plan')
                assert plan['can_apply'] and plan['actions'][0]['kind'] == 'trash_copy'
                command('recover', target_id=child_id, receipt=plan['receipt'])
                receipt_path = Path(env['XDG_STATE_HOME'])/'luma/file-tasks'/(child_id+'.json')
                recovered = json.loads(receipt_path.read_text())
                assert recovered['state'] == 'recovered' and not interrupted_path.exists()
                assert Path(recovered['recovery_saved_0']['path']).stat().st_ino == inode
                assert rows(interrupted_id)[0][3] == 'recovered'
                check('interruption after publishing a directory keeps its inode recoverable through the journal')

                early_id = creation('at prepared intent')
                early_moved = base/'parent at prepared intent'
                replace_parent_before_publish = f"""import os, sys
sys.path.insert(0, {str(WORKER.parent)!r})
import task_worker as w
original = w.Task.update
displaced = False
def update(self, state=None, **options):
    global displaced
    original(self, state, **options)
    steps = self.value['mutations']
    if not displaced and self.value['state'] == 'committing' and steps and steps[-1]['state'] == 'prepared':
        displaced = True
        os.rename({str(folder_parent)!r}, {str(early_moved)!r})
        os.mkdir({str(folder_parent)!r})
w.Task.update = update
raise SystemExit(w.main())
"""
                events = finish(start(dict(operation='run_batch', target_id=early_id), replace_parent_before_publish))
                receipt = next(event['task'] for event in reversed(events) if event.get('event') == 'task')
                assert batch(events, early_id)['counts'] == {'failed': 1} and 'parent folder changed' in receipt['message']
                assert receipt['stage_removed'] and not receipt['mutations'] and not list(early_moved.glob('.luma-task-*'))
                assert list(folder_parent.iterdir()) == [] and not (early_moved/'at prepared intent').exists()
                folder_parent.rmdir()
                early_moved.rename(folder_parent)
                check('replacing the parent after the intent prevents New Folder publication and cleans the moved stage')

                final_id = creation('at final rename')
                moved = base/'parent at final rename'
                rename_parent = f"""import os
import sys
sys.path.insert(0, {str(WORKER.parent)!r})
import task_worker as w
original = w.rename_new
def relocate(source, target, *, directory_fd):
    os.rename({str(folder_parent)!r}, {str(moved)!r})
    os.mkdir({str(folder_parent)!r})
    original(source, target, directory_fd=directory_fd)
w.rename_new = relocate
raise SystemExit(w.main())
"""
                events = finish(start(dict(operation='run_batch', target_id=final_id), rename_parent))
                assert batch(events, final_id)['counts'] == {'needs_attention': 1}
                published = moved/'at final rename'
                assert list(folder_parent.iterdir()) == [] and published.is_dir()
                receipt = next(event['task'] for event in reversed(events) if event.get('event') == 'task')
                assert not receipt['undo_available'] and receipt['mutations'][0]['state'] == 'prepared'
                assert receipt['stage_removed'] and not list(moved.glob('.luma-task-*'))
                check('renaming the open parent at publication cannot create anything in its replacement')

                child_id = rows(final_id)[0][0]
                recovery = command('inspect_recovery', target_id=child_id)
                plan = next(event['plan'] for event in recovery if event.get('event') == 'recovery_plan')
                assert plan['can_apply'] and plan['actions'][0]['source'] == str(published), plan
                inode = published.stat()
                child = published/'added.txt'
                child.write_text('work after creation')
                refused = command('recover', target_id=child_id, receipt=plan['receipt'])
                assert any(event['event'] == 'error' for event in refused) and child.read_text() == 'work after creation'
                check('New Folder recovery refuses a directory populated after review')
                child.unlink()
                os.utime(published, ns=(inode.st_atime_ns, inode.st_mtime_ns))
                recovery = command('inspect_recovery', target_id=child_id)
                plan = next(event['plan'] for event in recovery if event.get('event') == 'recovery_plan')
                assert plan['can_apply']
                command('recover', target_id=child_id, receipt=plan['receipt'])
                receipt_path = Path(env['XDG_STATE_HOME'])/'luma/file-tasks'/(child_id+'.json')
                recovered = json.loads(receipt_path.read_text())
                assert recovered['state'] == 'recovered' and not published.exists() and not list(folder_parent.iterdir())
                assert Path(recovered['recovery_saved_0']['path']).stat().st_ino == inode.st_ino
                assert rows(final_id)[0][3] == 'recovered'
                check('New Folder recovery finds the relocated directory and keeps its original inode in Trash')
            if worker == WORKER:
                source, copy, renamed = base/'original', dest/'copy.txt', dest/'renamed.txt'
                source.write_text('original contents')
                copy_batch = enqueue([item(source, copy)])
                command('run_batch', target_id=copy_batch)
                inode = copy.stat().st_ino
                rename_batch = enqueue([item(copy, renamed)], operation='rename')
                command('run_batch', target_id=rename_batch)
                assert renamed.stat().st_ino == inode

                def toggle(batch_id, token=None):
                    task_id = rows(batch_id)[0][0]
                    if token:
                        events = command('redo_latest', target_id=task_id, redo_token=token)
                    else:
                        events = command('undo_latest', target_id=task_id)
                    state = 'completed' if token else 'undone'
                    assert batch(events, batch_id)['counts'] == {state: 1}
                    assert rows(batch_id)[0][3] == state
                    head = next(e['tasks'][0] for e in events if e['event'] == 'history')
                    assert head['id'] == task_id and head['state'] == state
                    return head.get('redo_token')

                rename_token = toggle(rename_batch)
                copy_token = toggle(copy_batch)
                assert not copy.exists() and not renamed.exists()
                toggle(copy_batch, copy_token)
                assert copy.stat().st_ino == inode
                toggle(rename_batch, rename_token)
                assert renamed.stat().st_ino == inode and not copy.exists()
                assert renamed.read_bytes() == source.read_bytes()
                check('undo and redo across copy and rename keep queue counts, item IDs and the copied inode in sync')
                token = toggle(rename_batch)
                newer = enqueue([item(source, dest/'newer.txt')])
                command('run_batch', target_id=newer)
                stale = command('redo_latest', target_id=rows(rename_batch)[0][0], redo_token=token)
                assert any('Task history changed' in event.get('message', '') for event in stale)
                assert copy.stat().st_ino == inode and not renamed.exists()
                check('a new file operation invalidates an older redo in a separate worker')
                parent = base/'redo-parent'
                parent.mkdir()
                created = parent/'New Folder'
                folder_batch = enqueue([dict(name=created.name, folder=str(parent),
                                             folder_identity=identity(parent))], 'mkdir')
                command('run_batch', target_id=folder_batch)
                inode = created.stat().st_ino
                token = toggle(folder_batch)
                saved = parent.rename(base/'renamed-parent')
                parent.mkdir()
                rejected = command('redo_latest', target_id=rows(folder_batch)[0][0], redo_token=token)
                assert any(event['event'] == 'error' for event in rejected)
                assert not list(parent.iterdir()) and not list(saved.iterdir())
                parent.rmdir()
                saved.rename(parent)
                toggle(folder_batch, token)
                assert created.is_dir() and created.stat().st_ino == inode
                check('New Folder redo refuses a different parent and restores the same directory after retry')
                moved = dest/'Moved Folder'
                move_batch = enqueue([item(created, moved)], operation='move')
                command('run_batch', target_id=move_batch)
                token = toggle(move_batch)
                assert created.is_dir() and not moved.exists()
                toggle(move_batch, token)
                assert not created.exists() and moved.stat().st_ino == inode
                check('Move redo preserves the folder across directories on one volume')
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
