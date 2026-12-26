#!/usr/bin/env python3
"""Exercise actual Linux directory watches and parent-death reader cleanup."""
import argparse
import ctypes
import errno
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

from desktop_package import activate

activate()
from luma.files import directory

ROOT = Path(__file__).resolve().parents[1]


def identity(pid):
    try:
        f=Path('/proc',str(pid),'stat').read_text().rsplit(') ',1)[1].split()
        return dict(pid=pid,start_ticks=f[19],parent=int(f[1]),state=f[0])
    except FileNotFoundError:return None


def event_reader(process):
    buffer = bytearray()

    def message():
        deadline = time.monotonic() + 10
        while b'\n' not in buffer:
            assert time.monotonic() < deadline, 'reader message timed out'
            if select.select([process.stdout], [], [], .1)[0]:
                data = os.read(process.stdout.fileno(), 65536)
                assert data, 'reader ended unexpectedly'
                buffer.extend(data)
        line, _, remaining = buffer.partition(b'\n')
        buffer[:] = remaining
        return json.loads(line)

    return message


def initial_listing(message):
    events = []
    while True:
        event = message()
        events.append(event)
        if event['event'] == 'done':
            return events


def check_fallback(run, processes, result):
    for syscall, error, attempts in (
        ('inotify_init1', 'EMFILE', '1..2'),
        ('inotify_add_watch', 'ENOSPC', '1+'),
    ):
        with tempfile.TemporaryDirectory(prefix='fixture-fault-', dir=run) as temporary:
            workspace = Path(temporary)
            path = workspace/'folder'
            path.mkdir()
            home, documents = workspace/'home', workspace/'home'/'Documents'
            documents.mkdir(parents=True)
            (path/'original.txt').write_text('original')
            replacement = workspace/'replacement'
            if error == 'ENOSPC':
                replacement.mkdir()
                os.link(path/'original.txt', replacement/'original.txt')
            trace = run/(error+'.trace')
            command = ['strace', '-D', '-o', str(trace), '-e', 'trace=inotify_init1,inotify_add_watch,close',
                       '-e', f'inject={syscall}:error={error}:when={attempts}',
                       sys.executable, str(ROOT/'files/scan.py')]
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       env=dict(os.environ, HOME=str(home)))
            processes.append(process)
            request = dict(path=str(path), initial=str(path), sort='name', hidden=False,
                           descending=False, parent_pid=os.getpid(), breadcrumb_targets=error == 'ENOSPC')
            process.stdin.write(json.dumps(request).encode()+b'\n')
            process.stdin.close()
            message = event_reader(process)
            initial = initial_listing(message)[-1]
            assert initial['watching'] and initial['watch_mode'] == 'poll'
            assert initial['watch_errno'] == getattr(errno, error)
            original = identity(process.pid)
            assert original and original['parent'] == os.getpid()

            if error == 'ENOSPC':
                def documents_location(event):
                    return next(item for item in event['places'] if item['path'] == str(documents))

                original_location = documents_location(initial)
                assert original_location['available'] and not original_location['read_only']
                try:
                    documents.chmod(0o555)
                    place_revoked = message()
                    assert place_revoked['event'] == 'places', place_revoked
                    assert documents_location(place_revoked)['read_only'], place_revoked
                finally:
                    documents.chmod(0o755)
                place_restored = message()
                assert place_restored['event'] == 'places', place_restored
                assert documents_location(place_restored) == original_location
                assert identity(process.pid)['start_ticks'] == original['start_ticks']
                result['checks'].append(dict(name='the same polling reader updates Locations outside its listed directory',
                                             passed=True, revoked=place_revoked, restored=place_restored))

                depth = len(workspace.parts) - 1
                writable = initial['breadcrumb_targets'][depth]
                assert writable['available'] and not writable['read_only']
                try:
                    workspace.chmod(0o555)
                    revoked = message()
                    assert revoked == dict(event='breadcrumb_targets',
                                           updates=[[depth, dict(available=True, read_only=True)]]), revoked
                finally:
                    workspace.chmod(0o700)
                restored = message()
                assert restored == dict(event='breadcrumb_targets', updates=[[depth, writable]]), restored
                result['checks'].append(dict(name='the polling reader updates only the changed breadcrumb under ENOSPC',
                                             passed=True, revoked=revoked, restored=restored))

            (path/'created.txt').write_text('created')
            if error == 'ENOSPC':
                os.link(path/'created.txt', replacement/'created.txt')
            assert message()['event'] == 'changed'
            if error == 'EMFILE':
                assert message()['event'] == 'watch_restored'
                (path/'restored.txt').write_text('inotify notification')
                assert message()['event'] == 'changed'
                description = 'polling detects new files after EMFILE and the same reader restores inotify'
            else:
                (path/'original.txt').write_text('a longer original')
                assert message()['event'] == 'changed'
                path.rename(workspace/'retired')
                replacement.rename(path)
                relocated = message()
                assert relocated['event'] == 'places', relocated
                location = next(item for item in relocated['places'] if item['path'] == str(path))
                assert location['_directory_identity'] == dict(dev=path.stat().st_dev, ino=path.stat().st_ino)
                assert message()['event'] == 'changed'
                assert not any(os.readlink(fd) == 'anon_inode:inotify'
                               for fd in Path('/proc', str(process.pid), 'fd').iterdir())
                description = 'polling detects metadata and folder replacement during sustained ENOSPC without leaking inotify descriptors'
            assert identity(process.pid)['start_ticks'] == original['start_ticks']
            process.terminate()
            assert process.wait(timeout=5) == -signal.SIGTERM
            assert f' {error} ' in trace.read_text()
            result['checks'].append(dict(name=description, passed=True, identity=original,
                                         watch_errno=initial['watch_errno'], trace=trace.name))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--watch-faults', action='store_true', help='inject watcher setup failures in isolated readers with strace')
    modes.add_argument('--expect-watch-limit', action='store_true',
                       help='require a real inotify resource shortage and check sustained polling separately')
    args = parser.parse_args()
    run=ROOT/'.local/verification'/f'files-reader-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True,exist_ok=False)
    result=dict(scope='actual scan.py process and Linux inotify/parent-death, no GUI or Core acceptance',checks=[])
    if args.expect_watch_limit:
        result['scope'] = 'actual scan.py polling under a live watch limit and parent death, no inotify acceptance'
    processes=[]
    reader_pid=None
    try:
        libc=ctypes.CDLL(None,use_errno=True)
        libc.prctl.argtypes=[ctypes.c_int,ctypes.c_ulong,ctypes.c_ulong,ctypes.c_ulong,ctypes.c_ulong]
        libc.prctl.restype=ctypes.c_int
        assert libc.prctl(36,1,0,0,0)==0
        with tempfile.TemporaryDirectory(prefix='fixture-',dir=run)as temporary:
            folder=Path(temporary);(folder/'original.txt').write_text('original')
            request=dict(path=str(folder),initial=str(folder),sort='name',hidden=False,descending=False,parent_pid=os.getpid())
            process=subprocess.Popen([sys.executable,str(ROOT/'files/scan.py')],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            processes.append(process)
            process.stdin.write(json.dumps(request).encode()+b'\n');process.stdin.close()
            message = event_reader(process)
            events = initial_listing(message)
            initial = events[-1]
            if args.expect_watch_limit:
                assert initial['watching'] and initial['watch_mode'] == 'poll'
                assert initial['watch_errno'] in (errno.EMFILE, errno.ENFILE, errno.ENOSPC)
            else:
                assert initial['watch_mode'] == 'inotify'
            assert any(row['name']=='original.txt'for e in events if e['event']=='rows'for row in e['rows'])
            (folder/'created.txt').write_text('created')
            assert message()['event']=='changed'
            result['checks'].append(dict(name='actual live reader emits a real filesystem change after its completed listing',passed=True,identity=identity(process.pid),events=events))
            if args.expect_watch_limit:
                # Each change must arrive before any watch_restored event.
                created = folder/'created.txt'
                renamed = folder/'renamed.txt'
                created.rename(renamed)
                assert message()['event'] == 'changed'
                renamed.write_text('updated through the same reader')
                assert message()['event'] == 'changed'
                renamed.unlink()
                assert message()['event'] == 'changed'
                assert process.poll() is None
                assert not any(os.readlink(fd) == 'anon_inode:inotify'
                               for fd in Path('/proc', str(process.pid), 'fd').iterdir())
                result['checks'].append(dict(name='the same polling reader observes rename, edit and removal',
                                             passed=True, watch_errno=initial['watch_errno']))
            process.terminate();assert process.wait(timeout=5)==-signal.SIGTERM
            # A separate actual parent owns the next reader. This verifier
            # adopts and reaps the orphan to verify its exact exit signal.
            wrapper=run/'parent.py'
            wrapper.write_text('''import json,os,signal,subprocess,sys
from pathlib import Path
p=subprocess.Popen([sys.executable,READER],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
request=REQUEST
request['parent_pid']=os.getpid()
p.stdin.write(json.dumps(request).encode()+b'\\n');p.stdin.flush()
while True:
    value=json.loads(p.stdout.readline())
    if value['event']=='done':break
ticks=Path('/proc',str(p.pid),'stat').read_text().rsplit(') ',1)[1].split()[19]
Path(READY).write_text(json.dumps(dict(pid=p.pid,start_ticks=ticks,parent=os.getpid())))
signal.pause()
'''.replace('READER',repr(str(ROOT/'files/scan.py'))).replace('REQUEST',repr(request)).replace('READY',repr(str(run/'parent-ready.json'))))
            parent=subprocess.Popen([sys.executable,str(wrapper)],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            processes.append(parent)
            deadline=time.monotonic()+10
            while not(run/'parent-ready.json').exists():
                assert parent.poll()is None,parent.communicate()
                assert time.monotonic()<deadline,'actual parent setup timed out'
                time.sleep(.02)
            original=json.loads((run/'parent-ready.json').read_text());reader_pid=original['pid']
            assert identity(reader_pid)['start_ticks']==original['start_ticks']and identity(reader_pid)['parent']==parent.pid
            parent_before=identity(parent.pid)
            fd=os.pidfd_open(parent.pid)
            try:signal.pidfd_send_signal(fd,signal.SIGKILL)
            finally:os.close(fd)
            assert parent.wait(timeout=5)==-signal.SIGKILL
            deadline=time.monotonic()+5
            while True:
                done,status=os.waitpid(reader_pid,os.WNOHANG)
                if done:break
                assert time.monotonic()<deadline,'reader survived actual parent death'
                time.sleep(.01)
            assert os.WIFSIGNALED(status)and os.WTERMSIG(status)==signal.SIGKILL
            assert identity(reader_pid)is None
            result['checks'].append(dict(name='actual parent SIGKILL causes its original reader to exit by configured SIGKILL and be reaped',passed=True,parent=parent_before,reader=original,wait_status=status))
            reader_pid=None
        if args.watch_faults:
            check_fallback(run, processes, result)
        result['passed']=True
    except BaseException:
        result['error']=traceback.format_exc();print(result['error'],flush=True)
    finally:
        for process in processes:
            if process.poll()is None:process.kill()
            process.wait(timeout=5)
        if reader_pid and identity(reader_pid):
            os.kill(reader_pid,signal.SIGKILL)
            try:os.waitpid(reader_pid,0)
            except ChildProcessError:pass
        paths = [Path(__file__), ROOT/'files/scan.py', ROOT/'scripts/desktop_package.py', Path(directory.__file__)]
        result['sources'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
        result['cleanup']=all(p.poll()is not None for p in processes)and not any(run.glob('fixture-*'))
        result['passed']=result.get('passed',False)and result['cleanup']
        (run/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
