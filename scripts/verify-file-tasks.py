#!/usr/bin/env python3
"""Actual file worker operations against disposable files; no desktop or GPU claim."""
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.parse
import uuid

ROOT=Path(__file__).resolve().parents[1]
WORKER=ROOT/'files/task_worker.py'
USER_ATTRIBUTE='user.luma.fixture'
ATTRIBUTE_VALUE=b'original\0\xff comment'
ACCESS_ACL='system.posix_acl_access'
DEFAULT_ACL='system.posix_acl_default'


def named_acl(user_permissions):
    # Linux POSIX ACL xattr layout: version, then tag, permissions and ID per entry.
    entries=[(1,6,0xffffffff),(2,user_permissions,65534),(4,0,0xffffffff),
             (16,4,0xffffffff),(32,0,0xffffffff)]
    return struct.pack('<I',2)+b''.join(struct.pack('<HHI',*entry) for entry in entries)


def main():
    run=ROOT/'.local/verification'/f'file-tasks-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True)
    result=dict(scope=__doc__,checks=[],source_sha256=hashlib.sha256(WORKER.read_bytes()).hexdigest(),
                recovery_sha256=hashlib.sha256((ROOT/'files/recovery.py').read_bytes()).hexdigest())
    children=[]
    libc=ctypes.CDLL(None,use_errno=True)
    assert libc.prctl(36,1,0,0,0)==0, 'Linux child subreaper unavailable'
    with tempfile.TemporaryDirectory(dir=run,prefix='fixture-') as temporary:
        base=Path(temporary);data=base/'data';data.mkdir();state=base/'state';state.mkdir()
        env=dict(os.environ,XDG_DATA_HOME=str(data),XDG_STATE_HOME=str(state))
        def start(request,code=None,worker=WORKER):
            command=[sys.executable,str(worker)] if code is None else [sys.executable,'-c',code]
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
        def undo_latest(task):
            undone, _, events = operate('undo_latest', target_id=task['id'])
            assert undone and undone['state'] == 'undone' and undone.get('redo_token'), events
            return undone

        def redo_request(task):
            return dict(operation='redo_latest', target_id=task['id'], redo_token=task['redo_token'])

        def redo(task, *, refused=False):
            events = finish(start(redo_request(task)))
            history = next(e['tasks'] for e in events if e['event'] == 'history')
            receipt = next(t for t in history if t['id'] == task['id'])
            assert any(e['event'] == 'error' for e in events) == refused, events
            if refused:
                assert receipt['state'] == 'undone' and not receipt['undo_available'], receipt
            else:
                assert receipt['state'] == 'completed' and receipt['undo_available'], receipt
                assert len(receipt['mutations']) == (2 if task.get('replaced') else 1)
                assert all(step['state'] == 'applied' for step in receipt['mutations'])
            return receipt

        def occupy_before_rename(request, destination, choice=None, *, any_child=False):
            code = f'''import os, sys
from pathlib import Path
sys.path.insert(0, {str(WORKER.parent)!r})
import task_worker as w
original = w.rename_new
def rename(source, target, **options):
    path = Path(target)
    if not path.is_absolute():
        fd = options.get('target_directory_fd', options.get('directory_fd', -100))
        path = Path(os.readlink('/proc/self/fd/' + str(fd))) / path
    expected = Path({str(destination)!r})
    competing = path.parent == expected if {any_child!r} else path == expected
    if competing:
        with path.open('xb') as intruder:
            intruder.write(b'other writer')
    return original(source, target, **options)
w.rename_new = rename
raise SystemExit(w.main())
'''
            events = finish(start(request, code), choice)
            return [event['task'] for event in events if event.get('event') == 'task'][-1], events

        def replace_after_rename(operation, source, target, displaced, boundary):
            code = f'''import os, shutil, sys
from pathlib import Path
sys.path.insert(0, {str(WORKER.parent)!r})
import task_worker as w
expected, displaced = Path({str(target)!r}), Path({str(displaced)!r})
def replace_target():
    duplicate = expected.with_name(expected.name+'.replacement')
    shutil.copy2(expected, duplicate)
    os.rename(expected, displaced)
    os.rename(duplicate, expected)
real_rename, real_mutate, real_update = w.rename_new, w.Task.mutate, w.Task.update
def rename(source, target, **options):
    result = real_rename(source, target, **options)
    path = Path(target)
    if not path.is_absolute():
        fd = options.get('target_directory_fd', options.get('directory_fd', -100))
        path = Path(os.readlink('/proc/self/fd/' + str(fd))) / path
    if path == expected:
        replace_target()
    return result
def mutate(self, source, target, *args, **kwargs):
    result = real_mutate(self, source, target, *args, **kwargs)
    if Path(target) == expected:
        replace_target()
    return result
def update(self, state=None, **values):
    result = real_update(self, state, **values)
    if values.get('published') and Path(self.value['destination']) == expected:
        replace_target()
    return result
if {boundary!r} == 'syscall':
    w.rename_new = rename
elif {boundary!r} == 'mutation':
    w.Task.mutate = mutate
else:
    w.Task.update = update
raise SystemExit(w.main())
'''
            events = finish(start(dict(operation=operation, source=str(source), destination=str(target)), code))
            return [event['task'] for event in events if event.get('event') == 'task'][-1]

        def edit_during_undo(task, target, displaced=None, *, after_intent=False):
            code = f'''import os, shutil, sys
from pathlib import Path
sys.path.insert(0, {str(WORKER.parent)!r})
import task_worker as w
target = Path({str(target)!r})
displaced = {str(displaced) if displaced is not None else None!r}
real_update = w.Task.update
edited = False
def update(self, state=None, **values):
    global edited
    result = real_update(self, state, **values)
    if edited or self.value['state'] != 'undoing':
        return result
    steps = self.value['mutations']
    if {after_intent!r}:
        ready = len(steps) > self.value['undo_start'] and steps[-1]['state'] == 'prepared'
    else:
        ready = state == 'undoing'
    if ready:
        edited = True
        if displaced is None:
            target.write_bytes(b'edited during Undo')
        else:
            duplicate = target.with_name(target.name+'.replacement')
            shutil.copy2(target, duplicate)
            os.rename(target, displaced)
            os.rename(duplicate, target)
    return result
w.Task.update = update
raise SystemExit(w.main())
'''
            return finish(start(dict(operation='undo', target_id=task['id']), code))

        def replace_destination_folder(operation, after_check=False, *, replace=False):
            case = base / f'parent-change-{operation}-{after_check}'
            case.mkdir()
            parent, retained, source = (case/name for name in ('target', 'retained', 'source.txt'))
            parent.mkdir()
            if operation == 'rename':
                source = parent/source.name
            source.write_text('original')
            original_inode = source.stat().st_ino
            target = parent/'result.txt'
            if replace:
                target.write_text('old destination')
                replaced_inode = target.stat().st_ino
            code = f'''import sys
from pathlib import Path
sys.path.insert(0, {str(WORKER.parent)!r})
import task_worker as w
parent, retained = Path({str(parent)!r}), Path({str(retained)!r})
def replace_parent():
    parent.rename(retained)
    parent.mkdir()
    (parent/'other.txt').write_text('unchanged')
    if {operation == 'rename'!r}:
        (parent/'source.txt').write_text('different source')
real_update, real_rename = w.Task.update, w.rename_new
def update(self, state=None, **values):
    real_update(self, state, **values)
    steps = self.value['mutations']
    if self.value['state'] == 'committing' and steps and not retained.exists():
        assert steps[-1]['state'] == 'prepared'
        replace_parent()
def rename(source, target, **options):
    if Path(target).name == 'result.txt':
        replace_parent()
    real_rename(source, target, **options)
if {after_check!r}:
    w.rename_new = rename
else:
    w.Task.update = update
raise SystemExit(w.main())
'''
            events = finish(start(dict(operation=operation, source=str(source), destination=str(target)), code),
                            choice='replace' if replace else None)
            receipt = [event['task'] for event in events if event.get('event') == 'task'][-1]
            witnesses = {'other.txt': 'unchanged'}
            if operation == 'rename':
                witnesses['source.txt'] = 'different source'
            assert {path.name: path.read_text() for path in parent.iterdir()} == witnesses
            assert not receipt['undo_available'] and not list(retained.glob('.luma-task-*'))
            if after_check:
                assert receipt['state'] == 'needs_attention' and receipt['mutations'][-1]['state'] == 'prepared'
                published = retained/target.name
                assert published.read_text() == 'original'
                if operation != 'copy':
                    assert published.stat().st_ino == original_inode
                if operation == 'move':
                    assert not source.exists()
                published_inode = published.stat().st_ino
                task_id = receipt['id']

                def review():
                    _, _, events = operate('inspect_recovery', target_id=task_id)
                    return next(event['plan'] for event in events if event['event'] == 'recovery_plan')

                plan = review()
                assert plan['can_apply'] and plan['actions'][0]['source'] == str(published), plan
                if operation == 'move':
                    # The approved plan cannot run against a renamed-away directory.
                    elsewhere = case/'moved again'
                    retained.rename(elsewhere)
                    retained.mkdir()
                    _, _, events = operate('recover', target_id=task_id, receipt=plan['receipt'])
                    assert any(event['event'] == 'error' for event in events)
                    assert not source.exists() and not published.exists()
                    assert (elsewhere/target.name).stat().st_ino == published_inode
                    retained.rmdir()
                    elsewhere.rename(retained)
                    # A same-content substitute at the recorded name cannot be recovered.
                    parked = retained/'parked.txt'
                    published.rename(parked)
                    shutil.copy2(parked, published)
                    assert not review()['can_apply'] and published.stat().st_ino != published_inode
                    published.unlink()
                    parked.rename(published)
                plan = review()
                assert plan['can_apply'], plan
                recovered, _, _ = operate('recover', target_id=task_id, receipt=plan['receipt'])
                assert recovered['state'] == 'recovered'
                original_result = retained/source.name if operation == 'rename' else source
                assert original_result.stat().st_ino == original_inode and original_result.read_text() == 'original'
                if replace:
                    assert published.stat().st_ino == replaced_inode and published.read_text() == 'old destination'
                    assert Path(recovered['recovery_saved_0']['path']).stat().st_ino == published_inode
                else:
                    assert not published.exists()
                assert {path.name: path.read_text() for path in parent.iterdir()} == witnesses
            else:
                assert receipt['state'] == 'failed' and not receipt['mutations'] and not list(retained.iterdir())
                assert source.read_text() == 'original' and 'destination folder changed' in receipt['message']
                if operation == 'copy':
                    assert receipt['stage_removed']

        def relocate_copy_stage(restore_parent):
            case = base/f'copy-stage-parent-{restore_parent}'
            source, parent, moved = (case/name for name in ('source', 'target', 'moved'))
            source.mkdir(parents=True)
            parent.mkdir()
            original_inode = parent.stat().st_ino
            for name, contents in (('one', b'first file'), ('two', b'second file')):
                (source/name).write_bytes(contents)
            destination = parent/'copy'
            code = f'''import sys
from pathlib import Path
sys.path.insert(0, {str(WORKER.parent)!r})
import task_worker as w
parent, moved = Path({str(parent)!r}), Path({str(moved)!r})
original_stage, original_copy = w.Task.make_stage, w.Task.copy
def make_stage(self, folder):
    stage = original_stage(self, folder)
    parent.rename(moved)
    return stage
def copy(self, source, target, hardlinks):
    original_copy(self, source, target, hardlinks)
    if Path(source) == Path({str(source)!r}):
        assert Path(target).resolve().parent.parent == moved
        if {restore_parent!r}:
            moved.rename(parent)
w.Task.make_stage, w.Task.copy = make_stage, copy
raise SystemExit(w.main())
'''
            request = dict(operation='copy', source=str(source), destination=str(destination))
            receipt = [event['task'] for event in finish(start(request, code)) if event.get('event')=='task'][-1]
            result[f'copy_stage_parent_{restore_parent}'] = dict(
                state=receipt['state'], bytes_done=receipt['bytes_done'], message=receipt.get('message'),
                stage_removed=receipt.get('stage_removed', False))
            assert receipt['bytes_done'] == sum(path.stat().st_size for path in source.iterdir()), receipt
            assert receipt['stage_removed']
            if restore_parent:
                assert receipt['state'] == 'completed' and parent.stat().st_ino == original_inode
                assert receipt['mutations'][-1]['source'] == str(Path(receipt['stage'])/'payload')
                assert set(parent.iterdir()) == {destination}
                assert {p.name: p.read_bytes() for p in destination.iterdir()} == {
                    p.name: p.read_bytes() for p in source.iterdir()}
                assert undo(receipt)['state'] == 'undone' and not list(parent.iterdir())
            else:
                assert receipt['state'] == 'failed' and 'destination folder changed' in receipt['message']
                assert not receipt['mutations'] and not parent.exists()
                assert moved.stat().st_ino == original_inode and not list(moved.iterdir())
            assert (source/'one').read_bytes() == b'first file' and (source/'two').read_bytes() == b'second file'

        def linked_tree(folder):
            (folder/'nested').mkdir(parents=True)
            (folder/'original').write_text('shared bytes')
            os.link(folder/'original',folder/'nested'/'alias')
            shutil.copy2(folder/'original',folder/'independent')
            return folder
        def split_link(folder):
            directory=folder/'nested'
            before=directory.stat()
            detached=base/'detached'
            shutil.copy2(directory/'alias',detached)
            detached.replace(directory/'alias')
            os.utime(directory,ns=(before.st_atime_ns,before.st_mtime_ns))
        def sparse_file(path, size):
            with path.open('wb') as writer:
                writer.seek(2*1024*1024)
                writer.write(b'a'*4096)
                writer.seek(size//2)
                writer.write(b'b'*4096)
                writer.truncate(size)
            return path
        def sparse_layout(path):
            with path.open('rb') as reader:
                fd=reader.fileno()
                first=os.lseek(fd,0,os.SEEK_DATA)
                middle=os.lseek(fd,first,os.SEEK_HOLE)
                second=os.lseek(fd,middle,os.SEEK_DATA)
                end=os.lseek(fd,second,os.SEEK_HOLE)
            info=path.stat()
            return dict(size=info.st_size,blocks=info.st_blocks,data=[[first,middle],[second,end]])
        def edit_sparse_gap(path, data):
            info = path.stat()
            with path.open('r+b') as output:
                output.seek(3 * 1024**3 + 137)
                output.write(data)
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        def edit_during_copy(operation, source, target, boundary='staged'):
            ready=base/('copy-edit-'+uuid.uuid4().hex)
            code=f'''import os,signal,sys
from pathlib import Path
sys.path.insert(0,{str(WORKER.parent)!r})
import task_worker as w
real_copy=w.Task.copy
real_update=w.Task.update
real_fingerprints=w.tree_fingerprints
def hold():
    Path({str(ready)!r}).write_text('paused')
    os.kill(os.getpid(),signal.SIGSTOP)
def copy(self,source,target,*args):
    real_copy(self,source,target,*args)
    if Path(target)==self.stage_location(self.stage)/'payload':hold()
def update(self,state=None,**values):
    real_update(self,state,**values)
    if values.get('published'):hold()
def fingerprints(path,channel=None,**kwargs):
    result=real_fingerprints(path,channel,**kwargs)
    if Path(path)==Path({str(source)!r}):hold()
    return result
if {boundary!r}=='published':w.Task.update=update
elif {boundary!r}=='before_trash':w.tree_fingerprints=fingerprints
else:w.Task.copy=copy
raise SystemExit(w.main())
'''
            job=start(dict(operation=operation,source=str(source),destination=str(target)),code)
            deadline=time.monotonic()+10
            while not ready.exists():
                assert time.monotonic()<deadline and job[0].poll() is None
                if select.select([job[0].stdout],[],[],.05)[0]:message(job,2)
            waited, status = os.waitpid(job[0].pid, os.WUNTRACED)
            assert waited==job[0].pid and os.WIFSTOPPED(status)
            before=source.stat()
            (source/'nested'/'child').write_text('edited while copying')
            assert source.stat().st_ctime_ns==before.st_ctime_ns
            os.kill(job[0].pid,signal.SIGCONT)
            events=finish(job)
            return [event['task'] for event in events if event.get('event')=='task'][-1]
        try:
            relocate_copy_stage(True)
            check('Copy stages in the opened folder and completes when the original path returns')
            relocate_copy_stage(False)
            check('Copy cleans up its relocated stage when the original destination stays moved')
            for operation in ('move', 'copy'):
                replace_destination_folder(operation)
                check(f'{operation} rejects a replaced destination folder after recording intent')
            replace_destination_folder('move', after_check=True)
            check('recovery moves the verified publication back and refuses a moved-again folder or same-content substitute')
            replace_destination_folder('copy', after_check=True, replace=True)
            check('recovery keeps the relocated Copy in Trash and restores the replaced inode to the relocated folder')
            replace_destination_folder('rename', after_check=True)
            check('Rename and its recovery use the original directory even when the replacement contains the same source name')
            for after_intent in (False, True):
                label = 'intent' if after_intent else 'review'
                original, output, displaced = (base/f'undo-{label}-{suffix}' for suffix in ('source', 'output', 'displaced'))
                original.write_bytes(b'undo preserves this content')
                original_inode = original.stat().st_ino
                task, _, _ = operate('rename', original, output)
                assert task['state'] == 'completed'
                events = edit_during_undo(task, output, displaced, after_intent=after_intent)
                latest = json.loads((state/'luma/file-tasks'/(task['id']+'.json')).read_text())
                observation = dict(state=latest['state'], output_exists=output.exists(),
                                   original_exists=original.exists(), undo_error=any(e['event']=='error' for e in events))
                result[f'undo_source_after_{label}'] = observation
                assert observation['undo_error'] and observation['output_exists'] and not observation['original_exists'], observation
                assert displaced.stat().st_ino == original_inode != output.stat().st_ino
                assert latest['state'] == 'completed' and latest['mutations'] == task['mutations']
                check('Undo keeps a same-content replacement at its own path after '+label)

            original, output = base/'undo-tree', base/'undo-tree-output'
            original.mkdir()
            (original/'child').write_bytes(b'original content')
            task, _, _ = operate('copy', original, output)
            root_identity = output.stat()
            events = edit_during_undo(task, output/'child')
            assert any(event['event'] == 'error' for event in events)
            assert output.stat().st_ctime_ns == root_identity.st_ctime_ns
            assert (output/'child').read_bytes() == b'edited during Undo'
            check('Undo keeps a descendant edit after review even with unchanged root identity')

            for operation, boundary in (('rename', 'syscall'), ('copy', 'mutation')):
                original = base/f'original-{operation}'
                original.write_bytes(b'a different inode can have identical contents')
                target, displaced = (base/f'{operation}-{name}' for name in ('target', 'displaced'))
                task = replace_after_rename(operation, original, target, displaced, boundary)
                target_inode, original_inode = target.stat().st_ino, displaced.stat().st_ino
                _, _, events = operate('undo', target_id=task['id'])
                observation = dict(state=task['state'], recorded=task.get('output_identity'),
                                   published_inode=original_inode, replacement_inode=target_inode,
                                   target_remains=target.exists(), undo_accepted=not any(e['event'] == 'error' for e in events))
                result[f'replacement_after_{boundary}'] = observation
                assert not observation['undo_accepted'] and target.stat().st_ino == target_inode, observation
                assert displaced.stat().st_ino == original_inode and original_inode != target_inode
                if boundary == 'syscall':
                    assert task['state'] == 'needs_attention' and not task['undo_available'], task
                    assert task['mutations'][-1]['state'] == 'prepared' and not original.exists()
                    check('a replaced rename result cannot become the task output or be moved by Undo')
                else:
                    assert task['state'] == 'completed' and task['output_identity']['ino'] == original_inode, task
                    assert original.exists()
                    check('a Copy receipt keeps the verified publication identity even after the name is reused')
            source=base/'源 file.txt';source.write_text('original\n')
            target=base/'copy.txt'
            task,req,_=operate('copy',source,target)
            assert task['state']=='completed' and source.read_bytes()==target.read_bytes()
            assert undo(task)['state']=='undone' and not target.exists() and source.exists()
            check('copy and undo preserve original and retain output in private Trash')
            occupied = base/'appears-before-publish.txt'
            request = dict(operation='copy', source=str(source), destination=str(occupied))
            rejected, _ = occupy_before_rename(request, occupied)
            assert rejected['state'] == 'failed', rejected
            assert not rejected['mutations'] and rejected['stage_removed']
            assert occupied.read_bytes() == b'other writer' and source.read_bytes() == b'original\n'
            check('a rejected no-replace Copy cleans its stage and leaves a retryable failure')
            before = occupied.stat().st_ino
            rejected, _ = occupy_before_rename(request, occupied, 'replace')
            assert rejected['state'] == 'needs_attention'
            assert [step['state'] for step in rejected['mutations']] == ['applied']
            backup = Path(rejected['replaced']['path'])
            assert backup.stat().st_ino == before and occupied.stat().st_ino != before
            assert backup.read_bytes() == b'other writer'
            assert occupied.read_bytes() == b'other writer' and source.read_bytes() == b'original\n'
            partial_replacement = rejected
            check('a rejected publication after moving the replaced item retains the applied Trash receipt')
            rejected, _ = occupy_before_rename(dict(operation='trash', source=str(source)),
                                               data/'Trash/files', any_child=True)
            assert rejected['state'] == 'failed' and not rejected['mutations']
            assert not Path(rejected['trash']['info']).exists()
            assert Path(rejected['trash']['path']).read_bytes() == b'other writer'
            assert source.read_bytes() == b'original\n'
            check('a collision inside Trash removes the unpublished metadata and preserves both files')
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
            incoming, replaced = base/'incoming-tree', base/'replaced-tree'
            incoming.mkdir()
            replaced.mkdir()
            (incoming/'child').write_bytes(b'new data')
            (replaced/'child').write_bytes(b'old data')
            task,_,_=operate('copy',incoming,replaced,choice='replace')
            backup = Path(task['replaced']['path'])
            child = backup/'child'
            before = child.stat()
            child.write_bytes(b'new edit')
            os.utime(child, ns=(before.st_atime_ns, before.st_mtime_ns))
            assert backup.stat().st_ctime_ns == task['replaced']['identity']['ctime']
            journal = state/'luma/file-tasks'/(task['id']+'.json')
            receipt = journal.read_bytes()
            _,_,events=operate('undo',target_id=task['id'])
            assert any(event.get('event')=='error' for event in events), 'Undo accepted the modified backup'
            assert journal.read_bytes() == receipt
            assert (replaced/'child').read_bytes() == b'new data' and child.read_bytes() == b'new edit'
            child.write_bytes(b'old data')
            os.utime(child, ns=(before.st_atime_ns, before.st_mtime_ns))
            assert undo(task)['state'] == 'undone' and (replaced/'child').read_bytes() == b'old data'
            check('Undo rejects a changed descendant of a replaced folder in Trash, then accepts its restored contents')
            task,_,_=operate('copy',source,target,choice='keep_both')
            assert Path(task['destination']).name=='copy (2).txt' and target.read_text()=='old destination'
            check('keep both publishes a distinct name without overwriting conflict')
            limit = os.pathconf(base, 'PC_NAME_MAX')
            prefix = '界' * ((limit - len('.txt')) // 3)
            name = prefix + 'a' * ((limit - len('.txt')) % 3) + '.txt'
            long_target = base/name
            long_target.write_text('original long-name destination')
            alternate_prefix = '界' * ((limit - len(' (2).txt')) // 3)
            occupied = base/f'{alternate_prefix} (2).txt'
            occupied.write_text('reserved alternate')
            alternate = base/f'{alternate_prefix} (3).txt'
            task,_,_=operate('copy',source,long_target,choice='keep_both')
            assert task['state'] == 'completed', task.get('message')
            assert Path(task['destination']) == alternate
            assert alternate.read_bytes() == source.read_bytes()
            assert undo(task)['state'] == 'undone' and not alternate.exists()
            assert long_target.read_text() == 'original long-name destination'
            assert occupied.read_text() == 'reserved alternate'
            check('Keep both fits a numbered UTF-8 name in the destination limit and skips an occupied alternate')
            task,_,_=operate('copy',source,target,choice='skip')
            assert task['state']=='skipped' and target.read_text()=='old destination'
            check('skip leaves both conflict items unchanged')
            for operation in ('copy', 'move', 'rename'):
                ancestor = base/f'Ancestor {operation}'
                folder = ancestor/'nested'
                folder.mkdir(parents=True)
                child = folder/'source.txt'
                child.write_text('original source')
                sibling = ancestor/'sibling.txt'
                sibling.write_text('unrelated sibling')
                alias = base/f'Alias {operation}'
                alias.symlink_to(folder, target_is_directory=True)
                before = [(path.stat().st_ino, path.read_bytes()) for path in (child, sibling)]
                trash = sorted((data/'Trash/files').iterdir())
                task, _, events = operate(operation, alias/child.name, ancestor, choice='replace')
                result[f'ancestor_{operation}'] = dict(state=task['state'], source_retained=child.exists(),
                                                       ancestor_is_directory=ancestor.is_dir())
                assert task['state'] == 'failed' and not task['mutations'], result[f'ancestor_{operation}']
                conflict = next(event['task']['conflict'] for event in events
                                if event.get('task', {}).get('state') == 'waiting_conflict')
                assert conflict['can_replace'] is False
                assert [(path.stat().st_ino, path.read_bytes()) for path in (child, sibling)] == before
                assert sorted((data/'Trash/files').iterdir()) == trash
                check(f'{operation} refuses Replace for an ancestor and keeps the original tree')
            task, _, _ = operate('copy', child, ancestor, choice='keep_both')
            duplicate = ancestor.with_name(f'{ancestor.name} (2)')
            assert task['state'] == 'completed' and duplicate.read_text() == child.read_text()
            assert undo(task)['state'] == 'undone' and not duplicate.exists()
            task, _, _ = operate('move', child, ancestor, choice='skip')
            assert task['state'] == 'skipped' and child.read_text() == 'original source'
            check('Keep both and Skip remain available when an ancestor conflicts')
            target_alias = base/'Replaceable alias'
            target_alias.symlink_to(ancestor, target_is_directory=True)
            task, _, _ = operate('copy', child, target_alias, choice='replace')
            assert task['state'] == 'completed' and not target_alias.is_symlink()
            assert target_alias.read_text() == child.read_text() and ancestor.is_dir()
            assert undo(task)['state'] == 'undone' and target_alias.is_symlink()
            check('replacing an outside alias to the source ancestor preserves the real tree and supports Undo')
            tree=base/'tree';tree.mkdir();(tree/'child').write_text('nested');(tree/'link').symlink_to('../absent')
            treecopy=base/'treecopy'
            task,_,_=operate('copy',tree,treecopy)
            assert task['state']=='completed' and (treecopy/'child').read_text()=='nested' and os.readlink(treecopy/'link')=='../absent'
            assert undo(task)['state']=='undone' and not treecopy.exists()
            check('recursive directory and broken symlink copy plus undo')
            annotated=base/'annotated';annotated.mkdir()
            child=annotated/'child';child.write_text('retained permissions')
            os.setxattr(annotated,USER_ATTRIBUTE,b'folder comment')
            os.setxattr(annotated,DEFAULT_ACL,named_acl(4))
            os.setxattr(child,USER_ATTRIBUTE,ATTRIBUTE_VALUE)
            os.setxattr(child,ACCESS_ACL,named_acl(4))
            annotated_copy=base/'annotated-copy';copied_child=annotated_copy/'child'
            task,_,_=operate('copy',annotated,annotated_copy)
            assert task['state']=='completed'
            for original,copied,names in ((annotated,annotated_copy,(USER_ATTRIBUTE,DEFAULT_ACL)),
                                          (child,copied_child,(USER_ATTRIBUTE,ACCESS_ACL))):
                assert all(os.getxattr(original,name)==os.getxattr(copied,name) for name in names)
            check('recursive copy retains binary user attributes and exact access and default POSIX ACLs')
            os.setxattr(copied_child,USER_ATTRIBUTE,b'later comment')
            _,_,events=operate('undo',target_id=task['id'])
            assert any(e.get('event')=='error' for e in events)
            assert os.getxattr(copied_child,USER_ATTRIBUTE)==b'later comment'
            os.setxattr(copied_child,USER_ATTRIBUTE,ATTRIBUTE_VALUE)
            assert undo(task)['state']=='undone'
            check('Undo preserves a later descendant user attribute edit and works when it is restored')

            acl_parent=base/'inherited-acl';acl_parent.mkdir()
            os.setxattr(acl_parent,DEFAULT_ACL,named_acl(4))
            acl_copy=acl_parent/'without-acl'
            task,_,_=operate('copy',tree,acl_copy)
            assert task['state']=='completed'
            assert ACCESS_ACL not in os.listxattr(acl_copy) and DEFAULT_ACL not in os.listxattr(acl_copy)
            assert ACCESS_ACL not in os.listxattr(acl_copy/'child')
            check('a successful directory copy removes ACLs inherited only through staging')
            live_source=base/'live-source';(live_source/'nested').mkdir(parents=True)
            live_child=live_source/'nested'/'child';live_child.write_text('snapshot')
            live_target=base/'live-target'
            task=edit_during_copy('copy',live_source,live_target)
            assert task['state']=='failed' and task['stage_removed'] and not task['mutations']
            assert not live_target.exists() and live_child.read_text()=='edited while copying'
            check('a descendant edit after staging prevents Copy from publishing a stale tree')
            links=linked_tree(base/'links');linked_copy=base/'links-copy'
            os.link(links/'original',base/'outside-link')
            task,_,_=operate('copy',links,linked_copy)
            assert task['state']=='completed' and task['bytes_done']==task['bytes_total']==3*len('shared bytes')
            assert (linked_copy/'original').samefile(linked_copy/'nested'/'alias')
            assert not (linked_copy/'original').samefile(links/'original')
            assert not (linked_copy/'original').samefile(linked_copy/'independent')
            assert (linked_copy/'original').stat().st_nlink==2 and (links/'original').stat().st_nlink==3
            undone=undo(task)
            assert undone['state']=='undone' and not linked_copy.exists()
            kept=Path(undone['undo_trash']['path'])
            assert (kept/'original').samefile(kept/'nested'/'alias') and (links/'original').samefile(base/'outside-link')
            check('recursive copy and Undo keep internal hard links, independent equal files and separate source inodes')
            task,_,_=operate('copy',links,linked_copy)
            split_link(linked_copy)
            _,_,events=operate('undo',target_id=task['id'])
            assert any(e.get('event')=='error' for e in events) and (linked_copy/'nested'/'alias').read_text()=='shared bytes'
            assert not (linked_copy/'original').samefile(linked_copy/'nested'/'alias')
            check('Undo keeps a copy whose hard link was replaced by an independent file with matching bytes and metadata')
            sparse_size=24*1024*1024
            sparse=sparse_file(base/'sparse.bin',sparse_size)
            sparse_copy=base/'sparse-copy.bin'
            task,_,_=operate('copy',sparse,sparse_copy)
            assert task['state']=='completed' and task['bytes_done']==task['bytes_total']==sparse_size
            assert sparse_copy.read_bytes()==sparse.read_bytes()
            original_layout=sparse_layout(sparse);copy_layout=sparse_layout(sparse_copy)
            result['sparse_copy']=dict(source=original_layout,destination=copy_layout)
            assert 0<copy_layout['blocks']*512<sparse_size//4
            assert copy_layout['data']==original_layout['data']
            assert undo(task)['state']=='undone' and not sparse_copy.exists()
            check('sparse copy retains logical contents and leading, interior and trailing holes')
            empty_sparse=base/'holes-only.bin';empty_copy=base/'holes-copy.bin'
            with empty_sparse.open('wb') as writer:writer.truncate(sparse_size)
            task,_,_=operate('copy',empty_sparse,empty_copy)
            assert task['state']=='completed' and task['bytes_done']==task['bytes_total']==sparse_size
            assert empty_copy.stat().st_size==sparse_size and empty_copy.stat().st_blocks==0
            result['holes_only']=dict(size=empty_copy.stat().st_size,blocks=empty_copy.stat().st_blocks)
            assert undo(task)['state']=='undone' and not empty_copy.exists()
            check('all-hole copy retains logical size, zero allocated data blocks and Undo')
            large_sparse = sparse_file(base/'large-sparse.bin', 8 * 1024**3)
            large_copy = base/'large-sparse-copy.bin'
            started = time.monotonic()
            task, _, _ = operate('copy', large_sparse, large_copy)
            assert task['state'] == 'completed' and task['content_fingerprint'] == 'sha256-file-blocks-v1'
            assert task['bytes_done'] == task['bytes_total'] == large_sparse.stat().st_size
            assert sparse_layout(large_copy) == sparse_layout(large_sparse)
            copy_seconds = time.monotonic() - started
            started = time.monotonic()
            assert undo(task)['state'] == 'undone' and not large_copy.exists()
            result['large_sparse'] = dict(source=sparse_layout(large_sparse), copy_seconds=copy_seconds,
                                          undo_seconds=time.monotonic()-started)
            check('Copy and Undo complete on a sparse 8 GiB file with 8 KiB allocated')
            task, _, _ = operate('copy', large_sparse, large_copy)
            edit_sparse_gap(large_copy, b'edit')
            _, _, events = operate('undo', target_id=task['id'])
            assert any(event.get('event') == 'error' for event in events)
            with large_copy.open('rb') as reader:
                reader.seek(3 * 1024**3 + 137)
                assert reader.read(4) == b'edit'
            large_copy.unlink()
            check('Undo keeps a later nonzero edit inside a hole even when file size and mtime match')
            virtual=Path('/proc/version');virtual_copy=base/'virtual-file'
            assert virtual.stat().st_size==0 and virtual.read_bytes()
            task,_,_=operate('copy',virtual,virtual_copy)
            assert task['state']=='completed' and virtual_copy.read_bytes()==virtual.read_bytes()
            assert undo(task)['state']=='undone'
            check('a readable virtual regular file with stat size zero retains its actual bytes')
            for seek in (os.SEEK_DATA,os.SEEK_HOLE):
                fallback=base/f'no-seek-{seek}.bin'
                unsupported_seek=f'''import os,sys
sys.path.insert(0,{str(WORKER.parent)!r})
import task_worker as w
real_seek=os.lseek
def lseek(fd,offset,whence):
    if whence=={seek}:raise OSError({errno.EINVAL},'extent seeking unavailable')
    return real_seek(fd,offset,whence)
os.lseek=lseek
raise SystemExit(w.main())
'''
                events=finish(start(dict(operation='copy',source=str(sparse),destination=str(fallback)),unsupported_seek))
                task=[event['task'] for event in events if event.get('event')=='task'][-1]
                assert task['state']=='completed' and task['bytes_done']==task['bytes_total']==sparse_size
                assert fallback.read_bytes()==sparse.read_bytes()
                assert undo(task)['state']=='undone'
            check('unsupported SEEK_DATA or SEEK_HOLE falls back to copying all remaining data correctly')
            moved=base/'moved.txt'
            task,_,_=operate('move',source,moved)
            assert task['state']=='completed' and not source.exists() and moved.exists()
            undone, events = occupy_before_rename(dict(operation='undo', target_id=task['id']), source)
            assert any(event.get('event') == 'error' for event in events)
            assert undone == task, undone
            assert moved.read_bytes() == b'original\n' and source.read_bytes() == b'other writer'
            saved = base/'saved-original-path-occupant.txt'
            source.rename(saved)
            check('a rejected Undo leaves its completed receipt and remains available after the occupant is moved aside')
            assert undo(task)['state']=='undone' and source.exists() and not moved.exists()
            assert saved.read_bytes() == b'other writer'
            task,_,_=operate('rename',source,moved)
            assert task['state']=='completed' and undo(task)['state']=='undone'
            check('same filesystem move and rename plus undo')
            task,_,_=operate('trash',source)
            info=Path(task['trash']['info']).read_text()
            assert not source.exists() and '[Trash Info]\n' in info
            assert 'Path='+urllib.parse.quote_from_bytes(os.fsencode(str(source)),safe='/') in info
            assert undo(task)['state']=='undone' and source.read_text()=='original\n'
            check('Trash metadata preserves URL escaped original bytes and restores source')
            task,_,_=operate('trash',source)
            metadata = Path(task['trash']['info'])
            good = metadata.read_bytes()
            altered = good + b'Edited=true\n'
            metadata.write_bytes(altered)
            _,_,events=operate('undo',target_id=task['id'])
            assert any(event.get('event')=='error' for event in events), 'Undo accepted changed Trash metadata'
            assert not source.exists() and Path(task['trash']['path']).read_bytes() == b'original\n'
            assert metadata.read_bytes() == altered
            metadata.unlink()
            os.mkfifo(metadata)
            _,_,events=operate('undo',target_id=task['id'])
            assert any(event.get('event')=='error' for event in events) and not source.exists()
            metadata.unlink()
            metadata.write_bytes(good)
            assert undo(task)['state']=='undone' and source.read_bytes() == b'original\n' and not metadata.exists()
            check('Undo preserves altered Trash metadata and rejects a FIFO in its place without blocking')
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
def pause(source,target,**options):
    original(source,target,**options)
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
                    other=Path(other)
                    origin=base/'cross-raced.txt';origin.write_text('preserve this source')
                    cross, displaced = other/'cross-replaced.txt', other/'cross-displaced.txt'
                    original_inode = origin.stat().st_ino
                    task = replace_after_rename('move', origin, cross, displaced, 'before_trash')
                    assert task['state'] == 'needs_attention' and not task['undo_available'], task
                    assert origin.stat().st_ino == original_inode and origin.read_text() == 'preserve this source'
                    assert task['output_identity']['ino'] == displaced.stat().st_ino != cross.stat().st_ino
                    assert not task.get('source_trash') or not Path(task['source_trash']['path']).exists()
                    assert len(task['mutations']) == 1 and task['mutations'][0]['state'] == 'applied'
                    check('a replaced cross-filesystem publication leaves the source in its original location')
                    cross=other/'cross.txt';origin=base/'cross-original.txt';origin.write_text('cross filesystem')
                    task,_,_=operate('move',origin,cross)
                    assert task['state']=='completed' and not origin.exists() and cross.read_text()=='cross filesystem'
                    original_data=env['XDG_DATA_HOME'];env['XDG_DATA_HOME']=str(other/'private-data')
                    try:assert undo(task)['state']=='undone'
                    finally:env['XDG_DATA_HOME']=original_data
                    assert origin.read_text()=='cross filesystem' and not cross.exists()
                    check('actual cross filesystem move retains original in Trash and undo restores both locations')
                    origin=linked_tree(base/'cross-links');cross=other/'cross-links'
                    task,_,_=operate('move',origin,cross)
                    assert task['state']=='completed' and not origin.exists()
                    assert (cross/'original').samefile(cross/'nested'/'alias')
                    archived = Path(task['source_trash']['path'])/'original'
                    before = archived.stat()
                    archived.write_bytes(b'later bytes!')
                    os.utime(archived, ns=(before.st_atime_ns, before.st_mtime_ns))
                    _,_,events=operate('undo',target_id=task['id'])
                    assert any(event.get('event')=='error' for event in events)
                    assert not origin.exists() and (cross/'original').read_bytes()==b'shared bytes'
                    assert archived.read_bytes()==b'later bytes!'
                    archived.write_bytes(b'shared bytes')
                    os.utime(archived, ns=(before.st_atime_ns, before.st_mtime_ns))
                    check('cross filesystem Undo rejects modified contents in the original directory in Trash')
                    env['XDG_DATA_HOME']=str(other/'private-data')
                    try:undone=undo(task)
                    finally:env['XDG_DATA_HOME']=original_data
                    assert undone['state']=='undone' and not cross.exists()
                    assert (origin/'original').samefile(origin/'nested'/'alias')
                    saved=Path(undone['undo_trash']['path'])
                    assert (saved/'original').samefile(saved/'nested'/'alias')
                    check('cross filesystem directory move and Undo retain both sets of hard links')
                    origin=sparse_file(base/'cross-sparse',sparse_size);cross=other/'cross-sparse'
                    task,_,_=operate('move',origin,cross)
                    assert task['state']=='completed' and not origin.exists()
                    moved_layout=sparse_layout(cross)
                    assert moved_layout['data']==original_layout['data'] and 0<moved_layout['blocks']*512<sparse_size//4
                    env['XDG_DATA_HOME']=str(other/'private-data')
                    try:undone=undo(task)
                    finally:env['XDG_DATA_HOME']=original_data
                    assert undone['state']=='undone' and not cross.exists() and origin.read_bytes()==sparse.read_bytes()
                    assert sparse_layout(origin)==original_layout
                    assert sparse_layout(Path(undone['undo_trash']['path']))==moved_layout
                    result['cross_sparse']=moved_layout
                    check('cross filesystem sparse move and Undo preserve source and destination data ranges')
                    cross=other/'annotated-replacement';cross.write_text('existing destination')
                    try:
                        os.setxattr(cross,USER_ATTRIBUTE,b'destination attribute')
                    except OSError as error:
                        assert error.errno==errno.ENOTSUP
                        for operation in ('copy','move'):
                            task,_,_=operate(operation,child,cross,choice='replace')
                            assert task['state']=='failed' and 'extended attributes' in task['message']
                            assert task['stage_removed'] and not task['mutations']
                            assert cross.read_text()=='existing destination'
                            assert child.read_text()=='retained permissions'
                            assert os.getxattr(child,USER_ATTRIBUTE)==ATTRIBUTE_VALUE
                        check('real target without user xattrs refuses both Copy and Move before replacing or trashing either item')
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
            def interrupt(request,after=1,legacy_path=None):
                ready=base/('interrupt-'+uuid.uuid4().hex)
                code=f"""import sys,os,signal
sys.path.insert(0,{str(WORKER.parent)!r})
import task_worker as w
original=w.rename_new
count=0
def rename(source,target,**options):
    global count
    original(source,target,**options);count+=1
    if count=={after}:
        open({str(ready)!r},'w').write('after actual rename')
        os.kill(os.getpid(),signal.SIGSTOP)
w.rename_new=rename
raise SystemExit(w.main())
"""
                if legacy_path is not None:
                    code=code.replace('import task_worker as w',
                        'import importlib.util\nspec=importlib.util.spec_from_file_location("legacy_file_worker",'+repr(str(legacy_path))+')\nw=importlib.util.module_from_spec(spec)\nspec.loader.exec_module(w)')
                job=start(request,code);events=[];deadline=time.monotonic()+15
                while not ready.exists():
                    assert time.monotonic()<deadline and job[0].poll() is None,events
                    if select.select([job[0].stdout],[],[],.05)[0]:
                        event=message(job,2);events.append(event)
                        if event and event.get('task',{}).get('state')=='waiting_conflict':
                            job[0].stdin.write(b'{"command":"choice","choice":"replace"}\n');job[0].stdin.flush()
                job[0].kill();assert job[0].wait(timeout=5)==-signal.SIGKILL
                result.setdefault('interruptions',[]).append(dict(request=job[1],after_native_rename=after,wrapper_sha256=hashlib.sha256(code.encode()).hexdigest(),wrapper=code,events=events,exit_code=job[0].returncode))
                return request.get('target_id',job[1]['id'])
            def preview(task_id):
                _,_,events=operate('inspect_recovery',target_id=task_id)
                return next(e['plan'] for e in events if e.get('event')=='recovery_plan')
            def recover(task_id,plan):return operate('recover',target_id=task_id,receipt=plan['receipt'])
            raced_target = Path(partial_replacement['destination'])
            assert not preview(partial_replacement['id'])['can_apply']
            occupant = base/'raced-replacement-occupant.txt'
            raced_target.rename(occupant)
            plan = preview(partial_replacement['id'])
            assert plan['can_apply'], plan
            recovered,_,_=recover(partial_replacement['id'],plan)
            assert recovered['state']=='recovered'
            assert raced_target.stat().st_ino == partial_replacement['replaced']['identity']['ino']
            assert raced_target.read_bytes() == occupant.read_bytes() == b'other writer'
            check('explicit recovery restores the archived replacement after the competing file is moved aside')
            task,_,_=operate('copy',incoming,replaced,choice='replace')
            child = Path(task['replaced']['path'])/'child'
            before = child.stat()
            edit_before_restore = f'''import os, sys
from pathlib import Path
sys.path.insert(0, {str(WORKER.parent)!r})
import task_worker as w
restore = w.Task.restore
def change(self, item, destination, **options):
    child = Path(item['path'])/'child'
    before = child.stat()
    child.write_bytes(b'new edit')
    os.utime(child, ns=(before.st_atime_ns, before.st_mtime_ns))
    return restore(self, item, destination, **options)
w.Task.restore = change
raise SystemExit(w.main())
'''
            events = finish(start(dict(operation='undo', target_id=task['id']), edit_before_restore))
            attention = [event['task'] for event in events if event.get('event')=='task'][-1]
            assert attention['state'] == 'needs_attention' and not replaced.exists()
            kept = Path(attention['undo_trash']['path'])
            assert (kept/'child').read_bytes() == b'new data' and child.read_bytes() == b'new edit'
            Path(attention['undo_trash']['info']).unlink()
            plan = preview(task['id'])
            assert plan['can_apply'] and plan['warnings'], plan
            recovered,_,_=recover(task['id'],plan)
            assert recovered['state']=='completed' and (replaced/'child').read_bytes()==b'new data'
            assert child.read_bytes()==b'new edit'
            child.write_bytes(b'old data')
            os.utime(child, ns=(before.st_atime_ns, before.st_mtime_ns))
            assert undo(recovered)['state']=='undone' and (replaced/'child').read_bytes()==b'old data'
            check('Undo rechecks a Trash backup at restore time and explicit recovery can return the published copy')
            large_task = interrupt(dict(operation='copy', source=str(large_sparse), destination=str(large_copy)))
            plan = preview(large_task)
            assert plan['can_apply'], plan
            before = large_copy.stat()
            edit_sparse_gap(large_copy, b'edit')
            assert not preview(large_task)['can_apply']
            _, _, events = recover(large_task, plan)
            assert any(event.get('event') == 'error' for event in events) and large_copy.exists()
            edit_sparse_gap(large_copy, bytes(4))
            assert large_copy.stat().st_blocks > before.st_blocks
            plan = preview(large_task)
            assert plan['can_apply'], plan
            recovered, _, _ = recover(large_task, plan)
            assert recovered['state'] == 'recovered' and large_sparse.exists() and not large_copy.exists()
            check('Recovery detects nonzero bytes added to a hole but accepts the same logical zeros allocated on disk')
            if os.stat('/dev/shm').st_dev!=os.stat(base).st_dev:
                with tempfile.TemporaryDirectory(dir='/dev/shm',prefix='luma-edited-move-') as other:
                    other=Path(other)
                    for boundary in ('published','before_trash'):
                        live_target=other/'live-target';live_child.write_text('snapshot')
                        task=edit_during_copy('move',live_source,live_target,boundary)
                        assert task['state']=='needs_attention' and task['published']
                        assert live_child.read_text()=='edited while copying'
                        assert (live_target/'nested'/'child').read_text()=='snapshot'
                        assert all(step['source']!=str(live_source) for step in task['mutations'])
                        if reservation:=task.get('source_trash'):
                            assert not Path(reservation['path']).exists() and not Path(reservation['info']).exists()
                        original_data=env['XDG_DATA_HOME'];env['XDG_DATA_HOME']=str(other/'private-data')
                        try:
                            plan=preview(task['id']);assert plan['can_apply'],plan
                            task,_,_=recover(task['id'],plan)
                        finally:env['XDG_DATA_HOME']=original_data
                        assert task['state']=='recovered' and not live_target.exists()
                        assert live_child.read_text()=='edited while copying'
                        check('cross-volume Move preserves a descendant edit and recovers the published copy at '+boundary)
            recover_source=base/'recover-source.txt';recover_source.write_text('recover original')
            recover_target=base/'recover-target.txt'
            interrupted_id=interrupt(dict(operation='rename',source=str(recover_source),destination=str(recover_target)))
            plan=preview(interrupted_id);assert plan['can_apply'] and len(plan['actions'])==1
            task,_,_=recover(interrupted_id,plan)
            assert task['state']=='recovered' and recover_source.read_text()=='recover original' and not recover_target.exists()
            check('explicit recovery restores a rename interrupted after its real syscall')
            interrupted_id=interrupt(dict(operation='rename',source=str(recover_source),destination=str(recover_target)))
            plan=preview(interrupted_id);recover_target.write_text('edited after review')
            task,_,events=recover(interrupted_id,plan)
            assert any(e.get('event')=='error' for e in events) and recover_target.read_text()=='edited after review' and not recover_source.exists()
            check('recovery rejects a changed review receipt without moving later edits')
            recover_source.write_text('occupied original')
            assert not preview(interrupted_id)['can_apply'] and recover_source.read_text()=='occupied original'
            check('recovery refuses an occupied previous location')
            for boundary in (1,2):
                src=base/('replace-source-'+str(boundary));dst=base/('replace-destination-'+str(boundary))
                src.write_text('new content');dst.write_text('old content')
                interrupted_id=interrupt(dict(operation='copy',source=str(src),destination=str(dst)),boundary)
                plan=preview(interrupted_id);assert plan['can_apply'],plan
                task,_,_=recover(interrupted_id,plan)
                assert task['state']=='recovered' and src.read_text()=='new content' and dst.read_text()=='old content'
                saved=[item for field,item in task.items()if field.startswith('recovery_saved_')]
                assert saved and all(Path(item['path']).exists()for item in saved)
                assert not Path(task['stage']).exists()
                check('replacement recovery at actual rename boundary '+str(boundary)+' retains published or staged copy and restores old destination')
            for boundary in (1,2):
                src=base/('undo-source-'+str(boundary));dst=base/('undo-destination-'+str(boundary))
                src.write_text('new content');dst.write_text('old content')
                task,_,_=operate('copy',src,dst,choice='replace')
                interrupted_id=interrupt(dict(operation='undo',target_id=task['id']),boundary)
                plan=preview(interrupted_id);assert plan['can_apply'],plan
                task,_,_=recover(interrupted_id,plan)
                assert task['state']=='completed' and task['undo_available'] and dst.read_text()=='new content'
                task=undo(task);assert task['state']=='undone' and dst.read_text()=='old content'
                check('interrupted undo recovery at boundary '+str(boundary)+' restores completed task and permits subsequent undo')
            src=base/'retry-source';dst=base/'retry-destination';src.write_text('new content');dst.write_text('old content')
            interrupted_id=interrupt(dict(operation='copy',source=str(src),destination=str(dst)),2)
            plan=preview(interrupted_id);assert plan['can_apply']
            interrupt(dict(operation='recover',target_id=interrupted_id,receipt=plan['receipt']))
            plan=preview(interrupted_id);assert plan['can_apply'],plan
            task,_,_=recover(interrupted_id,plan)
            assert task['state']=='recovered' and dst.read_text()=='old content' and src.read_text()=='new content'
            check('recovery interrupted after a real syscall can be reviewed and safely continued')
            # A real unpublished partial copy is kept intact for review.
            stage_ready=base/'stage-recovery-ready'
            stage_code=cancel_code.replace(str(cancel_ready),str(stage_ready))
            stage_target=base/'never-published.bin'
            job=start(dict(operation='copy',source=str(large),destination=str(stage_target)),stage_code)
            deadline=time.monotonic()+10
            while not stage_ready.exists():
                assert time.monotonic()<deadline and job[0].poll() is None
                if select.select([job[0].stdout],[],[],.05)[0]:message(job,2)
            job[0].kill();job[0].wait(timeout=5)
            stage_id=job[1]['id'];plan=preview(stage_id)
            assert plan['can_apply'] and len(plan['actions'])==1 and plan['actions'][0]['kind']=='trash_staging'
            task,_,_=recover(stage_id,plan)
            assert task['state']=='recovered' and not stage_target.exists() and not Path(task['stage']).exists()
            saved=Path(task['recovery_saved_0']['path'])/'payload'
            assert saved.read_bytes()==b'z'*1024*1024 and large.stat().st_size==96*1024*1024
            check('recovery keeps an actual interrupted first MiB staging payload in Trash without publishing or deleting it')
            folder=base/'recovery-tree';folder.mkdir();(folder/'child').write_text('before')
            moved_folder=base/'recovery-tree-moved'
            interrupted_id=interrupt(dict(operation='rename',source=str(folder),destination=str(moved_folder)))
            (moved_folder/'child').write_text('later child edit')
            assert not preview(interrupted_id)['can_apply'] and (moved_folder/'child').read_text()=='later child edit' and not folder.exists()
            check('recovery compares descendant contents and refuses a changed tree')
            published=base/'interrupted-links'
            interrupted_id=interrupt(dict(operation='copy',source=str(links),destination=str(published)))
            plan=preview(interrupted_id);assert plan['can_apply'],plan
            assert (published/'original').samefile(published/'nested'/'alias')
            split_link(published)
            assert not preview(interrupted_id)['can_apply']
            _,_,events=recover(interrupted_id,plan)
            assert any(e.get('event')=='error' for e in events) and (published/'nested'/'alias').read_text()=='shared bytes'
            check('interrupted copy recovery blocks a hard-link split after review and keeps both locations')
            published=base/'interrupted-acl'
            interrupted_id=interrupt(dict(operation='copy',source=str(annotated),destination=str(published)))
            plan=preview(interrupted_id);assert plan['can_apply'],plan
            changed_acl=published/'child';before=changed_acl.stat()
            os.setxattr(changed_acl,ACCESS_ACL,named_acl(0))
            assert changed_acl.stat().st_mode==before.st_mode and changed_acl.stat().st_mtime_ns==before.st_mtime_ns
            assert not preview(interrupted_id)['can_apply']
            _,_,events=recover(interrupted_id,plan)
            assert any(e.get('event')=='error' for e in events)
            assert annotated.is_dir() and os.getxattr(changed_acl,ACCESS_ACL)==named_acl(0)
            check('interrupted recovery rejects a descendant ACL edit with unchanged file mode, time and data')
            fifo=base/'special-fifo';os.mkfifo(fifo)
            task,_,_=operate('trash',fifo)
            assert task['state']=='failed' and fifo.exists() and not task['mutations']
            check('unsupported special-file fingerprint fails before its Trash rename and leaves the original in place')
            if os.stat('/dev/shm').st_dev!=os.stat(base).st_dev:
                with tempfile.TemporaryDirectory(dir='/dev/shm',prefix='luma-recovery-')as other:
                    other=Path(other);origin=base/'recover-cross-original';origin.write_text('cross recovery')
                    dest=other/'recover-cross-output'
                    interrupted_id=interrupt(dict(operation='move',source=str(origin),destination=str(dest)),2)
                    original_data=env['XDG_DATA_HOME'];env['XDG_DATA_HOME']=str(other/'private-data')
                    try:
                        plan=preview(interrupted_id);assert plan['can_apply'],plan
                        task,_,_=recover(interrupted_id,plan)
                    finally:env['XDG_DATA_HOME']=original_data
                    assert task['state']=='recovered' and origin.read_text()=='cross recovery' and not dest.exists()
                    saved=[item for key,item in task.items()if key.startswith('recovery_saved_')]
                    assert any(Path(item['path']).is_file() and Path(item['path']).read_text()=='cross recovery'for item in saved)
                    check('actual cross filesystem recovery restores original and retains the published copy on its own volume')
            src=base/'denial-source';dst=base/'denial-destination';src.write_text('new content');dst.write_text('old content')
            interrupted_id=interrupt(dict(operation='copy',source=str(src),destination=str(dst)),2)
            denied=base/'denied-data';denied.mkdir();denied.chmod(0o500)
            plan=preview(interrupted_id);assert plan['can_apply']
            original_data=env['XDG_DATA_HOME'];env['XDG_DATA_HOME']=str(denied)
            try:task,_,events=recover(interrupted_id,plan)
            finally:denied.chmod(0o700);env['XDG_DATA_HOME']=original_data
            assert task['state']=='needs_attention' and dst.read_text()=='new content' and src.read_text()=='new content'
            assert any(e.get('event')=='error'for e in events)
            plan=preview(interrupted_id);assert plan['can_apply'],plan
            task,_,_=recover(interrupted_id,plan)
            assert task['state']=='recovered' and dst.read_text()=='old content'
            check('actual Trash permission failure preserves recovery data and a fresh review can retry')
            legacy=base/'legacy-worker.py'
            legacy_bytes=subprocess.check_output(['git','show','1b15c9f:files/task_worker.py'],cwd=ROOT)
            legacy.write_bytes(legacy_bytes)
            old_src=base/'legacy-original';old_dst=base/'legacy-result';old_src.write_text('old worker data')
            interrupted_id=interrupt(dict(operation='rename',source=str(old_src),destination=str(old_dst)),legacy_path=legacy)
            plan=preview(interrupted_id)
            assert not plan['can_apply'] and 'older task' in plan['message'] and not old_src.exists() and old_dst.read_text()=='old worker data'
            result['legacy_worker']=dict(commit='1b15c9f',sha256=hashlib.sha256(legacy_bytes).hexdigest())
            check('actual prior v1 worker interruption remains readable and refuses automatic recovery without sufficient receipts')
            prior_root=base/'prior-v2';prior_root.mkdir()
            prior=prior_root/'task_worker.py'
            prior_bytes=subprocess.check_output(['git','show','a6ebb63:files/task_worker.py'],cwd=ROOT)
            prior.write_bytes(prior_bytes)
            (prior_root/'file_queue.py').write_bytes(subprocess.check_output(
                ['git','show','a6ebb63:files/file_queue.py'],cwd=ROOT))
            prior_source=linked_tree(base/'prior-source');prior_target=base/'prior-target'
            sparse_file(prior_source/'legacy-sparse', 8 * 1024**2)
            rename=dict(operation='rename',source=str(prior_source),destination=str(prior_target))
            events=finish(start(rename,worker=prior))
            prior_task=[e['task'] for e in events if e.get('event')=='task'][-1]
            assert prior_task['state']=='completed' and 'hardlink_fingerprint' not in prior_task
            assert 'content_fingerprint' not in prior_task
            assert undo(prior_task)['state']=='undone' and (prior_source/'original').samefile(prior_source/'nested'/'alias')
            legacy_input = base/'old-worker-input.txt'
            legacy_input.write_text('incoming old worker data')
            for worker in (legacy, prior):
                existing = base/'old-worker-replacement.txt'
                existing.write_text('before old worker replacement')
                request = dict(operation='copy', source=str(legacy_input), destination=str(existing))
                events = finish(start(request, worker=worker), 'replace')
                replacement = [event['task'] for event in events if event.get('event')=='task'][-1]
                assert replacement['state'] == 'completed'
                assert undo(replacement)['state'] == 'undone'
                assert existing.read_text() == 'before old worker replacement'
            check('completed v1 and early v2 replacements still support Undo with their original Trash receipts')
            interrupted_id=interrupt(rename,legacy_path=prior)
            plan=preview(interrupted_id);assert plan['can_apply'],plan
            settled,_,_=recover(interrupted_id,plan)
            assert settled['state']=='recovered' and (prior_source/'original').samefile(prior_source/'nested'/'alias')
            result['prior_v2_worker']=dict(commit='a6ebb63',sha256=hashlib.sha256(prior_bytes).hexdigest())
            check('actual prior v2 receipts without link fingerprints still support Undo and interrupted recovery')

            # Keep the new history branch independent of the legacy worker fixtures.
            env['XDG_STATE_HOME'] = str(base/'redo-state')
            env['XDG_DATA_HOME'] = str(base/'redo-data')
            original, conflict, renamed = (base/name for name in ('redo-source', 'redo-copy', 'redo-renamed'))
            original.write_text('copied bytes')
            conflict.write_text('keep this')
            copied, _, _ = operate('copy', original, conflict, choice='keep_both')
            output = Path(copied['destination'])
            inode = output.stat().st_ino
            moved, _, _ = operate('rename', output, renamed)
            undo_rename = undo_latest(moved)
            undo_copy = undo_latest(copied)
            redo(undo_rename, refused=True)
            original.write_text('edited since copy')
            backup, info = (Path(undo_copy['undo_trash'][k]) for k in ('path', 'info'))
            refused, events = occupy_before_rename(redo_request(undo_copy), output)
            assert refused['state'] == 'undone' and any(e['event'] == 'error' for e in events)
            assert output.read_bytes() == b'other writer' and backup.stat().st_ino == inode and info.exists()
            output.unlink()
            redo(undo_copy)
            assert output.stat().st_ino == inode and output.read_text() == 'copied bytes'
            assert not backup.exists() and not info.exists() and conflict.read_text() == 'keep this'
            redone = redo(undo_rename)
            assert not output.exists() and renamed.stat().st_ino == inode
            check('Redo preserves Keep both and the original copy across a destination race and a subsequent rename')

            again = undo_latest(redone)
            redo(undo_rename, refused=True)
            assert output.stat().st_ino == inode and not renamed.exists()
            redone = redo(again)
            stale = undo_latest(redone)
            assert output.stat().st_ino == inode and not renamed.exists()
            check('Repeated Undo and Redo reject a stale token for the same task ID')

            trashed, _, _ = operate('trash', output)
            item, info = (Path(trashed['trash'][k]) for k in ('path', 'info'))
            metadata = info.read_bytes()
            undone = undo_latest(trashed)
            redo(stale, refused=True)
            saved = info.parent.rename(info.parent.with_name('saved-info'))
            info.parent.mkdir(mode=0o700)
            redo(undone, refused=True)
            assert output.stat().st_ino == inode and not item.exists() and not info.exists()
            info.parent.rmdir()
            saved.rename(info.parent)
            redone = redo(undone)
            assert not output.exists() and item.stat().st_ino == inode and info.read_bytes() == metadata
            undo_latest(redone)
            assert output.stat().st_ino == inode and not item.exists() and not info.exists()
            check('A new Trash action invalidates older Redo and requires the original metadata directory for retry')

            for operation in ('copy', 'move'):
                source, target = base/('redo-'+operation+'-tree'), base/('redo-'+operation+'-result')
                source.mkdir()
                (source/'child').write_bytes(b'original')
                task, _, _ = operate(operation, source, target)
                undone = undo_latest(task)
                kept = Path(undone['undo_trash']['path']) if operation == 'copy' else source
                child = kept/'child'
                before = child.stat()
                child.write_bytes(b'modified')
                os.utime(child, ns=(before.st_atime_ns, before.st_mtime_ns))
                redo(undone, refused=True)
                assert child.read_bytes() == b'modified' and not target.exists()
                if operation == 'copy':
                    assert (source/'child').read_bytes() == b'original' and Path(undone['undo_trash']['info']).exists()
                check('Redo keeps descendant edits after Undo of '+operation+' despite unchanged size and mtime')

            task, _, _ = operate('copy', original, renamed)
            undone = undo_latest(task)
            backup, info = (Path(undone['undo_trash'][k]) for k in ('path', 'info'))
            metadata = info.read_bytes()
            info.write_bytes(b'changed')
            redo(undone, refused=True)
            assert backup.exists() and info.read_bytes() == b'changed' and not renamed.exists()
            info.write_bytes(metadata)
            task_id = interrupt(redo_request(undone))
            assert renamed.exists() and not backup.exists() and info.read_bytes() == metadata
            plan = preview(task_id)
            assert plan['can_apply'] and [a['kind'] for a in plan['actions']] == ['retrash'], plan
            recovered, _, _ = recover(task_id, plan)
            assert recovered['state'] == 'recovered' and not recovered['undo_available'] and not renamed.exists()
            assert backup.stat().st_ino == task['output_identity']['ino'] and info.read_bytes() == metadata
            assert original.read_text() == backup.read_text() == 'edited since copy'
            check('Redo checks Trash metadata and recovery reverses only the interrupted restoration after SIGKILL')
            for action in ('copy', 'rename', 'move'):
                a, b = base/(action+'-incoming.txt'), base/(action+'-existing.txt')
                a.write_text('incoming')
                b.write_text('previous')
                before = b.stat().st_ino
                replaced, _, _ = operate(action, a, b, choice='replace')
                after = b.stat().st_ino
                undone = undo_latest(replaced)
                assert b.read_text() == 'previous' and b.stat().st_ino == before
                assert a.read_text() == 'incoming'
                if action == 'copy':
                    a.write_text('unrelated change')
                redone = redo(undone)
                assert b.stat().st_ino == after and b.read_text() == 'incoming'
                assert a.exists() == (action == 'copy')
                again = undo_latest(redone)
                assert b.read_text() == 'previous' and b.stat().st_ino == before
                b.write_text('new edit')
                redo(again, refused=True)
                assert b.read_text() == 'new edit' and b.stat().st_ino == before
                if action == 'copy':
                    assert Path(again['undo_trash']['path']).read_text() == 'incoming'
                else:
                    assert a.read_text() == 'incoming'
                check(action+' replacement redo is reversible and refuses a changed original')

            a, b = base/'changed-copy-source', base/'changed-copy-target'
            a.write_text('incoming')
            b.write_text('previous')
            undone = undo_latest(operate('copy', a, b, choice='replace')[0])
            backup = Path(undone['undo_trash']['path'])
            backup.write_text('changed')
            redo(undone, refused=True)
            assert b.read_text() == 'previous' and backup.read_text() == 'changed'
            check('a changed replacement backup blocks redo before vacating the original')

            a, b, output = base/'first-copy', base/'second-copy', base/'chain-result'
            a.write_text('first')
            b.write_text('second')
            first = operate('copy', a, output)[0]
            original_inode = output.stat().st_ino
            second = operate('copy', b, output, choice='replace')[0]
            replaced_inode = output.stat().st_ino
            undo_second = undo_latest(second)
            undo_first = undo_latest(first)
            assert not output.exists()
            redo(undo_first)
            assert output.read_text() == 'first' and output.stat().st_ino == original_inode
            redone = redo(undo_second)
            assert output.read_text() == 'second' and output.stat().st_ino == replaced_inode
            check('two successive redos restore the exact earlier copy and then its replacement')
            undone = undo_latest(redone)
            namesake = base/'namesake'
            shutil.copy2(output, namesake)
            namesake.replace(output)
            assert output.stat().st_ino != original_inode
            redo(undone, refused=True)
            assert output.read_text() == 'first' and output.stat().st_ino != original_inode
            check('a new namesake with identical content and mtime blocks replacement redo')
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
