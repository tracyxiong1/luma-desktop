#!/usr/bin/env python3
"""Actual standalone document-session entry, kernel mount and normal cleanup."""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import traceback
from control_client import ControlClient
from portal_documents import namespace
from document_portal_control import verify_documents_worker
from portal_frontend import default_version
from validation import wait
from validation_remote import _transport

ROOT=Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--flatpak-runtime', action='store_true',
                        help='verify the standard private runtime path with the upstream 1.22.1 runtime')
    args = parser.parse_args()
    assert ctypes.CDLL(None).prctl(36,1,0,0,0)==0
    run=ROOT/'.local/verification'/f'document-session-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}';run.mkdir(parents=True)
    paths=[Path(__file__),*[ROOT/'scripts'/n for n in ('run-session.py','run-session.sh','display_lease.py','portal_documents.py','portal_frontend.py','control_client.py','validation.py','validation_remote.py','verify-remote-input-integration.py')],ROOT/'dependencies/portal/frontend-source.json']
    if args.flatpak_runtime:
        paths.extend((ROOT/'dependencies/portal/modern-source.json', ROOT/'scripts/portal_upstream_runtime.py'))
    digest=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
    result=dict(scope='actual standalone wrapper, independent kernel mount inspection and original normal session shutdown',checks=[],sources={str(p.relative_to(ROOT)):digest(p)for p in paths},references=_transport.reference_processes())
    parent_namespace=os.readlink('/proc/self/ns/mnt');parent_mounts=Path('/proc/self/mountinfo').read_text();session=None;process=None
    try:
        try:expected_reuse=namespace()
        except RuntimeError:expected_reuse=None
        flags = ['--with-document-portal']
        if args.flatpak_runtime:
            flags = ['--with-flatpak-document-portal', '--upstream-portal-version', '1.22.1', '--profile', 'release']
        with (run/'launcher.log').open('wb') as log:
            process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), *flags, '--output-dir', str(run/'desktop')],
                                       stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        def ready():
            if process.poll()is not None:raise RuntimeError((run/'launcher.log').read_text())
            p=run/'desktop/session.json';return json.loads(p.read_text())if p.exists()else None
        session=wait(ready,'actual standalone document session',40);result['session']=session
        original=session['portal_document_state'];mounts=Path('/proc',str(session['session_pid']),'mountinfo').read_text()
        assert original['mount']['raw']in mounts and original['mount']['filesystem']=='fuse.portal'
        child_namespace=os.readlink('/proc/'+str(session['session_pid'])+'/ns/mnt')
        reused = child_namespace == parent_namespace
        assert reused == (bool(expected_reuse) and not args.flatpak_runtime)
        binary = Path('/proc', str(session['portal_documents_pid']), 'exe')
        if args.flatpak_runtime or default_version():
            from portal_upstream_runtime import verify as verify_upstream

            binary = verify_documents_worker(session, verify_upstream()/'libexec/xdg-document-portal')
        else:
            lock = json.loads((ROOT/'dependencies/portal/frontend-source.json').read_text())
            assert digest(binary) == lock['binaries']['xdg-document-portal']
        if args.flatpak_runtime:
            inside = Path('/run/user/0')
            alias = Path('/proc', str(session['session_pid']), 'root')/inside.relative_to('/')
            assert session['xdg_runtime_dir'] == str(inside) and alias.is_symlink()
            assert alias.readlink() == Path(session['runtime'])
            assert original['mount']['path'] == str(Path(session['runtime'])/'doc')
        result['checks'].append(dict(name='standalone entry prepares the private namespace and the locked daemon owns a real FUSE mount',
                                     passed=True, child_mount_namespace=child_namespace, reused=reused,
                                     binary_sha256=digest(binary)))
        with ControlClient(session['runtime'])as control:
            snapshot=wait(lambda:(s if(s:=control.state()['state'])['shell_connected']else None),'original Shell connection becomes ready')
            result['core_ready']=dict(shell_connected=snapshot['shell_connected'],window_count=len(snapshot['windows']))
        result['checks'].append(dict(name='the actual Core and Shell are available through the original session IPC from the calling namespace',passed=True))
        result['passed']=True
    except BaseException:result.update(passed=False,error=traceback.format_exc());print(result['error'],flush=True)
    finally:
        if process:
            if process.poll()is None:
                pid=session['session_pid']if session else process.pid
                if session:assert _transport.identity(pid)['start_ticks']==session['session_start_ticks']
                fd=os.pidfd_open(pid)
                try:signal.pidfd_send_signal(fd,signal.SIGTERM)
                finally:os.close(fd)
            process.wait(timeout=25)
        reaped=[]
        def done():
            for value in Path('/proc/self/task/'+str(os.getpid())+'/children').read_text().split():
                pid=int(value);original=_transport.identity(pid)
                try:ended,status=os.waitpid(pid,os.WNOHANG)
                except ChildProcessError:continue
                if ended:reaped.append(dict(process=original,wait_status=status))
            return not Path('/proc/self/task/'+str(os.getpid())+'/children').read_text().split()
        try:wait(done,'original standalone descendants reaped',10)
        except AssertionError as error:result.update(passed=False,cleanup_error=str(error))
        result['adopted_children_reaped']=reaped
        result['references_unchanged']=all((v:=_transport.identity(int(pid)))and v['start_ticks']==before['start_ticks']for pid,before in result['references'].items())
        result['sources_unchanged']=all(digest(p)==result['sources'][str(p.relative_to(ROOT))]for p in paths)
        result['parent_mounts_unchanged']=Path('/proc/self/mountinfo').read_text()==parent_mounts
        if session:
            cleanup=json.loads((run/'desktop/document-cleanup.json').read_text());result['document_cleanup']=cleanup
            result['cleanup']=process.returncode==0 and cleanup['unmounted']and not Path(session['runtime']).exists()and all(not Path('/proc',str(v)).exists()for k,v in session.items()if k.endswith('_pid')and type(v)is int)
        result['passed']=result.get('passed',False)and all(result.get(k)for k in ('cleanup','references_unchanged','sources_unchanged','parent_mounts_unchanged'))
        if result['passed']:result['checks'].append(dict(name='normal shutdown removes the original FUSE store and runtime, reaps original children and preserves host mounts and reference processes',passed=True))
        (run/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
